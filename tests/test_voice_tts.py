"""Voice Studio pipeline: offline, stdlib only, no TTS engine needed."""

from __future__ import annotations

import io
import json
import math
import struct
import threading
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest
from test_osm2rnse import _make_synthetic_pbf

from osm2rnse import cli, voice_tts as vt
from osm2rnse import voice_writer as vw
from osm2rnse.gui import create_server
from osm2rnse.iso_builder import build_iso


def _write_wav(path: Path, seconds: float = 0.3, rate: int = 22050) -> Path:
    n = int(seconds * rate)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{n}h", *(int(8000 * math.sin(i / 8)) for i in range(n))))
    return path


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OSM2RNSE_VOICE_VENV", str(tmp_path / "venv"))
    monkeypatch.setattr(vt, "default_packs_dir", lambda: tmp_path / "default-packs")


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Replace the TTS subprocess with a tone generator and record the texts."""
    seen: list[list[str]] = []

    def fake(cfg, items, cache, log, cancel) -> None:
        seen.append([text for text, _ in items])
        for _, path in items:
            _write_wav(path, 0.05)

    monkeypatch.setattr(vt, "_run_synth", fake)
    monkeypatch.setattr(vt, "engine_installed", lambda engine: True)
    return seen


def test_detect_voice_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vt, "detect_gpu", lambda: {"backend": "cpu", "name": "CPU"})
    env = vt.detect_voice_environment(tmp_path)
    assert not env["venv_present"] and env["engines"] == {"piper": False, "qwen3": False}
    python = vt.venv_python()
    python.parent.mkdir(parents=True)
    python.touch()
    (tmp_path / "venv/lib/python3.12/site-packages/piper").mkdir(parents=True)
    env = vt.detect_voice_environment(tmp_path)
    assert env["venv_present"] and env["engines"] == {"piper": True, "qwen3": False}
    assert env["phrase_counts"]["full"] == 597
    assert vt.venv_python(tmp_path, windows=True).parts[-2:] == ("Scripts", "python.exe")
    assert vt.venv_python(tmp_path, windows=False).parts[-2:] == ("bin", "python")


@pytest.mark.parametrize(
    ("text", "lang", "expected"),
    [
        ("200 m", "de", "zweihundert Meter"),
        ("In 200 m", "de", "In zweihundert Metern"),
        ("1,5 km", "de", "eins Komma fünf Kilometer"),
        ("Nach 1 km", "de", "Nach einem Kilometer"),
        ("Nach 1500 Metern", "de", "Nach eintausendfünfhundert Metern"),
        ("Die 21. Ausfahrt", "de", "Die einundzwanzig. Ausfahrt"),
        ("In 1,000 ft", "en", "In one thousand feet"),
        ("1.5 mi", "en", "one point five miles"),
        ("Turn left.", "en", "Turn left."),
    ],
)
def test_normalize_text(text: str, lang: str, expected: str) -> None:
    assert vt.normalize_text(text, lang) == expected


def test_phrase_presets() -> None:
    core = vt.select_phrases("core", "de")
    assert 240 <= len(core) <= 300
    for key in (0x140001, 0x151001, 0x164001, 0x181000, 0x193000, 0x19403C, 0x1C2098, 0x1C20AB):
        assert key in core
    assert 0x163064 not in core and 0x1B0201 not in core
    assert len(vt.select_phrases("full", "en")) == 597


def test_config_validation(tmp_path: Path) -> None:
    for bad in (
        vt.VoiceConfig("espeak"),
        vt.VoiceConfig("piper", model="../../x"),
        vt.VoiceConfig("piper", lang="en", model="de_DE-kerstin-low"),
        vt.VoiceConfig("piper", speed=3.0),
        vt.VoiceConfig("qwen3", model="voice-clone"),
    ):
        with pytest.raises(vt.VoiceError):
            bad.validate()
    with pytest.raises(vt.VoiceError, match="3-10 s"):
        vt.check_clone_wav(_write_wav(tmp_path / "short.wav", 0.5))
    assert vt.VoiceConfig("qwen3", model="Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice").voice_name() == "custom-voice"
    with pytest.raises(vt.VoiceError, match="not installed"):
        vt.check_ready(vt.VoiceConfig("piper"), tmp_path)


def test_wav_dir_to_iso_with_alldata_link(tmp_path: Path) -> None:
    wavs = tmp_path / "wavs"
    wavs.mkdir()
    _write_wav(wavs / "140001.wav")
    _write_wav(wavs / "0x140002.WAV")
    _write_wav(wavs / "notes.wav")
    pack = vt.build_voice_pack(vt.VoiceConfig("wav-dir", wav_dir=str(wavs)), tmp_path / "packs")
    assert pack.info["phrase_count"] == 2 == vt.voicedat_clip_count(pack.data)
    alldata = bytes(8192)
    keep = tmp_path / "disc"
    build_iso(alldata, tmp_path / "a.iso", keep_dir=keep, backend="pure", voicedat_bytes=pack.data)
    assert (keep / "VOICEDAT.KWI").read_bytes() == pack.data
    linked = (keep / "ALLDATA.KWI").read_bytes()
    assert linked[2048 + 6 * 18 + 6 : 2048 + 7 * 18] == b"VOICEDAT.KWI"  # mhr[6]


def test_pack_cache_sidecar_and_resume(tmp_path: Path, calls: list[list[str]]) -> None:
    cfg = vt.VoiceConfig("piper")
    first = vt.build_voice_pack(cfg, tmp_path)
    side = json.loads(first.path.with_suffix(".json").read_text())
    for key in ("engine", "voice", "lang", "phrase_count", "size", "created_at"):
        assert key in side
    assert vt.build_voice_pack(cfg, tmp_path).info["cached"] and len(calls) == 1
    # Interrupted build: the pack is gone and one clip is missing; only that one is redone.
    first.path.unlink()
    next((tmp_path / "cache").glob("*/140001-*.wav")).unlink()
    vt.build_voice_pack(cfg, tmp_path)
    assert len(calls[-1]) == 1
    # Other settings get their own cache and pack.
    other = vt.build_voice_pack(vt.VoiceConfig("piper", speed=1.2), tmp_path)
    assert other.path != first.path and len(calls[-1]) == first.info["phrase_count"]
    assert {p["name"] for p in vt.list_voice_packs(tmp_path)} == {first.path.stem, other.path.stem}
    # A cached pack can be loaded without any engine.
    loaded = vt.build_voice_pack(vt.VoiceConfig("prebuilt", pack=first.path.stem), tmp_path)
    assert loaded.data == first.data


def test_preview_round_trip(tmp_path: Path, calls: list[list[str]]) -> None:
    cfg = vt.VoiceConfig("piper")
    for simulate, rate in ((True, vw.SAMPLE_RATE), (False, 22050)):
        with wave.open(io.BytesIO(vt.synthesize_preview_wav(cfg, simulate, tmp_path))) as w:
            assert w.getframerate() == rate and w.getnframes()
    assert calls == [["In zweihundert Metern rechts abbiegen."]]


def _request(url: str, body: dict | None = None, content_type: str = "application/json") -> tuple[int, bytes]:
    req = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": content_type}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_gui_voice_api_and_build(tmp_path: Path, calls: list[list[str]], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(vt, "detect_gpu", lambda: {"backend": "cpu", "name": "CPU"})
    server, state = create_server(port=0, project_root=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, body = _request(f"{base}/api/voice/status")
        assert status == 200 and json.loads(body)["phrase_counts"]["full"] == 597
        status, body = _request(f"{base}/api/voice/preview", {"engine": "piper"})
        assert status == 200 and body[:4] == b"RIFF"
        assert _request(f"{base}/api/voice/preview", {"engine": "piper"}, "text/plain")[0] == 415
        assert _request(f"{base}/api/voice/setup", {"engine": "rm"})[0] == 400

        pbf = tmp_path / "mini.osm.pbf"
        _make_synthetic_pbf(pbf)
        for compress in (False, True):
            status, body = _request(
                f"{base}/api/build",
                {
                    "input_path": str(pbf), "iso_backend": "pure", "compress": compress,
                    "output_dir": str(tmp_path / "out"), "output_name": "voice",
                    "voice": {"engine": "piper"},
                },  # fmt: skip
            )
            assert status == 202, body
            events = _request(f"{base}/api/events/{json.loads(body)['job_id']}")[1].decode()
            snap = json.loads(events.strip().split("data: ")[-1])
            assert snap["status"] == "completed", snap["error"]
            assert snap["stats"]["voice"]["clips"] == len(vt.select_phrases())
            assert b"VOICEDAT.KWI" in (tmp_path / "out/voice.iso").read_bytes()
        packs = json.loads(_request(f"{base}/api/voice/packs")[1])["packs"]
        assert len(packs) == 1
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def test_cli_voice_dir_and_pack(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    wavs = tmp_path / "wavs"
    wavs.mkdir()
    _write_wav(wavs / "140001.wav")
    args = [str(pbf), "-o", str(tmp_path / "a.iso"), "--iso-backend", "pure"]
    assert cli.main([*args, "--voice-dir", str(wavs), "--keep-dir", str(tmp_path / "disc")]) == 0
    assert "[voice]" in capsys.readouterr().out
    pack = next((tmp_path / "default-packs").glob("*.kwi"))
    assert (tmp_path / "disc/VOICEDAT.KWI").read_bytes() == pack.read_bytes()
    assert cli.main([*args, "--voice-pack", str(pack), "--compress"]) == 0
    with pytest.raises(SystemExit):
        cli.main([*args, "--voice-pack", str(tmp_path / "missing.kwi")])
    with pytest.raises(SystemExit):
        cli.main([*args, "--voice-pack", str(pack), "--voice-dir", str(wavs)])
    with pytest.raises(SystemExit):
        cli.main([])
