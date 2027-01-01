"""Voice Studio: build VOICEDAT.KWI from local TTS engines, WAV folders or cached packs.

The core stays stdlib only. Piper and Qwen3-TTS live in an optional venv of their own
(default ``out/voice-venv``, or ``OSM2RNSE_VOICE_VENV``) and run as a subprocess there.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import platform
import queue
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from array import array
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from osm2rnse import voice_phrases, voice_writer
from osm2rnse.workdir import clean_subprocess_env, user_data_dir

LogCb = Callable[[str], None]
CancelCb = Callable[[], bool]
ENGINES = ("piper", "qwen3", "wav-dir", "prebuilt")
TTS_ENGINES = ("piper", "qwen3")
PRESETS = ("core", "full")

# name: (language, license of the training data)
PIPER_VOICES: dict[str, tuple[str, str]] = {
    "de_DE-thorsten-high": ("de", "CC0"),
    "de_DE-thorsten-medium": ("de", "CC0"),
    "de_DE-eva_k-x_low": ("de", "M-AILABS, see model card"),
    "de_DE-kerstin-low": ("de", "CC0"),
    "en_US-lessac-high": ("en", "Blizzard 2013, research use"),
    "en_GB-alba-medium": ("en", "CC BY 4.0"),
}
_PIPER_DEFAULT = {"de": "de_DE-thorsten-high", "en": "en_US-lessac-high"}

QWEN_MODELS = {
    "voice-design": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign",
    "voice-clone": "Qwen/Qwen3-TTS-12Hz-1.7B-Base",
    "custom-voice": "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice",
}
_QWEN_SPEAKERS = {"de": "Serena", "en": "Ryan"}
DEFAULT_PROMPT = {
    "de": "Ruhige, warme, klare deutsche Navigationsstimme.",
    "en": "Calm, warm, clear English navigation voice.",
}
SAMPLE_SENTENCE = {"de": "In zweihundert Metern rechts abbiegen.", "en": "In two hundred meters, turn right."}

# Versions that have both torch and torchaudio wheels. OSM2RNSE_TORCH_INDEX overrides the index.
_TORCH = {
    "cuda": ("https://download.pytorch.org/whl/cu128", "2.11.*"),
    "rocm": ("https://download.pytorch.org/whl/rocm6.4", "2.9.*"),
    "cpu": ("https://download.pytorch.org/whl/cpu", None),
    "mps": (None, None),
}


class VoiceError(RuntimeError):
    """A voice request that cannot be fulfilled; the message is meant for the user."""


class VoiceCancelled(VoiceError):
    """The caller cancelled a running synthesis or installation."""


@dataclass
class VoiceConfig:
    engine: str
    lang: str = "de"
    model: str | None = None  # Piper voice name, or Qwen3 mode / model id
    preset: str = "core"
    speed: float = 1.0  # Piper only
    expressiveness: float = 0.667  # Piper noise_scale
    prompt: str = ""  # Qwen3 Voice Design
    clone_wav: str | None = None
    wav_dir: str | None = None
    pack: str | None = None

    def validate(self) -> VoiceConfig:
        if self.engine not in ENGINES:
            raise VoiceError(f"Unknown voice engine {self.engine!r}")
        if self.lang not in ("de", "en"):
            raise VoiceError("Voice language must be 'de' or 'en'")
        if self.preset not in PRESETS:
            raise VoiceError("Phrase preset must be 'core' or 'full'")
        if not 0.75 <= self.speed <= 1.35:
            raise VoiceError("Voice speed must be between 0.75 and 1.35")
        if not 0.0 <= self.expressiveness <= 1.0:
            raise VoiceError("Voice expressiveness must be between 0 and 1")
        self.voice_name()
        return self

    def voice_name(self) -> str:
        """Piper voice name or Qwen3 mode, with defaults applied."""
        if self.engine == "piper":
            name = self.model or _PIPER_DEFAULT[self.lang]
            if name not in PIPER_VOICES:
                raise VoiceError(f"Unknown Piper voice {name!r}; known: {', '.join(PIPER_VOICES)}")
            if PIPER_VOICES[name][0] != self.lang:
                raise VoiceError(f"Piper voice {name} does not speak language {self.lang!r}")
            return name
        if self.engine == "qwen3":
            name = self.model or ("voice-clone" if self.clone_wav else "voice-design")
            name = next((k for k, v in QWEN_MODELS.items() if name in (k, v, v.split("/")[1])), None)
            if name is None:
                raise VoiceError(f"Unknown Qwen3 model; use one of: {', '.join(QWEN_MODELS)}")
            if name == "voice-clone" and not self.clone_wav:
                raise VoiceError("Voice cloning needs a 3-10 s reference WAV")
            return name
        return self.engine


@dataclass
class VoicePack:
    data: bytes
    path: Path
    info: dict[str, Any]


# ── Locations and environment ──


def default_root() -> Path:
    """The source checkout when running from one, per-user data dir when frozen, else cwd."""
    if getattr(sys, "frozen", False):
        return user_data_dir()
    repo = Path(__file__).resolve().parents[2]
    return repo if (repo / "src" / "osm2rnse").is_dir() else Path.cwd()


def venv_dir() -> Path:
    env = os.environ.get("OSM2RNSE_VOICE_VENV")
    return Path(env).expanduser() if env else default_root() / "out" / "voice-venv"


def default_packs_dir() -> Path:
    return default_root() / "out" / "voice-packs"


def models_dir() -> Path:
    return venv_dir().parent / "voice-models"


def venv_python(venv: Path | None = None, windows: bool | None = None) -> Path:
    venv = venv or venv_dir()
    windows = os.name == "nt" if windows is None else windows
    return venv / ("Scripts/python.exe" if windows else "bin/python")


def _has_module(name: str) -> bool:
    venv = venv_dir()
    sites = [venv / "Lib" / "site-packages", *venv.glob("lib/python*/site-packages")]
    return any((site / name).is_dir() for site in sites)


def engine_installed(engine: str) -> bool:
    if not venv_python().exists():
        return False
    if engine == "piper":
        return _has_module("piper") or _has_module("piper_tts")
    return _has_module("qwen_tts") and _has_module("torch")


def _command_output(cmd: list[str]) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False, env=clean_subprocess_env())
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


def detect_gpu() -> dict[str, str]:
    smi = shutil.which("nvidia-smi")
    if smi:
        out = _command_output([smi, "-L"])
        if out.startswith("GPU "):
            return {"backend": "cuda", "name": out.splitlines()[0].split(":", 1)[1].split("(")[0].strip()}
    info = shutil.which("rocminfo") or ("/opt/rocm/bin/rocminfo" if Path("/opt/rocm/bin/rocminfo").is_file() else None)
    if info:
        out = _command_output([info])
        for agent in out.split("*******"):
            if re.search(r"Device Type:\s+GPU", agent):
                name = re.search(r"Marketing Name:\s+(.+)", agent)
                return {"backend": "rocm", "name": name.group(1).strip() if name else "AMD GPU"}
    if Path("/opt/rocm").is_dir():
        return {"backend": "rocm", "name": "AMD ROCm"}
    if sys.platform == "darwin" and platform.machine() == "arm64":
        return {"backend": "mps", "name": "Apple Silicon"}
    return {"backend": "cpu", "name": "CPU"}


def detect_voice_environment(packs_dir: Path | None = None) -> dict[str, Any]:
    mdir = models_dir()
    return {
        "os": platform.system(),
        "venv_path": str(venv_dir()),
        "venv_present": venv_python().exists(),
        "engines": {e: engine_installed(e) for e in TTS_ENGINES},
        "gpu": detect_gpu(),
        "piper_voices": [
            {"name": n, "lang": lang, "license": lic, "downloaded": (mdir / f"{n}.onnx").is_file()}
            for n, (lang, lic) in PIPER_VOICES.items()
        ],
        "qwen_models": QWEN_MODELS,
        "phrase_counts": {preset: len(select_phrases(preset)) for preset in PRESETS},
        "packs": list_voice_packs(packs_dir),
    }


# ── Subprocesses and installer ──


def _stream(cmd: list[str], log: LogCb, cancel: CancelCb | None = None, cwd: Path | None = None) -> None:
    """Run cmd, hand every output line to log, kill it when cancel() turns true."""
    env = clean_subprocess_env({"PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"})
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
            encoding="utf-8", env=env, cwd=cwd,
        )
    except OSError as exc:
        raise VoiceError(f"Cannot run {cmd[0]}: {exc}") from exc
    lines: queue.Queue[str | None] = queue.Queue()

    def _read() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            lines.put(line.rstrip())
        lines.put(None)

    threading.Thread(target=_read, daemon=True).start()
    tail: list[str] = []
    try:
        while True:
            if cancel and cancel():
                raise VoiceCancelled("Cancelled by user")
            try:
                line = lines.get(timeout=0.3)
            except queue.Empty:
                continue
            if line is None:
                break
            if line:
                tail = [*tail[-4:], line]
                log(line)
        if proc.wait():
            raise VoiceError(f"Command failed with exit code {proc.returncode}: " + " | ".join(tail))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def _host_python() -> str:
    if not getattr(sys, "frozen", False):
        return sys.executable
    found = shutil.which("python3") or shutil.which("python")
    if not found:
        raise VoiceError("Installing a voice engine needs Python 3.11+ on PATH")
    return found


def install_voice_engine(
    engine: str,
    log_cb: LogCb = print,
    gpu_backend: str = "auto",
    voice: str | None = None,
    cancel: CancelCb | None = None,
) -> None:
    if engine not in TTS_ENGINES:
        raise VoiceError("Only 'piper' and 'qwen3' can be installed")
    if voice and voice not in PIPER_VOICES:
        raise VoiceError(f"Unknown Piper voice {voice!r}")
    backend = detect_gpu()["backend"] if gpu_backend == "auto" else gpu_backend
    if backend not in _TORCH:
        raise VoiceError(f"Unknown GPU backend {backend!r}")
    venv = venv_dir()
    if not venv_python().exists():
        log_cb(f"Creating isolated venv {venv}")
        _stream([_host_python(), "-m", "venv", str(venv)], log_cb, cancel)
    pip = [str(venv_python()), "-m", "pip", "install", "--progress-bar", "off"]
    if engine == "piper":
        _stream([*pip, "piper-tts"], log_cb, cancel)
        if voice:
            _download_piper_voice(voice, log_cb, cancel)
    else:
        index, version = _TORCH[backend]
        if os.name == "nt" and backend == "rocm":
            index, version = _TORCH["cpu"]
            log_cb("No ROCm wheels for Windows: installing the CPU build of PyTorch")
        index = os.environ.get("OSM2RNSE_TORCH_INDEX") or index
        pkgs = [f"{p}=={version}" if version else p for p in ("torch", "torchaudio")]
        log_cb(f"Installing PyTorch for backend '{backend}' (several GB)")
        _stream([*pip, *pkgs, *(["--index-url", index] if index else [])], log_cb, cancel)
        _stream([*pip, "qwen-tts", "soundfile"], log_cb, cancel)
    if not engine_installed(engine):
        raise VoiceError(f"{engine} is still missing in {venv} after installation")
    log_cb(f"Voice engine '{engine}' is ready. Models are downloaded on first use.")


def _download_piper_voice(name: str, log: LogCb, cancel: CancelCb | None) -> None:
    mdir = models_dir()
    if (mdir / f"{name}.onnx").is_file() and (mdir / f"{name}.onnx.json").is_file():
        return
    mdir.mkdir(parents=True, exist_ok=True)
    module = "piper" if _has_module("piper") else "piper_tts"
    log(f"Downloading Piper voice {name}")
    _stream([str(venv_python()), "-m", f"{module}.download_voices", name], log, cancel, cwd=mdir)


# Runs inside the voice venv, where osm2rnse is not installed.
_WORKER = r'''
import json, os, sys, wave

job = json.load(open(sys.argv[1], encoding="utf-8"))
items = job["items"]

def done(n, path):
    os.replace(path + ".part", path)
    print("DONE %d/%d" % (n, len(items)), flush=True)

if job["engine"] == "piper":
    try:
        from piper_tts import PiperVoice, SynthesisConfig
    except ImportError:
        from piper import PiperVoice, SynthesisConfig
    voice = PiperVoice.load(job["model_path"])
    cfg = SynthesisConfig(length_scale=job["length_scale"], noise_scale=job["noise_scale"])
    for n, (text, path) in enumerate(items, 1):
        with wave.open(path + ".part", "wb") as w:
            voice.synthesize_wav(text, w, syn_config=cfg)
        done(n, path)
else:
    import gc
    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel

    cuda = torch.cuda.is_available()
    mps = getattr(torch.backends, "mps", None)
    device = "cuda:0" if cuda else "mps" if mps and mps.is_available() else "cpu"
    print("Loading Qwen3-TTS on " + device, flush=True)

    def load(name):
        return Qwen3TTSModel.from_pretrained(name, device_map=device, dtype=torch.bfloat16 if cuda else torch.float32)

    def save(wavs, sr, path):
        sf.write(path, wavs[0], sr, subtype="PCM_16", format="WAV")

    lang, mode, prompt = job["language"], job["mode"], None
    if mode == "voice-design":
        # One designed reference, then cloned: every clip gets the same voice.
        ref = job["reference"]
        if not os.path.exists(ref):
            model = load(job["design_model"])
            save(*model.generate_voice_design(text=job["ref_text"], language=lang, instruct=job["prompt"]), ref + ".part")
            os.replace(ref + ".part", ref)
            del model
            gc.collect()
            if cuda:
                torch.cuda.empty_cache()
        model = load(job["clone_model"])
        prompt = model.create_voice_clone_prompt(ref_audio=ref, ref_text=job["ref_text"])
    else:
        model = load(job["model"])
        if mode == "voice-clone":
            prompt = model.create_voice_clone_prompt(ref_audio=job["clone_wav"], x_vector_only_mode=True)
    for n, (text, path) in enumerate(items, 1):
        torch.manual_seed(1)
        if prompt is None:
            wavs, sr = model.generate_custom_voice(text=text, language=lang, speaker=job["speaker"])
        else:
            wavs, sr = model.generate_voice_clone(text=text, language=lang, voice_clone_prompt=prompt)
        save(wavs, sr, path + ".part")
        done(n, path)
'''


def _run_synth(cfg: VoiceConfig, items: list[tuple[str, Path]], cache: Path, log: LogCb, cancel: CancelCb | None) -> None:
    """Synthesise (text, target WAV) pairs in the voice venv."""
    if not engine_installed(cfg.engine):
        raise VoiceError(f"{cfg.engine} is not installed: run 'osm2rnse --voice-setup {cfg.engine}'")
    name = cfg.voice_name()
    job: dict[str, Any] = {"engine": cfg.engine, "items": [[t, str(p)] for t, p in items]}
    if cfg.engine == "piper":
        _download_piper_voice(name, log, cancel)
        job.update(
            model_path=str(models_dir() / f"{name}.onnx"),
            length_scale=min(1.35, max(0.75, 1.0 / cfg.speed)),
            noise_scale=cfg.expressiveness,
        )
    else:
        job.update(
            mode=name,
            model=QWEN_MODELS[name],
            design_model=QWEN_MODELS["voice-design"],
            clone_model=QWEN_MODELS["voice-clone"],
            language="German" if cfg.lang == "de" else "English",
            speaker=_QWEN_SPEAKERS[cfg.lang],
            prompt=cfg.prompt.strip() or DEFAULT_PROMPT[cfg.lang],
            ref_text=SAMPLE_SENTENCE[cfg.lang],
            reference=str(cache / "_reference.wav"),
            clone_wav=str(Path(cfg.clone_wav).expanduser().resolve()) if cfg.clone_wav else None,
        )
    with tempfile.TemporaryDirectory(prefix="osm2rnse_tts_") as tmp:
        script, job_file = Path(tmp) / "voice_worker.py", Path(tmp) / "job.json"
        script.write_text(_WORKER, encoding="utf-8")
        job_file.write_text(json.dumps(job), encoding="utf-8")
        _stream([str(venv_python()), str(script), str(job_file)], log, cancel)


# ── Text and audio ──

_DE_ONES = ("null", "eins", "zwei", "drei", "vier", "fünf", "sechs", "sieben", "acht", "neun", "zehn", "elf",
            "zwölf", "dreizehn", "vierzehn", "fünfzehn", "sechzehn", "siebzehn", "achtzehn", "neunzehn")
_DE_TENS = ("", "", "zwanzig", "dreißig", "vierzig", "fünfzig", "sechzig", "siebzig", "achtzig", "neunzig")
_EN_ONES = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven",
            "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen")
_EN_TENS = ("", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety")
# abbreviation: (German singular, German plural, English singular, English plural)
_UNITS = {
    "km/h": ("Kilometer pro Stunde", "Kilometer pro Stunde", "kilometer per hour", "kilometers per hour"),
    "km": ("Kilometer", "Kilometer", "kilometer", "kilometers"),
    "m": ("Meter", "Meter", "meter", "meters"),
    "mi": ("Meile", "Meilen", "mile", "miles"),
    "ft": ("Fuß", "Fuß", "foot", "feet"),
    "yd": ("Yard", "Yards", "yard", "yards"),
}


def _number(n: int, lang: str) -> str:
    de = lang == "de"
    ones, tens = (_DE_ONES, _DE_TENS) if de else (_EN_ONES, _EN_TENS)
    if n < 20:
        return ones[n]
    if n < 100:
        t, o = divmod(n, 10)
        if not o:
            return tens[t]
        return f"{'ein' if o == 1 else ones[o]}und{tens[t]}" if de else f"{tens[t]}-{ones[o]}"
    if n >= 10_000:
        return " ".join(ones[int(d)] for d in str(n))
    size, word = (1000, "tausend" if de else "thousand") if n >= 1000 else (100, "hundert" if de else "hundred")
    head, rest = divmod(n, size)
    lead = "ein" if de and head == 1 else _number(head, lang)
    tail = _number(rest, lang) if rest else ""
    if de:
        return lead + word + tail
    return f"{lead} {word}" + (f" {tail}" if tail else "")


def normalize_text(text: str, lang: str = "de") -> str:
    """Spell out digits and units so an LLM-based TTS cannot guess wrong."""
    de = lang == "de"
    sep = "," if de else r"\."

    def _repl(m: re.Match[str]) -> str:
        whole, frac, unit = m["int"], m["frac"], m["unit"]
        if not de:
            whole = whole.replace(",", "")
        else:
            whole = whole.replace(".", "")
        words = _number(int(whole), lang)
        if frac:
            words += (" Komma " if de else " point ") + " ".join(_number(int(d), lang) for d in frac)
        if unit:
            one = int(whole) == 1 and not frac
            if one and de:
                words = "eine" if unit == "mi" else "ein"
            noun = _UNITS[unit][(0 if de else 2) + (0 if one else 1)]
            # "In/Nach" asks for the dative: "nach einem Kilometer", "in 200 Metern".
            if de and re.search(r"\b(?:in|nach)\s+$", m.string[: m.start()], re.IGNORECASE):
                if one:
                    words = "einer" if unit == "mi" else "einem"
                elif noun.startswith(("Kilometer", "Meter")):
                    noun = noun.replace("Kilometer", "Kilometern", 1) if unit != "m" else "Metern"
                elif unit == "mi":
                    noun = "Meilen"
            words += " " + noun
        return words

    group = r"\." if de else ","
    pattern = (
        rf"(?<![\w])(?P<int>\d{{1,3}}(?:{group}\d{{3}})+|\d+)(?:{sep}(?P<frac>\d+))?"
        rf"(?:\s?(?P<unit>km/h|km|mi|m|ft|yd)(?![\w/]))?"
    )
    return re.sub(pattern, _repl, text)


def _read_wav(path: Path) -> tuple[array, int]:
    with wave.open(str(path), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise VoiceError(f"{path.name}: voice clips must be 16-bit mono PCM WAV files")
        pcm, rate = array("h", w.readframes(w.getnframes())), w.getframerate()
    if sys.byteorder == "big":
        pcm.byteswap()
    return pcm, rate


def _wav_bytes(pcm: array, rate: int) -> bytes:
    if sys.byteorder == "big":
        pcm = array("h", pcm)
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def process_audio(pcm: array, rate: int) -> array:
    """For TTS output: 120 Hz high-pass for the car, trim silence, peak at -1 dBFS."""
    a = 1.0 / (1.0 + 2 * math.pi * 120 / rate)
    filtered, y, prev = [], 0.0, 0
    for s in pcm:
        y, prev = a * (y + s - prev), s
        filtered.append(y)
    peak = max(map(abs, filtered), default=0.0)
    if peak < 1:
        return array("h", pcm)
    floor = peak * 10 ** (-45 / 20)
    loud = [i for i, v in enumerate(filtered) if abs(v) > floor]
    pad = rate // 50
    gain = 32767 * 10 ** (-1 / 20) / peak
    return array("h", [round(v * gain) for v in filtered[max(0, loud[0] - pad) : loud[-1] + pad + 1]])


def check_clone_wav(path: str | Path) -> None:
    try:
        with wave.open(str(Path(path).expanduser()), "rb") as w:
            seconds = w.getnframes() / w.getframerate()
    except (OSError, EOFError, wave.Error) as exc:
        raise VoiceError(f"Cannot read the clone reference WAV: {exc}") from exc
    if not 3.0 <= seconds <= 15.0:
        raise VoiceError(f"The clone reference is {seconds:.1f} s long; use 3-10 s")


# ── Phrases ──

# Metric turn-by-turn set; imperial distances are only in the full preset.
# Includes 0x193000..0x193019 (A-Z), 0x194000..0x194063 (0-99), 0x1C2098 ("Richtung"),
# 0x1C207E / 0x1D3000 ("Ausfahrt") so spoken motorway numbers & signpost directions work out of the box.
_CORE_RANGES = (
    (0x140000, 0x147FFF), (0x151000, 0x153FFF), (0x163000, 0x163000), (0x164000, 0x164032),
    (0x164069, 0x164073), (0x181000, 0x183005), (0x193000, 0x193019), (0x194000, 0x194063),
    (0x1C2000, 0x1C2005), (0x1C200B, 0x1C200B), (0x1C205D, 0x1C207E), (0x1C2080, 0x1C208A),
    (0x1C208C, 0x1C2098), (0x1C20A8, 0x1C20AE), (0x1C2100, 0x1C2101),
    (0x1D2011, 0x1D2013), (0x1D3000, 0x1D3005), (0x1D3010, 0x1D3010),
)  # fmt: skip


def select_phrases(preset: str = "core", lang: str = "de") -> dict[int, str]:
    catalog = voice_phrases.GERMAN if lang == "de" else voice_phrases.ENGLISH
    if preset == "full":
        return dict(catalog)
    return {k: v for k, v in catalog.items() if any(lo <= k <= hi for lo, hi in _CORE_RANGES)}


def wav_dir_files(directory: str | Path) -> dict[int, Path]:
    """WAV files named by hex phrase ID: 140001.wav or 0x140001.wav."""
    root = Path(directory).expanduser()
    if not root.is_dir():
        raise VoiceError(f"Voice WAV folder not found: {root}")
    files: dict[int, Path] = {}
    for p in sorted(root.iterdir()):
        m = re.fullmatch(r"(?:0x)?([0-9a-f]{6})\.wav", p.name, re.IGNORECASE)
        if m and int(m[1], 16) and p.is_file():
            files[int(m[1], 16)] = p
    if not files:
        raise VoiceError(f"No WAV files named by hex phrase ID (e.g. 140001.wav) in {root}")
    return files


# ── Packs ──


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _settings(cfg: VoiceConfig) -> dict[str, Any]:
    """Everything that changes how a clip sounds."""
    s: dict[str, Any] = {"engine": cfg.engine, "model": cfg.voice_name(), "lang": cfg.lang}
    if cfg.engine == "piper":
        s.update(speed=cfg.speed, noise=cfg.expressiveness)
    elif s["model"] == "voice-design":
        s["prompt"] = cfg.prompt.strip() or DEFAULT_PROMPT[cfg.lang]
    elif s["model"] == "voice-clone":
        check_clone_wav(cfg.clone_wav or "")
        s["clone"] = hashlib.sha256(Path(cfg.clone_wav or "").expanduser().read_bytes()).hexdigest()
    return s


def voicedat_clip_count(data: bytes) -> int:
    """Validate a VOICEDAT.KWI and return the number of clips."""
    if len(data) < 2048 or struct.unpack_from(">H", data, 4)[0] != 8:
        raise VoiceError("Not a VOICEDAT.KWI file")
    count = struct.unpack_from(">H", data, 24)[0]
    if not count or 2 * struct.unpack_from(">I", data)[0] > len(data):
        raise VoiceError("Not a VOICEDAT.KWI file")
    return count


def resolve_pack_path(pack: str, packs_dir: Path | None = None) -> Path:
    path = Path(pack).expanduser()
    if not path.is_file():
        path = (packs_dir or default_packs_dir()) / (pack if pack.endswith(".kwi") else f"{pack}.kwi")
    if not path.is_file():
        raise VoiceError(f"Voice pack not found: {pack}")
    return path


def list_voice_packs(packs_dir: Path | None = None) -> list[dict[str, Any]]:
    root = packs_dir or default_packs_dir()
    packs = []
    for side in sorted(root.glob("*.json")) if root.is_dir() else []:
        kwi = side.with_suffix(".kwi")
        try:
            info = json.loads(side.read_text(encoding="utf-8"))
            if kwi.is_file() and isinstance(info, dict):
                packs.append({**info, "name": side.stem, "path": str(kwi), "size": kwi.stat().st_size})
        except (OSError, ValueError):
            continue
    return packs


def _write_atomic(path: Path, data: bytes) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def check_ready(cfg: VoiceConfig, packs_dir: Path | None = None) -> None:
    """Fail before a long map build when the voice cannot be produced."""
    cfg.validate()
    if cfg.engine == "prebuilt":
        resolve_pack_path(cfg.pack or "", packs_dir)
    elif cfg.engine == "wav-dir":
        wav_dir_files(cfg.wav_dir or "")
    else:
        if cfg.clone_wav and cfg.voice_name() == "voice-clone":
            check_clone_wav(cfg.clone_wav)
        if not engine_installed(cfg.engine) and _cached_pack(cfg, packs_dir or default_packs_dir())[1] is None:
            raise VoiceError(f"{cfg.engine} is not installed: run 'osm2rnse --voice-setup {cfg.engine}'")


def _cached_pack(cfg: VoiceConfig, packs_dir: Path) -> tuple[Path, VoicePack | None]:
    phrases = select_phrases(cfg.preset, cfg.lang)
    key = _digest([_settings(cfg), sorted(phrases.items())])[:10]
    path = packs_dir / f"{cfg.engine}-{cfg.voice_name()}-{cfg.lang}-{cfg.preset}-{key}.kwi"
    return path, _load_pack(path) if path.is_file() and path.with_suffix(".json").is_file() else None


def _load_pack(path: Path) -> VoicePack:
    data = path.read_bytes()
    count = voicedat_clip_count(data)
    try:
        info = json.loads(path.with_suffix(".json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        info = {"engine": "prebuilt", "voice": path.stem}
    return VoicePack(data, path, {**info, "phrase_count": count, "size": len(data), "cached": True})


def build_voice_pack(
    cfg: VoiceConfig,
    packs_dir: Path | None = None,
    log: LogCb = print,
    cancel: CancelCb | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> VoicePack:
    """Load or synthesise a VOICEDAT.KWI; finished clips and packs are cached."""
    cfg.validate()
    packs_dir = packs_dir or default_packs_dir()
    if cfg.engine == "prebuilt":
        return _load_pack(resolve_pack_path(cfg.pack or "", packs_dir))

    if cfg.engine == "wav-dir":
        files = wav_dir_files(cfg.wav_dir or "")
        key = _digest([cfg.lang, [(k, p.stat().st_size, p.stat().st_mtime_ns) for k, p in files.items()]])[:10]
        path = packs_dir / f"wav-dir-{cfg.lang}-{key}.kwi"
        if path.is_file() and path.with_suffix(".json").is_file():
            return _load_pack(path)
        sources, voice = files, Path(cfg.wav_dir or "").name
    else:
        path, pack = _cached_pack(cfg, packs_dir)
        if pack:
            log(f"Using cached voice pack {path.name}")
            return pack
        voice = cfg.voice_name()
        cache = packs_dir / "cache" / f"{cfg.engine}-{voice}-{_digest(_settings(cfg))[:12]}"
        cache.mkdir(parents=True, exist_ok=True)
        sources, todo = {}, []
        for pid, text in select_phrases(cfg.preset, cfg.lang).items():
            spoken = normalize_text(text, cfg.lang) if cfg.engine == "qwen3" else text
            wav = cache / f"{pid:06x}-{_digest(spoken)[:8]}.wav"
            sources[pid] = wav
            if not wav.is_file():
                todo.append((spoken, wav))
        log(f"Synthesising {len(todo)} of {len(sources)} phrases ({len(sources) - len(todo)} cached)")
        if todo:
            _run_synth(cfg, todo, cache, log, cancel)

    clips: dict[int, bytes] = {}
    for n, (pid, wav) in enumerate(sources.items(), 1):
        if cancel and cancel():
            raise VoiceCancelled("Cancelled by user")
        try:
            if cfg.engine == "wav-dir":
                clips[pid] = voice_writer.encode_wav(wav)
            else:
                pcm, rate = _read_wav(wav)
                clips[pid] = voice_writer.encode_adpcm(voice_writer.resample(process_audio(pcm, rate), rate))
        except (OSError, EOFError, ValueError, wave.Error) as exc:
            raise VoiceError(f"{wav.name}: {exc}") from exc
        if progress:
            progress(n, len(sources))
    lang = voice_writer.LANG_GERMAN if cfg.lang == "de" else voice_writer.LANG_ENGLISH
    data = voice_writer.build_voicedat_kwi(clips, lang=lang)
    info = {
        "engine": cfg.engine, "voice": voice, "lang": cfg.lang, "preset": cfg.preset,
        "phrase_count": len(clips), "size": len(data), "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }  # fmt: skip
    packs_dir.mkdir(parents=True, exist_ok=True)
    _write_atomic(path, data)
    _write_atomic(path.with_suffix(".json"), json.dumps(info, indent=2).encode())
    return VoicePack(data, path, {**info, "cached": False})


def synthesize_signpost_clips(
    cfg: VoiceConfig,
    names: list[str] | tuple[str, ...],
    packs_dir: Path | None = None,
    log: LogCb = print,
    cancel: CancelCb | None = None,
) -> dict[str, bytes]:
    """Synthesise 18.9 kHz ADPCM clips for regional motorway signpost destination names (e.g. 'MAINZ')."""
    cfg.validate()
    unique = sorted({n.strip().upper() for n in names if n and n.strip()})
    if not unique or cfg.engine not in TTS_ENGINES:
        return {}
    packs_dir = packs_dir or default_packs_dir()
    voice = cfg.voice_name()
    cache = packs_dir / "cache" / f"{cfg.engine}-{voice}-{_digest(_settings(cfg))[:12]}" / "signposts"
    cache.mkdir(parents=True, exist_ok=True)
    sources: dict[str, Path] = {}
    todo: list[tuple[str, Path]] = []
    for name in unique:
        # Title-case for natural German/English TTS pronunciation (ALL CAPS can cause acronym spelling)
        spoken = name.title()
        if cfg.engine == "qwen3":
            spoken = normalize_text(spoken, cfg.lang)
        wav = cache / f"sp-{_digest(name)[:12]}.wav"
        sources[name] = wav
        if not wav.is_file():
            todo.append((spoken, wav))
    if todo:
        log(f"Synthesising {len(todo)} of {len(unique)} signpost destinations ({len(unique) - len(todo)} cached)")
        _run_synth(cfg, todo, cache, log, cancel)
    clips: dict[str, bytes] = {}
    for name, wav in sources.items():
        if cancel and cancel():
            raise VoiceCancelled("Cancelled by user")
        pcm, rate = _read_wav(wav)
        clips[name] = voice_writer.encode_adpcm(voice_writer.resample(process_audio(pcm, rate), rate))
    return clips


def synthesize_preview_wav(
    cfg: VoiceConfig,
    simulate: bool = True,
    packs_dir: Path | None = None,
    log: LogCb = print,
    cancel: CancelCb | None = None,
) -> bytes:
    """One sample phrase as WAV; simulate=True runs it through the unit's ADPCM codec."""
    cfg.validate()
    packs_dir = packs_dir or default_packs_dir()
    sample_id = 0x140002  # "turn right"
    if cfg.engine == "prebuilt":
        data = _load_pack(resolve_pack_path(cfg.pack or "", packs_dir)).data
        return _wav_bytes(voice_writer.decode_adpcm(_clip_from_kwi(data, sample_id)), voice_writer.SAMPLE_RATE)
    if cfg.engine == "wav-dir":
        files = wav_dir_files(cfg.wav_dir or "")
        source = files.get(sample_id) or next(iter(files.values()))
        pcm, rate = _read_wav(source)
    else:
        cache = packs_dir / "cache" / f"{cfg.engine}-{cfg.voice_name()}-{_digest(_settings(cfg))[:12]}"
        cache.mkdir(parents=True, exist_ok=True)
        source = cache / "_preview.wav"
        if not source.is_file():
            _run_synth(cfg, [(SAMPLE_SENTENCE[cfg.lang], source)], cache, log, cancel)
        pcm, rate = _read_wav(source)
        pcm = process_audio(pcm, rate)
    if not simulate:
        return _wav_bytes(pcm, rate)
    try:
        coded = voice_writer.encode_adpcm(voice_writer.resample(pcm, rate))
    except ValueError as exc:
        raise VoiceError(str(exc)) from exc
    return _wav_bytes(voice_writer.decode_adpcm(coded), voice_writer.SAMPLE_RATE)


def _clip_from_kwi(data: bytes, wanted: int) -> bytes:
    """The ADPCM data of one phrase (or of the first phrase) in a VOICEDAT.KWI."""
    count = voicedat_clip_count(data)
    head = 6 + 8 * 28
    entries = [struct.unpack_from(">IHIH", data, head + 12 * i) for i in range(count)]
    entry = next((e for e in entries if e[0] & 0xFFFFFF == wanted), entries[0])
    return data[2 * entry[2] : 2 * entry[2] + 2 * entry[3]]
