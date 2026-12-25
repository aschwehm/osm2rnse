"""GUI BBox map selector, font assets and Windows launchers."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
import urllib.request
from pathlib import Path

import pytest
from test_osm2rnse import _make_synthetic_pbf

from osm2rnse.gui import _INDEX_HTML, create_server

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def base_url(tmp_path: Path):
    server, state = create_server(host="127.0.0.1", port=0, project_root=tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def _get(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return resp.read()


def _post(url: str, data: bytes, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def test_font_assets_route(base_url: str) -> None:
    fonts = sorted((ROOT / "src/osm2rnse/assets/fonts").glob("*.woff2"))
    assert fonts
    for font in fonts:
        assert _get(f"{base_url}/assets/fonts/{font.name}") == font.read_bytes()


def test_html_has_map_selector() -> None:
    for needle in (
        'id="bbox-input"', 'id="bbox-presets"', 'id="bbox-map-btn"', 'id="bbox-dialog"',
        '<canvas id="bbox-canvas"', 'id="map-apply"', 'id="opt-pois"', "OpenStreetMap contributors",
    ):
        assert needle in _INDEX_HTML, needle
    # Online tiles are opt-in: the checkbox ships unchecked.
    assert '<input type="checkbox" id="map-online">' in _INDEX_HTML


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_inline_script_syntax_and_bbox_parsing(tmp_path: Path) -> None:
    script = _INDEX_HTML.split("<script>")[1].split("</script>")[0]
    check = """
    const assert = require("assert");
    assert.deepStrictEqual(parseBBox("7.78,49.80,7.95,49.89"), [7.78, 49.8, 7.95, 49.89]);
    for (const bad of ["", "1,2,3", "1,,3,4", "a,1,2,3", "8,49,7,50", "0,0,200,1"]) assert.strictEqual(parseBBox(bad), null, bad);
    assert.strictEqual(bboxKey("7.78,49.80,7.95,49.89"), bboxKey("7.78,49.8,7.95,49.89"));
    assert(Math.abs(unmercY(mercY(49.85)) - 49.85) < 1e-9);
    """
    js = tmp_path / "gui.js"
    js.write_text("globalThis.document = { addEventListener() {}, getElementById() {} };\n" + script + check, encoding="utf-8")
    subprocess.run(["node", str(js)], check=True)


def test_windows_launchers() -> None:
    bat = (ROOT / "scripts/osm2rnse-gui.bat").read_bytes()
    assert bat.count(b"\n") == bat.count(b"\r\n")
    text = bat.decode("ascii")
    for needle in (r".venv\Scripts\python.exe", "py -3", "-m osm2rnse.gui", "Python 3.11"):
        assert needle in text
    labels = {line[1:] for line in text.splitlines() if line.startswith(":")}
    targets = {line.split("goto ")[1] for line in text.splitlines() if "goto " in line}
    assert targets <= labels

    ps1 = (ROOT / "scripts/build_windows_exe.ps1").read_text(encoding="ascii")
    assert "PyInstaller" in ps1 and "*.woff2;osm2rnse/assets/fonts" in ps1
    if shutil.which("pwsh"):
        cmd = "$e=$null;[void][System.Management.Automation.Language.Parser]::ParseFile($args[0],[ref]$null,[ref]$e);exit $e.Count"
        subprocess.run(["pwsh", "-NoProfile", "-Command", f"& {{{cmd}}} '{ROOT / 'scripts/build_windows_exe.ps1'}'"], check=True)


def test_pure_iso_build_with_map_bbox(base_url: str, tmp_path: Path) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    up = _post(f"{base_url}/api/upload", pbf.read_bytes(), {"X-Filename": "mini.osm.pbf"})
    body = {
        "upload_id": up["upload_id"],
        "bbox": "7.0,49.0,8.5,50.5",  # same format the Apply button writes
        "iso_backend": "pure",
        "output_dir": str(tmp_path / "out"),
        "output_name": "bbox_map",
    }
    job = _post(f"{base_url}/api/build", json.dumps(body).encode(), {"Content-Type": "application/json"})
    events = _get(f"{base_url}/api/events/{job['job_id']}").decode()
    snap = json.loads(events.strip().split("data: ")[-1])
    assert snap["status"] == "completed", snap["error"]
    assert (tmp_path / "out/bbox_map.iso").read_bytes()[0x8001:0x8006] == b"CD001"
