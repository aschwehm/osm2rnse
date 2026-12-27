"""Cross-platform packaging & runtime compatibility tests (macOS, Windows ARM64, Linux AppImage)."""

from __future__ import annotations

import io
import multiprocessing
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from osm2rnse import gui, parallel, sd_builder


def test_worker_pool_uses_spawn_on_darwin_and_frozen(monkeypatch: pytest.MonkeyPatch) -> None:
    chosen: list[str] = []

    class _FakePool:
        def __init__(self, max_workers: int, mp_context: object = None) -> None:
            self.max_workers = max_workers

        def shutdown(self, cancel_futures: bool = False) -> None:
            return None

    def fake_get_context(method: str) -> object:
        chosen.append(method)
        return SimpleNamespace(set_forkserver_preload=lambda _mods: None)

    monkeypatch.setattr(multiprocessing, "get_all_start_methods", lambda: ["fork", "spawn", "forkserver"])
    monkeypatch.setattr(multiprocessing, "get_context", fake_get_context)
    monkeypatch.setattr(parallel, "ProcessPoolExecutor", _FakePool)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delattr(sys, "frozen", raising=False)
    with parallel.WorkerPool(2) as pool:
        pool._start()

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    with parallel.WorkerPool(2) as pool:
        pool._start()

    monkeypatch.delattr(sys, "frozen", raising=False)
    with parallel.WorkerPool(2) as pool:
        pool._start()

    assert chosen == ["spawn", "spawn", "forkserver"]


def test_pick_local_file_prefers_osascript_on_macos(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(gui.os, "name", "posix")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(gui.shutil, "which", lambda name: "/usr/bin/osascript" if name == "osascript" else None)

    def fake_run(cmd: list[str], cancelled: int) -> str:
        calls.append(cmd)
        assert cancelled == 1
        return "/Users/test/map.osm.pbf"

    monkeypatch.setattr(gui, "_run_dialog_command", fake_run)
    assert gui.pick_local_file('Pick "OSM" map') == "/Users/test/map.osm.pbf"
    assert calls and calls[0][0] == "osascript"
    assert 'Pick \\"OSM\\" map' in calls[0][2]


def test_resolve_font_asset_uses_meipass_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bundle_fonts = tmp_path / "osm2rnse" / "assets" / "fonts"
    bundle_fonts.mkdir(parents=True)
    target = bundle_fonts / "custom-test.woff2"
    target.write_bytes(b"wOF2")
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert gui._resolve_font_asset("custom-test.woff2") == target
    assert gui._resolve_font_asset("oxanium-latin.woff2") is not None


def test_mark_sparse_is_safe_noop_on_non_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    sd_builder._mark_sparse(io.BytesIO())
