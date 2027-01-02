"""Cross-platform zero-dependency browser GUI for osm2rnse (Linux, macOS & Windows)."""

from __future__ import annotations

import argparse
import html
import json
import multiprocessing
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from osm2rnse import geofabrik, profiles, sd_updater, verifier, voice_tts
from osm2rnse.countries import COUNTRIES
from osm2rnse.cli import parse_bbox
from osm2rnse.custom_pois import (
    ALL_ICON_PRESETS,
    CIRCLE_PRESETS,
    GLYPH_PRESETS,
    MAX_CUSTOM_CATEGORIES,
    CustomPoiSet,
    icon_preview_data_url,
    load_custom_poi_set,
    merge_custom_pois,
)
from osm2rnse.highway_writer import collect_signpost_names
from osm2rnse.iso_builder import MIN_DVD_SECTORS, build_iso, compress_disc_files, resolve_iso_backend
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import BBox, read_osm_multi
from osm2rnse.parallel import WorkerPool
from osm2rnse.sd_builder import build_sd_image, check_sd_options
from osm2rnse.tmc_writer import read_location_list
from osm2rnse.verpara_writer import render_custom_icon_preview_png
from osm2rnse.voice_writer import append_signpost_clips
from osm2rnse.workdir import WorkDir, clean_subprocess_env, remove_stale, user_data_dir, work_dir


class BuildCancelled(Exception):
    """Raised when a running conversion job is cancelled by the user."""


@dataclass
class BuildJob:
    job_id: str
    config: dict[str, Any]
    status: str = "queued"  # queued | running | completed | failed | cancelled
    stage: str = "Queued"
    stage_index: int = 0
    total_stages: int = 5
    progress_pct: int = 0
    logs: list[str] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    artifacts: dict[str, str] = field(default_factory=dict)
    error: str | None = None
    cancel_event: threading.Event = field(default_factory=threading.Event)
    cond: threading.Condition = field(default_factory=threading.Condition)
    created_at: float = field(default_factory=time.time)
    kind: str = "build"  # build | setup | sd

    def log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        line = f"[{ts}] {msg}"
        with self.cond:
            self.logs.append(line)
            self.cond.notify_all()

    def set_progress(self, stage: str, idx: int, total: int, pct: int) -> None:
        with self.cond:
            self.stage = stage
            self.stage_index = idx
            self.total_stages = total
            self.progress_pct = max(0, min(100, pct))
            self.cond.notify_all()

    def to_dict(self) -> dict[str, Any]:
        with self.cond:
            artifact_info = {}
            for kind, p_str in self.artifacts.items():
                p = Path(p_str)
                if p.is_file():
                    artifact_info[kind] = {
                        "filename": p.name,
                        "path": str(p),
                        "size_bytes": p.stat().st_size,
                        "download_url": f"/api/download/{self.job_id}/{kind}",
                    }
            return {
                "job_id": self.job_id,
                "kind": self.kind,
                "status": self.status,
                "stage": self.stage,
                "stage_index": self.stage_index,
                "total_stages": self.total_stages,
                "progress_pct": self.progress_pct,
                "logs": list(self.logs),
                "stats": dict(self.stats),
                "artifacts": artifact_info,
                "error": self.error,
                "cancel_requested": self.cancel_event.is_set(),
            }


class GuiState:
    """Shared state across HTTP requests for uploads, jobs, and defaults."""

    def __init__(self, project_root: Path | None = None, workers: int | None = None) -> None:
        if project_root is None:
            if getattr(sys, "frozen", False):
                project_root = user_data_dir()
            else:
                # Resolve repo root when running from source, or cwd otherwise
                cand = Path(__file__).resolve().parent.parent.parent
                project_root = cand if (cand / "src" / "osm2rnse").is_dir() else Path.cwd()
        self.project_root = project_root
        self.workers = workers
        self.lock = threading.Lock()
        self.jobs: dict[str, BuildJob] = {}
        self.uploads: dict[str, Path] = {}
        self.voice_lock = threading.Lock()  # one synthesis or installation at a time
        self.voice_packs_dir = project_root / "out" / "voice-packs"
        self.browse_lock = threading.Lock()
        self.work_dirs: dict[Path, WorkDir] = {}  # by output directory
        self.geo_status: dict[str, Any] = {"status": "idle"}  # the one Geofabrik download
        self.geo_cancel = threading.Event()
        self.sd_lock = threading.Lock()  # one card at a time
        self.profiles_path: Path | None = None
        remove_stale(self.default_output_dir())

    def default_output_dir(self) -> Path:
        if (self.project_root / "fixtures" / "osm").is_dir() or (self.project_root / "out").is_dir():
            return self.project_root / "out"
        return Path.home() / "osm2rnse-out"

    def list_fixtures(self) -> list[dict[str, Any]]:
        fdir = self.project_root / "fixtures" / "osm"
        if not fdir.is_dir():
            return []
        items: list[dict[str, Any]] = []
        for p in sorted(fdir.iterdir()):
            if p.is_file() and "*" not in p.name and p.name.lower().endswith((".pbf", ".gpkg")):
                items.append(
                    {
                        "name": p.name,
                        "path": str(p),
                        "size_bytes": p.stat().st_size,
                    }
                )
        return items

    def register_upload(self, filename: str, path: Path) -> str:
        uid = uuid.uuid4().hex[:12]
        with self.lock:
            self.uploads[uid] = path
        return uid

    def get_upload(self, uid: str) -> Path | None:
        with self.lock:
            return self.uploads.get(uid)

    def upload_dir(self, out_dir: Path) -> Path:
        """New directory for one upload, on the drive of the output and not on the system drive."""
        with self.lock:
            if out_dir not in self.work_dirs:
                self.work_dirs[out_dir] = WorkDir(out_dir)
            dest = self.work_dirs[out_dir].path / uuid.uuid4().hex[:8]
        dest.mkdir()
        return dest

    def drop_upload(self, uid: str) -> None:
        with self.lock:
            path = self.uploads.pop(uid, None)
        if path is not None:
            shutil.rmtree(path.parent, ignore_errors=True)

    def create_job(self, config: dict[str, Any]) -> BuildJob:
        jid = uuid.uuid4().hex[:12]
        job = BuildJob(job_id=jid, config=config)
        with self.lock:
            self.jobs[jid] = job
        return job

    def get_job(self, jid: str) -> BuildJob | None:
        with self.lock:
            return self.jobs.get(jid)

    def last_iso(self) -> str:
        """Newest finished ISO of this session that still exists."""
        with self.lock:
            paths = [job.artifacts["iso"] for job in self.jobs.values() if "iso" in job.artifacts]
        return next((p for p in reversed(paths) if Path(p).is_file()), "")

    def start_geo_download(self, region_id: str, dest_dir: Path | None) -> None:
        with self.lock:
            if self.geo_status["status"] == "running":
                raise geofabrik.GeofabrikError("A download is already running")
            self.geo_cancel.clear()
            self.geo_status = {"status": "running", "region_id": region_id, "done": 0, "total": 0, "speed_bps": 0}
        threading.Thread(target=_run_geo_download, args=(self, region_id, dest_dir), daemon=True).start()

    def update_geo(self, **values: Any) -> None:
        with self.lock:
            self.geo_status = {**self.geo_status, **values}

    def cleanup(self) -> None:
        self.geo_cancel.set()
        with self.lock:
            self.uploads.clear()
            while self.work_dirs:
                self.work_dirs.popitem()[1].close()


_FILE_KINDS = {
    "osm": ("OpenStreetMap", ("pbf", "gpkg")),
    "iso": ("ISO-9660", ("iso",)),
    "img": ("SD image", ("img",)),
    "tmc": ("TMC Location List", ("zip", "csv", "tsv", "txt", "dat")),
    "poi": ("Custom POIs", ("csv", "gpx", "geojson", "json")),
    "icon": ("Icon image", ("png", "bmp")),
}

_PRESET_PREVIEWS_CACHE: list[dict[str, str]] | None = None


def _get_icon_presets_payload() -> list[dict[str, str]]:
    global _PRESET_PREVIEWS_CACHE
    if _PRESET_PREVIEWS_CACHE is None:
        items: list[dict[str, str]] = []
        for key in ALL_ICON_PRESETS:
            if key in CIRCLE_PRESETS:
                label, rgb = CIRCLE_PRESETS[key]
                kind = "circle"
                color = f"#{rgb:06x}"
            else:
                label, _fill, ink, _rows = GLYPH_PRESETS[key]
                kind = "glyph"
                color = f"#{ink:06x}"
            items.append(
                {
                    "id": key,
                    "label": label,
                    "kind": kind,
                    "color": color,
                    "preview_url": icon_preview_data_url(render_custom_icon_preview_png(key)),
                }
            )
        _PRESET_PREVIEWS_CACHE = items
    return _PRESET_PREVIEWS_CACHE


def _resolve_custom_poi_item(item: dict[str, Any], state: GuiState, index: int) -> CustomPoiSet:
    uid = str(item.get("upload_id") or "").strip()
    raw_path = str(item.get("path") or "").strip()
    if uid:
        poi_path = state.get_upload(uid)
        if poi_path is None or not poi_path.is_file():
            raise ValueError("Uploaded custom POI file not found")
    elif raw_path:
        poi_path = Path(raw_path).expanduser()
    else:
        raise ValueError("Custom POI entry requires a file path or upload")

    icon_uid = str(item.get("icon_upload_id") or "").strip()
    icon_path_raw = str(item.get("icon_path") or "").strip()
    icon_spec: str | Path | None = str(item.get("icon") or "").strip() or None
    if icon_uid:
        up_icon = state.get_upload(icon_uid)
        if up_icon is None or not up_icon.is_file():
            raise ValueError("Uploaded custom icon file not found")
        icon_spec = up_icon
    elif icon_path_raw:
        icon_spec = Path(icon_path_raw).expanduser()

    name = str(item.get("name") or "").strip() or None
    return load_custom_poi_set(poi_path, name=name, icon=icon_spec, index=index)


def _parse_gui_custom_pois(raw_items: Any, state: GuiState) -> list[CustomPoiSet]:
    if not raw_items:
        return []
    if not isinstance(raw_items, list):
        raise ValueError("custom_pois must be a list")
    if len(raw_items) > MAX_CUSTOM_CATEGORIES:
        raise ValueError(f"At most {MAX_CUSTOM_CATEGORIES} custom POI sets are supported")
    return [_resolve_custom_poi_item(dict(it), state, idx) for idx, it in enumerate(raw_items)]


def _tk_open_dialog(title: str, kind: str) -> str:
    import tkinter
    from tkinter import filedialog

    label, extensions = _FILE_KINDS[kind]
    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        return filedialog.askopenfilename(
            parent=root, title=title, filetypes=[(label, " ".join(f"*.{e}" for e in extensions)), ("*", "*")]
        )
    finally:
        root.destroy()


def _run_tk_dialog(title: str, kind: str) -> str:
    # Tk must not run in a server thread, so the dialog gets its own process
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        return pool.submit(_tk_open_dialog, title, kind).result()


def _run_dialog_command(cmd: list[str], cancelled: int) -> str:
    done = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=clean_subprocess_env()
    )
    if done.returncode not in (0, cancelled):
        raise OSError(done.stderr.strip() or f"{cmd[0]} failed")
    return done.stdout.strip("\r\n")


_POWERSHELL_DIALOG = (
    "[Console]::OutputEncoding=[Text.Encoding]::UTF8; Add-Type -AssemblyName System.Windows.Forms; "
    "$d=New-Object System.Windows.Forms.OpenFileDialog; $d.Filter='@FILTER@'; "
    "$o=New-Object System.Windows.Forms.Form -Property @{TopMost=$true}; "
    "if($d.ShowDialog($o) -eq 'OK'){$d.FileName}"
)


def _macos_dialog_script(title: str, kind: str) -> str:
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    types = ", ".join(f'"{e}"' for e in _FILE_KINDS[kind][1])
    return f'POSIX path of (choose file with prompt "{safe_title}" of type {{{types}}})'


def pick_local_file(title: str = "", kind: str = "osm") -> str:
    """Let the user pick a file in a native dialog; return its path, or "" if the dialog was closed."""
    label, extensions = _FILE_KINDS[kind]
    title = title or "osm2rnse: " + " / ".join(f".{e}" for e in extensions)
    patterns = [f"*.{e}" for e in extensions]
    attempts: list[Callable[[], str]] = [lambda: _run_tk_dialog(title, kind)]
    if os.name == "nt":
        script = _POWERSHELL_DIALOG.replace("@FILTER@", f"{label}|{';'.join(patterns)}")
        attempts.append(lambda: _run_dialog_command(["powershell", "-NoProfile", "-STA", "-Command", script], 0))
    elif sys.platform == "darwin" and shutil.which("osascript"):
        cmd = ["osascript", "-e", _macos_dialog_script(title, kind)]
        attempts.insert(0, lambda: _run_dialog_command(cmd, 1))
    elif shutil.which("zenity"):
        cmd = ["zenity", "--file-selection", f"--title={title}", f"--file-filter={label} | {' '.join(patterns)}"]
        attempts.insert(0, lambda: _run_dialog_command(cmd, 1))
    for attempt in attempts:
        try:
            return attempt()
        except Exception:  # no display, no tkinter, ...: try the next one
            continue
    raise OSError("No file dialog available here, please enter the path")


def _sanitize_basename(name: str, default: str = "osm2rnse_map") -> str:
    base = Path(name.strip()).name if name else ""
    for ext in (".iso", ".img", ".ISO", ".IMG"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._-")
    return clean or default


def _check_cancel(job: BuildJob) -> None:
    if job.cancel_event.is_set():
        raise BuildCancelled("Cancelled by user")


def _voice_config(body: dict[str, Any], state: GuiState) -> voice_tts.VoiceConfig:
    """Voice settings of a request; uploads and pack names are resolved on the server."""

    def text(key: str) -> str:
        return str(body.get(key) or "").strip()

    clone = None
    if text("clone_upload_id"):
        path = state.get_upload(text("clone_upload_id"))
        if path is None or path.suffix.lower() != ".wav":
            raise voice_tts.VoiceError("Uploaded reference WAV not found")
        clone = str(path)
    config = voice_tts.VoiceConfig(
        text("engine"),
        lang=text("lang") or "de",
        model=text("model") or None,
        preset=text("preset") or "core",
        speed=float(body.get("speed") or 1.0),
        expressiveness=float(body.get("expressiveness", 0.667)),
        prompt=text("prompt")[:500],
        clone_wav=clone,
        wav_dir=text("wav_dir") or None,
        pack=text("pack") or None,
    )
    if config.engine == "prebuilt" and not config.pack:
        raise voice_tts.VoiceError("Select a cached voice pack")
    if config.engine == "wav-dir" and not config.wav_dir:
        raise voice_tts.VoiceError("Enter the folder with your WAV files")
    return config.validate()


def _run_setup_job(job: BuildJob, state: GuiState) -> None:
    engine = job.config["engine"]
    with job.cond:
        job.status = "running"
    job.set_progress(f"Installing {engine}", 1, 1, 30)
    try:
        with state.voice_lock:
            voice_tts.install_voice_engine(
                engine, job.log, voice=job.config["voice"], cancel=job.cancel_event.is_set
            )
        status, stage, error = "completed", "Completed", None
    except voice_tts.VoiceCancelled:
        status, stage, error = "cancelled", "Cancelled", "Installation cancelled by user"
    except Exception as exc:
        status, stage, error = "failed", "Failed", str(exc)
        job.log(f"ERROR: {exc}")
    job.set_progress(stage, 1, 1, 100 if status == "completed" else 30)
    with job.cond:
        job.error = error
        job.status = status
        job.cond.notify_all()


def _run_geo_download(state: GuiState, region_id: str, dest_dir: Path | None) -> None:
    first: tuple[float, int] | None = None

    def progress(done: int, total: int) -> None:
        nonlocal first
        now = time.monotonic()
        first = first or (now, done)
        speed = (done - first[1]) / (now - first[0]) if now > first[0] else 0
        state.update_geo(done=done, total=total, speed_bps=round(speed))

    try:
        result = geofabrik.download_region(region_id, dest_dir, progress=progress, cancel=state.geo_cancel.is_set)
        state.update_geo(status="completed", **{**asdict(result), "path": str(result.path)})
    except geofabrik.DownloadCancelled:
        state.update_geo(status="cancelled")
    except Exception as exc:
        state.update_geo(status="failed", error=str(exc))


def _run_sd_job(job: BuildJob, state: GuiState) -> None:
    """Update partition 2 of a card; the caller has taken state.sd_lock."""
    target, iso_path = job.config["target"], job.config["iso_path"]
    expected_fp = job.config.get("mbr_fingerprint") or None
    stage = "Writing Partition 2 (0x96)"
    with job.cond:
        job.status = "running"
    job.set_progress(stage, 4, 4, 0)
    job.log(f"Updating partition 2 of {target} from {Path(iso_path).name}; partition 1 stays untouched")
    try:
        result = sd_updater.update_sd_partition2(
            target,
            iso_path,
            progress_cb=lambda done, total: job.set_progress(stage, 4, 4, 99 * done // total),
            expected_fingerprint=expected_fp,
        )
        job.log(f"Wrote and verified {result.bytes_written:,} B. Eject the card before you remove it.")
        status, stage, error = "completed", "Completed", None
    except Exception as exc:
        status, stage, error = "failed", "Failed", str(exc)
        job.log(f"ERROR: {exc}")
    finally:
        state.sd_lock.release()
    job.set_progress(stage, 4, 4, 100 if status == "completed" else job.progress_pct)
    with job.cond:
        job.error = error
        job.status = status
        job.cond.notify_all()


def _run_build_job(job: BuildJob, state: GuiState) -> None:
    cfg = job.config
    t0 = time.perf_counter()
    pool = WorkerPool(1)
    try:
        with job.cond:
            job.status = "running"
            job.cond.notify_all()

        raw_inputs = cfg.get("input_paths") or ([cfg["input_path"]] if cfg.get("input_path") else [])
        geo_regions: list[str] = list(cfg.get("geofabrik_regions") or [])
        sd_refresh_target: str = str(cfg.get("sd_refresh_target") or "").strip()
        sd_refresh_fp: str | None = cfg.get("sd_refresh_fingerprint")
        sd_refresh_dry: bool = bool(cfg.get("sd_refresh_dry_run", False))
        out_dir = Path(cfg["output_dir"])
        out_dir.mkdir(parents=True, exist_ok=True)
        out_base = cfg["output_base"]
        out_fmt = cfg["output_format"]  # iso | sd | both
        title = cfg["title"]
        country = cfg["country"]
        bbox: BBox | None = cfg["bbox"]
        routing: bool = cfg["routing"]
        address_search: bool = cfg["address_search"] and routing
        sds: bool = bool(cfg.get("sds", True)) and address_search
        pois: bool = bool(cfg.get("pois", True))
        custom_poi_raw: list[dict[str, Any]] = list(cfg.get("custom_pois") or [])
        tmc: bool = bool(cfg.get("tmc", True))
        tmc_lcl_path: str | None = str(cfg.get("tmc_lcl_path") or "").strip() or None
        compress: bool = cfg["compress"]
        iso_backend = cfg["iso_backend"]
        sd_opts = {"fat_mb": cfg["sd_fat_mb"], "fs": cfg["sd_fs"], "card_gb": cfg["sd_card_gb"]}
        sd_fit_data: bool = bool(cfg.get("sd_fit_data", False))

        voice_cfg: voice_tts.VoiceConfig | None = cfg.get("voice")
        total_stages = 5 if compress else 4
        if geo_regions:
            total_stages += 1
        if voice_cfg is not None:
            total_stages += 1
        if out_fmt in ("sd", "both") or sd_refresh_target:
            total_stages += 1

        # Optional Stage 0: Refresh Geofabrik regions (used by 1-Click SD Refresh / multi-region profile)
        stage_offset = 0
        if geo_regions:
            stage_offset = 1
            job.set_progress("Refreshing Geofabrik regions", 1, total_stages, 5)
            dl_paths: list[Path] = []
            dl_dir = Path(cfg["download_dir"]).expanduser() if cfg.get("download_dir") else None
            for idx_r, reg in enumerate(geo_regions, 1):
                _check_cancel(job)
                job.log(f"[download {idx_r}/{len(geo_regions)}] Checking/downloading {reg}...")
                res = geofabrik.download_region(reg, dl_dir, cancel=job.cancel_event.is_set)
                dl_paths.append(res.path)
                job.log(f"[download {idx_r}/{len(geo_regions)}] Ready: {res.path.name} ({res.size_bytes:,} B)")
            input_paths = dl_paths
        else:
            input_paths = [Path(p) for p in raw_inputs]
        input_path = input_paths[0]
        src_label = input_path.name if len(input_paths) == 1 else f"{len(input_paths)} files ({', '.join(p.name for p in input_paths)})"

        resolved_backend = resolve_iso_backend(iso_backend)
        job.log(
            f"Starting build: input={src_label}, format={out_fmt}, "
            f"routing={routing}, search={address_search}, sds={sds}, pois={pois}, tmc={tmc}, compress={compress}, "
            f"iso_backend={resolved_backend}"
        )

        # Stage 1: Read OSM
        total_input_bytes = sum(p.stat().st_size for p in input_paths if p.is_file())
        pool = WorkerPool(state.workers, total_input_bytes)
        _check_cancel(job)
        job.set_progress("Reading OSM data", 1 + stage_offset, total_stages, 10)
        ts1 = time.perf_counter()
        dataset = read_osm_multi(input_paths, bbox=bbox, pool=pool)
        if cfg.get("upload_id"):
            state.drop_upload(cfg["upload_id"])  # not needed any more
        assigned_custom: list[CustomPoiSet] = []
        if pois and custom_poi_raw:
            custom_sets = _parse_gui_custom_pois(custom_poi_raw, state)
            assigned_custom = merge_custom_pois(dataset, custom_sets)
            for item in custom_poi_raw:
                if item.get("upload_id"):
                    state.drop_upload(str(item["upload_id"]))
                if item.get("icon_upload_id"):
                    state.drop_upload(str(item["icon_upload_id"]))
        te1 = time.perf_counter()
        custom_log = (
            f" (+{sum(len(s.pois) for s in assigned_custom):,} custom in {len(assigned_custom)} set(s))"
            if assigned_custom
            else ""
        )
        job.log(
            f"[{1 + stage_offset}/{total_stages}] Read {src_label} in {te1 - ts1:.2f}s: "
            f"roads={len(dataset.roads):,}, bg_lines={len(dataset.bg_lines):,}, "
            f"polygons={len(dataset.polygons):,}, places={len(dataset.places):,}, pois={len(dataset.pois):,}{custom_log}"
        )
        _check_cancel(job)

        # Stage 2: Tile parcels
        job.set_progress("Tiling KIWI parcels", 2 + stage_offset, total_stages, 30)
        ts2 = time.perf_counter()
        n_polygons = len(dataset.polygons)
        tiled = tile_dataset(dataset, split_junctions=routing, pool=pool)
        dataset.bg_lines, dataset.polygons = [], []  # the parcels have their own copies
        te2 = time.perf_counter()
        lvl_summary = ", ".join(f"L{lvl}={len(pmap)}" for lvl, pmap in sorted(tiled.items()))
        job.log(f"[{2 + stage_offset}/{total_stages}] Tiled parcels in {te2 - ts2:.2f}s: {lvl_summary}")
        _check_cancel(job)

        # Optional Voice Guidance (before KIWI binaries so regional highway signpost clips can be linked into RG frames)
        stage_idx = 2 + stage_offset
        voicedat: bytes | None = None
        voice_stats: dict[str, Any] | None = None
        signpost_voice_map: dict[str, tuple[int, int]] | None = None
        if voice_cfg is not None:
            stage_idx += 1
            job.set_progress("Voice guidance", stage_idx, total_stages, 40)

            def _voice_progress(n: int, total: int) -> None:
                job.set_progress(f"Encoding voice {n}/{total}", stage_idx, total_stages, 40 + 10 * n // total)

            tv0 = time.perf_counter()
            with state.voice_lock:
                pack = voice_tts.build_voice_pack(
                    voice_cfg, state.voice_packs_dir, log=job.log,
                    cancel=job.cancel_event.is_set, progress=_voice_progress,
                )  # fmt: skip
                voicedat = pack.data
                sp_count = 0
                if routing and voice_cfg.engine in voice_tts.TTS_ENGINES:
                    sp_names = collect_signpost_names(dataset)
                    if sp_names:
                        sp_clips = voice_tts.synthesize_signpost_clips(
                            voice_cfg, sp_names, state.voice_packs_dir,
                            log=job.log, cancel=job.cancel_event.is_set,
                        )
                        if sp_clips:
                            voicedat, signpost_voice_map = append_signpost_clips(voicedat, sp_clips)
                            sp_count = len(signpost_voice_map)
            voice_stats = {
                "bytes": len(voicedat),
                "clips": pack.info["phrase_count"] + sp_count,
                "signpost_clips": sp_count,
                "engine": pack.info.get("engine", voice_cfg.engine),
                "pack": pack.path.name,
            }
            sp_msg = f" (+{sp_count} signposts)" if sp_count else ""
            job.log(
                f"[{stage_idx}/{total_stages}] VOICEDAT.KWI {pack.path.name} in {time.perf_counter() - tv0:.2f}s: "
                f"{voice_stats['clips']} clips{sp_msg}, {len(voicedat):,} B"
            )
            _check_cancel(job)

        # Build KIWI binaries
        stage_idx += 1
        job.set_progress("Building KIWI binaries", stage_idx, total_stages, 54)
        ts3 = time.perf_counter()
        alldata, extra_files, stats = build_kiwi_disc_files(
            tiled,
            title=title,
            bbox=dataset.bbox,
            routing=routing,
            country=country,
            dataset=dataset if (routing or address_search or pois or tmc) else None,
            pois=pois,
            pool=pool,
            enable_tmc=tmc,
            tmc_lcl_path=tmc_lcl_path,
            address_search=address_search,
            enable_sds=sds,
            signpost_voice_map=signpost_voice_map,
        )
        te3 = time.perf_counter()
        reg_msg = ""
        if stats.region_stats is not None:
            rs = stats.region_stats
            reg_msg = (
                f", regions={rs.num_regions}, nodes={rs.total_nodes:,} "
                f"(boundary={rs.total_boundary_nodes:,}), links={rs.total_links:,}"
            )
        if stats.address_stats is not None:
            reg_msg += f", cities={stats.address_stats.cities:,}, streets={stats.address_stats.streets:,}"
        if stats.poi_stats is not None:
            reg_msg += f", pois={stats.poi_stats.pois:,}/{stats.poi_stats.meshes} meshes"
        if stats.tmc_stats is not None and stats.tmc_stats.bytes:
            ts = stats.tmc_stats
            f3_info = f", {ts.stretches:,} stretches/{ts.frame3_parcels:,} parcels" if ts.frame3_parcels else ""
            reg_msg += f", tmc={ts.locations:,} locs{f3_info} ({ts.bytes:,} B)"
        if stats.highway_stats is not None:
            hs = stats.highway_stats
            hwy_total = hs.n_exits + hs.n_rest_areas + hs.n_parking + hs.n_interchanges
            if hwy_total or hs.n_signposts:
                reg_msg += f", highway={hwy_total} facilities, {hs.n_signposts} signposts"
        if stats.sds_stats is not None:
            ss = stats.sds_stats
            reg_msg += f", sds={ss.countries} ctry/{ss.cities:,} cities ({ss.total_bytes:,} B)"
        job.log(
            f"[{stage_idx}/{total_stages}] Built KIWI binaries in {te3 - ts3:.2f}s: "
            f"ALLDATA.KWI={stats.alldata_bytes:,} B across {stats.total_parcels} parcels"
            f"{reg_msg}"
        )
        _check_cancel(job)

        comp_stats_dict: dict[str, Any] | None = None
        if compress:
            stage_idx += 1
            job.set_progress("Compressing 05.CMP EXPBPE", stage_idx, total_stages, 68)
            tc0 = time.perf_counter()
            alldata, extra_files, cstats = compress_disc_files(
                alldata, extra_files or None, pool=pool, voicedat_bytes=voicedat
            )
            tc1 = time.perf_counter()
            ratio_pct = round(100.0 * cstats.ratio, 1)
            comp_stats_dict = {
                "before_bytes": cstats.total_before_bytes,
                "after_bytes": cstats.total_after_with_cmp_bytes,
                "cmp_table_bytes": cstats.cmp_table_bytes,
                "ratio_pct": ratio_pct,
                "saved_bytes": cstats.total_before_bytes - cstats.total_after_with_cmp_bytes,
            }
            job.log(
                f"[{stage_idx}/{total_stages}] Compressed 05.CMP EXPBPE in {tc1 - tc0:.2f}s: "
                f"{cstats.total_before_bytes:,} -> {cstats.total_after_with_cmp_bytes:,} B "
                f"({ratio_pct:.1f}%, 05.CMP={cstats.cmp_table_bytes:,} B)"
            )
            voicedat = None  # already linked into ALLDATA.KWI and listed in 05.CMP
            _check_cancel(job)

        # Stage 4/5: Package ISO
        stage_idx += 1
        job.set_progress(f"Writing ISO-9660 ({resolved_backend})", stage_idx, total_stages, 84)
        ti0 = time.perf_counter()
        artifacts: dict[str, str] = {}

        if out_fmt == "sd":
            with work_dir(out_dir) as tmpdir:
                iso_tmp = tmpdir / f"{out_base}.iso"
                build_iso(
                    alldata,
                    iso_tmp,
                    extra_files=extra_files or None,
                    backend=resolved_backend,
                    voicedat_bytes=voicedat,
                    min_sectors=0 if sd_fit_data else MIN_DVD_SECTORS,
                )
                ti1 = time.perf_counter()
                job.log(
                    f"[{stage_idx}/{total_stages}] Built staging ISO "
                    f"({iso_tmp.stat().st_size / (1024 * 1024):.1f} MiB) in {ti1 - ti0:.2f}s"
                )
                _check_cancel(job)

                stage_idx += 1
                job.set_progress("Writing SD Card (FAT16/FAT32 + 0x96)", stage_idx, total_stages, 94)
                sd_path = out_dir / f"{out_base}.img"
                tsd0 = time.perf_counter()
                sd_stats = build_sd_image(iso_tmp, sd_path, **sd_opts)
                tsd1 = time.perf_counter()
                artifacts["sd"] = str(sd_path)
                job.log(
                    f"[{stage_idx}/{total_stages}] Built SD image {sd_path.name} "
                    f"({sd_stats.image_bytes:,} B; P1 {sd_stats.fat_sectors // 2048} MiB, "
                    f"P2 0x96 {sd_stats.iso_bytes / (1024 * 1024):.1f} MiB) in {tsd1 - tsd0:.2f}s"
                )
        else:
            iso_path = out_dir / f"{out_base}.iso"
            build_iso(
                alldata,
                iso_path,
                extra_files=extra_files or None,
                backend=resolved_backend,
                voicedat_bytes=voicedat,
                min_sectors=0 if (sd_refresh_target and sd_fit_data) else MIN_DVD_SECTORS,
            )
            ti1 = time.perf_counter()
            artifacts["iso"] = str(iso_path)
            job.log(
                f"[{stage_idx}/{total_stages}] Built ISO {iso_path.name} "
                f"({iso_path.stat().st_size:,} B) in {ti1 - ti0:.2f}s"
            )
            if out_fmt == "both":
                _check_cancel(job)
                stage_idx += 1
                job.set_progress("Writing SD Card (FAT16/FAT32 + 0x96)", stage_idx, total_stages, 94)
                sd_path = out_dir / f"{out_base}.img"
                tsd0 = time.perf_counter()
                if sd_fit_data:
                    with work_dir(out_dir) as tmpdir:
                        sd_iso = tmpdir / f"{out_base}_sd.iso"
                        build_iso(
                            alldata,
                            sd_iso,
                            extra_files=extra_files or None,
                            backend=resolved_backend,
                            voicedat_bytes=voicedat,
                            min_sectors=0,
                        )
                        sd_stats = build_sd_image(sd_iso, sd_path, **sd_opts)
                else:
                    sd_stats = build_sd_image(iso_path, sd_path, **sd_opts)
                tsd1 = time.perf_counter()
                artifacts["sd"] = str(sd_path)
                job.log(
                    f"[{stage_idx}/{total_stages}] Built SD image {sd_path.name} "
                    f"({sd_stats.image_bytes:,} B; P1 {sd_stats.fat_sectors // 2048} MiB, "
                    f"P2 0x96 {sd_stats.iso_bytes / (1024 * 1024):.1f} MiB) in {tsd1 - tsd0:.2f}s"
                )
            if sd_refresh_target:
                _check_cancel(job)
                pre_vr = verifier.verify_disc(iso_path)
                job.log(
                    f"[verify] Pre-flash check {'PASS' if pre_vr.ok else 'FAIL'}: "
                    f"{len(pre_vr.checks)} checks, {pre_vr.warnings} warn, {pre_vr.failures} fail"
                )
                if not pre_vr.ok:
                    failed_names = ", ".join(c.name for c in pre_vr.checks if c.status == "fail")
                    raise RuntimeError(f"Pre-flash verification failed ({failed_names}); aborted SD card write.")
                stage_idx += 1
                job.set_progress("Refreshing SD Partition 2 (0x96)", stage_idx, total_stages, 95)
                with state.sd_lock:
                    sd_res = sd_updater.update_sd_partition2(
                        sd_refresh_target,
                        iso_path,
                        dry_run=sd_refresh_dry,
                        expected_fingerprint=sd_refresh_fp,
                    )
                if sd_res.dry_run:
                    job.log(f"[{stage_idx}/{total_stages}] SD dry-run ok ({sd_res.iso_bytes:,} B fits Partition 2)")
                else:
                    job.log(
                        f"[{stage_idx}/{total_stages}] Refreshed SD Partition 2 ({sd_res.bytes_written:,} B written & verified; Partition 1 untouched)"
                    )

        verify_report_dict: dict[str, Any] | None = None
        verify_path: Path | None = None
        if "sd" in artifacts:
            verify_path = Path(artifacts["sd"])
        elif "iso" in artifacts:
            verify_path = Path(artifacts["iso"])
        if verify_path is not None and verify_path.is_file():
            try:
                vr = verifier.verify_disc(verify_path)
                verify_report_dict = vr.to_dict()
                job.log(
                    f"[verify] {'PASS' if vr.ok else 'FAIL'}: {len(vr.checks)} checks, "
                    f"{vr.warnings} warn, {vr.failures} fail"
                )
            except Exception as vexc:
                job.log(f"[verify] Skipped ({vexc})")

        duration = round(time.perf_counter() - t0, 2)
        summary_stats: dict[str, Any] = {
            "duration_sec": duration,
            "verify": verify_report_dict,
            "iso_backend": resolved_backend,
            "roads": len(dataset.roads),
            "polygons": n_polygons,
            "places": len(dataset.places),
            "parcels": stats.total_parcels,
            "parcels_by_level": stats.parcels_by_level or {},
            "max_parcel_bytes": stats.max_parcel_bytes,
            "alldata_bytes": stats.alldata_bytes,
            "regions": stats.region_stats.num_regions if stats.region_stats else 0,
            "nodes": stats.region_stats.total_nodes if stats.region_stats else 0,
            "boundary_nodes": stats.region_stats.total_boundary_nodes if stats.region_stats else 0,
            "links": stats.region_stats.total_links if stats.region_stats else 0,
            "cities": stats.address_stats.cities if stats.address_stats else 0,
            "streets": stats.address_stats.streets if stats.address_stats else 0,
            "pois": stats.poi_stats.pois if stats.poi_stats else 0,
            "poi_meshes": stats.poi_stats.meshes if stats.poi_stats else 0,
            "tmc": (
                {
                    "locations": stats.tmc_stats.locations,
                    "points": stats.tmc_stats.points,
                    "linears": stats.tmc_stats.linears,
                    "areas": stats.tmc_stats.areas,
                    "from_list": stats.tmc_stats.from_list,
                    "bytes": stats.tmc_stats.bytes,
                    "stretches": stats.tmc_stats.stretches,
                    "frame3_parcels": stats.tmc_stats.frame3_parcels,
                    "frame3_bytes": stats.tmc_stats.frame3_bytes,
                }
                if stats.tmc_stats
                else None
            ),
            "compression": comp_stats_dict,
            "voice": voice_stats,
            "highway": (
                {
                    "exits": stats.highway_stats.n_exits,
                    "rest_areas": stats.highway_stats.n_rest_areas,
                    "parking": stats.highway_stats.n_parking,
                    "interchanges": stats.highway_stats.n_interchanges,
                    "signposts": stats.highway_stats.n_signposts,
                    "voiced_signposts": stats.highway_stats.n_voiced_signposts,
                }
                if stats.highway_stats
                else None
            ),
            "sds": (
                {
                    "countries": stats.sds_stats.countries,
                    "cities": stats.sds_stats.cities,
                    "street_files": stats.sds_stats.street_files,
                    "streets": stats.sds_stats.streets,
                    "bytes": stats.sds_stats.total_bytes,
                }
                if stats.sds_stats
                else None
            ),
        }

        with job.cond:
            job.artifacts = artifacts
            job.stats = summary_stats
            job.stage = "Completed"
            job.stage_index = total_stages
            job.total_stages = total_stages
            job.progress_pct = 100
            job.status = "completed"
            job.cond.notify_all()
        job.log(f"Build completed in {duration:.2f}s.")

    except (BuildCancelled, voice_tts.VoiceCancelled):
        with job.cond:
            job.status = "cancelled"
            job.stage = "Cancelled"
            job.error = "Build cancelled by user"
            job.cond.notify_all()
        job.log("Build cancelled.")
    except Exception as exc:
        with job.cond:
            job.status = "failed"
            job.stage = "Failed"
            job.error = str(exc)
            job.cond.notify_all()
        job.log(f"ERROR: {exc}")
    finally:
        pool.close()
        state.drop_upload(cfg["upload_id"])


def _make_handler(state: GuiState) -> type[BaseHTTPRequestHandler]:
    class Osm2RnseHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            # Suppress noisy default stderr access logs
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, body_str: str) -> None:
            body = body_str.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_048_576:
                raise ValueError("Invalid JSON request body length")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object")
            return data

        def _is_allowed_host(self) -> bool:
            """Reject DNS-rebinding Host headers from external origins."""
            raw_host = (self.headers.get("Host") or "").strip().lower()
            if not raw_host:
                return True
            if raw_host.startswith("["):
                host_only = raw_host.split("]", 1)[0] + "]"
            else:
                host_only = raw_host.split(":", 1)[0]
            bound = str(self.server.server_address[0]).lower()
            allowed = {"127.0.0.1", "localhost", "[::1]", "::1", bound, f"[{bound}]"}
            if host_only in allowed:
                return True
            self.close_connection = True
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"Forbidden Host header: {raw_host}"})
            return False

        def _is_json_request(self) -> bool:
            # A JSON content type forces a CORS preflight, so other sites cannot trigger anything here.
            if self.headers.get("Content-Type", "").startswith("application/json"):
                return True
            self.close_connection = True
            self._send_json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "Expected application/json"})
            return False

        def _post_geofabrik(self, path: str) -> None:
            body = self._read_json_body()
            if path == "/api/geofabrik/cancel":
                state.geo_cancel.set()
                self._send_json(HTTPStatus.OK, {"cancel_requested": True})
                return
            region = geofabrik.get_region(str(body.get("region_id") or ""), geofabrik.load_catalog())
            dest_dir = str(body.get("download_dir") or "").strip()
            state.start_geo_download(region.id, Path(dest_dir) if dest_dir else None)
            self._send_json(HTTPStatus.ACCEPTED, {"status": "running", "region_id": region.id})

        def _post_sd(self, path: str) -> None:
            body = self._read_json_body()
            target = str(body.get("target") or "").strip()
            raw_iso = str(body.get("iso_path") or "").strip()
            iso_path = str(Path(raw_iso).expanduser()) if raw_iso else ""
            if not target:
                raise sd_updater.SdUpdateError("Select an SD card or an .img file")
            if path == "/api/sd/inspect" and not iso_path:
                self._send_json(HTTPStatus.OK, {"info": sd_updater.inspect_sd_target(target).to_dict()})
                return
            if not iso_path:
                raise sd_updater.SdUpdateError("Select an ISO file")
            plan = sd_updater.update_sd_partition2(target, iso_path, dry_run=True)
            if path == "/api/sd/inspect":
                self._send_json(HTTPStatus.OK, plan.to_dict())
                return
            if body.get("confirm") is not True:
                raise sd_updater.SdUpdateError("Confirm that partition 2 may be replaced")
            if not state.sd_lock.acquire(blocking=False):
                raise sd_updater.SdUpdateError("Another card update is still running")
            job = state.create_job(
                {
                    "target": plan.info.target,
                    "iso_path": iso_path,
                    "mbr_fingerprint": plan.info.mbr_fingerprint,
                }
            )
            job.kind = "sd"
            threading.Thread(target=_run_sd_job, args=(job, state), daemon=True).start()
            self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.job_id, "status": job.status})

        def do_GET(self) -> None:
            if not self._is_allowed_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            if path == "/" or path == "/index.html":
                self._send_html(_INDEX_HTML)
                return

            if path.startswith("/assets/fonts/"):
                font_name = Path(path[len("/assets/fonts/") :]).name
                if not re.fullmatch(r"[A-Za-z0-9._-]+\.woff2", font_name):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid font asset name"})
                    return
                font_path = _resolve_font_asset(font_name)
                if font_path is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Font asset not found"})
                    return
                data = font_path.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "font/woff2")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "public, max-age=86400")
                self.end_headers()
                self.wfile.write(data)
                return

            if path == "/api/defaults":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "default_output_dir": str(state.default_output_dir()),
                        "xorriso_available": shutil.which("xorriso") is not None,
                        "default_iso_backend": "auto",
                        "default_title": "OSM2RNSE",
                        "fixtures": state.list_fixtures(),
                        "presets": [
                            {"id": "full", "label_en": "Full File", "label_de": "Gesamte Datei", "bbox": ""},
                            {"id": "bk", "label_en": "Bad Kreuznach", "label_de": "Bad Kreuznach", "bbox": "7.78,49.80,7.95,49.89"},
                            {"id": "li", "label_en": "Liechtenstein", "label_de": "Liechtenstein", "bbox": "9.47,47.04,9.64,47.27"},
                        ],
                    },
                )
                return

            if path == "/api/geofabrik/regions":
                catalog = geofabrik.load_catalog()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "source": catalog.source,
                        "default_dir": str(geofabrik.default_cache_dir()),
                        "regions": [asdict(r) for r in catalog.regions.values()],
                    },
                )
                return

            if path == "/api/geofabrik/status":
                with state.lock:
                    snapshot = state.geo_status
                self._send_json(HTTPStatus.OK, snapshot)
                return

            if path == "/api/sd/devices":
                try:
                    devices = [d.to_dict() for d in sd_updater.list_sd_devices()]
                except (sd_updater.SdUpdateError, OSError, ValueError) as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                    return
                self._send_json(HTTPStatus.OK, {"devices": devices, "last_iso": state.last_iso()})
                return

            if path == "/api/voice/status":
                self._send_json(HTTPStatus.OK, voice_tts.detect_voice_environment(state.voice_packs_dir))
                return

            if path == "/api/voice/packs":
                self._send_json(HTTPStatus.OK, {"packs": voice_tts.list_voice_packs(state.voice_packs_dir)})
                return

            if path == "/api/custom-pois/presets":
                self._send_json(HTTPStatus.OK, {"presets": _get_icon_presets_payload()})
                return

            if path == "/api/profiles":
                self._send_json(HTTPStatus.OK, {"profiles": profiles.list_profiles(state.profiles_path)})
                return

            if path.startswith("/api/jobs/"):
                jid = path[len("/api/jobs/") :].strip("/")
                job = state.get_job(jid)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown job {jid}"})
                    return
                self._send_json(HTTPStatus.OK, job.to_dict())
                return

            if path.startswith("/api/events/"):
                jid = path[len("/api/events/") :].strip("/")
                job = state.get_job(jid)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown job {jid}"})
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                last_log_len = -1
                last_pct = -1
                last_status = ""
                try:
                    while True:
                        snap = job.to_dict()
                        if (
                            len(snap["logs"]) != last_log_len
                            or snap["progress_pct"] != last_pct
                            or snap["status"] != last_status
                        ):
                            last_log_len = len(snap["logs"])
                            last_pct = snap["progress_pct"]
                            last_status = snap["status"]
                            chunk = f"data: {json.dumps(snap)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        if snap["status"] in ("completed", "failed", "cancelled"):
                            break
                        with job.cond:
                            job.cond.wait(timeout=0.5)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return

            if path.startswith("/api/download/"):
                parts = [p for p in path[len("/api/download/") :].split("/") if p]
                if len(parts) != 2:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid download path"})
                    return
                jid, kind = parts
                if kind not in ("iso", "sd"):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid artifact type"})
                    return
                job = state.get_job(jid)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown job"})
                    return
                p_str = job.artifacts.get(kind)
                if not p_str:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Artifact not available"})
                    return
                file_path = Path(p_str)
                if not file_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "Artifact file missing on disk"})
                    return
                size = file_path.stat().st_size
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Disposition", f'attachment; filename="{file_path.name}"')
                self.send_header("Content-Length", str(size))
                self.end_headers()
                with file_path.open("rb") as f:
                    while True:
                        buf = f.read(1048576)
                        if not buf:
                            break
                        self.wfile.write(buf)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:
            if not self._is_allowed_host():
                return
            parsed = urlparse(self.path)
            path = parsed.path

            posts = {
                "/api/geofabrik/download": self._post_geofabrik,
                "/api/geofabrik/cancel": self._post_geofabrik,
                "/api/sd/inspect": self._post_sd,
                "/api/sd/update": self._post_sd,
            }
            if path in posts:
                if not self._is_json_request():
                    return
                try:
                    posts[path](path)
                except sd_updater.SdPermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc), "needs_elevation": True})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path in ("/api/voice/setup", "/api/voice/preview"):
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    if path == "/api/voice/setup":
                        engine = str(body.get("engine") or "")
                        if engine not in voice_tts.TTS_ENGINES:
                            raise voice_tts.VoiceError("Only 'piper' and 'qwen3' can be installed")
                        piper_voice = None
                        if engine == "piper":
                            lang = str(body.get("lang") or "de")
                            model = str(body.get("model") or "") or None
                            piper_voice = voice_tts.VoiceConfig(engine, lang=lang, model=model).validate().voice_name()
                        job = state.create_job({"engine": engine, "voice": piper_voice})
                        job.kind = "setup"
                        threading.Thread(target=_run_setup_job, args=(job, state), daemon=True).start()
                        self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.job_id, "status": job.status})
                        return
                    config = _voice_config(body, state)
                    if not state.voice_lock.acquire(blocking=False):
                        raise voice_tts.VoiceError("The voice engine is busy; try again after the running job")
                    try:
                        audio = voice_tts.synthesize_preview_wav(
                            config, bool(body.get("simulate", True)), state.voice_packs_dir
                        )
                    finally:
                        state.voice_lock.release()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(audio)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(audio)
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/upload":
                dest = None
                try:
                    raw_name = unquote(self.headers.get("X-Filename", "upload.osm.pbf"))
                    safe_name = Path(raw_name.replace("\\", "/")).name
                    lower_name = safe_name.lower()
                    allowed_exts = (".pbf", ".gpkg", ".wav", ".csv", ".gpx", ".geojson", ".json", ".png", ".bmp")
                    if not lower_name.endswith(allowed_exts):
                        self._send_json(
                            HTTPStatus.BAD_REQUEST,
                            {"error": "Unsupported file type (expected .osm.pbf, .gpkg, .csv, .gpx, .geojson, .png, .bmp, or .wav)"},
                        )
                        return
                    length = int(self.headers.get("Content-Length", "-1"))
                    if not lower_name.endswith((".pbf", ".gpkg")) and length > 20_000_000:
                        self.close_connection = True
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Uploaded file is larger than 20 MB"})
                        return
                    if length <= 0:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Missing or empty Content-Length"})
                        return
                    out_dir_raw = unquote(self.headers.get("X-Output-Dir", "")).strip()
                    out_dir = Path(out_dir_raw).expanduser() if out_dir_raw else state.default_output_dir()
                    dest = state.upload_dir(out_dir) / safe_name
                    remaining = length
                    with dest.open("wb") as out_f:
                        while remaining > 0:
                            chunk = self.rfile.read(min(65536, remaining))
                            if not chunk:
                                raise ValueError("Unexpected EOF during file upload")
                            out_f.write(chunk)
                            remaining -= len(chunk)
                    uid = state.register_upload(safe_name, dest)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "upload_id": uid,
                            "filename": safe_name,
                            "path": str(dest),
                            "size_bytes": length,
                        },
                    )
                except Exception as exc:
                    if dest is not None:
                        shutil.rmtree(dest.parent, ignore_errors=True)
                    self.close_connection = True
                    with suppress(OSError):  # the browser may be gone
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/browse":
                if not self._is_json_request():
                    return
                try:
                    kind = str(self._read_json_body().get("kind") or "osm")
                    if kind not in _FILE_KINDS:
                        raise ValueError(f"Invalid file kind: {kind}")
                    if not state.browse_lock.acquire(blocking=False):
                        self._send_json(HTTPStatus.CONFLICT, {"error": "The file dialog is already open"})
                        return
                    try:
                        picked = pick_local_file() if kind == "osm" else pick_local_file(kind=kind)
                    finally:
                        state.browse_lock.release()
                    size = Path(picked).stat().st_size if picked else 0
                    self._send_json(HTTPStatus.OK, {"path": picked, "size_bytes": size})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/custom-pois/inspect":
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    cset = _resolve_custom_poi_item(body, state, int(body.get("index") or 0))
                    preview_url = icon_preview_data_url(render_custom_icon_preview_png(cset.icon))
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "poi_count": len(cset.pois),
                            "suggested_name": cset.name,
                            "sample_names": [p.name for p in cset.pois[:5]],
                            "preview_url": preview_url,
                        },
                    )
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/verify":
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    raw_path = str(body.get("path") or "").strip()
                    if not raw_path:
                        raise ValueError("Missing image path (.iso or .img).")
                    target = Path(raw_path).expanduser()
                    if target.suffix.lower() not in (".iso", ".img"):
                        raise ValueError("Expected an .iso or .img file.")
                    if not target.is_file():
                        raise FileNotFoundError(f"File not found: {target}")
                    report = verifier.verify_disc(target)
                    self._send_json(HTTPStatus.OK, report.to_dict())
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/profiles":
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    name = str(body.get("name") or "").strip()
                    saved = profiles.save_profile(name, body, state.profiles_path)
                    self._send_json(HTTPStatus.OK, {"profile": saved, "profiles": profiles.list_profiles(state.profiles_path)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/profiles/delete":
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    name = str(body.get("name") or "").strip()
                    removed = profiles.delete_profile(name, state.profiles_path)
                    if not removed:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Profile not found: {name}"})
                        return
                    self._send_json(HTTPStatus.OK, {"deleted": name, "profiles": profiles.list_profiles(state.profiles_path)})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/profiles/refresh-sd":
                if not self._is_json_request():
                    return
                try:
                    body = self._read_json_body()
                    name = str(body.get("name") or "").strip()
                    prof = profiles.get_profile(name, state.profiles_path)
                    if prof is None:
                        self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Profile not found: {name}"})
                        return
                    target = str(body.get("sd_target") or prof.get("sd_target") or "").strip()
                    if not target:
                        raise ValueError("Set an SD target device or .img file first.")
                    dry_run = bool(body.get("dry_run", False))
                    if not dry_run and body.get("confirm") is not True:
                        raise ValueError("Tick the confirmation box before writing to partition 2.")
                    card_info = sd_updater.inspect_sd_target(target)
                    geo_regions = list(prof.get("geofabrik_regions") or []) if body.get("redownload", True) else []
                    in_paths = [str(Path(p).expanduser()) for p in (prof.get("input_paths") or [])]
                    if not geo_regions:
                        if not in_paths:
                            raise ValueError("Profile has neither Geofabrik regions nor input files.")
                        for p in in_paths:
                            if not Path(p).is_file():
                                raise ValueError(f"Profile input file not found: {p}")
                    out_dir_str = str(body.get("output_dir") or "").strip()
                    out_dir = Path(out_dir_str).expanduser() if out_dir_str else state.default_output_dir()
                    out_base = _sanitize_basename(prof["name"], default="osm2rnse_refresh")
                    bbox_list = prof.get("bbox")
                    bbox = tuple(float(x) for x in bbox_list) if isinstance(bbox_list, list) and len(bbox_list) == 4 else None
                    country = str(prof.get("country") or "auto")
                    voice_cfg = None
                    if isinstance(prof.get("voice"), dict) and prof["voice"].get("mode") not in (None, "", "none"):
                        voice_cfg = _voice_config(dict(prof["voice"]), state)
                        voice_tts.check_ready(voice_cfg, state.voice_packs_dir)
                    job = state.create_job(
                        {
                            "voice": voice_cfg,
                            "input_path": in_paths[0] if in_paths else "",
                            "input_paths": in_paths,
                            "geofabrik_regions": geo_regions,
                            "upload_id": "",
                            "output_format": "iso",
                            "output_dir": str(out_dir),
                            "output_base": out_base,
                            "title": str(prof.get("title") or "OSM2RNSE"),
                            "country": "auto" if country.lower() == "auto" else country.upper(),
                            "bbox": bbox,
                            "routing": bool(prof.get("routing", True)),
                            "address_search": bool(prof.get("routing", True)),
                            "sds": bool(prof.get("sds", True)),
                            "pois": bool(prof.get("pois", True)),
                            "custom_pois": list(prof.get("custom_pois") or []),
                            "tmc": bool(prof.get("tmc", True)),
                            "tmc_lcl_path": str(prof.get("tmc_lcl_path") or ""),
                            "compress": bool(prof.get("compress", False)),
                            "iso_backend": "auto",
                            "sd_fat_mb": int(prof.get("sd_fat_mb") or 16),
                            "sd_card_gb": prof.get("sd_card_gb"),
                            "sd_fs": str(prof.get("sd_fs") or "auto"),
                            "sd_fit_data": bool(prof.get("sd_fit_data", False)),
                            "sd_refresh_target": target,
                            "sd_refresh_fingerprint": card_info.mbr_fingerprint,
                            "sd_refresh_dry_run": dry_run,
                        }
                    )
                    threading.Thread(target=_run_build_job, args=(job, state), daemon=True).start()
                    self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.job_id, "status": job.status})
                except sd_updater.SdPermissionError as exc:
                    self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc), "needs_elevation": True})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path == "/api/build":
                try:
                    body = self._read_json_body()
                    upload_id = str(body.get("upload_id") or "").strip()
                    raw_inputs = body.get("input_paths")
                    raw_input = str(body.get("input_path") or "").strip()
                    input_paths: list[Path] = []
                    if upload_id:
                        up_path = state.get_upload(upload_id)
                        if up_path is None or not up_path.is_file():
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Uploaded file not found"})
                            return
                        input_paths = [up_path]
                    elif isinstance(raw_inputs, list) and any(str(x).strip() for x in raw_inputs):
                        for item in raw_inputs:
                            s = str(item).strip()
                            if not s:
                                continue
                            p = Path(s).expanduser()
                            if not p.is_file():
                                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Input file not found: {p}"})
                                return
                            input_paths.append(p)
                    elif raw_input:
                        p = Path(raw_input).expanduser()
                        if not p.is_file():
                            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Input file not found: {p}"})
                            return
                        input_paths = [p]
                    else:
                        self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Select an input file or upload one first"})
                        return

                    for ip in input_paths:
                        if not ip.name.lower().endswith((".pbf", ".gpkg")):
                            self._send_json(
                                HTTPStatus.BAD_REQUEST,
                                {"error": f"Unsupported input format (expected .osm.pbf or .gpkg): {ip.name}"},
                            )
                            return
                    input_path = input_paths[0]

                    out_fmt = str(body.get("output_format") or "iso").lower()
                    if out_fmt not in ("iso", "sd", "both"):
                        raise ValueError(f"Invalid output_format: {out_fmt}")

                    out_dir_str = str(body.get("output_dir") or "").strip()
                    out_dir = Path(out_dir_str).expanduser() if out_dir_str else state.default_output_dir()

                    default_base = input_path.name
                    for suf in (".osm.pbf", ".pbf", ".gpkg"):
                        if default_base.lower().endswith(suf):
                            default_base = default_base[: -len(suf)]
                            break
                    out_base = _sanitize_basename(str(body.get("output_name") or default_base), default=default_base)

                    bbox_raw = str(body.get("bbox") or "").strip()
                    bbox = parse_bbox(bbox_raw) if bbox_raw else None

                    title = str(body.get("title") or "OSM2RNSE").strip() or "OSM2RNSE"
                    country = str(body.get("country") or "auto").strip()
                    if country.upper() not in ("AUTO", *COUNTRIES):
                        raise ValueError(f"Invalid country: {country}")
                    country_norm = "auto" if country.lower() == "auto" else country.upper()

                    routing = bool(body.get("routing", True))
                    address_search = bool(body.get("address_search", True))
                    sds = bool(body.get("sds", True))
                    pois = bool(body.get("pois", True))
                    custom_pois_raw = body.get("custom_pois") or []
                    if pois and custom_pois_raw:
                        _parse_gui_custom_pois(custom_pois_raw, state)
                    tmc = bool(body.get("tmc", True))
                    tmc_lcl_path = str(body.get("tmc_lcl_path") or "").strip()
                    compress = bool(body.get("compress", False))
                    if tmc and tmc_lcl_path:
                        read_location_list(tmc_lcl_path)
                    iso_backend = str(body.get("iso_backend") or "auto").lower()
                    if iso_backend not in ("auto", "xorriso", "pure"):
                        raise ValueError(f"Invalid iso_backend: {iso_backend}")
                    sd_fat_mb = int(body.get("sd_fat_mb") or 16)
                    sd_card_gb = int(body["sd_card_gb"]) if body.get("sd_card_gb") else None
                    sd_fs = str(body.get("sd_fs") or "auto").lower()
                    sd_fit_data = bool(body.get("sd_fit_data", False))
                    check_sd_options(sd_fat_mb, sd_fs, sd_card_gb)

                    voice_cfg = None
                    if body.get("voice"):
                        voice_cfg = _voice_config(dict(body["voice"]), state)
                        voice_tts.check_ready(voice_cfg, state.voice_packs_dir)

                    job = state.create_job(
                        {
                            "voice": voice_cfg,
                            "input_path": str(input_path),
                            "input_paths": [str(p) for p in input_paths],
                            "upload_id": upload_id,
                            "output_format": out_fmt,
                            "output_dir": str(out_dir),
                            "output_base": out_base,
                            "title": title,
                            "country": country_norm,
                            "bbox": bbox,
                            "routing": routing,
                            "address_search": address_search,
                            "sds": sds,
                            "pois": pois,
                            "custom_pois": list(custom_pois_raw) if (pois and custom_pois_raw) else [],
                            "tmc": tmc,
                            "tmc_lcl_path": tmc_lcl_path,
                            "compress": compress,
                            "iso_backend": iso_backend,
                            "sd_fat_mb": sd_fat_mb,
                            "sd_card_gb": sd_card_gb,
                            "sd_fs": sd_fs,
                            "sd_fit_data": sd_fit_data,
                        }
                    )
                    worker = threading.Thread(target=_run_build_job, args=(job, state), daemon=True)
                    worker.start()
                    self._send_json(HTTPStatus.ACCEPTED, {"job_id": job.job_id, "status": job.status})
                except Exception as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
                return

            if path.startswith("/api/jobs/") and path.endswith("/cancel"):
                jid = path[len("/api/jobs/") : -len("/cancel")].strip("/")
                job = state.get_job(jid)
                if job is None:
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown job {jid}"})
                    return
                job.cancel_event.set()
                with job.cond:
                    job.cond.notify_all()
                self._send_json(HTTPStatus.OK, {"job_id": jid, "cancel_requested": True})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return Osm2RnseHandler


def _resolve_font_asset(font_name: str) -> Path | None:
    """Locate a bundled .woff2 font both in editable/wheel installs and frozen bundles."""
    candidates = [Path(__file__).resolve().parent / "assets" / "fonts" / font_name]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "osm2rnse" / "assets" / "fonts" / font_name)
    return next((p for p in candidates if p.is_file()), None)


def create_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    project_root: Path | None = None,
    workers: int | None = None,
) -> tuple[ThreadingHTTPServer, GuiState]:
    """Create a configured ThreadingHTTPServer bound to host:port."""
    state = GuiState(project_root=project_root, workers=workers)
    handler = _make_handler(state)
    server = ThreadingHTTPServer((host, port), handler)
    return server, state


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()  # frozen builds (.exe / .app / AppImage) re-exec themselves for worker processes
    parser = argparse.ArgumentParser(
        prog="osm2rnse-gui",
        description="Launch local browser GUI for osm2rnse (Linux, macOS & Windows).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not automatically open web browser")
    parser.add_argument(
        "--workers", type=int, metavar="N", help="Worker processes, 1 = none (default: one per CPU thread, at most 16)"
    )
    args = parser.parse_args(argv)

    server, state = create_server(host=args.host, port=args.port, workers=args.workers)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}/"
    print(f"osm2rnse-gui listening at {url} (Ctrl+C to stop)")

    if hasattr(signal, "SIGTERM"):
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=server.shutdown, daemon=True).start()

        with suppress(ValueError, OSError):
            signal.signal(signal.SIGTERM, _handle_sigterm)

    if not args.no_browser:
        threading.Timer(0.25, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down osm2rnse-gui...")
    finally:
        server.server_close()
        if state.sd_lock.locked():
            print("Waiting for running SD card update to finish...")
            with state.sd_lock:
                pass
        state.cleanup()
    return 0


_INDEX_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>osm2rnse — RNS-E 193 KIWI Map Compiler</title>
<link rel="icon" href="data:,">
<style>
  @font-face {
    font-family: "Oxanium";
    font-style: normal;
    font-weight: 400 700;
    font-display: swap;
    src: url("/assets/fonts/oxanium-latin-ext.woff2") format("woff2");
    unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
  }
  @font-face {
    font-family: "Oxanium";
    font-style: normal;
    font-weight: 400 700;
    font-display: swap;
    src: url("/assets/fonts/oxanium-latin.woff2") format("woff2");
    unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD;
  }
  @font-face {
    font-family: "Michroma";
    font-style: normal;
    font-weight: 400;
    font-display: swap;
    src: url("/assets/fonts/michroma-400-latin-ext.woff2") format("woff2");
    unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
  }
  @font-face {
    font-family: "Michroma";
    font-style: normal;
    font-weight: 400;
    font-display: swap;
    src: url("/assets/fonts/michroma-400-latin.woff2") format("woff2");
    unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD;
  }

  :root {
    --stage-outer: #000000;
    --stage-top: #040406;
    --stage-mid: #07080a;
    --stage-floor: #15171b;
    --chrome-top: #262930;
    --chrome-mid: #121418;
    --chrome-bot: #1c1f25;
    --input-bg: #08090b;
    --input-border: #2c3038;
    --input-focus: #cfd5df;
    --hairline: #23262d;
    --dotted: #40444d;
    --ink: #eef1f5;
    --ink-muted: #9da3af;
    --ink-dim: #9399a6;
    --crimson: #c8102e;
    --plate-ink: #0b0d10;
    --plate-muted: #393d45;
    --plate-rule: rgba(16, 19, 24, 0.13);
    --danger-bg: rgba(200, 16, 46, 0.16);
    --danger-border: rgba(235, 68, 90, 0.55);
    --danger-ink: #ffd5dc;
    --display: "Oxanium", "Michroma", sans-serif;
    --tech: "Oxanium", "Segoe UI", system-ui, sans-serif;
    --ui: "Segoe UI", system-ui, -apple-system, Roboto, Ubuntu, Cantarell, sans-serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
    --ease-2007: cubic-bezier(0.16, 1, 0.3, 1);
  }

  @keyframes metallicSheen {
    0% { transform: translateX(-140%) skewX(-24deg); opacity: 0; }
    20% { opacity: 0.75; }
    80% { opacity: 0.45; }
    100% { transform: translateX(260%) skewX(-24deg); opacity: 0; }
  }

  @keyframes scrubberPulse {
    0% { background-position: 200% 0; }
    100% { background-position: -200% 0; }
  }

  @keyframes rowReveal {
    from { opacity: 0; transform: translateY(4px); }
    to { opacity: 1; transform: translateY(0); }
  }

  * { box-sizing: border-box; }
  ::selection { background: #dce0e6; color: #060709; }

  html, body {
    margin: 0;
    padding: 0;
    min-height: 100%;
    background-color: var(--stage-outer);
    background-image:
      radial-gradient(rgba(255, 255, 255, 0.055) 1px, transparent 1px),
      radial-gradient(ellipse 85% 38% at 50% 0%, rgba(72, 78, 90, 0.14), transparent 72%);
    background-size: 7px 7px, 100% 100%;
    color: var(--ink);
    font-family: var(--ui);
    font-size: 13.5px;
    line-height: 1.42;
    -webkit-font-smoothing: antialiased;
  }

  .stage-wrap {
    min-height: 100vh;
    display: flex;
    align-items: center;
    justify-content: center;
    padding: 18px 20px;
  }

  .cockpit {
    width: 100%;
    max-width: 1180px;
    background:
      radial-gradient(ellipse 55% 22% at 28% 92%, rgba(255, 255, 255, 0.055), transparent 75%),
      linear-gradient(180deg, var(--stage-top) 0%, var(--stage-mid) 74%, var(--stage-floor) 100%);
    border: 1px solid #262a32;
    box-shadow: 0 28px 80px rgba(0, 0, 0, 0.92), inset 0 1px 0 rgba(255, 255, 255, 0.08);
    display: flex;
    flex-direction: column;
    overflow: hidden;
  }

  /* ── Top Brand Header ── */
  .header-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 26px 14px;
    background:
      linear-gradient(180deg, rgba(255, 255, 255, 0.035) 0%, rgba(0, 0, 0, 0) 65%),
      #030405;
    border-bottom: 1px solid #1a1d23;
  }

  .wordmark-wrap {
    position: relative;
    display: inline-flex;
    align-items: center;
    padding: 2px 12px 2px 4px;
  }

  .wordmark-glint {
    position: absolute;
    left: -26px;
    width: 240px;
    top: 56%;
    height: 14px;
    transform: translateY(-50%);
    background:
      linear-gradient(90deg, rgba(200, 16, 46, 0) 0%, rgba(200, 16, 46, 0.68) 26%, rgba(200, 16, 46, 0.24) 64%, transparent 100%);
    filter: blur(5px);
    pointer-events: none;
  }

  .wordmark {
    position: relative;
    margin: 0;
    font-family: var(--display);
    font-size: 27px;
    font-weight: 700;
    letter-spacing: 0.045em;
    line-height: 1;
    color: #f2f4f7;
    transform: skewX(-12deg) scaleX(1.16);
    transform-origin: left center;
    text-shadow: 0 1px 0 rgba(255, 255, 255, 0.35), 0 3px 10px rgba(0, 0, 0, 0.9);
  }

  .header-utility {
    display: flex;
    align-items: center;
    gap: 14px;
    font-size: 12.5px;
    color: var(--ink-muted);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }

  .util-sep {
    width: 1px;
    height: 16px;
    background: #2f333c;
    flex-shrink: 0;
  }

  .util-iso {
    display: inline-flex;
    align-items: center;
    gap: 7px;
    color: #b8bec8;
    white-space: nowrap;
  }

  .util-dot {
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: #dce1e8;
    flex-shrink: 0;
  }
  .util-dot.pure {
    background: #9aa3b2;
  }

  .lang-switch {
    background: transparent;
    border: 0;
    padding: 3px 4px;
    color: var(--ink-dim);
    font-family: var(--tech);
    font-size: 12.5px;
    font-weight: 600;
    letter-spacing: 0.06em;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 4px;
    transition: color 160ms var(--ease-2007);
  }
  .lang-switch:hover { color: var(--ink); }
  .lang-switch .lang-active { color: #ffffff; }

  /* ── Top-Rail Telemetry Deck (Hero Band) ── */
  .telemetry-deck {
    background:
      linear-gradient(180deg, #272b33 0%, #171a20 42%, #0e1014 62%, #1b1e24 100%);
    border-top: 1px solid #3f444f;
    border-bottom: 1px solid #272b33;
    padding: 13px 26px 12px;
    box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.16), 0 8px 24px rgba(0, 0, 0, 0.5);
  }

  .telemetry-top {
    display: grid;
    grid-template-columns: auto 1fr auto;
    align-items: center;
    gap: 20px;
  }

  /* Chained 2007 Machined Metallic Chevron Format Tabs */
  .chevron-tabs {
    display: inline-flex;
    align-items: center;
    gap: 0;
    filter: drop-shadow(0 3px 6px rgba(0, 0, 0, 0.65));
  }

  .chev-wrap {
    position: relative;
    display: inline-flex;
    margin-right: -7px;
    padding: 1px;
    background: linear-gradient(180deg, rgba(255, 255, 255, 0.72) 0%, rgba(130, 136, 146, 0.55) 55%, rgba(45, 48, 56, 0.9) 100%);
    clip-path: polygon(0 0, calc(100% - 11px) 0, 100% 50%, calc(100% - 11px) 100%, 0 100%, 8px 50%);
    transition: transform 180ms var(--ease-2007), filter 180ms var(--ease-2007);
  }

  .chev-wrap:first-child {
    clip-path: polygon(0 0, calc(100% - 11px) 0, 100% 50%, calc(100% - 11px) 100%, 0 100%);
  }

  .chev-wrap.is-active {
    z-index: 3;
    background: linear-gradient(180deg, #ffffff 0%, #c8cdd6 50%, #7d838e 100%);
  }

  .chev-btn {
    position: relative;
    overflow: hidden;
    border: 0;
    padding: 7px 21px 7px 17px;
    font-family: var(--ui);
    font-size: 12.5px;
    font-weight: 700;
    letter-spacing: 0.01em;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    color: #0b0d10;
    background: linear-gradient(180deg, #bcc1c9 0%, #9ba0a9 48%, #888d96 100%);
    clip-path: polygon(0 0, calc(100% - 10px) 0, 100% 50%, calc(100% - 10px) 100%, 0 100%, 7px 50%);
    transition: background 180ms var(--ease-2007), color 180ms var(--ease-2007);
    white-space: nowrap;
  }

  .chev-wrap:first-child .chev-btn {
    padding-left: 14px;
    clip-path: polygon(0 0, calc(100% - 10px) 0, 100% 50%, calc(100% - 10px) 100%, 0 100%);
  }

  .chev-btn::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 45%;
    background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.55), transparent);
    transform: translateX(-160%) skewX(-24deg);
    pointer-events: none;
  }

  .chev-btn:hover::after {
    animation: metallicSheen 480ms var(--ease-2007);
  }

  .chev-btn:hover:not(.active) {
    background: linear-gradient(180deg, #cfd3da 0%, #adb2bb 50%, #8e949d 100%);
    color: #0b0d10;
  }

  .chev-btn.active {
    color: #090b0e;
    background: linear-gradient(180deg, #ffffff 0%, #ebedf0 48%, #cfd3da 100%);
    text-shadow: 0 1px 0 rgba(255, 255, 255, 0.7);
  }

  .chev-icon {
    width: 7px;
    height: 7px;
    flex-shrink: 0;
    transition: transform 180ms var(--ease-2007);
  }

  .chev-btn:hover .chev-icon,
  .btn-chevron-primary:hover:not(:disabled) .chev-icon,
  .dl-chevron:hover .chev-icon {
    transform: translateX(2px);
  }

  /* Numbered 00–04 Chapter Rail */
  .chapters {
    display: grid;
    grid-template-columns: repeat(5, minmax(56px, 1fr));
    gap: 6px;
    justify-items: center;
    max-width: 390px;
    margin: 0 auto;
    width: 100%;
  }

  .chapter {
    position: relative;
    display: flex;
    flex-direction: column;
    align-items: center;
    text-align: center;
    padding: 2px 6px 4px;
    color: var(--ink-dim);
    transition: color 220ms var(--ease-2007), transform 220ms var(--ease-2007);
  }

  .chapter::after {
    content: "";
    position: absolute;
    left: 20%;
    right: 20%;
    bottom: -1px;
    height: 1.5px;
    background: transparent;
    transition: background 240ms var(--ease-2007), left 240ms var(--ease-2007), right 240ms var(--ease-2007);
  }

  .chapter-num {
    font-family: var(--tech);
    font-size: 16px;
    font-weight: 700;
    line-height: 1.05;
    font-variant-numeric: tabular-nums;
    letter-spacing: 0.04em;
  }

  .chapter-lbl {
    font-size: 11px;
    line-height: 1.2;
    margin-top: 2px;
    letter-spacing: 0.02em;
  }

  .chapter.done {
    color: #b8bec8;
  }

  .chapter.active {
    color: #ffffff;
    transform: translateY(-1px);
  }

  .chapter.active::after {
    left: 8%;
    right: 8%;
    background: linear-gradient(90deg, transparent, #ffffff, transparent);
  }

  /* Large Tabular Telemetry Readout */
  .telemetry-readout {
    font-family: var(--tech);
    font-size: 25px;
    font-weight: 400;
    letter-spacing: 0.04em;
    color: #d4d8df;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    text-align: right;
    min-width: 168px;
  }

  .telemetry-readout .sep-dot {
    color: #828894;
    margin: 0 5px;
  }

  /* 2007 Scrubber Progress Rail */
  .scrubber-wrap {
    position: relative;
    margin-top: 10px;
    height: 12px;
    display: flex;
    align-items: center;
  }

  .scrubber-track {
    position: relative;
    width: 100%;
    height: 1px;
    border-bottom: 1px dotted #5a5f69;
  }

  .scrubber-fill {
    position: absolute;
    left: 0;
    top: -1px;
    height: 2.5px;
    width: 0%;
    background: linear-gradient(90deg, #9fa5b0 0%, #ffffff 100%);
    transition: width 240ms var(--ease-2007);
  }

  .scrubber-fill.active {
    background: linear-gradient(90deg, #8e94a0 0%, #ffffff 48%, #9aa0ac 100%);
    background-size: 200% 100%;
    animation: scrubberPulse 1.6s linear infinite;
  }

  .scrubber-fill.fail {
    background: linear-gradient(90deg, #8e1125 0%, #e03a50 100%);
    box-shadow: none;
  }

  .scrubber-pip {
    position: absolute;
    right: -1px;
    top: -4px;
    width: 2px;
    height: 10px;
    background: #ffffff;
    opacity: 0;
    transition: opacity 180ms var(--ease-2007);
  }
  .scrubber-fill.active .scrubber-pip,
  .scrubber-fill.done .scrubber-pip {
    opacity: 1;
  }

  /* ── Main Two-Column Cockpit Deck ── */
  .deck-body {
    display: grid;
    grid-template-columns: minmax(360px, 1.06fr) minmax(340px, 0.94fr);
    gap: 0;
    padding: 20px 26px 22px;
  }

  .col-left {
    padding-right: 24px;
    border-right: 1px dotted var(--dotted);
  }

  .col-right {
    padding-left: 24px;
    display: flex;
    flex-direction: column;
    gap: 16px;
  }

  /* Form Structure & Dotted Rules */
  .group-label {
    display: block;
    font-size: 11.5px;
    font-weight: 600;
    color: var(--ink-muted);
    margin-bottom: 6px;
    letter-spacing: 0.02em;
  }

  .source-zone {
    padding-bottom: 14px;
    border-bottom: 1px dotted var(--dotted);
    transition: background 150ms ease;
  }

  .source-zone.dragover {
    background: rgba(255, 255, 255, 0.04);
    outline: 1px dashed #cfd4dc;
    outline-offset: 4px;
  }

  .source-top {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-bottom: 6px;
  }

  .upload-trigger {
    background: transparent;
    border: 0;
    padding: 2px 0;
    color: #c4c9d2;
    font-size: 11.5px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    transition: color 150ms ease;
  }
  .upload-trigger:hover { color: #ffffff; }

  .fixture-strip {
    display: flex;
    flex-wrap: wrap;
    gap: 5px;
    margin-bottom: 8px;
  }

  .fx-chip {
    background: linear-gradient(180deg, #1f2228 0%, #121418 100%);
    color: #c6cbd4;
    border: 1px solid #353942;
    border-radius: 3px;
    padding: 5px 10px;
    font-size: 12px;
    cursor: pointer;
    font-variant-numeric: tabular-nums;
    transition: border-color 160ms var(--ease-2007), color 160ms var(--ease-2007), background 160ms var(--ease-2007);
  }
  .fx-chip:hover {
    border-color: #939aa6;
    color: #ffffff;
  }
  .fx-chip.active {
    background: linear-gradient(180deg, #353a44 0%, #23262d 100%);
    border-color: #dde2ea;
    color: #ffffff;
  }

  .path-row {
    display: flex;
    gap: 6px;
  }
  .path-row input { flex: 1; min-width: 0; }

  .btn-browse {
    flex: none;
    background: linear-gradient(180deg, #353a44 0%, #23262d 100%);
    color: #ffffff;
    border: 1px solid #5a606c;
    border-radius: 3px;
    padding: 0 14px;
    font-size: 12px;
    font-weight: 600;
    cursor: pointer;
    transition: border-color 160ms var(--ease-2007);
  }
  .btn-browse:hover:not(:disabled) { border-color: #dde2ea; }
  .btn-browse:disabled { opacity: 0.5; cursor: default; }

  .upload-note {
    font-size: 11.5px;
    color: var(--ink-dim);
    margin-top: 5px;
  }

  .form-grid {
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 11px 14px;
    padding: 14px 0;
    border-bottom: 1px dotted var(--dotted);
  }

  .field-span {
    grid-column: 1 / -1;
  }

  .label-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 6px;
    min-height: 16px;
    margin-bottom: 6px;
  }
  .label-row .group-label { margin: 0; }
  .preset-cluster, .inline-presets { display: inline-flex; gap: 3px; }
  .preset-cluster .mini-chip { padding-top: 0; padding-bottom: 0; line-height: 15px; }

  .mini-chip {
    background: #1a1d23;
    color: #b4bac5;
    border: 1px solid #343842;
    border-radius: 2px;
    padding: 2px 6px;
    font-size: 11.5px;
    font-weight: 600;
    cursor: pointer;
    transition: border-color 140ms ease, color 140ms ease, background 140ms ease;
  }
  .mini-chip:hover, .mini-chip.active {
    border-color: #dce0e6;
    color: #ffffff;
    background: #2c313b;
  }

  input[type="text"], input[type="number"], select {
    width: 100%;
    height: 33px;
    background: linear-gradient(180deg, #060709 0%, #0e1014 100%);
    color: var(--ink);
    border: 1px solid var(--input-border);
    border-radius: 3px;
    padding: 0 10px;
    font-family: var(--ui);
    font-size: 12.5px;
    caret-color: #ffffff;
    box-shadow: inset 0 1px 3px rgba(0, 0, 0, 0.78);
    transition: border-color 150ms ease, box-shadow 150ms ease;
  }

  input.mono {
    font-family: var(--mono);
    font-size: 12px;
  }

  input::placeholder {
    color: #8c93a0;
  }

  input:focus, select:focus, button:focus-visible, a:focus-visible {
    outline: 1.5px solid #e2e6ec;
    outline-offset: 2px;
  }

  input:focus, select:focus {
    border-color: var(--input-focus);
  }

  select option {
    background: #14161a;
    color: var(--ink);
  }

  /* 2007 Backlit Circular White-Dot Toggles */
  .toggles-block {
    padding: 13px 0 15px;
    display: flex;
    flex-direction: column;
    gap: 9px;
  }

  .dot-toggle {
    display: inline-flex;
    align-items: center;
    gap: 10px;
    cursor: pointer;
    user-select: none;
    width: fit-content;
  }

  .dot-toggle input[type="checkbox"] {
    appearance: none;
    -webkit-appearance: none;
    width: 16px;
    height: 16px;
    margin: 0;
    border-radius: 50%;
    border: 1.5px solid #757b86;
    background: radial-gradient(circle at 50% 50%, #14161b 0%, #07080a 100%);
    display: grid;
    place-items: center;
    cursor: pointer;
    flex-shrink: 0;
    transition: border-color 180ms var(--ease-2007), transform 160ms var(--ease-2007);
  }

  .dot-toggle input[type="checkbox"]::after {
    content: "";
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: #ffffff;
    transform: scale(0);
    transition: transform 180ms var(--ease-2007);
  }

  .dot-toggle input[type="checkbox"]:checked {
    border-color: #eef1f5;
  }

  .dot-toggle input[type="checkbox"]:checked::after {
    transform: scale(1);
  }

  .dot-toggle:hover input[type="checkbox"]:not(:disabled) {
    border-color: #c8ced8;
  }

  .dot-toggle input[type="checkbox"]:disabled {
    opacity: 0.35;
    cursor: not-allowed;
  }

  .dot-toggle-label {
    font-size: 13px;
    color: #e6e9ef;
    font-weight: 500;
  }

  .dot-toggle-sub {
    font-size: 11.5px;
    color: var(--ink-dim);
    margin-left: 4px;
  }

  /* Bottom Action Bar with Machined Beveled Metallic Chevron CTA */
  .cta-row {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 14px;
    padding-top: 6px;
  }

  .cta-chevron-shell {
    display: inline-flex;
    filter: drop-shadow(0 6px 14px rgba(0, 0, 0, 0.72));
  }

  .cta-chevron-bevel {
    padding: 1.5px;
    background: linear-gradient(180deg, #ffffff 0%, #c6cbd4 48%, #5e636e 100%);
    clip-path: polygon(0 0, calc(100% - 14px) 0, 100% 50%, calc(100% - 14px) 100%, 0 100%);
    display: inline-flex;
  }

  .btn-chevron-primary {
    position: relative;
    overflow: hidden;
    border: 0;
    padding: 9.5px 28px 9.5px 22px;
    min-width: 198px;
    font-family: var(--tech);
    font-size: 14px;
    font-weight: 700;
    letter-spacing: 0.02em;
    color: #0b0d10;
    background: linear-gradient(180deg, #f7f8fa 0%, #dcdfe4 46%, #b2b7c0 100%);
    clip-path: polygon(0 0, calc(100% - 13px) 0, 100% 50%, calc(100% - 13px) 100%, 0 100%);
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 8px;
    text-shadow: 0 1px 0 rgba(255, 255, 255, 0.65);
    transition: filter 160ms var(--ease-2007), transform 160ms var(--ease-2007);
  }

  .btn-chevron-primary::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 44%;
    background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.8), transparent);
    transform: translateX(-160%) skewX(-24deg);
    pointer-events: none;
  }

  .btn-chevron-primary:hover:not(:disabled)::after {
    animation: metallicSheen 520ms var(--ease-2007);
  }

  .btn-chevron-primary:hover:not(:disabled) {
    filter: brightness(1.06);
  }

  .btn-chevron-primary:active:not(:disabled) {
    filter: brightness(0.95);
  }

  .btn-chevron-primary:disabled {
    opacity: 0.42;
    cursor: not-allowed;
  }

  .btn-cancel {
    background: linear-gradient(180deg, #242830 0%, #14161b 100%);
    color: #cfd4dd;
    border: 1px solid #3c404a;
    border-radius: 3px;
    padding: 9px 20px;
    font-family: var(--ui);
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    box-shadow: 0 4px 12px rgba(0, 0, 0, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.08);
    transition: border-color 150ms ease, color 150ms ease;
  }

  .btn-cancel:hover:not(:disabled) {
    border-color: #d6dbe3;
    color: #ffffff;
  }

  .btn-cancel:disabled {
    opacity: 0.38;
    cursor: not-allowed;
  }

  /* ── Signature 2007 Frosted White-Silver Summary Plate ── */
  .summary-plate {
    position: relative;
    overflow: hidden;
    background: linear-gradient(150deg, #ffffff 0%, #f6f7f9 48%, #d6dae0 82%, #aeb3bc 100%);
    color: var(--plate-ink);
    border: 1px solid #eef0f3;
    border-radius: 2px;
    padding: 18px 20px 16px;
    box-shadow: 0 16px 40px rgba(0, 0, 0, 0.72), inset 0 1px 0 #ffffff;
    display: flex;
    flex-direction: column;
    min-height: 236px;
  }

  .summary-plate::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 48%;
    background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.85), transparent);
    transform: translateX(-160%) skewX(-24deg);
    pointer-events: none;
  }

  .summary-plate.sheen-sweep::after {
    animation: metallicSheen 680ms var(--ease-2007);
  }

  .summary-head {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 10px;
    margin-bottom: 10px;
  }

  .summary-title {
    margin: 0;
    font-family: var(--tech);
    font-size: 17px;
    font-weight: 700;
    letter-spacing: 0.01em;
    color: var(--plate-ink);
  }

  .summary-state {
    font-family: var(--tech);
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: var(--plate-muted);
  }
  .summary-state.running { color: #0f172a; }
  .summary-state.failed { color: #a30d26; }

  .summary-rows {
    list-style: none;
    margin: 0;
    padding: 0;
    flex: 1;
  }

  .summary-rows li {
    display: flex;
    align-items: baseline;
    justify-content: space-between;
    gap: 12px;
    padding: 6px 0;
    border-bottom: 1px solid var(--plate-rule);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
  }

  .summary-rows.animate-rows li {
    animation: rowReveal 260ms var(--ease-2007) both;
  }

  .summary-rows li:last-child {
    border-bottom: 0;
  }

  .sr-k {
    color: var(--plate-muted);
    font-weight: 500;
  }

  .sr-v {
    color: var(--plate-ink);
    font-weight: 700;
    text-align: right;
  }

  .summary-actions {
    display: flex;
    flex-wrap: wrap;
    justify-content: flex-end;
    gap: 8px;
    margin-top: 12px;
    min-height: 36px;
    align-items: center;
  }

  .summary-hint {
    font-size: 12px;
    color: var(--plate-muted);
    margin-right: auto;
  }

  .dl-chevron-shell {
    display: inline-flex;
    filter: drop-shadow(0 3px 6px rgba(10, 12, 16, 0.34));
  }

  .dl-chevron-bevel {
    padding: 1px;
    background: linear-gradient(180deg, #ffffff 0%, #8c929c 55%, #525760 100%);
    clip-path: polygon(0 0, calc(100% - 11px) 0, 100% 50%, calc(100% - 11px) 100%, 0 100%);
    display: inline-flex;
  }

  .dl-chevron {
    position: relative;
    overflow: hidden;
    display: inline-flex;
    align-items: center;
    gap: 7px;
    padding: 7px 20px 7px 14px;
    font-family: var(--tech);
    font-size: 12.5px;
    font-weight: 700;
    color: #0b0d10;
    text-decoration: none;
    background: linear-gradient(180deg, #f3f5f8 0%, #d4d8df 52%, #b0b5be 100%);
    clip-path: polygon(0 0, calc(100% - 10px) 0, 100% 50%, calc(100% - 10px) 100%, 0 100%);
    text-shadow: 0 1px 0 rgba(255, 255, 255, 0.6);
    transition: filter 150ms var(--ease-2007);
  }

  .dl-chevron::after {
    content: "";
    position: absolute;
    inset: 0;
    width: 45%;
    background: linear-gradient(90deg, transparent, rgba(255, 255, 255, 0.8), transparent);
    transform: translateX(-160%) skewX(-24deg);
    pointer-events: none;
  }

  .dl-chevron:hover::after {
    animation: metallicSheen 480ms var(--ease-2007);
  }

  .dl-chevron:hover {
    filter: brightness(1.06);
  }

  /* ── Matte-Black BUILD LOG Terminal ── */
  .log-panel {
    background: #07080a;
    border: 1px solid #2b2f37;
    border-radius: 2px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    flex: 1;
  }

  .log-head {
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 7px 12px;
    background: linear-gradient(180deg, #21242b 0%, #14161b 100%);
    border-bottom: 1px solid #2c3038;
  }

  .log-title {
    font-family: var(--tech);
    font-size: 11.5px;
    font-weight: 700;
    letter-spacing: 0.08em;
    text-transform: uppercase;
    color: #b4bac5;
  }

  .log-stage {
    font-family: var(--mono);
    font-size: 11px;
    color: var(--ink-muted);
    font-variant-numeric: tabular-nums;
  }

  .console {
    background: #050608;
    padding: 10px 12px;
    height: 196px;
    overflow-y: auto;
    font-family: var(--mono);
    font-size: 11.8px;
    line-height: 1.5;
    color: #c8ced8;
    white-space: pre-wrap;
    word-break: break-word;
    scrollbar-width: thin;
    scrollbar-color: #363b45 #050608;
  }

  .console::-webkit-scrollbar { width: 7px; }
  .console::-webkit-scrollbar-track { background: #050608; }
  .console::-webkit-scrollbar-thumb { background: #363b45; border-radius: 3px; }

  .error-box {
    margin: 0;
    padding: 8px 12px;
    background: var(--danger-bg);
    border-top: 1px solid var(--danger-border);
    color: var(--danger-ink);
    font-size: 12px;
    display: none;
  }

  /* ── Slim Dark Chrome Utility Footer ── */
  .footer-bar {
    display: flex;
    align-items: center;
    justify-content: space-between;
    flex-wrap: wrap;
    gap: 10px;
    padding: 8px 26px;
    background: linear-gradient(180deg, #121418 0%, #090a0d 100%);
    border-top: 1px solid #262931;
    font-size: 11.5px;
    color: var(--ink-dim);
    font-variant-numeric: tabular-nums;
  }

  .footer-items {
    display: inline-flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 10px;
  }

  .footer-sep {
    color: #3a3e48;
  }

  .footer-status {
    color: #b4bac4;
  }

  /* ── BBox Map Selector ── */
  .bbox-dialog {
    width: min(1060px, calc(100vw - 20px));
    max-height: calc(100vh - 20px);
    padding: 0;
    overflow: auto;
    color: var(--ink);
    background: linear-gradient(180deg, var(--stage-top) 0%, var(--stage-mid) 100%);
    border: 1px solid #3f444f;
    border-radius: 2px;
    box-shadow: 0 28px 80px rgba(0, 0, 0, 0.92), inset 0 1px 0 rgba(255, 255, 255, 0.16);
  }
  .bbox-dialog[open] { animation: rowReveal 240ms var(--ease-2007); }
  .bbox-dialog::backdrop { background: rgba(0, 0, 0, 0.82); }

  .map-bar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 10px;
    padding: 10px 16px;
  }
  .map-head {
    background: linear-gradient(180deg, #272b33 0%, #171a20 42%, #0e1014 62%, #1b1e24 100%);
    border-bottom: 1px solid #272b33;
  }
  .map-title {
    margin: 0;
    font-family: var(--tech);
    font-size: 17px;
    font-weight: 700;
    letter-spacing: 0.01em;
  }
  .map-tools { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }
  .map-tools .fx-chip { min-width: 30px; }

  #bbox-canvas {
    display: block;
    width: 100%;
    height: clamp(240px, 54vh, 520px);
    background: #050608;
    cursor: crosshair;
    touch-action: none;
  }
  #bbox-canvas.panning { cursor: grab; }
  #bbox-canvas:focus-visible { outline: 1.5px solid #e2e6ec; outline-offset: -3px; }

  .map-readout {
    font-family: var(--tech);
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    color: #d4d8df;
  }
  .map-hint { font-size: 13px; color: var(--ink-muted); }
  .map-foot { border-top: 1px dotted var(--dotted); }
  .map-foot > div { flex: 1 1 320px; }

  .hidden { display: none !important; }

  /* ── Voice Studio ── */
  .voice-studio {
    margin: 0 0 15px;
    padding: 12px 0 14px;
    border-top: 1px dotted var(--dotted);
    border-bottom: 1px dotted var(--dotted);
    animation: rowReveal 240ms var(--ease-2007);
  }
  .voice-head, .voice-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; }
  .voice-head { justify-content: space-between; margin-bottom: 10px; }
  .voice-title, .voice-badge {
    font-family: "Michroma", var(--tech);
    font-size: 11px;
    font-weight: 400;
    letter-spacing: 0.08em;
    margin: 0;
  }
  .voice-badge { color: var(--ink-muted); }
  .voice-badge.ready { color: var(--ink); }
  .voice-studio .chevron-tabs { flex-wrap: wrap; margin-bottom: 11px; }
  .voice-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 11px 14px; margin-bottom: 11px; }
  .voice-grid > * { min-width: 0; }
  .voice-studio input[type="range"] { width: 100%; height: 33px; margin: 0; accent-color: #dcdfe4; }
  .voice-studio input[type="file"] { width: 100%; font-size: 11.5px; color: var(--ink-muted); }
  .voice-studio input[type="file"]::file-selector-button {
    background: linear-gradient(180deg, #1f2228 0%, #121418 100%);
    color: #c6cbd4;
    border: 1px solid #353942;
    border-radius: 3px;
    padding: 5px 10px;
    margin-right: 8px;
    cursor: pointer;
  }
  .voice-studio audio { width: 100%; height: 36px; margin-top: 10px; color-scheme: dark; }
  .voice-note { font-size: 11.5px; color: var(--ink-dim); margin-top: 8px; overflow-wrap: anywhere; }

  /* ── Geofabrik Downloader & SD Card Updater ── */
  .geo-zone { padding-bottom: 14px; margin-bottom: 14px; border-bottom: 1px dotted var(--dotted); }
  .geo-zone select[size] { height: 126px; padding: 4px 6px; margin: 6px 0; }
  /* A gradient, because Chromium replaces a plain background color of the selected row */
  .geo-zone option:checked { background: linear-gradient(180deg, #353a44 0%, #353a44 100%); color: #ffffff; }
  .geo-zone optgroup { color: var(--ink-muted); font-style: normal; font-weight: 600; }
  .geo-zone .path-row, .sd-panel .path-row { min-height: 33px; }
  .geo-zone .btn-cancel, .sd-panel .btn-cancel { flex: none; padding: 0 14px; font-size: 12px; }
  .job-line { margin-top: 9px; }
  .job-line .scrubber-wrap { margin-top: 0; }
  .job-note { font-size: 11.5px; color: var(--ink-muted); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .sd-panel { margin-top: 16px; padding-top: 12px; border-top: 1px dotted var(--dotted); }
  .sd-panel > summary {
    cursor: pointer;
    font-family: var(--tech);
    font-size: 14px;
    font-weight: 700;
    color: var(--ink);
  }
  .sd-panel > summary:hover { color: #ffffff; }
  .sd-panel > summary:focus-visible { outline: 1.5px solid #e2e6ec; outline-offset: 2px; }
  .sd-panel > div { margin-top: 11px; }
  .sd-plan { margin: 0; display: grid; grid-template-columns: auto 1fr; gap: 6px 14px; font-size: 12px; }
  .sd-plan dt { color: var(--ink-muted); }
  .sd-plan dd { margin: 0; color: var(--ink); font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
  .sd-panel .error-box { overflow-wrap: anywhere; }

  /* ── Inline Help Badges & Dark-Chrome Popover ── */
  .field-head {
    display: flex;
    align-items: center;
    gap: 5px;
    margin-bottom: 6px;
    min-height: 16px;
  }
  .field-head .group-label { margin: 0; }
  .label-left {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    min-width: 0;
  }
  .toggle-row {
    display: flex;
    align-items: center;
    gap: 7px;
    flex-wrap: wrap;
  }
  .help-tip {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    width: 16px;
    height: 16px;
    padding: 0;
    border-radius: 50%;
    border: 1px solid #484d58;
    background: linear-gradient(180deg, #22262e 0%, #121418 100%);
    color: #b8bec9;
    font-family: var(--tech);
    font-size: 11px;
    font-weight: 700;
    line-height: 1;
    cursor: help;
    flex-shrink: 0;
    transition: border-color 140ms var(--ease-2007), color 140ms var(--ease-2007), background 140ms var(--ease-2007);
  }
  .help-tip:hover,
  .help-tip:focus-visible,
  .help-tip[aria-expanded="true"] {
    border-color: #e4e8ef;
    color: #ffffff;
    background: linear-gradient(180deg, #343944 0%, #1d2027 100%);
  }
  .help-popover {
    position: fixed;
    z-index: 220;
    max-width: min(300px, calc(100vw - 24px));
    padding: 9px 11px;
    background: linear-gradient(180deg, #1b1e25 0%, #101217 100%);
    color: #e6e9ef;
    border: 1px solid #4c5260;
    border-radius: 3px;
    box-shadow: 0 12px 28px rgba(0, 0, 0, 0.82), inset 0 1px 0 rgba(255, 255, 255, 0.14);
    font-family: var(--ui);
    font-size: 12px;
    line-height: 1.45;
    pointer-events: auto;
  }
  .help-popover[hidden] { display: none; }

  /* ── Responsive Breakpoints ── */
  @media (max-width: 960px) {
    .stage-wrap { padding: 0; align-items: stretch; }
    .cockpit { border-left: 0; border-right: 0; }
    .telemetry-top {
      grid-template-columns: 1fr;
      gap: 12px;
    }
    .telemetry-readout {
      text-align: left;
      font-size: 21px;
    }
    .chapters {
      max-width: none;
      margin: 0;
    }
    .deck-body {
      grid-template-columns: 1fr;
      padding: 16px 18px 20px;
    }
    .col-left {
      padding-right: 0;
      padding-bottom: 18px;
      border-right: 0;
      border-bottom: 1px dotted var(--dotted);
    }
    .col-right {
      padding-left: 0;
      padding-top: 18px;
    }
  }

  @media (max-width: 560px) {
    .header-bar {
      padding: 13px 14px;
      flex-wrap: wrap;
      gap: 8px;
    }
    .telemetry-deck, .footer-bar { padding-left: 14px; padding-right: 14px; }
    .wordmark { font-size: 21px; }
    .header-utility { gap: 10px; font-size: 11.5px; }
    .util-sep-lead { display: none; }
    .form-grid, .voice-grid { grid-template-columns: 1fr; }
    .chevron-tabs { flex-wrap: wrap; gap: 4px; }
    .chev-wrap { margin-right: 0; }
    .cta-row { flex-direction: column; align-items: stretch; }
    .cta-chevron-shell, .cta-chevron-bevel, .btn-chevron-primary { width: 100%; }
  }

  /* ── Custom POIs panel ── */
  .cpoi-wrap { margin: 4px 0 10px 26px; padding: 10px 12px; border: 1px dotted var(--dotted); border-radius: 6px; background: rgba(255,255,255,0.02); }
  .cpoi-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 8px; }
  .cpoi-preview-row { display: flex; align-items: center; gap: 10px; margin-top: 8px; }
  .cpoi-badge-box { width: 42px; height: 42px; border-radius: 6px; border: 1px solid rgba(255,255,255,0.14); background: #14181f; display: flex; align-items: center; justify-content: center; flex: none; }
  .cpoi-badge-box img { width: 34px; height: 36px; image-rendering: pixelated; }
  .cpoi-meta { flex: 1; min-width: 0; font-size: 11.5px; color: var(--ink-muted); overflow-wrap: anywhere; }
  .cpoi-list { list-style: none; margin: 10px 0 0; padding: 0; display: flex; flex-direction: column; gap: 6px; }
  .cpoi-item { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 5px; background: rgba(255,255,255,0.04); border: 1px solid rgba(255,255,255,0.08); font-size: 12px; }
  .cpoi-item img { width: 24px; height: 25px; flex: none; }
  .cpoi-item-name { font-weight: 600; color: var(--ink); flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cpoi-item-count { font-size: 11px; color: var(--ink-muted); font-variant-numeric: tabular-nums; }
  .cpoi-remove { background: transparent; border: 1px solid rgba(255,255,255,0.16); color: var(--ink-muted); border-radius: 4px; padding: 2px 7px; font-size: 11px; cursor: pointer; }
  .cpoi-remove:hover { color: #ffffff; border-color: rgba(255,255,255,0.35); }
  @media (max-width: 640px) { .cpoi-grid { grid-template-columns: 1fr; } }

  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after {
      transition-duration: 0.01ms !important;
      animation-duration: 0.01ms !important;
    }
  }
</style>
</head>
<body>
<div class="stage-wrap">
  <div class="cockpit">
    <header class="header-bar">
      <div class="wordmark-wrap">
        <div class="wordmark-glint" aria-hidden="true"></div>
        <h1 class="wordmark">osm2rnse</h1>
      </div>
      <div class="header-utility">
        <span class="util-sep util-sep-lead" aria-hidden="true"></span>
        <span class="util-iso" id="backend-pill">
          <span class="util-dot" id="backend-dot" aria-hidden="true"></span>
          <span id="backend-text">ISO: checking...</span>
        </span>
        <span class="util-sep" aria-hidden="true"></span>
        <button type="button" class="lang-switch" id="lang-toggle" title="Switch EN / DE">
          <span id="lang-en" class="lang-active">EN</span>
          <span>/</span>
          <span id="lang-de">DE</span>
        </button>
      </div>
    </header>

    <section class="telemetry-deck" aria-label="Format and Pipeline Telemetry">
      <div class="telemetry-top">
        <div class="chevron-tabs" id="format-seg" role="group" aria-label="Output Format">
          <span class="chev-wrap is-active">
            <button type="button" class="chev-btn active" data-fmt="iso">
              <span>DVD-ISO</span>
              <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
            </button>
          </span>
          <span class="chev-wrap">
            <button type="button" class="chev-btn" data-fmt="sd">
              <span>SD 0x96</span>
              <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
            </button>
          </span>
          <span class="chev-wrap">
            <button type="button" class="chev-btn" data-fmt="both">
              <span data-i18n="fmt_both">Both</span>
              <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
            </button>
          </span>
          <button type="button" class="help-tip" data-tip="tip_format" aria-label="Help: Output Format" style="margin-left:8px;">?</button>
        </div>

        <div class="chapters" id="chapter-rail" aria-label="Pipeline Stages">
          <div class="chapter active" data-step="0">
            <span class="chapter-num">00</span>
            <span class="chapter-lbl" data-i18n="ch_0">Source</span>
          </div>
          <div class="chapter" data-step="1">
            <span class="chapter-num">01</span>
            <span class="chapter-lbl" data-i18n="ch_1">OSM</span>
          </div>
          <div class="chapter" data-step="2">
            <span class="chapter-num">02</span>
            <span class="chapter-lbl" data-i18n="ch_2">Parcels</span>
          </div>
          <div class="chapter" data-step="3">
            <span class="chapter-num">03</span>
            <span class="chapter-lbl" data-i18n="ch_3">KIWI</span>
          </div>
          <div class="chapter" data-step="4">
            <span class="chapter-num">04</span>
            <span class="chapter-lbl" data-i18n="ch_4">Image</span>
          </div>
        </div>

        <div class="telemetry-readout" id="telemetry-readout" aria-live="polite">
          <span id="elapsed-text">00.00 s</span><span class="sep-dot">&middot;</span><span id="pct-text">0%</span>
        </div>
      </div>

      <div class="scrubber-wrap" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="progress-bar">
        <div class="scrubber-track">
          <div class="scrubber-fill" id="progress-fill"><span class="scrubber-pip"></span></div>
        </div>
      </div>
    </section>

    <main class="deck-body">
      <section class="col-left" aria-label="Build Configuration">
        <div class="geo-zone" role="group" aria-labelledby="prof-title" id="profiles-zone">
          <div class="source-top">
            <span class="label-left">
              <span class="group-label" id="prof-title" style="margin:0;">Saved Profiles &amp; 1-Click SD Refresh</span>
            </span>
            <span class="job-note" id="profile-note" aria-live="polite"></span>
          </div>
          <div class="path-row">
            <select id="profile-select" aria-label="Saved profile" style="flex:1;"><option value="">— Saved profiles —</option></select>
            <button type="button" class="btn-browse" id="profile-load">Load</button>
            <button type="button" class="btn-browse" id="profile-save">Save…</button>
            <button type="button" class="btn-browse" id="profile-del">Delete</button>
            <button type="button" class="btn-browse" id="profile-refresh-sd" title="Rebuild saved profile &amp; update SD Partition 2">1-Click SD Refresh</button>
          </div>
        </div>

        <div class="geo-zone" role="group" aria-labelledby="geo-title">
          <div class="source-top">
            <span class="label-left">
              <span class="group-label" id="geo-title" style="margin:0;" data-i18n="geo_title">Geofabrik Region Downloader</span>
              <button type="button" class="help-tip" data-tip="tip_geo" aria-label="Help: Geofabrik Region Downloader">?</button>
            </span>
            <span class="job-note" id="geo-source" aria-live="polite"></span>
          </div>
          <input type="text" id="geo-search" data-i18n-ph="geo_search" data-i18n-aria="geo_search" placeholder="Search region, e.g. Bayern" aria-label="Search region, e.g. Bayern" autocomplete="off">
          <select id="geo-region" size="6" data-i18n-aria="geo_list" aria-label="Regions"></select>
          <div class="path-row">
            <input type="text" id="geo-dir" class="mono" data-i18n-aria="geo_dir" aria-label="Download folder">
            <button type="button" class="btn-browse" id="geo-download" disabled data-i18n="geo_download">Download</button>
            <button type="button" class="btn-cancel hidden" id="geo-cancel" data-i18n="btn_cancel">Cancel</button>
          </div>
          <div class="job-line hidden" id="geo-progress">
            <div class="scrubber-wrap" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="geo-bar" aria-labelledby="geo-title">
              <div class="scrubber-track"><div class="scrubber-fill" id="geo-fill"><span class="scrubber-pip"></span></div></div>
            </div>
          </div>
          <div class="job-note" id="geo-note" aria-live="polite"></div>
        </div>

        <div class="source-zone" id="dropzone">
          <input type="file" id="file-input" accept=".pbf,.gpkg" class="hidden">
          <div class="source-top">
            <span class="label-left">
              <span class="group-label" style="margin:0;" data-i18n="source_bar">Source Bar</span>
              <button type="button" class="help-tip" data-tip="tip_source" aria-label="Help: Source">?</button>
            </span>
            <button type="button" class="upload-trigger" id="upload-btn">
              <svg width="11" height="11" viewBox="0 0 12 12" fill="none" stroke="currentColor" stroke-width="1.6" aria-hidden="true">
                <path d="M6 9V2M3 4.5L6 1.5L9 4.5M2 10.5H10"/>
              </svg>
              <span data-i18n="upload_action">Upload .pbf / .gpkg</span>
            </button>
          </div>
          <div class="fixture-strip hidden" id="fixtures-list"></div>
          <div class="path-row">
            <input type="text" id="input-path" class="mono" placeholder="/path/to/region.osm.pbf or C:\maps\region.gpkg" aria-label="Local File Path">
            <button type="button" class="btn-browse" id="browse-btn" data-i18n="browse">Browse…</button>
            <button type="button" class="btn-browse" id="add-extra-input" title="Add another .osm.pbf/.gpkg for multi-country cross-border builds">+ Multi</button>
          </div>
          <div class="fixture-strip hidden" id="extra-inputs-list" aria-label="Extra input extracts"></div>
          <div class="upload-note" id="upload-status" data-i18n="drop_hint">Browse… reads the file where it is. Dropped or uploaded files are copied first.</div>
          <button type="button" class="upload-trigger hidden" id="upload-anyway" data-i18n="upload_anyway">Copy it anyway</button>
        </div>

        <div class="form-grid">
          <div>
            <div class="field-head">
              <label class="group-label" for="disc-title" data-i18n="disc_title">Disc Title</label>
              <button type="button" class="help-tip" data-tip="tip_disc_title" aria-label="Help: Disc Title">?</button>
            </div>
            <input type="text" id="disc-title" value="OSM2RNSE" maxlength="64">
          </div>
          <div>
            <div class="field-head">
              <label class="group-label" for="country" data-i18n="country_label">Country</label>
              <button type="button" class="help-tip" data-tip="tip_country" aria-label="Help: Country">?</button>
            </div>
            <select id="country">
              <option value="auto">Auto</option>
              <option value="DE">Germany (DE)</option>
              <option value="AT">Austria (AT)</option>
              <option value="CH">Switzerland (CH)</option>
              <option value="LI">Liechtenstein (LI)</option>
              <option value="FR">France (FR)</option>
              <option value="NL">Netherlands (NL)</option>
              <option value="BE">Belgium (BE)</option>
              <option value="LU">Luxembourg (LU)</option>
              <option value="IT">Italy (IT)</option>
              <option value="ES">Spain (ES)</option>
              <option value="PT">Portugal (PT)</option>
              <option value="DK">Denmark (DK)</option>
              <option value="SE">Sweden (SE)</option>
              <option value="NO">Norway (NO)</option>
              <option value="FI">Finland (FI)</option>
              <option value="GB">United Kingdom (GB)</option>
              <option value="IE">Ireland (IE)</option>
              <option value="PL">Poland (PL)</option>
              <option value="CZ">Czech Republic (CZ)</option>
              <option value="SK">Slovakia (SK)</option>
              <option value="HU">Hungary (HU)</option>
              <option value="SI">Slovenia (SI)</option>
              <option value="HR">Croatia (HR)</option>
              <option value="GR">Greece (GR)</option>
            </select>
          </div>

          <div>
            <div class="label-row">
              <span class="label-left">
                <label class="group-label" for="bbox-input" data-i18n="bbox_label">Crop Area</label>
                <button type="button" class="help-tip" data-tip="tip_bbox" aria-label="Help: Crop Area">?</button>
              </span>
              <span class="preset-cluster">
                <span class="inline-presets" id="bbox-presets"></span>
                <button type="button" class="mini-chip" id="bbox-map-btn" aria-haspopup="dialog" data-i18n="map_chip">Map</button>
              </span>
            </div>
            <input type="text" id="bbox-input" class="mono" placeholder="Full file (no crop)">
          </div>
          <div>
            <div class="field-head">
              <label class="group-label" for="iso-backend" data-i18n="iso_backend_label">ISO Backend</label>
              <button type="button" class="help-tip" data-tip="tip_iso_backend" aria-label="Help: ISO Backend">?</button>
            </div>
            <select id="iso-backend">
              <option value="auto">auto (xorriso / pure)</option>
              <option value="pure">pure Python (zero-dep)</option>
              <option value="xorriso">xorriso</option>
            </select>
          </div>

          <div>
            <div class="field-head">
              <label class="group-label" for="output-dir" data-i18n="output_dir_label">Output Directory</label>
              <button type="button" class="help-tip" data-tip="tip_output_dir" aria-label="Help: Output Directory">?</button>
            </div>
            <input type="text" id="output-dir" class="mono">
          </div>
          <div>
            <div class="field-head">
              <label class="group-label" for="output-name" data-i18n="output_name_label">Filename Base</label>
              <button type="button" class="help-tip" data-tip="tip_output_name" aria-label="Help: Filename Base">?</button>
            </div>
            <input type="text" id="output-name" class="mono" placeholder="auto from input">
          </div>

          <div id="sd-fat-wrap" class="hidden">
            <div class="field-head">
              <label class="group-label" for="sd-fat-mb" data-i18n="sd_fat_label">SD Card Size</label>
              <button type="button" class="help-tip" data-tip="tip_sd_fat" aria-label="Help: SD Card Size">?</button>
            </div>
            <select id="sd-preset">
              <option value="compact" data-i18n="sd_compact">Compact 16 MB (FAT16)</option>
              <option value="4" data-i18n="sd_4">4 GB SD (FAT32)</option>
              <option value="8" data-i18n="sd_8">8 GB SD (FAT32)</option>
              <option value="16" data-i18n="sd_16">16 GB SD (FAT32)</option>
              <option value="32" data-i18n="sd_32">32 GB SD (FAT32)</option>
              <option value="custom" data-i18n="sd_custom">Custom size (MiB)</option>
            </select>
            <input type="number" id="sd-fat-mb" class="hidden" min="16" max="30000" value="1024" aria-label="Music partition size in MiB">
            <div class="toggle-row" style="margin-top:8px;">
              <label class="dot-toggle">
                <input type="checkbox" id="opt-sd-fit-data">
                <span class="dot-toggle-label" data-i18n="tog_sd_fit_data">Auto-size Partition 2 to nav data</span>
                <span class="dot-toggle-sub" data-i18n="tog_sd_fit_sub">(no 883 MiB DVD pad)</span>
              </label>
              <button type="button" class="help-tip" data-tip="tip_sd_fit_data" aria-label="Help: Auto-size Partition 2">?</button>
            </div>
          </div>
        </div>

        <div class="toggles-block">
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-routing" checked>
              <span class="dot-toggle-label" data-i18n="tog_routing">Routing Graph</span>
              <span class="dot-toggle-sub">(REGION.KWI)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_routing" aria-label="Help: Routing Graph">?</button>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-search" checked>
              <span class="dot-toggle-label" data-i18n="tog_search">Address Search</span>
              <span class="dot-toggle-sub">(IDX + House Numbers)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_search" aria-label="Help: Address Search">?</button>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-pois" checked aria-controls="cpoi-wrap">
              <span class="dot-toggle-label" data-i18n="tog_pois">POIs &amp; Road Shields</span>
              <span class="dot-toggle-sub">(VERPARA + POIDT)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_pois" aria-label="Help: POIs and Road Shields">?</button>
          </div>
          <div id="cpoi-wrap" class="cpoi-wrap">
            <div class="field-head">
              <label class="group-label" for="cpoi-path" data-i18n="cpoi_label">Custom POIs (optional)</label>
              <button type="button" class="help-tip" data-tip="tip_cpoi" aria-label="Help: Custom POIs">?</button>
            </div>
            <div class="path-row">
              <input type="text" id="cpoi-path" class="mono" data-i18n-ph="cpoi_path_ph" placeholder="CSV, GPX, or GeoJSON file">
              <button type="button" class="btn-browse" id="cpoi-browse" data-i18n="browse">Browse…</button>
              <button type="button" class="btn-browse" id="cpoi-upload-btn" data-i18n="cpoi_upload">Upload</button>
              <input type="file" id="cpoi-file-input" accept=".csv,.gpx,.geojson,.json" hidden>
            </div>
            <div class="cpoi-grid">
              <div>
                <label class="group-label" for="cpoi-name" data-i18n="cpoi_name_label">Category Name</label>
                <input type="text" id="cpoi-name" data-i18n-ph="cpoi_name_ph" placeholder="e.g. Favorites, EV Chargers">
              </div>
              <div>
                <label class="group-label" for="cpoi-icon" data-i18n="cpoi_icon_label">Map Icon</label>
                <div class="path-row">
                  <select id="cpoi-icon"></select>
                  <button type="button" class="btn-browse" id="cpoi-icon-upload-btn" data-i18n="cpoi_icon_png">PNG/BMP</button>
                  <input type="file" id="cpoi-icon-input" accept=".png,.bmp" hidden>
                </div>
              </div>
            </div>
            <div class="cpoi-preview-row">
              <div class="cpoi-badge-box"><img id="cpoi-preview" alt="Icon preview" width="34" height="36"></div>
              <div class="cpoi-meta" id="cpoi-status" data-i18n="cpoi_hint">Pick a CSV, GPX or GeoJSON file to preview its badge and POI count.</div>
              <button type="button" class="btn-browse" id="cpoi-add" data-i18n="cpoi_add">+ Add Set</button>
            </div>
            <ul class="cpoi-list" id="cpoi-list" aria-label="Added custom POI sets"></ul>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-sds" checked>
              <span class="dot-toggle-label" data-i18n="tog_sds">SDS Speech Spelling</span>
              <span class="dot-toggle-sub">(/SDS/SML/)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_sds" aria-label="Help: SDS Speech Spelling">?</button>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-tmc" checked aria-controls="tmc-lcl-wrap">
              <span class="dot-toggle-label" data-i18n="tog_tmc">TMC Traffic Database</span>
              <span class="dot-toggle-sub">(RDS-TMC Info)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_tmc" aria-label="Help: TMC Traffic Database">?</button>
          </div>
          <div id="tmc-lcl-wrap" style="margin:2px 0 8px 26px;">
            <div class="field-head">
              <label class="group-label" for="tmc-lcl-path" data-i18n="tmc_lcl_label">TMC Location List (optional)</label>
              <button type="button" class="help-tip" data-tip="tip_tmc_lcl" aria-label="Help: TMC Location List">?</button>
            </div>
            <div class="path-row">
              <input type="text" id="tmc-lcl-path" class="mono" data-i18n-ph="tmc_lcl_ph" placeholder="Optional LCL folder, ZIP, or CSV">
              <button type="button" class="btn-browse" id="tmc-lcl-browse" data-i18n="browse">Browse…</button>
            </div>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-compress">
              <span class="dot-toggle-label" data-i18n="tog_compress">05.CMP EXPBPE Compression</span>
              <span class="dot-toggle-sub">(~50% smaller)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_compress" aria-label="Help: Compression">?</button>
          </div>
          <div class="toggle-row">
            <label class="dot-toggle">
              <input type="checkbox" id="opt-voice" aria-controls="voice-studio">
              <span class="dot-toggle-label" data-i18n="tog_voice">Voice Guidance</span>
              <span class="dot-toggle-sub">(VOICEDAT.KWI)</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_voice" aria-label="Help: Voice Guidance">?</button>
          </div>
        </div>

        <div class="voice-studio hidden" id="voice-studio">
          <div class="voice-head">
            <span class="label-left">
              <h2 class="voice-title">VOICE STUDIO</h2>
              <button type="button" class="help-tip" data-tip="tip_voice_engine" aria-label="Help: Voice Engine">?</button>
            </span>
            <span class="voice-badge" id="voice-badge" aria-live="polite">CHECKING</span>
          </div>
          <div class="chevron-tabs" id="voice-tabs" role="group" aria-label="Voice Engine">
            <span class="chev-wrap is-active">
              <button type="button" class="chev-btn active" data-engine="piper" aria-pressed="true">
                <span>Piper CPU</span>
                <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
              </button>
            </span>
            <span class="chev-wrap">
              <button type="button" class="chev-btn" data-engine="qwen3" aria-pressed="false">
                <span>Qwen3 GPU</span>
                <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
              </button>
            </span>
            <span class="chev-wrap">
              <button type="button" class="chev-btn" data-engine="wav-dir" aria-pressed="false">
                <span data-i18n="v_tab_wav">Custom WAV</span>
                <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
              </button>
            </span>
            <span class="chev-wrap">
              <button type="button" class="chev-btn" data-engine="prebuilt" aria-pressed="false">
                <span data-i18n="v_tab_pack">Cached Pack</span>
                <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
              </button>
            </span>
          </div>
          <div class="voice-grid">
            <div data-for="piper qwen3 wav-dir">
              <div class="field-head">
                <label class="group-label" for="voice-lang" data-i18n="v_lang">Language</label>
              </div>
              <select id="voice-lang"><option value="de">Deutsch</option><option value="en">English</option></select>
            </div>
            <div data-for="piper qwen3">
              <div class="field-head">
                <label class="group-label" for="voice-model" data-i18n="v_model">Voice / Model</label>
              </div>
              <select id="voice-model"></select>
            </div>
            <div data-for="piper qwen3">
              <div class="field-head">
                <label class="group-label" for="voice-preset" data-i18n="v_scope">Phrase Scope</label>
                <button type="button" class="help-tip" data-tip="tip_v_scope" aria-label="Help: Phrase Scope">?</button>
              </div>
              <select id="voice-preset">
                <option value="core" id="voice-core">Core</option>
                <option value="full" id="voice-full">Full</option>
              </select>
            </div>
            <div data-for="piper">
              <div class="field-head">
                <label class="group-label" for="voice-speed"><span data-i18n="v_speed">Speed</span> <span id="voice-speed-val">1.00x</span></label>
              </div>
              <input type="range" id="voice-speed" min="0.8" max="1.25" step="0.05" value="1">
            </div>
            <div class="field-span" data-for="qwen3" id="voice-prompt-wrap">
              <div class="field-head">
                <label class="group-label" for="voice-prompt" data-i18n="v_prompt">Voice Design Prompt</label>
                <button type="button" class="help-tip" data-tip="tip_v_prompt" aria-label="Help: Voice Design Prompt">?</button>
              </div>
              <input type="text" id="voice-prompt" maxlength="500" placeholder="Calm, warm, clear navigation voice">
            </div>
            <div class="field-span" data-for="qwen3" id="voice-clone-wrap">
              <div class="field-head">
                <label class="group-label" for="voice-clone" data-i18n="v_clone">Reference WAV (3-10 s)</label>
                <button type="button" class="help-tip" data-tip="tip_v_clone" aria-label="Help: Reference WAV">?</button>
              </div>
              <input type="file" id="voice-clone" accept=".wav">
            </div>
            <div class="field-span" data-for="wav-dir">
              <div class="field-head">
                <label class="group-label" for="voice-wav-dir" data-i18n="v_wavdir">WAV Folder (140001.wav, ...)</label>
                <button type="button" class="help-tip" data-tip="tip_v_wavdir" aria-label="Help: WAV Folder">?</button>
              </div>
              <input type="text" id="voice-wav-dir" class="mono">
            </div>
            <div class="field-span" data-for="prebuilt">
              <div class="field-head">
                <label class="group-label" for="voice-pack" data-i18n="v_pack">Cached Voice Pack</label>
                <button type="button" class="help-tip" data-tip="tip_v_pack" aria-label="Help: Cached Voice Pack">?</button>
              </div>
              <select id="voice-pack"></select>
            </div>
          </div>
          <div class="voice-row">
            <button type="button" class="btn-cancel" id="voice-preview" data-i18n="v_preview">Preview Voice</button>
            <button type="button" class="btn-cancel hidden" id="voice-setup" data-i18n="v_install">Install Prerequisites</button>
            <label class="dot-toggle">
              <input type="checkbox" id="voice-simulate" checked>
              <span class="dot-toggle-label" data-i18n="v_sim">Simulate RNS-E 18.9 kHz ADPCM</span>
            </label>
            <button type="button" class="help-tip" data-tip="tip_v_sim" aria-label="Help: ADPCM Simulation">?</button>
          </div>
          <audio controls id="voice-audio" class="hidden"></audio>
          <div class="voice-note" id="voice-note" aria-live="polite"></div>
        </div>

        <div class="cta-row">
          <span class="cta-chevron-shell">
            <span class="cta-chevron-bevel">
              <button type="button" class="btn-chevron-primary" id="start-btn">
                <span data-i18n="btn_start">Start Conversion</span>
                <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
              </button>
            </span>
          </span>
          <button type="button" class="btn-cancel" id="cancel-btn" disabled data-i18n="btn_cancel">Cancel</button>
        </div>

        <details class="sd-panel" id="sd-panel">
          <summary data-i18n="sdu_title">Update Existing SD Card (Keep MP3s)</summary>
          <div>
            <div class="field-head">
              <label class="group-label" for="sdu-device" data-i18n="sdu_target">SD Card</label>
              <button type="button" class="help-tip" data-tip="tip_sdu" aria-label="Help: Update Existing SD Card">?</button>
            </div>
            <div class="path-row">
              <select id="sdu-device"></select>
              <button type="button" class="btn-cancel" id="sdu-refresh" data-i18n="sdu_refresh">Refresh</button>
            </div>
            <div class="path-row hidden" id="sdu-img-row" style="margin-top:6px;">
              <input type="text" id="sdu-img" class="mono" placeholder="card.img" data-i18n-aria="sdu_img" aria-label="Path of the .img file">
              <button type="button" class="btn-browse" id="sdu-img-browse" data-i18n="browse">Browse…</button>
            </div>
          </div>
          <div>
            <div class="field-head">
              <label class="group-label" for="sdu-iso" data-i18n="sdu_iso">New Map (.iso)</label>
            </div>
            <div class="path-row">
              <input type="text" id="sdu-iso" class="mono" placeholder="map.iso">
              <button type="button" class="btn-browse" id="sdu-iso-browse" data-i18n="browse">Browse…</button>
            </div>
          </div>
          <div>
            <button type="button" class="btn-cancel" id="sdu-check" style="height:33px;" data-i18n="sdu_check">Check Card (writes nothing)</button>
          </div>
          <div class="hidden" id="sdu-plan-wrap">
            <dl class="sd-plan" id="sdu-plan" aria-live="polite"></dl>
            <label class="dot-toggle" style="margin:11px 0;">
              <input type="checkbox" id="sdu-confirm">
              <span class="dot-toggle-label" data-i18n="sdu_confirm">Replace the map in partition 2 of this card</span>
            </label>
            <div>
              <button type="button" class="btn-browse" id="sdu-write" style="height:33px;" disabled data-i18n="sdu_write">Update SD Card</button>
            </div>
          </div>
          <div class="job-line hidden" id="sdu-progress">
            <div class="scrubber-wrap" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="sdu-bar" data-i18n-aria="sdu_write" aria-label="Update SD Card">
              <div class="scrubber-track"><div class="scrubber-fill" id="sdu-fill"><span class="scrubber-pip"></span></div></div>
            </div>
          </div>
          <div class="job-note" id="sdu-note" aria-live="polite"></div>
          <div class="error-box" id="sdu-error" role="alert"></div>
        </details>
      </section>

      <section class="col-right" aria-label="Build Summary and Live Log">
        <article class="summary-plate" id="result-panel">
          <div class="summary-head">
            <h2 class="summary-title" data-i18n="result_title">Build Summary</h2>
            <span class="summary-state" id="status-badge">READY</span>
          </div>
          <ul class="summary-rows" id="stats-grid">
            <li><span class="sr-k" data-i18n="row_target">Target</span><span class="sr-v" id="ready-format">DVD-ISO (.iso)</span></li>
            <li><span class="sr-k" data-i18n="row_source">Source</span><span class="sr-v" id="ready-source">—</span></li>
            <li><span class="sr-k" data-i18n="row_modules">Modules</span><span class="sr-v" id="ready-modules">Routing · Address Search</span></li>
            <li><span class="sr-k" data-i18n="row_compress">Compression</span><span class="sr-v" id="ready-compress">Off (uncompressed)</span></li>
            <li><span class="sr-k" data-i18n="row_backend">ISO Engine</span><span class="sr-v" id="ready-backend">auto</span></li>
          </ul>
          <div class="summary-actions" id="downloads-list">
            <span class="summary-hint" id="result-empty" data-i18n="result_empty">Select an OSM source and start conversion to generate media.</span>
          </div>
        </article>

        <div class="log-panel">
          <div class="log-head">
            <span class="log-title" data-i18n="exec_title">BUILD LOG</span>
            <span class="log-stage" id="stage-text" data-i18n="stage_ready">Ready</span>
          </div>
          <div class="console" id="console-log">Waiting for conversion job...</div>
          <div class="error-box" id="error-box" role="alert"></div>
        </div>
      </section>
    </main>

    <footer class="footer-bar">
      <div class="footer-items">
        <span>osm2rnse Engine</span>
        <span class="footer-sep">|</span>
        <span>RNS-E 193 &middot; KIWI JIS D 0810 &middot; 0x96</span>
        <span class="footer-sep">|</span>
        <span id="footer-status" class="footer-status">Status: Ready</span>
      </div>
      <span id="footer-host">127.0.0.1 &middot; Offline Local Cockpit</span>
    </footer>
  </div>
</div>

<dialog class="bbox-dialog" id="bbox-dialog" aria-labelledby="map-title">
  <div class="map-bar map-head">
    <h2 class="map-title" id="map-title" data-i18n="map_title">Select Map Area</h2>
    <label class="dot-toggle">
      <input type="checkbox" id="map-online">
      <span class="dot-toggle-label" data-i18n="map_online">OSM Tiles (Online)</span>
      <span class="dot-toggle-sub">(openstreetmap.org)</span>
    </label>
    <button type="button" class="btn-cancel" id="map-close" data-i18n="map_close">Close</button>
  </div>
  <div class="map-bar">
    <div class="map-tools" id="map-jumps" role="group" aria-label="Quick areas">
      <button type="button" class="fx-chip" data-jump="7.78,49.80,7.95,49.89">Bad Kreuznach</button>
      <button type="button" class="fx-chip" data-jump="9.47,47.04,9.64,47.27">Liechtenstein</button>
      <button type="button" class="fx-chip" data-jump="6.11,48.97,8.51,50.94" data-i18n="jump_rlp">Rhineland-Palatinate</button>
      <button type="button" class="fx-chip" data-jump="8.98,47.27,13.84,50.56" data-i18n="jump_by">Bavaria</button>
      <button type="button" class="fx-chip" data-jump="5.87,45.82,17.16,55.06">DACH</button>
      <button type="button" class="fx-chip" data-jump="" data-i18n="jump_full">Full File</button>
    </div>
    <div class="map-tools">
      <button type="button" class="fx-chip" id="map-pan" aria-pressed="false" data-i18n="map_pan">Pan mode</button>
      <button type="button" class="fx-chip" id="map-zoom-out" aria-label="Zoom out">&minus;</button>
      <button type="button" class="fx-chip" id="map-zoom-in" aria-label="Zoom in">+</button>
    </div>
  </div>
  <canvas id="bbox-canvas" tabindex="0" role="application" aria-label="Map" aria-describedby="map-hint"></canvas>
  <div class="map-bar map-foot">
    <div>
      <div class="map-readout" id="map-readout" aria-live="polite"></div>
      <div class="map-hint" id="map-hint" data-i18n="map_hint">Drag to select. Shift-drag or right-drag pans, wheel zooms. Keys: arrows, +/−, Enter selects the view. Borders are schematic.</div>
    </div>
    <span class="cta-chevron-shell">
      <span class="cta-chevron-bevel">
        <button type="button" class="btn-chevron-primary" id="map-apply">
          <span data-i18n="map_apply">Apply BBox</span>
          <svg class="chev-icon" viewBox="0 0 8 8" fill="currentColor" aria-hidden="true"><polygon points="1,1 7,4 1,7"/></svg>
        </button>
      </span>
    </span>
  </div>
</dialog>

<div class="help-popover" id="help-popover" role="tooltip" hidden></div>

<script>
const I18N = {
  en: {
    tog_voice: "Voice Guidance",
    v_tab_wav: "Custom WAV",
    v_tab_pack: "Cached Pack",
    v_lang: "Language",
    v_model: "Voice / Model",
    v_scope: "Phrase Scope",
    v_speed: "Speed",
    v_prompt: "Voice Design Prompt",
    v_clone: "Reference WAV (3-10 s)",
    v_wavdir: "WAV Folder (140001.wav, ...)",
    v_pack: "Cached Voice Pack",
    v_preview: "Preview Voice",
    v_install: "Install Prerequisites",
    v_sim: "Simulate RNS-E 18.9 kHz ADPCM",
    v_ready: "READY",
    v_missing: "NOT INSTALLED",
    v_checking: "CHECKING",
    v_core: "Core",
    v_full: "Full",
    v_no_pack: "No cached packs yet",
    v_busy: "Synthesising the sample. The first run downloads the model.",
    v_first: "Models are downloaded on first use.",
    v_license: "Voice license: ",
    fmt_both: "Both",
    ch_0: "Source",
    ch_1: "OSM",
    ch_2: "Parcels",
    ch_3: "KIWI",
    ch_4: "Image",
    source_bar: "Source Bar",
    upload_action: "Upload .pbf / .gpkg",
    drop_hint: "Browse… reads the file where it is. Dropped or uploaded files are copied first.",
    browse: "Browse…",
    browse_wait: "Choose the file in the dialog window.",
    upload_anyway: "Copy it anyway",
    upload_done: "The uploaded copy has been deleted. Choose the file again for another build.",
    big_file: "{name} is {size}. Use Browse… or paste its path, then nothing is copied.",
    geo_title: "Geofabrik Region Downloader",
    geo_search: "Search region, e.g. Bayern",
    geo_list: "Regions",
    geo_dir: "Download folder",
    geo_download: "Download",
    geo_live: "{n} regions",
    geo_offline: "Offline: built-in list",
    geo_none: "No region matches.",
    geo_dach: "DACH",
    geo_states: "German states",
    geo_europe: "Europe",
    geo_other: "More regions",
    geo_starting: "Connecting to Geofabrik...",
    geo_done: "{name} is selected as the source ({size}).",
    geo_reused: "{name} was already up to date and is selected as the source ({size}).",
    geo_unverified: "Geofabrik has no checksum for this file, so it was not verified.",
    geo_cancelled: "Cancelled. Download again to continue where it stopped.",
    sdu_title: "Update Existing SD Card (Keep MP3s)",
    sdu_target: "SD Card",
    sdu_refresh: "Refresh",
    sdu_img: "Path of the .img file",
    sdu_img_option: "Image file (.img)",
    sdu_searching: "Looking for cards...",
    sdu_layout_yes: "RNS-E card",
    sdu_layout_no: "not an RNS-E card",
    sdu_layout_unknown: "needs administrator rights",
    sdu_iso: "New Map (.iso)",
    sdu_need_iso: "Select the .iso with the new map.",
    sdu_check: "Check Card (writes nothing)",
    sdu_confirm: "Replace the map in partition 2 of this card",
    sdu_write: "Update SD Card",
    sdu_p1: "Partition 1",
    sdu_p1_text: "FAT{bits}, {size}. UNTOUCHED: your MP3s stay safe.",
    sdu_p2: "Partition 2",
    sdu_p2_text: "Map 0x96, now {old}, new {next} (up to {max} possible).",
    sdu_mounted: "Mounted",
    sdu_mounted_text: "{paths}. Unmount the card before the update, but leave it in.",
    sdu_done: "Map updated and verified. Eject the card before you remove it.",
    tip_geo: "Downloads a ready-made OpenStreetMap extract from download.geofabrik.de, checks its MD5 and selects it as the source. An interrupted download continues, and a file that is still current is not loaded again. Start with a German state or a small country: big files take long to build.",
    tip_sdu: "Writes only the hidden map partition (type 0x96) of a card that already works in the RNS-E. The music partition is never written, moved or resized. Only removable cards and sticks are listed, never disks of this computer. Writing to a card needs administrator rights on most systems.",
    disc_title: "Disc Title",
    country_label: "Country",
    bbox_label: "Crop Area",
    bbox_placeholder: "Full file (no crop)",
    iso_backend_label: "ISO Backend",
    output_dir_label: "Output Directory",
    output_name_label: "Filename Base",
    output_name_placeholder: "auto from input",
    sd_fat_label: "SD Card Size",
    sd_compact: "Compact 16 MB (FAT16)",
    sd_4: "4 GB SD (FAT32)",
    sd_8: "8 GB SD (FAT32)",
    sd_16: "16 GB SD (FAT32)",
    sd_32: "32 GB SD (FAT32)",
    sd_custom: "Custom size (MiB)",
    sd_mib_aria: "Music partition size in MiB",
    tog_routing: "Routing Graph",
    tog_search: "Address Search",
    tog_pois: "POIs & Road Shields",
    tog_sds: "SDS Speech Spelling",
    tog_tmc: "TMC Traffic Database",
    tmc_lcl_label: "TMC Location List (optional)",
    tmc_lcl_ph: "Browse ZIP/CSV/DAT or paste LCL folder path",
    cpoi_label: "Custom POIs (optional)",
    cpoi_path_ph: "CSV, GPX, or GeoJSON file",
    cpoi_upload: "Upload",
    cpoi_name_label: "Category Name",
    cpoi_name_ph: "e.g. Favorites, EV Chargers",
    cpoi_icon_label: "Map Icon",
    cpoi_icon_png: "PNG/BMP",
    cpoi_hint: "Pick a CSV, GPX or GeoJSON file to preview its badge and POI count.",
    cpoi_add: "+ Add Set",
    tog_compress: "05.CMP EXPBPE Compression",
    btn_start: "Start Conversion",
    btn_cancel: "Cancel",
    result_title: "Build Summary",
    row_target: "Target",
    row_source: "Source",
    row_modules: "Modules",
    row_compress: "Compression",
    row_backend: "ISO Engine",
    result_empty: "Select an OSM source and start conversion to generate media.",
    exec_title: "BUILD LOG",
    stage_ready: "Ready",
    map_chip: "Map",
    map_title: "Select Map Area",
    map_online: "OSM Tiles (Online)",
    map_close: "Close",
    jump_rlp: "Rhineland-Palatinate",
    jump_by: "Bavaria",
    jump_full: "Full File",
    map_pan: "Pan mode",
    map_hint: "Drag to select. Shift-drag or right-drag pans, wheel zooms. Keys: arrows, +/\u2212, Enter selects the view. Borders are schematic.",
    map_apply: "Apply Crop Area",
    map_full: "No selection: full file (no crop)",
    map_zoom_in: "Zoom in",
    map_zoom_out: "Zoom out",
    tip_format: "DVD-ISO: standard RNS-E map disc image (burn to DVD, load into NavPOInt, or test in the emulator). SD 0x96: ready-to-flash SD image (FAT16/FAT32 + hidden 0x96 map partition) for pcbbc custom firmware in SD Slot 2. Both: writes both files.",
    tip_source: "Select an OpenStreetMap extract (.osm.pbf, e.g. from Geofabrik) or GeoPackage (.gpkg). Use Browse… or paste the path so large files are read directly in-place without copying.",
    tip_disc_title: "Volume name shown in the RNS-E media info and ISO header (up to 64 characters).",
    tip_country: "Countries indexed for RNS-E address search. Auto detects all countries touched by the extract. Tip: border extracts (like Rhineland-Palatinate) include small BE/FR/LU villages, so pick DE explicitly if you only want Germany.",
    tip_bbox: "Optional bounding box (min_lon,min_lat,max_lon,max_lat) to cut out a smaller rectangle from a huge file like germany-latest.osm.pbf. Leave this field empty (or click ALL) to convert 100% of the file without cropping.",
    tip_iso_backend: "Tool used to write the ISO 9660 disc image. auto uses xorriso when installed and otherwise falls back to the built-in zero-dependency Python writer (identical RNS-E result).",
    tip_output_dir: "Folder where finished .iso/.img files and temporary staging data are saved (keeps C:\\Temp clean on Windows).",
    tip_output_name: "Output filename without extension (e.g. rlp_map -> rlp_map.iso). Leave empty to derive automatically from the input file.",
    tip_sd_fat: "Partition 1 holds your MP3 music, the RNS-E map sits behind it in Partition 2 (type 0x96). Pick your card size to fill the whole card (FAT32, SDHC up to 32 GB). Compact keeps the file small. Custom: 16..30000 MiB, FAT32 from 512 MiB. A card-sized image is as large as the card, so flashing takes a while.",
    tog_sd_fit_data: "Auto-size Partition 2 to nav data",
    tog_sd_fit_sub: "(no 883 MiB DVD pad)",
    tip_sd_fit_data: "Sizes Partition 2 (0x96) strictly to the generated navigation files by omitting the ~883 MiB DVD PAD.BIN. Saves ~750–850 MiB for MP3s in Partition 1 on regional maps. Keep unchecked if booting the .img in the jroark/rnse emulator (its DVD check expects > 879 MiB).",
    tip_routing: "Generates the multi-level routing graph (REGION.KWI) with speed limits, one-ways, and roundabouts. Uncheck for a map-only view.",
    tip_search: "Builds city, street, and house-number search indexes (IDX) for the RNS-E destination entry menu. Requires Routing Graph.",
    tip_pois: "Adds highway/federal road shields (e.g. A61, B41) and Special Destinations (fuel, parking, hospitals, restaurants, hotels, etc.).",
    tip_sds: "Generates clean-room /SDS/SML/ city and street spelling lists so RNS-E Speech Dialogue System commands (Enter City / Enter Street) prompt letter-by-letter spelling instead of aborting. Requires Address Search.",
    tip_tmc: "Builds a clean-room RDS-TMC traffic database in ALLDATA.KWI from OSM TMC tags (and an optional Location Code List) so your car's FM RDS-TMC tuner displays traffic alerts in the RNS-E Info list and detail screen. Note: OSM tags alone cover ~2% of German TMC codes — supply an ISO 14819-3 LCL for full coverage.",
    tip_tmc_lcl: "Optional ISO 14819-3 Location Code List (use Browse… for a ZIP/CSV/DAT file, or paste an unpacked folder path) merged with OSM TMC tags. No official LCL is bundled due to redistribution restrictions.",
    tip_cpoi: "Add up to 16 custom POI sets from CSV, GPX, or GeoJSON files. Each set gets its own category under Custom / Eigene Ziele and a coloured circle, glyph, or custom PNG/BMP icon quantized into VERPARA.KWI.",
    tip_compress: "Compresses KIWI files with 05.CMP EXPBPE (~50% smaller image). Recommended for large states/countries or single-layer DVDs; adds a little build time.",
    tip_voice: "Generates open-source spoken turn-by-turn navigation prompts (VOICEDAT.KWI). Optional: without it, map, routing, and guidance arrows still work normally (silent).",
    tip_voice_engine: "Piper CPU runs fast on any CPU (~1 min). Qwen3 GPU uses CUDA/ROCm for natural neural voices or 3-second voice cloning. Custom WAV packs your own numbered .wav files. Cached Pack reuses a previously built voice pack.",
    tip_v_scope: "Core covers all common turn-by-turn maneuvers (~126 phrases, fast). Full synthesizes the complete RNS-E phrase table (~597 phrases).",
    tip_v_prompt: "Free-text description of tone, age, and delivery style for Qwen3 VoiceDesign (e.g. calm, clear studio narrator).",
    tip_v_clone: "Upload a clean 3–10 second WAV recording of any voice to clone it locally with Qwen3 Base.",
    tip_v_wavdir: "Folder containing your own WAV files named by RNS-E phrase ID (e.g. 140001.wav). They are resampled to 18.9 kHz XA ADPCM automatically.",
    tip_v_pack: "Reuse a previously synthesized VOICEDAT.KWI pack from disk instantly without re-running TTS.",
    tip_v_sim: "Plays the voice preview through the real 18.9 kHz CD-ROM XA ADPCM codec so you hear exactly how it will sound in the car."
  },
  de: {
    tog_voice: "Sprachführung",
    v_tab_wav: "Eigene WAVs",
    v_tab_pack: "Cache-Paket",
    v_lang: "Sprache",
    v_model: "Stimme / Modell",
    v_scope: "Ansagen-Umfang",
    v_speed: "Tempo",
    v_prompt: "Stimmbeschreibung (Voice Design)",
    v_clone: "Referenz-WAV (3-10 s)",
    v_wavdir: "WAV-Ordner (140001.wav, ...)",
    v_pack: "Gespeichertes Sprachpaket",
    v_preview: "Stimme anhören",
    v_install: "Voraussetzungen installieren",
    v_sim: "RNS-E-Klang (18,9 kHz ADPCM)",
    v_ready: "BEREIT",
    v_missing: "NICHT INSTALLIERT",
    v_checking: "PRÜFE",
    v_core: "Kern",
    v_full: "Vollständig",
    v_no_pack: "Noch keine Pakete",
    v_busy: "Hörprobe wird erzeugt. Beim ersten Mal wird das Modell geladen.",
    v_first: "Modelle werden beim ersten Gebrauch geladen.",
    v_license: "Stimmlizenz: ",
    fmt_both: "Beide",
    ch_0: "Quelle",
    ch_1: "OSM",
    ch_2: "Kacheln",
    ch_3: "KIWI",
    ch_4: "Image",
    source_bar: "Eingabequelle",
    upload_action: ".pbf / .gpkg hochladen",
    drop_hint: "Durchsuchen… liest die Datei direkt am Speicherort. Abgelegte oder hochgeladene Dateien werden erst kopiert.",
    browse: "Durchsuchen…",
    browse_wait: "Datei im Dialogfenster auswählen.",
    upload_anyway: "Trotzdem kopieren",
    upload_done: "Die hochgeladene Kopie wurde gelöscht. Für einen weiteren Bau die Datei neu wählen.",
    big_file: "{name} ist {size} groß. Mit Durchsuchen… oder eingefügtem Pfad wird nichts kopiert.",
    geo_title: "Geofabrik-Regionen herunterladen",
    geo_search: "Region suchen, z. B. Bayern",
    geo_list: "Regionen",
    geo_dir: "Download-Ordner",
    geo_download: "Herunterladen",
    geo_live: "{n} Regionen",
    geo_offline: "Offline: eingebaute Liste",
    geo_none: "Keine passende Region.",
    geo_dach: "DACH",
    geo_states: "Bundesländer",
    geo_europe: "Europa",
    geo_other: "Weitere Regionen",
    geo_starting: "Verbinde mit Geofabrik...",
    geo_done: "{name} ist als Quelle gewählt ({size}).",
    geo_reused: "{name} war schon aktuell und ist als Quelle gewählt ({size}).",
    geo_unverified: "Geofabrik bietet für diese Datei keine Prüfsumme an, sie ist ungeprüft.",
    geo_cancelled: "Abgebrochen. Erneutes Herunterladen macht an dieser Stelle weiter.",
    sdu_title: "Vorhandene SD-Karte aktualisieren (MP3s bleiben)",
    sdu_target: "SD-Karte",
    sdu_refresh: "Neu suchen",
    sdu_img: "Pfad der .img-Datei",
    sdu_img_option: "Image-Datei (.img)",
    sdu_searching: "Suche Karten...",
    sdu_layout_yes: "RNS-E-Karte",
    sdu_layout_no: "keine RNS-E-Karte",
    sdu_layout_unknown: "braucht Administratorrechte",
    sdu_iso: "Neue Karte (.iso)",
    sdu_need_iso: "Wähle die .iso mit der neuen Karte.",
    sdu_check: "SD-Karte prüfen (schreibt nichts)",
    sdu_confirm: "Karte in Partition 2 dieser SD-Karte ersetzen",
    sdu_write: "SD-Karte aktualisieren",
    sdu_p1: "Partition 1",
    sdu_p1_text: "FAT{bits}, {size}. UNBERÜHRT: deine MP3s bleiben erhalten.",
    sdu_p2: "Partition 2",
    sdu_p2_text: "Karte 0x96, jetzt {old}, neu {next} (bis {max} möglich).",
    sdu_mounted: "Eingehängt",
    sdu_mounted_text: "{paths}. Vor dem Aktualisieren aushängen, die Karte aber stecken lassen.",
    sdu_done: "Karte aktualisiert und geprüft. Vor dem Herausnehmen auswerfen.",
    tip_geo: "Lädt einen fertigen OpenStreetMap-Ausschnitt von download.geofabrik.de, prüft die MD5-Summe und wählt ihn als Quelle. Ein abgebrochener Download geht weiter, eine noch aktuelle Datei wird nicht neu geladen. Am besten mit einem Bundesland oder kleinen Land anfangen: Große Dateien brauchen beim Bauen lange.",
    tip_sdu: "Schreibt nur die versteckte Kartenpartition (Typ 0x96) einer SD-Karte, die im RNS-E schon läuft. Die Musikpartition wird weder verschoben noch verkleinert oder beschrieben. Zur Auswahl stehen nur Wechselmedien, nie Festplatten dieses Rechners. Zum Schreiben sind meist Administratorrechte nötig.",
    disc_title: "Disc-Titel",
    country_label: "Land",
    bbox_label: "Ausschnitt",
    bbox_placeholder: "Ganze Datei (kein Zuschnitt)",
    iso_backend_label: "ISO-Backend",
    output_dir_label: "Ausgabe-Ordner",
    output_name_label: "Dateiname",
    output_name_placeholder: "automatisch aus Eingabe",
    sd_fat_label: "SD-Kartengr\u00f6\u00dfe",
    sd_compact: "Kompakt 16 MB (FAT16)",
    sd_4: "4-GB-SD (FAT32)",
    sd_8: "8-GB-SD (FAT32)",
    sd_16: "16-GB-SD (FAT32)",
    sd_32: "32-GB-SD (FAT32)",
    sd_custom: "Eigene Gr\u00f6\u00dfe (MiB)",
    sd_mib_aria: "Gr\u00f6\u00dfe der Musikpartition in MiB",
    tog_routing: "Routing-Graph",
    tog_search: "Adresssuche",
    tog_pois: "POIs & Stra\u00dfenschilder",
    tog_sds: "SDS-Sprach-Buchstabieren",
    tog_tmc: "TMC-Verkehrsdatenbank",
    tmc_lcl_label: "TMC-Location-Code-Liste (optional)",
    tmc_lcl_ph: "ZIP/CSV/DAT wählen oder LCL-Ordnerpfad einfügen",
    cpoi_label: "Eigene Sonderziele / Custom POIs (optional)",
    cpoi_path_ph: "CSV-, GPX- oder GeoJSON-Datei",
    cpoi_upload: "Hochladen",
    cpoi_name_label: "Kategoriename",
    cpoi_name_ph: "z. B. Lieblingsorte, Ladepunkte",
    cpoi_icon_label: "Kartensymbol",
    cpoi_icon_png: "PNG/BMP",
    cpoi_hint: "CSV, GPX oder GeoJSON wählen für Symbol-Vorschau und Anzahl.",
    cpoi_add: "+ Hinzufügen",
    tog_compress: "05.CMP EXPBPE-Kompression",
    btn_start: "Konvertierung starten",
    btn_cancel: "Abbrechen",
    result_title: "Build-Zusammenfassung",
    row_target: "Zielmedium",
    row_source: "Quelle",
    row_modules: "Module",
    row_compress: "Kompression",
    row_backend: "ISO-Engine",
    result_empty: "OSM-Quelle wählen und Konvertierung starten, um Medien zu erzeugen.",
    exec_title: "BUILD-LOG",
    stage_ready: "Bereit",
    map_chip: "Karte",
    map_title: "Kartenausschnitt w\u00e4hlen",
    map_online: "OSM-Kacheln (Online)",
    map_close: "Schlie\u00dfen",
    jump_rlp: "Rheinland-Pfalz",
    jump_by: "Bayern",
    jump_full: "Gesamte Datei",
    map_pan: "Verschieben",
    map_hint: "Ziehen w\u00e4hlt aus. Umschalt- oder Rechts-Ziehen verschiebt, Mausrad zoomt. Tasten: Pfeile, +/\u2212, Enter w\u00e4hlt die Ansicht. Grenzen sind schematisch.",
    map_apply: "Ausschnitt \u00fcbernehmen",
    map_full: "Keine Auswahl: gesamte Datei (kein Zuschnitt)",
    map_zoom_in: "Vergr\u00f6\u00dfern",
    map_zoom_out: "Verkleinern",
    tip_format: "DVD-ISO: Standard-Karten-Image fürs RNS-E (zum Brennen auf DVD, für NavPOInt oder den Emulator). SD 0x96: direkt flashbares SD-Image (FAT16/FAT32 + versteckte 0x96-Kartenpartition) für pcbbc-Custom-Firmware in SD-Slot 2. Beide: erzeugt beide Dateien.",
    tip_source: "OpenStreetMap-Ausschnitt (.osm.pbf, z. B. von Geofabrik) oder GeoPackage (.gpkg) wählen. Mit Durchsuchen… oder eingefügtem Pfad wird die Datei direkt am Speicherort gelesen, ohne Kopie auf C:.",
    tip_disc_title: "Medienname für die RNS-E-Anzeige und das ISO-Volume-Label (bis 64 Zeichen).",
    tip_country: "Länder für die RNS-E-Adresssuche. Auto erkennt alle Länder im Ausschnitt automatisch. Tipp: Grenzregionen (z. B. Rheinland-Pfalz) enthalten kleine BE/FR/LU-Grenzorte — wähle direkt DE, wenn nur Deutschland erscheinen soll.",
    tip_bbox: "Optionaler Rechteck-Zuschnitt (min_lon,min_lat,max_lon,max_lat), um aus einer sehr großen Datei wie germany-latest.osm.pbf nur eine Teilregion auszuschneiden. Leer lassen (oder ALL klicken) = 100 % der Datei ohne Zuschnitt.",
    tip_iso_backend: "Engine zum Schreiben der ISO-9660-Datei. auto nutzt xorriso falls vorhanden und sonst den eingebauten Python-Writer ohne Zusatzprogramme (identisches Ergebnis).",
    tip_output_dir: "Zielordner für die fertigen .iso/.img-Dateien sowie temporäre Arbeitsdaten (lässt C:\\Temp auf Windows sauber).",
    tip_output_name: "Dateiname ohne Endung (z. B. rlp_karte -> rlp_karte.iso). Leer lassen, um automatisch den Namen der Eingabedatei zu verwenden.",
    tip_sd_fat: "Partition 1 nimmt deine MP3-Musik auf, die RNS-E-Karte liegt dahinter in Partition 2 (Typ 0x96). Mit der passenden Kartengröße wird die ganze Karte genutzt (FAT32, SDHC bis 32 GB). Kompakt hält die Datei klein. Eigene Größe: 16..30000 MiB, ab 512 MiB FAT32. Ein Image in Kartengröße ist so groß wie die Karte, das Flashen dauert entsprechend.",
    tog_sd_fit_data: "Partition 2 an Kartendaten anpassen",
    tog_sd_fit_sub: "(ohne 883-MiB-DVD-Pad)",
    tip_sd_fit_data: "Macht Partition 2 (0x96) exakt so groß wie die erzeugten Navigationsdateien und lässt das ~883-MiB-DVD-Padding (PAD.BIN) weg. Spart bei Bundesländern ~750–850 MiB zugunsten der Musikpartition (FAT32). Deaktiviert lassen, wenn das .img im jroark/rnse-Emulator gebootet werden soll (DVD-Prüfung erwartet > 879 MiB).",
    tip_routing: "Erzeugt den mehrstufigen Routing-Graphen (REGION.KWI) inkl. Tempolimits, Einbahnstraßen und Kreisverkehren. Ohne Haken entsteht eine reine Anzeigekarte.",
    tip_search: "Erstellt Orts-, Straßen- und Hausnummern-Suchindizes (IDX) für die RNS-E-Zieleingabe. Benötigt den Routing-Graph.",
    tip_pois: "Fügt Autobahn-/Bundesstraßenschilder (z. B. A61, B41) sowie Sonderziele (Tankstellen, Parkplätze, Kliniken, Restaurants, Hotels usw.) hinzu.",
    tip_sds: "Erzeugt Clean-Room /SDS/SML/-Buchstabierlisten für Orte und Straßen, damit die RNS-E-Sprachbedienung („Zielort eingeben“ / „Straße eingeben“) direkt zum Buchstabieren auffordert statt abzubrechen. Benötigt Adresssuche.",
    tip_tmc: "Erstellt eine Clean-Room RDS-TMC-Datenbank in ALLDATA.KWI aus OSM-TMC-Tags (und optional einer Location-Code-Liste), damit der FM-TMC-Tuner im Auto Verkehrsmeldungen in der RNS-E-Info-Liste und Detailansicht zeigt. Hinweis: Reine OSM-Tags decken in DE nur ~2 % der TMC-Codes ab — für volle Abdeckung eine ISO-14819-3-LCL angeben.",
    tip_tmc_lcl: "Optionale ISO-14819-3 Location-Code-Liste (per Durchsuchen… als ZIP/CSV/DAT wählen oder entpackten Ordnerpfad einfügen). Aus Lizenzgründen wird keine offizielle LCL mitgeliefert.",
    tip_cpoi: "Bis zu 16 eigene POI-Listen aus CSV, GPX oder GeoJSON einbinden. Jede Liste erhält eine eigene Kategorie unter Eigene Ziele und ein farbiges Kreis-, Symbol- oder eigenes PNG/BMP-Icon in VERPARA.KWI.",
    tip_compress: "Komprimiert die KIWI-Dateien per 05.CMP EXPBPE (~50 % kleineres Image). Empfohlen für große Bundesländer/Länder oder Single-Layer-DVDs; dauert beim Bauen etwas länger.",
    tip_voice: "Erzeugt lizenzfreie gesprochene Navigationsansagen (VOICEDAT.KWI). Optional: ohne Haken funktionieren Karte, Routing und Pfeile trotzdem normal (stumm).",
    tip_voice_engine: "Piper CPU läuft schnell auf jeder CPU (~1 Min). Qwen3 GPU nutzt CUDA/ROCm für sehr natürliche Stimmen oder 3-Sekunden-Stimmklonen. Eigene WAVs packt eigene nummerierte .wav-Dateien. Cache-Paket nutzt ein bereits gebautes Paket sofort wieder.",
    tip_v_scope: "Kern deckt alle üblichen Fahrmanöver ab (~126 Ansagen, schnell). Vollständig erzeugt den kompletten RNS-E-Satz (~597 Ansagen).",
    tip_v_prompt: "Freitext-Beschreibung von Klangfarbe, Alter und Sprechstil für Qwen3 VoiceDesign (z. B. ruhige, klare Studio-Navigationsstimme).",
    tip_v_clone: "Saubere 3–10 Sekunden WAV-Aufnahme einer beliebigen Stimme hochladen, um sie lokal mit Qwen3 Base zu klonen.",
    tip_v_wavdir: "Ordner mit eigenen WAV-Dateien benannt nach RNS-E-Phrase-ID (z. B. 140001.wav). Werden automatisch auf 18,9 kHz XA ADPCM konvertiert.",
    tip_v_pack: "Bereits erzeugtes VOICEDAT.KWI-Sprachpaket direkt aus dem Cache übernehmen, ohne TTS neu laufen zu lassen.",
    tip_v_sim: "Spielt die Hörprobe durch den echten 18,9 kHz CD-ROM XA ADPCM-Codec ab, damit du genau hörst, wie es im Auto klingt."
  }
};

let currentLang = "en";
let selectedFormat = "iso";
let uploadedFile = null;
let activeJobId = null;
let pollTimer = null;
let tickTimer = null;
let jobStartedAt = 0;
let presetsData = [];
let hasCompletedResult = false;

const $ = (id) => document.getElementById(id);

function fmtBytes(b) {
  if (b == null) return "—";
  if (b < 1024) return b + " B";
  if (b < 1048576) return (b / 1024).toFixed(1) + " KiB";
  if (b < 1073741824) return (b / 1048576).toFixed(2) + " MiB";
  return (b / 1073741824).toFixed(2) + " GiB";
}

function updateReadyPreview() {
  if (hasCompletedResult) return;
  const fmtMap = { iso: "DVD-ISO (.iso)", sd: "SD 0x96 (.img)", both: "DVD-ISO + SD 0x96" };
  const elFmt = $("ready-format");
  if (!elFmt) return;
  elFmt.textContent = fmtMap[selectedFormat] || selectedFormat;
  const pVal = $("input-path").value.trim();
  const srcName = uploadedFile ? uploadedFile.filename : (pVal ? pVal.split(/[\\/]/).pop() : "—");
  $("ready-source").textContent = srcName;
  const mods = [];
  if ($("opt-routing").checked) mods.push("Routing");
  if ($("opt-search").checked && $("opt-routing").checked) mods.push("Search + House Nr.");
  if ($("opt-sds").checked && $("opt-search").checked && $("opt-routing").checked) mods.push("SDS");
  if ($("opt-pois").checked) {
    mods.push(customPoiSets.length ? `POIs & Shields (+${customPoiSets.length} custom)` : "POIs & Shields");
  }
  if ($("opt-tmc").checked) mods.push("TMC");
  if ($("opt-voice").checked) mods.push("Voice");
  $("ready-modules").textContent = mods.length ? mods.join(" · ") : "Basemap only";
  $("ready-compress").textContent = $("opt-compress").checked ? "05.CMP EXPBPE (~50%)" : "Off (uncompressed)";
  $("ready-backend").textContent = $("iso-backend").value;
}

function setChapters(stageIdx, status) {
  const nodes = document.querySelectorAll("#chapter-rail .chapter");
  let activeStep = 0;
  if (status === "completed") activeStep = 5;
  else if (status === "running" || status === "queued") activeStep = Math.min(4, Math.max(1, stageIdx));
  else activeStep = 0;

  nodes.forEach((el) => {
    const s = parseInt(el.getAttribute("data-step"), 10);
    el.classList.remove("active", "done");
    if (s < activeStep) el.classList.add("done");
    else if (s === activeStep || (activeStep === 5 && s === 4)) el.classList.add("active");
  });
}

function applyLang(lang) {
  currentLang = lang;
  document.documentElement.lang = lang;
  $("lang-en").classList.toggle("lang-active", lang === "en");
  $("lang-de").classList.toggle("lang-active", lang === "de");
  const dict = I18N[lang];
  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const k = el.getAttribute("data-i18n");
    if (dict[k]) el.textContent = dict[k];
  });
  document.querySelectorAll("[data-i18n-ph]").forEach((el) => { el.placeholder = dict[el.dataset.i18nPh]; });
  document.querySelectorAll("[data-i18n-aria]").forEach((el) => el.setAttribute("aria-label", dict[el.dataset.i18nAria]));
  $("bbox-input").placeholder = dict.bbox_placeholder;
  $("output-name").placeholder = dict.output_name_placeholder;
  $("sd-fat-mb").setAttribute("aria-label", dict.sd_mib_aria);
  $("bbox-canvas").setAttribute("aria-label", dict.map_title);
  $("map-zoom-in").setAttribute("aria-label", dict.map_zoom_in);
  $("map-zoom-out").setAttribute("aria-label", dict.map_zoom_out);
  refreshOpenHelpTip();
  renderPresets();
  renderVoice();
  renderRegions();
  renderDevices();
  renderPlan();
}

let activeTipBtn = null;
let pinnedTipBtn = null;

function positionHelpTip(btn) {
  const pop = $("help-popover");
  if (!pop || pop.hidden || !btn) return;
  const r = btn.getBoundingClientRect();
  const pw = pop.offsetWidth || 280;
  const ph = pop.offsetHeight || 60;
  const pad = 10;
  let left = r.left + r.width / 2 - pw / 2;
  left = Math.max(pad, Math.min(window.innerWidth - pw - pad, left));
  let top = r.top - ph - 8;
  if (top < pad) top = r.bottom + 8;
  top = Math.max(pad, Math.min(window.innerHeight - ph - pad, top));
  pop.style.left = Math.round(left) + "px";
  pop.style.top = Math.round(top) + "px";
}

function showHelpTip(btn, pin) {
  const pop = $("help-popover");
  if (!pop || !btn) return;
  const key = btn.getAttribute("data-tip");
  const text = (I18N[currentLang] && I18N[currentLang][key]) || (I18N.en && I18N.en[key]) || "";
  if (!text) return;
  if (activeTipBtn && activeTipBtn !== btn) activeTipBtn.setAttribute("aria-expanded", "false");
  activeTipBtn = btn;
  if (pin) pinnedTipBtn = btn;
  btn.setAttribute("aria-expanded", "true");
  pop.textContent = text;
  pop.hidden = false;
  positionHelpTip(btn);
}

function hideHelpTip(force) {
  if (!force && pinnedTipBtn) return;
  const pop = $("help-popover");
  if (activeTipBtn) activeTipBtn.setAttribute("aria-expanded", "false");
  activeTipBtn = null;
  pinnedTipBtn = null;
  if (pop) pop.hidden = true;
}

function refreshOpenHelpTip() {
  if (activeTipBtn) showHelpTip(activeTipBtn, pinnedTipBtn === activeTipBtn);
}

function initHelpTips() {
  document.querySelectorAll(".help-tip[data-tip]").forEach((btn) => {
    btn.setAttribute("aria-expanded", "false");
    btn.addEventListener("mouseenter", () => { if (!pinnedTipBtn) showHelpTip(btn, false); });
    btn.addEventListener("mouseleave", () => { if (!pinnedTipBtn) hideHelpTip(false); });
    btn.addEventListener("focus", () => { if (!pinnedTipBtn) showHelpTip(btn, false); });
    btn.addEventListener("blur", () => { if (!pinnedTipBtn) hideHelpTip(false); });
    btn.addEventListener("click", (e) => {
      e.preventDefault();
      e.stopPropagation();
      if (pinnedTipBtn === btn) hideHelpTip(true);
      else showHelpTip(btn, true);
    });
  });
  document.addEventListener("click", (e) => {
    if (!pinnedTipBtn) return;
    const pop = $("help-popover");
    if (pop && !pop.contains(e.target) && !e.target.closest(".help-tip")) hideHelpTip(true);
  });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape" && activeTipBtn) hideHelpTip(true); });
  window.addEventListener("resize", () => { if (activeTipBtn) positionHelpTip(activeTipBtn); });
  window.addEventListener("scroll", () => { if (activeTipBtn) positionHelpTip(activeTipBtn); }, true);
}

function renderPresets() {
  const wrap = $("bbox-presets");
  wrap.innerHTML = "";
  const shortLabels = { full: "ALL", bk: "BK", li: "LI" };
  presetsData.forEach((p) => {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "mini-chip" + (bboxKey($("bbox-input").value) === bboxKey(p.bbox) ? " active" : "");
    btn.textContent = shortLabels[p.id] || p.id.toUpperCase();
    btn.title = currentLang === "de" ? p.label_de : p.label_en;
    btn.addEventListener("click", () => {
      $("bbox-input").value = p.bbox;
      renderPresets();
    });
    wrap.appendChild(btn);
  });
}

function bboxKey(raw) {
  return raw.trim() ? raw.split(",").map(Number).join() : "";
}

function parseBBox(raw) {
  const v = raw.split(",").map((x) => (x.trim() ? Number(x) : NaN));
  const ok = v.length === 4 && v.every(Number.isFinite) && v[0] < v[2] && v[1] < v[3]
    && v[0] >= -180 && v[2] <= 180 && v[1] >= -85 && v[3] <= 85;
  return ok ? v : null;
}

// Web Mercator in 0..1 world units, so offline vectors and OSM tiles align.
const mercX = (lon) => (lon + 180) / 360;
const mercY = (lat) => {
  const s = Math.sin(lat * Math.PI / 180);
  return 0.5 - Math.log((1 + s) / (1 - s)) / (4 * Math.PI);
};
const unmercX = (x) => x * 360 - 180;
const unmercY = (y) => Math.atan(Math.sinh(Math.PI * (1 - 2 * y))) * 180 / Math.PI;

// Schematic "lon lat" polylines, hand-simplified: orientation only.
const MAP_LINES = {
  coast: [
    "-1.9 49.7 -1.3 49.7 -1.1 49.4 0.1 49.5 0.2 49.7 1.6 50.2 1.6 50.9 2.5 51.1 3.4 51.4 4.0 52.0 4.7 53.0 5.4 53.2 6.2 53.4 7.0 53.3 7.2 53.7 8.0 53.7 8.5 53.5 8.7 53.9 8.9 54.4 8.6 54.9 8.1 55.6 8.2 56.7 10.0 57.6 10.6 57.7 10.3 56.6 10.9 56.4 10.2 56.2 9.6 55.4 9.5 54.8 10.0 54.5 10.2 54.3 11.1 54.4 10.8 54.0 11.5 53.9 12.1 54.2 12.5 54.5 13.4 54.6 13.7 54.1 14.2 53.9 16.2 54.3 18.4 54.8 18.7 54.4 19.6 54.4",
    "7.5 43.8 8.9 44.4 10.0 44.0 10.3 43.5 11.1 42.4",
    "3.1 42.4 3.1 43.1 4.0 43.5 5.4 43.3 6.6 43.2 7.5 43.8",
    "12.3 45.5 13.1 45.7 13.8 45.6 13.5 45.1 14.5 45.3 15.2 44.2 16.4 43.5",
    "12.3 45.5 12.2 44.8 12.6 44.1 13.6 43.6 14.7 42.1"
  ],
  border: [
    "7.0 53.3 7.2 53.2 7.0 52.6 6.7 52.5 7.1 52.2 6.0 51.8 6.2 51.4 5.9 51.0 6.0 50.8 6.4 50.3 6.1 50.1 6.5 49.8 6.4 49.5 6.7 49.2 7.4 49.2 8.2 49.0 7.6 48.0 7.6 47.6 8.6 47.8 8.9 47.65 9.6 47.5 10.2 47.3 11.0 47.4 12.2 47.6 13.0 47.5 13.0 47.9 12.8 48.2 13.4 48.6 13.8 48.8 12.7 49.4 12.1 50.3 13.0 50.4 14.3 50.9 14.8 50.9 15.0 51.3 14.6 51.8 14.6 52.6 14.1 52.9 14.4 53.3 14.2 53.9",
    "8.6 54.9 9.5 54.8",
    "7.6 47.6 7.0 47.4 6.1 46.6 6.0 46.1 6.8 46.4 7.0 45.9 7.9 45.9 8.4 46.5 9.0 45.8 9.3 46.5 10.1 46.2 10.5 46.9 9.6 47.05 9.5 47.3 9.6 47.5",
    "10.5 46.9 11.2 47.0 12.2 47.0 12.4 46.7 13.7 46.5 14.6 46.4 16.0 46.7 16.1 46.9 16.5 47.0 16.7 47.6 17.1 47.7 17.2 48.0 16.9 48.6 16.1 48.7 15.0 49.0 14.7 48.6 13.8 48.8",
    "9.53 47.27 9.62 47.15 9.63 47.06 9.49 47.06 9.50 47.19 9.53 47.27",
    "14.8 50.9 16.0 50.6 16.3 50.7 16.9 50.2 17.7 50.3 18.6 49.9 18.9 49.5 17.6 48.9 16.9 48.6",
    "3.4 51.4 4.2 51.4 5.0 51.5 5.8 51.2 5.7 50.8 6.0 50.8",
    "2.5 51.1 3.2 50.7 4.2 50.3 4.9 50.1 5.5 49.5 6.4 49.5",
    "5.8 50.1 6.1 50.1",
    "7.5 43.8 7.0 44.3 6.6 45.1 7.0 45.9",
    "13.7 46.5 13.6 45.8 13.8 45.6",
    "17.1 47.7 18.8 47.8 19.6 48.2",
    "16.1 46.9 16.6 46.5 18.0 45.8 18.9 45.9"
  ],
  state: [
    "6.1 50.1 6.4 50.3 6.9 50.5 7.3 50.7 7.9 50.8 8.1 50.7 7.8 50.3 7.8 50.0 8.3 50.0 8.5 49.6 8.4 49.3 8.2 49.0",
    "9.6 47.5 10.1 47.7 10.0 48.5 10.4 48.7 10.4 49.2 9.3 49.7 9.0 50.1 9.9 50.4 10.5 50.3 11.3 50.5 12.1 50.3"
  ]
};

// Order is label priority when names would overlap.
const MAP_CITIES = [
  [13.40, 52.52, "Berlin"], [2.35, 48.86, "Paris"], [16.37, 48.21, "Vienna", "Wien"],
  [11.58, 48.14, "Munich", "M\u00fcnchen"], [8.68, 50.11, "Frankfurt"], [8.54, 47.37, "Zurich", "Z\u00fcrich"],
  [4.90, 52.37, "Amsterdam"], [9.99, 53.55, "Hamburg"], [14.42, 50.09, "Prague", "Prag"],
  [4.35, 50.85, "Brussels", "Br\u00fcssel"], [7.87, 49.85, "Bad Kreuznach"], [9.52, 47.14, "Vaduz"],
  [6.96, 50.94, "Cologne", "K\u00f6ln"], [9.18, 48.78, "Stuttgart"], [8.27, 50.00, "Mainz"]
];

const map = { cx: 0, cy: 0, scale: 1, sel: null, dirty: false, pan: false, drag: null, tiles: new Map() };
const MAP_MIN_SCALE = 256 * 2 ** 3.5;
const MAP_MAX_SCALE = 256 * 2 ** 16;

function mapFit(b) {
  const c = $("bbox-canvas");
  const x0 = mercX(b[0]), x1 = mercX(b[2]), y0 = mercY(b[3]), y1 = mercY(b[1]);
  map.cx = (x0 + x1) / 2;
  map.cy = (y0 + y1) / 2;
  map.scale = Math.min(MAP_MAX_SCALE, Math.max(MAP_MIN_SCALE,
    0.78 * Math.min(c.clientWidth / (x1 - x0), c.clientHeight / (y1 - y0))));
}

function mapZoom(factor, px, py) {
  const c = $("bbox-canvas");
  const dx = (px == null ? c.clientWidth / 2 : px) - c.clientWidth / 2;
  const dy = (py == null ? c.clientHeight / 2 : py) - c.clientHeight / 2;
  const next = Math.min(MAP_MAX_SCALE, Math.max(MAP_MIN_SCALE, map.scale * factor));
  map.cx += dx / map.scale - dx / next;
  map.cy += dy / map.scale - dy / next;
  map.scale = next;
  mapDraw();
}

function mapLonLat(px, py) {
  const c = $("bbox-canvas");
  return [
    Math.max(-180, Math.min(180, unmercX(map.cx + (px - c.clientWidth / 2) / map.scale))),
    Math.max(-85, Math.min(85, unmercY(map.cy + (py - c.clientHeight / 2) / map.scale)))
  ];
}

function mapSelect(a, b) {
  const r = (v) => Math.round(v * 1e4) / 1e4;
  const s = [r(Math.min(a[0], b[0])), r(Math.min(a[1], b[1])), r(Math.max(a[0], b[0])), r(Math.max(a[1], b[1]))];
  if (s[0] >= s[2] || s[1] >= s[3]) return;
  map.sel = s;
  map.dirty = true;
  mapDraw();
}

function mapTile(z, x, y) {
  const key = z + "/" + x + "/" + y;
  let img = map.tiles.get(key);
  if (!img) {
    img = new Image();
    img.onload = mapDraw;
    img.src = "https://tile.openstreetmap.org/" + key + ".png";
    map.tiles.set(key, img);
    if (map.tiles.size > 256) map.tiles.delete(map.tiles.keys().next().value);
  }
  return img.complete && img.naturalWidth ? img : null;
}

function mapReadout() {
  const el = $("map-readout");
  const s = map.sel;
  if (!s) {
    el.textContent = I18N[currentLang].map_full;
    return;
  }
  const rad = Math.PI / 180;
  const km2 = 6371.0088 ** 2 * (s[2] - s[0]) * rad * (Math.sin(s[3] * rad) - Math.sin(s[1] * rad));
  el.textContent = `SW ${s[1].toFixed(4)}\u00b0, ${s[0].toFixed(4)}\u00b0 \u00b7 NE ${s[3].toFixed(4)}\u00b0, ${s[2].toFixed(4)}\u00b0 \u00b7 `
    + `${km2.toLocaleString(currentLang, { maximumFractionDigits: km2 < 100 ? 1 : 0 })} km\u00b2`;
}

function mapDraw() {
  if (!$("bbox-dialog").open) return;
  const c = $("bbox-canvas");
  const w = c.clientWidth, h = c.clientHeight, dpr = window.devicePixelRatio || 1;
  if (c.width !== Math.round(w * dpr) || c.height !== Math.round(h * dpr)) {
    c.width = Math.round(w * dpr);
    c.height = Math.round(h * dpr);
  }
  const g = c.getContext("2d");
  g.setTransform(dpr, 0, 0, dpr, 0, 0);
  g.clearRect(0, 0, w, h);
  const X = (lon) => (mercX(lon) - map.cx) * map.scale + w / 2;
  const Y = (lat) => (mercY(lat) - map.cy) * map.scale + h / 2;
  const online = $("map-online").checked;
  const text = (str, x, y, color) => {
    g.lineWidth = 3;
    g.strokeStyle = "rgba(5, 6, 8, 0.92)";
    g.strokeText(str, x, y);
    g.fillStyle = color;
    g.fillText(str, x, y);
  };

  if (online) {
    const z = Math.max(0, Math.min(18, Math.round(Math.log2(map.scale / 256))));
    const n = 2 ** z, size = map.scale / n;
    const left = map.cx - w / 2 / map.scale, top = map.cy - h / 2 / map.scale;
    g.filter = "grayscale(1) invert(1) brightness(0.72) contrast(0.95)";
    for (let tx = Math.max(0, Math.floor(left * n)); tx < n && (tx / n - left) * map.scale < w; tx++) {
      for (let ty = Math.max(0, Math.floor(top * n)); ty < n && (ty / n - top) * map.scale < h; ty++) {
        const img = mapTile(z, tx, ty);
        if (img) g.drawImage(img, (tx / n - left) * map.scale, (ty / n - top) * map.scale, size + 0.5, size + 0.5);
      }
    }
    g.filter = "none";
  }

  const [west, north] = mapLonLat(0, 0), [east, south] = mapLonLat(w, h);
  const step = [0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10].find((d) => d / 360 * map.scale >= 90) || 20;
  g.font = "11px Oxanium, system-ui, sans-serif";
  g.lineWidth = 1;
  g.setLineDash([1, 4]);
  g.strokeStyle = "#40444d";
  g.beginPath();
  const lons = [], lats = [];
  for (let v = Math.ceil(west / step) * step; v <= east; v += step) lons.push(v);
  for (let v = Math.ceil(south / step) * step; v <= north; v += step) lats.push(v);
  lons.forEach((v) => { g.moveTo(X(v), 0); g.lineTo(X(v), h); });
  lats.forEach((v) => { g.moveTo(0, Y(v)); g.lineTo(w, Y(v)); });
  g.stroke();
  g.setLineDash([]);
  lons.forEach((v) => text(+v.toFixed(2) + "\u00b0", X(v) + 3, h - 6, "#9399a6"));
  lats.forEach((v) => text(+v.toFixed(2) + "\u00b0", 4, Y(v) - 3, "#9399a6"));

  if (!online) {
    [["coast", "#9da3af", 1.4], ["border", "#6d737f", 1.1], ["state", "#40444d", 1]].forEach(([kind, color, width]) => {
      g.strokeStyle = color;
      g.lineWidth = width;
      MAP_LINES[kind].forEach((line) => {
        const v = line.split(" ").map(Number);
        g.beginPath();
        for (let i = 0; i < v.length; i += 2) g[i ? "lineTo" : "moveTo"](X(v[i]), Y(v[i + 1]));
        g.stroke();
      });
    });
    g.font = "600 12px Oxanium, system-ui, sans-serif";
    const used = [];
    MAP_CITIES.forEach(([lon, lat, en, de]) => {
      const name = currentLang === "de" && de ? de : en;
      const x = X(lon), y = Y(lat), tw = g.measureText(name).width;
      g.fillStyle = "#eef1f5";
      g.fillRect(x - 1.5, y - 1.5, 3, 3);
      const box = [x + 6, y - 8, x + 6 + tw, y + 6];
      if (used.some((u) => box[0] < u[2] && box[2] > u[0] && box[1] < u[3] && box[3] > u[1])) return;
      used.push(box);
      text(name, x + 6, y + 4, "#c8ced8");
    });
  }

  if (map.sel) {
    const s = map.sel;
    const x0 = X(s[0]), x1 = X(s[2]), y0 = Y(s[3]), y1 = Y(s[1]);
    g.fillStyle = "rgba(220, 223, 228, 0.12)";
    g.fillRect(x0, y0, x1 - x0, y1 - y0);
    g.save();
    g.shadowColor = "rgba(255, 255, 255, 0.65)";
    g.shadowBlur = 8;
    g.strokeStyle = "#f7f8fa";
    g.lineWidth = 1.5;
    g.strokeRect(x0, y0, x1 - x0, y1 - y0);
    g.restore();
    g.fillStyle = "#ffffff";
    [[x0, y0], [x1, y0], [x0, y1], [x1, y1]].forEach(([x, y]) => g.fillRect(x - 3, y - 3, 6, 6));
    g.font = "600 11.5px Oxanium, system-ui, sans-serif";
    const corner = (lat, lon, x, y) => {
      const str = lat.toFixed(4) + ", " + lon.toFixed(4);
      const tw = g.measureText(str).width;
      text(str, Math.max(4, Math.min(w - tw - 4, x)), Math.max(13, Math.min(h - 20, y)), "#ffffff");
    };
    corner(s[3], s[2], x1 - 90, y0 - 8);
    corner(s[1], s[0], x0, y1 + 17);
  }

  if (online) {
    g.font = "11px system-ui, sans-serif";
    const credit = "\u00a9 OpenStreetMap contributors";
    text(credit, w - g.measureText(credit).width - 6, h - 20, "#eef1f5");
  }
  mapReadout();
}

function openMap() {
  map.sel = parseBBox($("bbox-input").value);
  map.dirty = false;
  $("bbox-dialog").showModal();
  mapFit(map.sel || [5.87, 45.82, 17.16, 55.06]);
  mapDraw();
}

function initMap() {
  const c = $("bbox-canvas");
  const dlg = $("bbox-dialog");
  $("bbox-map-btn").addEventListener("click", openMap);
  $("map-close").addEventListener("click", () => dlg.close());
  $("map-apply").addEventListener("click", () => {
    // Leave typed input alone unless the selection was changed on the map.
    if (map.dirty) {
      $("bbox-input").value = map.sel ? map.sel.join(",") : "";
      renderPresets();
    }
    dlg.close();
  });
  $("map-jumps").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-jump]");
    if (!btn) return;
    map.sel = parseBBox(btn.getAttribute("data-jump"));
    map.dirty = true;
    if (map.sel) mapFit(map.sel);
    mapDraw();
  });
  $("map-pan").addEventListener("click", () => {
    map.pan = !map.pan;
    $("map-pan").setAttribute("aria-pressed", String(map.pan));
    $("map-pan").classList.toggle("active", map.pan);
    c.classList.toggle("panning", map.pan);
  });
  $("map-online").addEventListener("change", mapDraw);
  $("map-zoom-in").addEventListener("click", () => mapZoom(1.6));
  $("map-zoom-out").addEventListener("click", () => mapZoom(1 / 1.6));
  c.addEventListener("wheel", (e) => {
    e.preventDefault();
    mapZoom(Math.exp(-e.deltaY * (e.deltaMode ? 0.05 : 0.0015)), e.offsetX, e.offsetY);
  }, { passive: false });
  c.addEventListener("contextmenu", (e) => e.preventDefault());
  c.addEventListener("pointerdown", (e) => {
    c.setPointerCapture(e.pointerId);
    map.drag = {
      pan: map.pan || e.shiftKey || e.button !== 0,
      x: e.offsetX, y: e.offsetY, cx: map.cx, cy: map.cy,
      start: mapLonLat(e.offsetX, e.offsetY)
    };
  });
  c.addEventListener("pointermove", (e) => {
    const d = map.drag;
    if (!d) return;
    if (d.pan) {
      map.cx = d.cx - (e.offsetX - d.x) / map.scale;
      map.cy = d.cy - (e.offsetY - d.y) / map.scale;
      mapDraw();
    } else if (Math.abs(e.offsetX - d.x) > 3 && Math.abs(e.offsetY - d.y) > 3) {
      mapSelect(d.start, mapLonLat(e.offsetX, e.offsetY));
    }
  });
  const end = () => { map.drag = null; };
  c.addEventListener("pointerup", end);
  c.addEventListener("pointercancel", end);
  c.addEventListener("keydown", (e) => {
    const move = { ArrowLeft: [-60, 0], ArrowRight: [60, 0], ArrowUp: [0, -60], ArrowDown: [0, 60] }[e.key];
    if (move) {
      map.cx += move[0] / map.scale;
      map.cy += move[1] / map.scale;
      mapDraw();
    } else if (e.key === "+" || e.key === "=") {
      mapZoom(1.6);
    } else if (e.key === "-") {
      mapZoom(1 / 1.6);
    } else if (e.key === "Enter") {
      mapSelect(mapLonLat(c.clientWidth * 0.2, c.clientHeight * 0.2), mapLonLat(c.clientWidth * 0.8, c.clientHeight * 0.8));
    } else {
      return;
    }
    e.preventDefault();
  });
  window.addEventListener("resize", mapDraw);
  document.fonts.ready.then(mapDraw);
}

async function loadDefaults() {
  try {
    const res = await fetch("/api/defaults");
    const data = await res.json();
    $("output-dir").value = data.default_output_dir || "";
    $("disc-title").value = data.default_title || "OSM2RNSE";
    presetsData = data.presets || [];
    renderPresets();

    if (data.xorriso_available) {
      $("backend-dot").className = "util-dot";
      $("backend-text").textContent = "ISO: xorriso + pure";
    } else {
      $("backend-dot").className = "util-dot pure";
      $("backend-text").textContent = "ISO: pure Python";
    }

    const fixList = $("fixtures-list");
    if (data.fixtures && data.fixtures.length > 0) {
      fixList.classList.remove("hidden");
      fixList.innerHTML = "";
      data.fixtures.forEach((fx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "fx-chip";
        btn.textContent = fx.name;
        btn.title = fx.name + " (" + fmtBytes(fx.size_bytes) + ")";
        btn.addEventListener("click", () => {
          uploadedFile = null;
          $("input-path").value = fx.path;
          $("upload-status").textContent = "Selected: " + fx.name + " (" + fmtBytes(fx.size_bytes) + ")";
          if (!$("output-name").value.trim()) {
            $("output-name").placeholder = fx.name.replace(/\.(osm\.pbf|pbf|gpkg)$/i, "");
          }
          document.querySelectorAll("#fixtures-list .fx-chip").forEach((b) => b.classList.remove("active"));
          btn.classList.add("active");
          updateReadyPreview();
        });
        fixList.appendChild(btn);
      });
    }
    updateReadyPreview();
  } catch (err) {
    $("error-box").style.display = "block";
    $("error-box").textContent = "Failed to load defaults: " + err;
  }
}

let voiceEnv = null;
let voiceEngine = "piper";
let cloneUpload = null;
let voiceAudioUrl = null;
const QWEN_LABELS = {
  "voice-design": "Voice Design 1.7B",
  "voice-clone": "Voice Clone 1.7B",
  "custom-voice": "Custom Voice 0.6B (4 GB)"
};

function fillSelect(sel, items) {
  const prev = sel.value;
  sel.replaceChildren(...items.map(([value, label]) => new Option(label, value)));
  if (items.some(([value]) => value === prev)) sel.value = prev;
}

function renderVoice() {
  const t = I18N[currentLang];
  document.querySelectorAll("#voice-studio [data-for]").forEach((el) => {
    el.classList.toggle("hidden", !el.dataset.for.split(" ").includes(voiceEngine));
  });
  const lang = $("voice-lang").value;
  const voices = voiceEnv ? voiceEnv.piper_voices : [];
  fillSelect($("voice-model"), voiceEngine === "qwen3"
    ? Object.entries(QWEN_LABELS)
    : voices.filter((v) => v.lang === lang).map((v) => [v.name, v.name]));
  if (voiceEngine === "qwen3") {
    $("voice-prompt-wrap").classList.toggle("hidden", $("voice-model").value !== "voice-design");
    $("voice-clone-wrap").classList.toggle("hidden", $("voice-model").value !== "voice-clone");
  }
  const count = voiceEnv ? voiceEnv.phrase_counts : null;
  $("voice-core").textContent = t.v_core + (count ? ` (${count.core})` : "");
  $("voice-full").textContent = t.v_full + (count ? ` (${count.full})` : "");
  const packs = voiceEnv ? voiceEnv.packs : [];
  fillSelect($("voice-pack"), packs.length
    ? packs.map((p) => [p.name, `${p.engine} · ${p.voice} · ${p.lang} · ${p.phrase_count} · ${fmtBytes(p.size)}`])
    : [["", t.v_no_pack]]);

  const installable = voiceEngine === "piper" || voiceEngine === "qwen3";
  const ready = !!voiceEnv && (!installable || voiceEnv.engines[voiceEngine]);
  const badge = $("voice-badge");
  const gpu = voiceEnv && voiceEngine === "qwen3" ? ` · ${voiceEnv.gpu.backend.toUpperCase()}` : "";
  badge.textContent = (voiceEnv ? (ready ? t.v_ready : t.v_missing) : t.v_checking) + gpu;
  badge.className = "voice-badge" + (ready ? " ready" : "");
  $("voice-setup").classList.toggle("hidden", !voiceEnv || ready);
  const picked = voices.find((v) => v.name === $("voice-model").value);
  $("voice-note").textContent = voiceEngine === "piper" && picked
    ? t.v_license + picked.license + ". " + t.v_first
    : voiceEngine === "qwen3" ? (voiceEnv ? voiceEnv.gpu.name + ". " : "") + t.v_first : "";
}

async function loadVoiceStatus() {
  try {
    const res = await fetch("/api/voice/status");
    voiceEnv = await res.json();
  } catch (err) {
    voiceEnv = null;
  }
  renderVoice();
}

function voicePayload() {
  return {
    engine: voiceEngine,
    lang: $("voice-lang").value,
    model: voiceEngine === "piper" || voiceEngine === "qwen3" ? $("voice-model").value : "",
    preset: $("voice-preset").value,
    speed: voiceEngine === "piper" ? Number($("voice-speed").value) : 1,
    prompt: $("voice-prompt").value.trim(),
    clone_upload_id: voiceEngine === "qwen3" && $("voice-model").value === "voice-clone" && cloneUpload ? cloneUpload : "",
    wav_dir: $("voice-wav-dir").value.trim(),
    pack: voiceEngine === "prebuilt" ? $("voice-pack").value : ""
  };
}

function showError(message) {
  $("error-box").style.display = "block";
  $("error-box").textContent = message;
}

async function previewVoice() {
  const btn = $("voice-preview");
  btn.disabled = true;
  $("error-box").style.display = "none";
  $("voice-note").textContent = I18N[currentLang].v_busy;
  try {
    const res = await fetch("/api/voice/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ...voicePayload(), simulate: $("voice-simulate").checked })
    });
    if (!res.ok) throw new Error((await res.json()).error || "Preview failed");
    if (voiceAudioUrl) URL.revokeObjectURL(voiceAudioUrl);
    voiceAudioUrl = URL.createObjectURL(await res.blob());
    const audio = $("voice-audio");
    audio.src = voiceAudioUrl;
    audio.classList.remove("hidden");
    audio.play().catch(() => {});
    renderVoice();
  } catch (err) {
    renderVoice();
    showError(err.message);
  } finally {
    btn.disabled = false;
  }
}

async function setupVoice() {
  $("error-box").style.display = "none";
  try {
    const res = await fetch("/api/voice/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(voicePayload())
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Setup failed");
    activeJobId = data.job_id;
    $("start-btn").disabled = true;
    $("cancel-btn").disabled = false;
    pollJob(activeJobId);
  } catch (err) {
    showError(err.message);
  }
}

async function uploadCloneWav(file) {
  cloneUpload = null;
  if (!file) return;
  try {
    const res = await fetch("/api/upload", { method: "POST", headers: { "X-Filename": "reference.wav" }, body: file });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed");
    cloneUpload = data.upload_id;
  } catch (err) {
    showError(err.message);
  }
}

function initVoice() {
  $("opt-voice").addEventListener("change", () => {
    $("voice-studio").classList.toggle("hidden", !$("opt-voice").checked);
    if ($("opt-voice").checked) loadVoiceStatus();
    updateReadyPreview();
  });
  document.querySelectorAll("#voice-tabs .chev-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      voiceEngine = btn.dataset.engine;
      document.querySelectorAll("#voice-tabs .chev-btn").forEach((b) => {
        b.classList.toggle("active", b === btn);
        b.setAttribute("aria-pressed", String(b === btn));
        b.parentElement.classList.toggle("is-active", b === btn);
      });
      $("voice-audio").classList.add("hidden");
      renderVoice();
    });
  });
  $("voice-lang").addEventListener("change", renderVoice);
  $("voice-model").addEventListener("change", renderVoice);
  $("voice-speed").addEventListener("input", () => {
    $("voice-speed-val").textContent = Number($("voice-speed").value).toFixed(2) + "x";
  });
  $("voice-clone").addEventListener("change", () => uploadCloneWav($("voice-clone").files[0]));
  $("voice-preview").addEventListener("click", previewVoice);
  $("voice-setup").addEventListener("click", setupVoice);
}

const BIG_UPLOAD_BYTES = 200 * 1024 * 1024;
let bigFile = null;

function offerUpload(file) {
  if (!file) return;
  bigFile = file.size > BIG_UPLOAD_BYTES ? file : null;
  $("upload-anyway").classList.toggle("hidden", !bigFile);
  if (!bigFile) {
    uploadSelectedFile(file);
    return;
  }
  $("upload-status").textContent = I18N[currentLang].big_file.replace("{name}", file.name).replace("{size}", fmtBytes(file.size));
}

async function api(url, body) {
  const res = await fetch(url, body && { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Request failed");
  return data;
}

const fillIn = (text, values) => text.replace(/\{(\w+)\}/g, (_, key) => values[key]);

function selectLocalSource(path, size) {
  uploadedFile = null;
  bigFile = null;
  const name = path.split(/[\\/]/).pop();
  $("upload-anyway").classList.add("hidden");
  $("input-path").value = path;
  $("output-name").placeholder = name.replace(/\.(osm\.pbf|pbf|gpkg)$/i, "");
  $("upload-status").textContent = name + " (" + fmtBytes(size) + ")";
  document.querySelectorAll("#fixtures-list .fx-chip").forEach((b) => b.classList.remove("active"));
  updateReadyPreview();
}

function setBar(prefix, pct, state) {
  $(prefix + "-progress").classList.remove("hidden");
  $(prefix + "-fill").style.width = pct + "%";
  $(prefix + "-fill").className = "scrubber-fill " + state;
  $(prefix + "-bar").setAttribute("aria-valuenow", String(Math.round(pct)));
}

const GEO_DACH = ["germany", "austria", "switzerland", "liechtenstein", "dach"];
let geoCatalog = null;
let geoNote = null;
let geoRunning = false;

function renderRegions() {
  if (!geoCatalog) return;
  const t = I18N[currentLang];
  const words = $("geo-search").value.toLowerCase().split(/\s+/).filter(Boolean);
  const groups = [[t.geo_dach, []], [t.geo_states, []], [t.geo_europe, []], [t.geo_other, []]];
  geoCatalog.regions.forEach((r) => {
    const text = `${r.id} ${r.name} ${r.parent || ""}`.toLowerCase();
    if (!words.every((w) => text.includes(w))) return;
    const idx = GEO_DACH.includes(r.id) ? 0 : r.parent === "germany" ? 1 : r.parent === "europe" ? 2 : 3;
    groups[idx][1].push(r);
  });
  const sel = $("geo-region");
  const prev = sel.value;
  const filled = groups.filter(([, regions]) => regions.length);
  sel.replaceChildren(...filled.map(([label, regions]) => {
    const group = document.createElement("optgroup");
    group.label = label;
    regions.sort((a, b) => a.name.localeCompare(b.name, currentLang));
    group.append(...regions.map((r) => {
      // There are two Georgias, so regions outside the first groups show their parent
      return new Option(r.name + (label === t.geo_other && r.parent ? ` (${r.parent})` : ""), r.id);
    }));
    return group;
  }));
  sel.value = prev;
  if (sel.selectedIndex < 0 && words.length && sel.options.length) sel.selectedIndex = 0;
  $("geo-source").textContent = geoCatalog.source === "builtin" ? t.geo_offline : fillIn(t.geo_live, { n: geoCatalog.regions.length });
  if (!filled.length) $("geo-note").textContent = t.geo_none;
  else renderGeoNote();
  updateGeoButton();
}


function updateGeoButton() {
  $("geo-download").disabled = geoRunning || !$("geo-region").value;
  $("geo-cancel").classList.toggle("hidden", !geoRunning);
}

function renderGeoNote() {
  $("geo-note").textContent = geoNote ? geoNote(I18N[currentLang]) : "";
}

function showGeoStatus(st) {
  geoRunning = st.status === "running";
  updateGeoButton();
  if (st.status === "idle") return;
  const pct = st.status === "completed" ? 100 : st.total ? 100 * st.done / st.total : 0;
  setBar("geo", pct, { running: "active", completed: "done", failed: "fail" }[st.status] || "");
  geoNote = (t) => {
    if (st.status === "running") {
      return st.done ? `${pct.toFixed(0)}% \u00b7 ${fmtBytes(st.done)} / ${fmtBytes(st.total)} \u00b7 ${(st.speed_bps / 1e6).toFixed(1)} MB/s` : t.geo_starting;
    }
    if (st.status === "completed") {
      const text = fillIn(st.reused ? t.geo_reused : t.geo_done, { name: st.path.split(/[\\/]/).pop(), size: fmtBytes(st.size_bytes) });
      return st.verified ? text : text + " " + t.geo_unverified;
    }
    return st.status === "cancelled" ? t.geo_cancelled : st.error;
  };
  renderGeoNote();
}

async function pollGeo() {
  try {
    const st = await api("/api/geofabrik/status");
    showGeoStatus(st);
    if (st.status === "completed") selectLocalSource(st.path, st.size_bytes);
  } catch (err) {
    // the next poll tries again
  }
  if (geoRunning) setTimeout(pollGeo, 300);
}

async function startGeoDownload() {
  showGeoStatus({ status: "running", done: 0, total: 0 });
  try {
    await api("/api/geofabrik/download", { region_id: $("geo-region").value, download_dir: $("geo-dir").value.trim() });
    pollGeo();
  } catch (err) {
    showGeoStatus({ status: "failed", error: err.message });
  }
}

async function initGeofabrik() {
  $("geo-search").addEventListener("input", renderRegions);
  $("geo-search").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !$("geo-download").disabled) startGeoDownload();
  });
  $("geo-region").addEventListener("change", updateGeoButton);
  $("geo-download").addEventListener("click", startGeoDownload);
  $("geo-cancel").addEventListener("click", () => api("/api/geofabrik/cancel", {}).catch(() => {}));
  try {
    geoCatalog = await api("/api/geofabrik/regions");
    $("geo-dir").value = geoCatalog.default_dir;
    renderRegions();
    const st = await api("/api/geofabrik/status");
    if (st.status === "running") pollGeo();
  } catch (err) {
    $("geo-note").textContent = err.message;
  }
}

let sdDevices = [];
let sdPlan = null;
let sdBusy = false;

function sdTarget() {
  return $("sdu-device").value || $("sdu-img").value.trim();
}

function sdError(message) {
  $("sdu-error").style.display = message ? "block" : "none";
  $("sdu-error").textContent = message;
}

function updateSdButtons() {
  $("sdu-write").disabled = sdBusy || !sdPlan || !$("sdu-confirm").checked || $("start-btn").disabled;
  ["sdu-device", "sdu-refresh", "sdu-img", "sdu-iso", "sdu-check", "sdu-confirm"].forEach((id) => { $(id).disabled = sdBusy; });
}

// Any change of card or map needs a new check before writing.
function resetPlan() {
  sdPlan = null;
  $("sdu-confirm").checked = false;
  $("sdu-note").textContent = "";
  $("sdu-progress").classList.add("hidden");
  sdError("");
  $("sdu-img-row").classList.toggle("hidden", $("sdu-device").value !== "");
  renderPlan();
}

function renderDevices() {
  const t = I18N[currentLang];
  const layout = (d) => d.rnse_layout === null ? t.sdu_layout_unknown : d.rnse_layout ? t.sdu_layout_yes : t.sdu_layout_no;
  fillSelect($("sdu-device"), [
    ...sdDevices.map((d) => [d.path, `${d.model || d.path} \u00b7 ${(d.size_bytes / 1e9).toFixed(1)} GB \u00b7 ${d.path} \u00b7 ${layout(d)}`]),
    ["", t.sdu_img_option]
  ]);
}

function renderPlan() {
  $("sdu-plan-wrap").classList.toggle("hidden", !sdPlan);
  updateSdButtons();
  if (!sdPlan) return;
  const t = I18N[currentLang];
  const info = sdPlan.info;
  const rows = [
    [t.sdu_p1, fillIn(t.sdu_p1_text, { bits: info.fat_bits, size: fmtBytes(info.part1_sectors * 512) })],
    [t.sdu_p2, fillIn(t.sdu_p2_text, {
      old: fmtBytes(info.part2_sectors * 512), next: fmtBytes(sdPlan.new_part2_sectors * 512), max: fmtBytes(info.max_part2_sectors * 512)
    })]
  ];
  if (info.mountpoints.length) rows.push([t.sdu_mounted, fillIn(t.sdu_mounted_text, { paths: info.mountpoints.join(", ") })]);
  $("sdu-plan").replaceChildren(...rows.flatMap(([key, value]) => {
    const dt = document.createElement("dt");
    const dd = document.createElement("dd");
    dt.textContent = key;
    dd.textContent = value;
    return [dt, dd];
  }));
}

async function loadSdDevices() {
  resetPlan();
  $("sdu-note").textContent = I18N[currentLang].sdu_searching;
  $("sdu-refresh").disabled = true;
  try {
    const data = await api("/api/sd/devices");
    sdDevices = data.devices;
    if (!$("sdu-iso").value) $("sdu-iso").value = data.last_iso;
  } catch (err) {
    sdDevices = [];
    sdError(err.message);
  }
  const before = $("sdu-device").value;
  renderDevices();
  // An RNS-E card that was just plugged in is what the user came for
  if (!before) $("sdu-device").value = (sdDevices.find((d) => d.rnse_layout) || sdDevices[0] || { path: "" }).path;
  $("sdu-img-row").classList.toggle("hidden", $("sdu-device").value !== "");
  $("sdu-note").textContent = "";
  $("sdu-refresh").disabled = false;
}

async function checkSd() {
  resetPlan();
  $("sdu-check").disabled = true;
  try {
    const plan = await api("/api/sd/inspect", { target: sdTarget(), iso_path: $("sdu-iso").value.trim() });
    if (plan.new_part2_sectors === undefined) throw new Error(I18N[currentLang].sdu_need_iso);
    sdPlan = plan;
  } catch (err) {
    sdError(err.message);
  }
  renderPlan();
}

async function writeSd() {
  sdError("");
  sdBusy = true;
  updateSdButtons();
  try {
    const job = await api("/api/sd/update", { target: sdTarget(), iso_path: $("sdu-iso").value.trim(), confirm: $("sdu-confirm").checked });
    activeJobId = job.job_id;
    pollJob(activeJobId);
  } catch (err) {
    sdBusy = false;
    sdError(err.message);
    updateSdButtons();
  }
}

function showSdJob(snap, running) {
  $("cancel-btn").disabled = true;  // a half-written map is of no use to anyone
  setBar("sdu", snap.progress_pct, running ? "active" : snap.status === "completed" ? "done" : "fail");
  if (running) {
    $("sdu-note").textContent = snap.progress_pct + "%";
    return;
  }
  sdBusy = false;
  sdPlan = null;
  $("sdu-confirm").checked = false;
  renderPlan();
  $("sdu-note").textContent = snap.status === "completed" ? I18N[currentLang].sdu_done : "";
  sdError(snap.error || "");
}

async function browseInto(input, kind) {
  try {
    const data = await api("/api/browse", { kind });
    if (!data.path) return;
    input.value = data.path;
    resetPlan();
  } catch (err) {
    sdError(err.message);
  }
}

function initSdUpdater() {
  $("sd-panel").addEventListener("toggle", () => { if ($("sd-panel").open && !sdBusy) loadSdDevices(); });
  $("sdu-refresh").addEventListener("click", loadSdDevices);
  $("sdu-device").addEventListener("change", resetPlan);
  $("sdu-img").addEventListener("input", resetPlan);
  $("sdu-iso").addEventListener("input", resetPlan);
  $("sdu-img-browse").addEventListener("click", () => browseInto($("sdu-img"), "img"));
  $("sdu-iso-browse").addEventListener("click", () => browseInto($("sdu-iso"), "iso"));
  $("sdu-check").addEventListener("click", checkSd);
  $("sdu-confirm").addEventListener("change", updateSdButtons);
  $("sdu-write").addEventListener("click", writeSd);
}

async function browseLocalFile() {
  $("browse-btn").disabled = true;
  $("upload-status").textContent = I18N[currentLang].browse_wait;
  try {
    const data = await api("/api/browse", {});
    if (data.path) selectLocalSource(data.path, data.size_bytes);
    else $("upload-status").textContent = I18N[currentLang].drop_hint;
  } catch (err) {
    $("upload-status").textContent = err.message;
  } finally {
    $("browse-btn").disabled = false;
  }
}

async function uploadSelectedFile(file) {
  if (!file) return;
  bigFile = null;
  $("upload-anyway").classList.add("hidden");
  $("upload-status").textContent = "Uploading " + file.name + " (" + fmtBytes(file.size) + ")...";
  $("error-box").style.display = "none";
  try {
    const res = await fetch("/api/upload", {
      method: "POST",
      headers: { "X-Filename": file.name, "X-Output-Dir": encodeURIComponent($("output-dir").value.trim()) },
      body: file
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Upload failed");
    uploadedFile = data;
    $("input-path").value = data.filename;
    document.querySelectorAll("#fixtures-list .fx-chip").forEach((b) => b.classList.remove("active"));
    $("upload-status").textContent = "Uploaded: " + data.filename + " (" + fmtBytes(data.size_bytes) + ")";
    $("output-name").placeholder = data.filename.replace(/\.(osm\.pbf|pbf|gpkg)$/i, "");
    updateReadyPreview();
  } catch (err) {
    $("upload-status").textContent = "Upload error: " + err.message;
  }
}

function stopTicker() {
  if (tickTimer) {
    clearInterval(tickTimer);
    tickTimer = null;
  }
}

function updateJobUI(snap) {
  const badge = $("status-badge");
  badge.className = "summary-state " + snap.status;
  badge.textContent = snap.status.toUpperCase();

  $("footer-status").textContent = "Status: " + snap.stage;

  const pct = snap.progress_pct || 0;
  const fill = $("progress-fill");
  fill.style.width = pct + "%";
  const running = snap.status === "running" || snap.status === "queued";
  fill.className = "scrubber-fill" + (running ? " active" : (snap.status === "completed" ? " done" : (snap.status === "failed" ? " fail" : "")));
  $("progress-bar").setAttribute("aria-valuenow", String(pct));

  setChapters(snap.stage_index || 0, snap.status);

  $("stage-text").textContent = snap.stage + (snap.total_stages ? ` (${snap.stage_index}/${snap.total_stages})` : "");
  $("pct-text").textContent = pct + "%";

  if (snap.status === "completed" && snap.stats && snap.stats.duration_sec != null) {
    stopTicker();
    $("elapsed-text").textContent = Number(snap.stats.duration_sec).toFixed(2).padStart(5, "0") + " s";
  } else if (!running) {
    stopTicker();
  }

  const con = $("console-log");
  con.textContent = snap.logs && snap.logs.length ? snap.logs.join("\n") : "Running...";
  con.scrollTop = con.scrollHeight;

  if (snap.error) {
    $("error-box").style.display = "block";
    $("error-box").textContent = snap.error;
  } else {
    $("error-box").style.display = "none";
  }

  $("start-btn").disabled = running;
  $("cancel-btn").disabled = !running;

  if (snap.kind === "sd") {
    showSdJob(snap, running);
    return;
  }
  updateSdButtons();

  if (!running && snap.kind !== "setup" && uploadedFile) {
    uploadedFile = null;
    $("input-path").value = "";
    $("upload-status").textContent = I18N[currentLang].upload_done;
  }

  if (snap.kind === "setup") {
    if (!running) loadVoiceStatus();
    return;
  }

  if (snap.status === "completed" && snap.stats) {
    if (snap.stats.voice) loadVoiceStatus();
    if (snap.artifacts.iso) {
      $("sdu-iso").value = snap.artifacts.iso.path;
      resetPlan();
    }
    const firstComplete = !hasCompletedResult;
    hasCompletedResult = true;
    const st = snap.stats;
    const rows = [
      ["ALLDATA.KWI", fmtBytes(st.alldata_bytes)],
      ["Parcels", `${st.parcels} (max ${fmtBytes(st.max_parcel_bytes)})`],
      ["Routing", st.regions ? `${st.regions} Regions / ${st.nodes.toLocaleString()} Nodes` : "Disabled"],
      ["Address Search", (st.cities || st.streets) ? `${st.cities} Cities / ${st.streets.toLocaleString()} Streets` : "Disabled"],
      ["SDS Spelling", st.sds ? `${st.sds.countries} Ctry / ${st.sds.cities.toLocaleString()} Cities (${fmtBytes(st.sds.bytes)})` : "Disabled"],
      ["POIs & Shields", st.pois ? `${st.pois.toLocaleString()} POIs / ${st.poi_meshes || 0} Meshes` : "Disabled"],
      ["TMC Traffic", st.tmc && st.tmc.bytes ? `${st.tmc.locations.toLocaleString()} Locations${st.tmc.frame3_parcels ? ` / ${st.tmc.stretches || 0} Stretches` : ""} (${fmtBytes(st.tmc.bytes)})` : (st.tmc ? "0 OSM TMC tags" : "Disabled")],
      ["05.CMP EXPBPE", st.compression ? `${st.compression.ratio_pct}% (${fmtBytes(st.compression.after_bytes)})` : `Uncompressed (${st.iso_backend})`]
    ];
    if (st.voice) rows.push(["VOICEDAT.KWI", `${fmtBytes(st.voice.bytes)} / ${st.voice.clips} clips (${st.voice.engine})`]);
    if (st.verify) {
      const okCnt = (st.verify.checks || []).filter((c) => c.status === "ok").length;
      const totCnt = (st.verify.checks || []).length;
      const vText = st.verify.ok
        ? `PASS (${okCnt}/${totCnt} ok${st.verify.warnings ? `, ${st.verify.warnings} warn` : ""})`
        : `FAIL (${st.verify.failures} fail, ${st.verify.warnings} warn)`;
      rows.push(["Pre-Flash Check", vText]);
    }
    const grid = $("stats-grid");
    grid.innerHTML = "";
    grid.classList.remove("animate-rows");
    rows.forEach(([k, v], idx) => {
      const li = document.createElement("li");
      li.style.animationDelay = `${idx * 45}ms`;
      const sk = document.createElement("span");
      sk.className = "sr-k";
      sk.textContent = k;
      const sv = document.createElement("span");
      sv.className = "sr-v";
      sv.textContent = v;
      li.appendChild(sk);
      li.appendChild(sv);
      grid.appendChild(li);
    });
    if (firstComplete) {
      grid.classList.add("animate-rows");
      const plate = $("result-panel");
      plate.classList.remove("sheen-sweep");
      void plate.offsetWidth;
      plate.classList.add("sheen-sweep");
    }

    const dl = $("downloads-list");
    dl.innerHTML = "";
    Object.entries(snap.artifacts || {}).forEach(([kind, info]) => {
      const shell = document.createElement("span");
      shell.className = "dl-chevron-shell";
      const bevel = document.createElement("span");
      bevel.className = "dl-chevron-bevel";
      const a = document.createElement("a");
      a.className = "dl-chevron";
      a.href = info.download_url;
      a.download = info.filename;
      a.title = `${info.filename} (${fmtBytes(info.size_bytes)})`;
      const lbl = document.createElement("span");
      lbl.textContent = `Download ${kind.toUpperCase()}`;
      a.appendChild(lbl);
      const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      svg.setAttribute("class", "chev-icon");
      svg.setAttribute("viewBox", "0 0 8 8");
      svg.setAttribute("fill", "currentColor");
      svg.setAttribute("aria-hidden", "true");
      const poly = document.createElementNS("http://www.w3.org/2000/svg", "polygon");
      poly.setAttribute("points", "1,1 7,4 1,7");
      svg.appendChild(poly);
      a.appendChild(svg);
      bevel.appendChild(a);
      shell.appendChild(bevel);
      dl.appendChild(shell);
    });
  }
}

async function pollJob(jid) {
  if (pollTimer) clearTimeout(pollTimer);
  try {
    const res = await fetch("/api/jobs/" + encodeURIComponent(jid));
    const snap = await res.json();
    updateJobUI(snap);
    if (snap.status === "running" || snap.status === "queued") {
      pollTimer = setTimeout(() => pollJob(jid), 220);
    }
  } catch (err) {
    pollTimer = setTimeout(() => pollJob(jid), 500);
  }
}

async function startBuild() {
  $("error-box").style.display = "none";
  hasCompletedResult = false;
  jobStartedAt = performance.now();
  stopTicker();
  tickTimer = setInterval(() => {
    const sec = (performance.now() - jobStartedAt) / 1000;
    $("elapsed-text").textContent = sec.toFixed(2).padStart(5, "0") + " s";
  }, 80);

  const allInputPaths = uploadedFile ? [] : collectInputPaths();
  const payload = {
    upload_id: uploadedFile ? uploadedFile.upload_id : "",
    input_path: uploadedFile ? "" : (allInputPaths[0] || $("input-path").value.trim()),
    input_paths: allInputPaths,
    output_format: selectedFormat,
    title: $("disc-title").value.trim() || "OSM2RNSE",
    country: $("country").value,
    bbox: $("bbox-input").value.trim(),
    routing: $("opt-routing").checked,
    address_search: $("opt-search").checked,
    sds: $("opt-sds").checked,
    pois: $("opt-pois").checked,
    custom_pois: $("opt-pois").checked ? customPoisPayload() : [],
    tmc: $("opt-tmc").checked,
    tmc_lcl_path: $("opt-tmc").checked ? $("tmc-lcl-path").value.trim() : "",
    compress: $("opt-compress").checked,
    iso_backend: $("iso-backend").value,
    ...sdPayload(),
    output_dir: $("output-dir").value.trim(),
    output_name: $("output-name").value.trim(),
    voice: $("opt-voice").checked ? voicePayload() : null
  };

  try {
    const res = await fetch("/api/build", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload)
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || "Failed to start build");
    activeJobId = data.job_id;
    $("start-btn").disabled = true;
    $("cancel-btn").disabled = false;
    pollJob(activeJobId);
  } catch (err) {
    stopTicker();
    $("error-box").style.display = "block";
    $("error-box").textContent = err.message;
  }
}

function sdPayload() {
  const preset = $("sd-preset").value;
  const fit = $("opt-sd-fit-data").checked;
  if (preset === "compact") return { sd_fat_mb: 16, sd_fs: "fat16", sd_fit_data: fit };
  if (preset === "custom") return { sd_fat_mb: parseInt($("sd-fat-mb").value || "16", 10), sd_fs: "auto", sd_fit_data: fit };
  return { sd_card_gb: parseInt(preset, 10), sd_fs: "fat32", sd_fit_data: fit };
}

async function cancelBuild() {
  if (!activeJobId) return;
  $("cancel-btn").disabled = true;
  await fetch("/api/jobs/" + encodeURIComponent(activeJobId) + "/cancel", { method: "POST" });
}

let customPoiSets = [];
let customPoiPresets = [];
let cpoiDraftUploadId = "";
let cpoiDraftIconUploadId = "";
let cpoiDraftPreviewUrl = "";

function customPoisPayload() {
  return customPoiSets.map((s) => ({
    path: s.upload_id ? "" : s.path,
    upload_id: s.upload_id || "",
    name: s.name,
    icon: s.icon_upload_id ? "" : s.icon,
    icon_upload_id: s.icon_upload_id || ""
  }));
}

async function uploadSmallFile(file) {
  const res = await fetch("/api/upload", {
    method: "POST",
    headers: {
      "X-Filename": encodeURIComponent(file.name),
      "X-Output-Dir": encodeURIComponent($("output-dir") ? $("output-dir").value.trim() : "")
    },
    body: file
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "Upload failed");
  return data;
}

function renderCustomPoiList() {
  const ul = $("cpoi-list");
  if (!ul) return;
  ul.innerHTML = "";
  customPoiSets.forEach((s, idx) => {
    const li = document.createElement("li");
    li.className = "cpoi-item";
    const img = document.createElement("img");
    img.src = s.preview_url || "";
    img.alt = s.name;
    const nm = document.createElement("span");
    nm.className = "cpoi-item-name";
    nm.textContent = s.name;
    const cnt = document.createElement("span");
    cnt.className = "cpoi-item-count";
    cnt.textContent = `${s.poi_count} POIs`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "cpoi-remove";
    btn.textContent = "×";
    btn.setAttribute("aria-label", `Remove ${s.name}`);
    btn.addEventListener("click", () => {
      customPoiSets.splice(idx, 1);
      renderCustomPoiList();
      updateReadyPreview();
    });
    li.append(img, nm, cnt, btn);
    ul.appendChild(li);
  });
}

async function inspectCustomPoiDraft() {
  const pathVal = $("cpoi-path").value.trim();
  const iconVal = $("cpoi-icon").value || "purple-circle";
  if (!pathVal && !cpoiDraftUploadId) {
    const preset = customPoiPresets.find((p) => p.id === iconVal);
    if (preset && !cpoiDraftIconUploadId) {
      cpoiDraftPreviewUrl = preset.preview_url;
      $("cpoi-preview").src = preset.preview_url;
    }
    return null;
  }
  try {
    const data = await api("/api/custom-pois/inspect", {
      path: cpoiDraftUploadId ? "" : pathVal,
      upload_id: cpoiDraftUploadId,
      name: $("cpoi-name").value.trim(),
      icon: cpoiDraftIconUploadId ? "" : iconVal,
      icon_upload_id: cpoiDraftIconUploadId,
      index: customPoiSets.length
    });
    cpoiDraftPreviewUrl = data.preview_url;
    $("cpoi-preview").src = data.preview_url;
    if (!$("cpoi-name").value.trim() && data.suggested_name) {
      $("cpoi-name").value = data.suggested_name;
    }
    const sample = (data.sample_names || []).slice(0, 2).join(", ");
    $("cpoi-status").textContent = `${data.poi_count} POIs` + (sample ? ` · ${sample}` : "");
    return data;
  } catch (err) {
    $("cpoi-status").textContent = err.message;
    return null;
  }
}

async function initCustomPois() {
  const sel = $("cpoi-icon");
  if (!sel) return;
  try {
    const res = await fetch("/api/custom-pois/presets");
    if (res.ok) {
      const data = await res.json();
      customPoiPresets = data.presets || [];
      sel.innerHTML = "";
      customPoiPresets.forEach((p) => {
        const opt = document.createElement("option");
        opt.value = p.id;
        opt.textContent = p.label;
        sel.appendChild(opt);
      });
      if (customPoiPresets.length) {
        cpoiDraftPreviewUrl = customPoiPresets[0].preview_url;
        $("cpoi-preview").src = cpoiDraftPreviewUrl;
      }
    }
  } catch (_) {}

  $("cpoi-browse").addEventListener("click", async () => {
    try {
      const data = await api("/api/browse", { kind: "poi" });
      if (data.path) {
        cpoiDraftUploadId = "";
        $("cpoi-path").value = data.path;
        await inspectCustomPoiDraft();
      }
    } catch (err) {
      $("cpoi-status").textContent = err.message;
    }
  });
  $("cpoi-upload-btn").addEventListener("click", () => $("cpoi-file-input").click());
  $("cpoi-file-input").addEventListener("change", async () => {
    const f = $("cpoi-file-input").files[0];
    $("cpoi-file-input").value = "";
    if (!f) return;
    try {
      const up = await uploadSmallFile(f);
      cpoiDraftUploadId = up.upload_id;
      $("cpoi-path").value = up.filename;
      await inspectCustomPoiDraft();
    } catch (err) {
      $("cpoi-status").textContent = err.message;
    }
  });
  $("cpoi-path").addEventListener("change", () => {
    cpoiDraftUploadId = "";
    inspectCustomPoiDraft();
  });
  $("cpoi-icon").addEventListener("change", () => {
    cpoiDraftIconUploadId = "";
    inspectCustomPoiDraft();
  });
  $("cpoi-icon-upload-btn").addEventListener("click", () => $("cpoi-icon-input").click());
  $("cpoi-icon-input").addEventListener("change", async () => {
    const f = $("cpoi-icon-input").files[0];
    $("cpoi-icon-input").value = "";
    if (!f) return;
    try {
      const up = await uploadSmallFile(f);
      cpoiDraftIconUploadId = up.upload_id;
      $("cpoi-status").textContent = `Icon: ${up.filename}`;
      await inspectCustomPoiDraft();
    } catch (err) {
      $("cpoi-status").textContent = err.message;
    }
  });
  $("cpoi-add").addEventListener("click", async () => {
    if (customPoiSets.length >= 16) {
      $("cpoi-status").textContent = "Maximum 16 custom POI sets reached.";
      return;
    }
    const info = await inspectCustomPoiDraft();
    if (!info) return;
    customPoiSets.push({
      path: cpoiDraftUploadId ? "" : $("cpoi-path").value.trim(),
      upload_id: cpoiDraftUploadId,
      name: $("cpoi-name").value.trim() || info.suggested_name,
      icon: $("cpoi-icon").value || "purple-circle",
      icon_upload_id: cpoiDraftIconUploadId,
      poi_count: info.poi_count,
      preview_url: info.preview_url
    });
    cpoiDraftUploadId = "";
    cpoiDraftIconUploadId = "";
    $("cpoi-path").value = "";
    $("cpoi-name").value = "";
    const nextIdx = customPoiSets.length % Math.max(1, customPoiPresets.length);
    if (customPoiPresets[nextIdx]) {
      $("cpoi-icon").value = customPoiPresets[nextIdx].id;
      $("cpoi-preview").src = customPoiPresets[nextIdx].preview_url;
    }
    $("cpoi-status").textContent = `${customPoiSets.length} set(s) ready.`;
    renderCustomPoiList();
    updateReadyPreview();
  });
}

document.addEventListener("DOMContentLoaded", () => {
  loadDefaults();
  initMap();
  initVoice();
  initGeofabrik();
  initSdUpdater();
  initCustomPois();
  initHelpTips();
  $("lang-toggle").addEventListener("click", () => applyLang(currentLang === "en" ? "de" : "en"));

  document.querySelectorAll("#format-seg .chev-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      selectedFormat = btn.getAttribute("data-fmt");
      document.querySelectorAll("#format-seg .chev-btn").forEach((b) => {
        b.classList.remove("active");
        if (b.parentElement) b.parentElement.classList.remove("is-active");
      });
      btn.classList.add("active");
      if (btn.parentElement) btn.parentElement.classList.add("is-active");
      $("sd-fat-wrap").classList.toggle("hidden", selectedFormat === "iso");
      updateReadyPreview();
    });
  });

  $("sd-preset").addEventListener("change", () => {
    $("sd-fat-mb").classList.toggle("hidden", $("sd-preset").value !== "custom");
  });

  $("opt-routing").addEventListener("change", () => {
    if (!$("opt-routing").checked) {
      $("opt-search").checked = false;
      $("opt-search").disabled = true;
      $("opt-sds").checked = false;
      $("opt-sds").disabled = true;
    } else {
      $("opt-search").disabled = false;
      $("opt-sds").disabled = !$("opt-search").checked;
    }
    updateReadyPreview();
  });
  $("opt-search").addEventListener("change", () => {
    if (!$("opt-search").checked) {
      $("opt-sds").checked = false;
      $("opt-sds").disabled = true;
    } else {
      $("opt-sds").disabled = false;
    }
    updateReadyPreview();
  });
  $("opt-sds").addEventListener("change", updateReadyPreview);
  $("opt-pois").addEventListener("change", () => {
    $("cpoi-wrap").classList.toggle("hidden", !$("opt-pois").checked);
    updateReadyPreview();
  });
  $("opt-tmc").addEventListener("change", () => {
    $("tmc-lcl-wrap").classList.toggle("hidden", !$("opt-tmc").checked);
    updateReadyPreview();
  });
  $("tmc-lcl-browse").addEventListener("click", async () => {
    try {
      const data = await api("/api/browse", { kind: "tmc" });
      if (data.path) $("tmc-lcl-path").value = data.path;
    } catch (err) {
      $("error-box").style.display = "block";
      $("error-box").textContent = err.message;
    }
  });
  $("opt-compress").addEventListener("change", updateReadyPreview);
  $("iso-backend").addEventListener("change", updateReadyPreview);

  const dz = $("dropzone");
  const fi = $("file-input");
  $("upload-btn").addEventListener("click", () => fi.click());
  fi.addEventListener("change", () => { offerUpload(fi.files[0]); fi.value = ""; });
  $("browse-btn").addEventListener("click", browseLocalFile);
  $("upload-anyway").addEventListener("click", () => uploadSelectedFile(bigFile));
  dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("dragover"); });
  dz.addEventListener("dragleave", () => dz.classList.remove("dragover"));
  dz.addEventListener("drop", (e) => {
    e.preventDefault();
    dz.classList.remove("dragover");
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
      offerUpload(e.dataTransfer.files[0]);
    }
  });

  $("input-path").addEventListener("input", () => {
    if ($("input-path").value.trim()) uploadedFile = null;
    updateReadyPreview();
  });
  $("bbox-input").addEventListener("input", renderPresets);
  $("start-btn").addEventListener("click", startBuild);
  $("cancel-btn").addEventListener("click", cancelBuild);
  initProfilesAndMulti();
});

let extraInputPaths = [];
let savedProfiles = [];

function collectInputPaths() {
  const main = $("input-path").value.trim();
  const out = [];
  if (main) out.push(main);
  extraInputPaths.forEach((p) => { if (p && !out.includes(p)) out.push(p); });
  return out;
}

function renderExtraInputs() {
  const box = $("extra-inputs-list");
  if (!box) return;
  box.innerHTML = "";
  box.classList.toggle("hidden", extraInputPaths.length === 0);
  extraInputPaths.forEach((p, idx) => {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "fixture-chip";
    const base = p.split(/[\\/]/).pop() || p;
    chip.textContent = `+ ${base} ×`;
    chip.title = p;
    chip.addEventListener("click", () => {
      extraInputPaths.splice(idx, 1);
      renderExtraInputs();
    });
    box.appendChild(chip);
  });
}

function currentProfilePayload(name) {
  const rawBbox = $("bbox-input").value.trim();
  let parsedBbox = null;
  if (rawBbox) {
    const nums = rawBbox.split(",").map((s) => Number(s.trim()));
    if (nums.length === 4 && nums.every((n) => Number.isFinite(n)) && nums[0] < nums[2] && nums[1] < nums[3]) {
      parsedBbox = nums;
    }
  }
  return {
    name,
    input_paths: collectInputPaths(),
    output_format: selectedFormat,
    title: $("disc-title").value.trim() || "OSM2RNSE",
    country: $("country").value,
    bbox: parsedBbox,
    routing: $("opt-routing").checked,
    pois: $("opt-pois").checked,
    tmc: $("opt-tmc").checked,
    tmc_lcl_path: $("tmc-lcl-path").value.trim(),
    sds: $("opt-sds").checked,
    compress: $("opt-compress").checked,
    ...sdPayload(),
    sd_target: sdTarget(),
    custom_pois: customPoisPayload(),
    voice: $("opt-voice").checked ? voicePayload() : { mode: "none" }
  };
}

function applyProfile(prof) {
  if (!prof) return;
  uploadedFile = null;
  const paths = prof.input_paths || [];
  $("input-path").value = paths[0] || "";
  extraInputPaths = paths.slice(1);
  renderExtraInputs();
  if (prof.output_format && typeof setFormat === "function") setFormat(prof.output_format);
  if (prof.title) $("disc-title").value = prof.title;
  if (prof.country) $("country").value = prof.country;
  $("bbox-input").value = Array.isArray(prof.bbox) ? prof.bbox.join(",") : "";
  $("opt-routing").checked = prof.routing !== false;
  $("opt-pois").checked = prof.pois !== false;
  $("opt-tmc").checked = prof.tmc !== false;
  $("tmc-lcl-path").value = prof.tmc_lcl_path || "";
  $("opt-sds").checked = prof.sds !== false;
  $("opt-compress").checked = Boolean(prof.compress);
  if ($("opt-sd-fit-data")) $("opt-sd-fit-data").checked = Boolean(prof.sd_fit_data);
  if (prof.sd_fat_mb && $("sd-fat-mb")) $("sd-fat-mb").value = String(prof.sd_fat_mb);
  if (prof.sd_target) {
    if ($("sdu-device")) $("sdu-device").value = "";
    if ($("sdu-img")) $("sdu-img").value = prof.sd_target;
  }
  $("profile-note").textContent = `Loaded "${prof.name}"`;
  updateReadyPreview();
}

async function refreshProfileList(selectName) {
  try {
    const data = await api("/api/profiles");
    savedProfiles = data.profiles || [];
    const sel = $("profile-select");
    if (!sel) return;
    sel.innerHTML = '<option value="">— Saved profiles —</option>';
    savedProfiles.forEach((p) => {
      const opt = document.createElement("option");
      opt.value = p.name;
      opt.textContent = p.name + (p.input_paths && p.input_paths.length > 1 ? ` (${p.input_paths.length} maps)` : "");
      sel.appendChild(opt);
    });
    if (selectName) sel.value = selectName;
  } catch (_err) {}
}

function initProfilesAndMulti() {
  refreshProfileList();
  const addBtn = $("add-extra-input");
  if (addBtn) {
    addBtn.addEventListener("click", async () => {
      try {
        const data = await api("/api/browse", { kind: "osm" });
        if (data.path && !extraInputPaths.includes(data.path) && data.path !== $("input-path").value.trim()) {
          extraInputPaths.push(data.path);
          renderExtraInputs();
        }
      } catch (err) {
        $("error-box").style.display = "block";
        $("error-box").textContent = err.message;
      }
    });
  }
  const loadBtn = $("profile-load");
  if (loadBtn) loadBtn.addEventListener("click", () => {
    const p = savedProfiles.find((x) => x.name === $("profile-select").value);
    if (p) applyProfile(p);
  });
  const saveBtn = $("profile-save");
  if (saveBtn) saveBtn.addEventListener("click", async () => {
    const defName = $("profile-select").value || $("disc-title").value.trim() || "My Map";
    const name = window.prompt("Profile name:", defName);
    if (!name || !name.trim()) return;
    try {
      const res = await api("/api/profiles", currentProfilePayload(name.trim()));
      await refreshProfileList(res.profile.name);
      $("profile-note").textContent = `Saved "${res.profile.name}"`;
    } catch (err) {
      $("profile-note").textContent = err.message;
    }
  });
  const delBtn = $("profile-del");
  if (delBtn) delBtn.addEventListener("click", async () => {
    const name = $("profile-select").value;
    if (!name) return;
    try {
      await api("/api/profiles/delete", { name });
      await refreshProfileList("");
      $("profile-note").textContent = `Deleted "${name}"`;
    } catch (err) {
      $("profile-note").textContent = err.message;
    }
  });
  const refBtn = $("profile-refresh-sd");
  if (refBtn) refBtn.addEventListener("click", async () => {
    const name = $("profile-select").value;
    if (!name) { $("profile-note").textContent = "Select a saved profile first."; return; }
    const prof = savedProfiles.find((x) => x.name === name);
    const target = (prof && prof.sd_target) || sdTarget();
    if (!target) { $("profile-note").textContent = "Set an SD device or .img target first."; return; }
    if (!window.confirm(`Rebuild profile "${name}" and replace Partition 2 on:\n${target}\n\nPartition 1 (your MP3s) stays untouched.`)) return;
    $("error-box").style.display = "none";
    hasCompletedResult = false;
    jobStartedAt = performance.now();
    stopTicker();
    tickTimer = setInterval(() => {
      const sec = (performance.now() - jobStartedAt) / 1000;
      $("elapsed-text").textContent = sec.toFixed(2).padStart(5, "0") + " s";
    }, 80);
    try {
      const res = await api("/api/profiles/refresh-sd", { name, sd_target: target, confirm: true });
      activeJobId = res.job_id;
      $("start-btn").disabled = true;
      $("cancel-btn").disabled = false;
      pollJob(activeJobId);
    } catch (err) {
      stopTicker();
      $("profile-note").textContent = err.message;
    }
  });
}
</script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
