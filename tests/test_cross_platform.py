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


def test_gui_rejects_dns_rebinding_host_header(tmp_path: Path) -> None:
    import http.client
    import threading

    srv, _state = gui.create_server("127.0.0.1", 0, project_root=tmp_path)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/api/defaults", headers={"Host": "evil.example.com:8765"})
        resp = conn.getresponse()
        assert resp.status == 403
        conn.close()

        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn2.request("GET", "/api/defaults", headers={"Host": f"127.0.0.1:{port}"})
        resp2 = conn2.getresponse()
        assert resp2.status == 200
        conn2.close()
    finally:
        srv.shutdown()
        srv.server_close()


def test_frozen_user_data_dir_and_clean_subprocess_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from osm2rnse import voice_tts, workdir

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/tmp/_MEI123")
    monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", "/usr/lib")
    env = workdir.clean_subprocess_env()
    assert env["LD_LIBRARY_PATH"] == "/usr/lib"

    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    env2 = workdir.clean_subprocess_env()
    assert "LD_LIBRARY_PATH" not in env2

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "linux")
    assert voice_tts.default_root() == tmp_path / "osm2rnse"

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(sys, "platform", "win32")
    assert voice_tts.default_root() == tmp_path / "osm2rnse"


def test_sd_updater_detects_swapped_card_fingerprint(tmp_path: Path) -> None:
    from osm2rnse import sd_updater

    iso1 = tmp_path / "a.iso"
    iso1.write_bytes(b"\x00" * (16 * 2048) + b"\x01CD001" + b"\x00" * (2048 - 6) + b"\x00" * (4 * 2048))
    img = tmp_path / "card.img"
    sd_builder.build_sd_image(iso1, img, fat_mb=16, fs="fat16")
    info = sd_updater.inspect_sd_target(img)
    assert info.mbr_fingerprint
    with pytest.raises(sd_updater.SdUpdateError, match="changed since it was checked"):
        sd_updater.update_sd_partition2(img, iso1, expected_fingerprint="0000000000000000")
