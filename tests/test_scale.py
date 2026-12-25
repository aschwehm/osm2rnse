"""Large regions: 16-bit limits, compact point storage, worker processes and temporary files. No fixtures needed."""

from __future__ import annotations

import json
import math
import multiprocessing
import random
import struct
import subprocess
import sys
import threading
import urllib.error
import urllib.request
import zlib
from pathlib import Path

import pytest
from test_osm2rnse import _encode_svarint, _make_synthetic_pbf, _pb_bytes, _pb_varint, _town_grid

from osm2rnse import gui
from osm2rnse.index_writer import NearestPoint
from osm2rnse.iso_builder import compress_disc_files
from osm2rnse.kiwi_geo import ClippedBgLine, ClippedPlace, ClippedPolygon, ClippedRoad, ParcelData, tile_dataset
from osm2rnse.kiwi_writer import (
    LOG_SIZE,
    MAX_PARCEL_BYTES,
    ParcelTooLarge,
    build_background_frame,
    build_kiwi_disc_files,
    build_parcel_bytes_with_links,
    build_road_frame_with_links,
)
from osm2rnse.osm_reader import AddressPoint, PolygonFeature, read_osm
from osm2rnse.parallel import LonLatArray, PointArray, WorkerPool
from osm2rnse.workdir import WORK_DIR_NAME, WorkDir, work_dir

ROOT = Path(__file__).resolve().parent.parent


def _parcel(**features) -> ParcelData:
    return ParcelData(
        level=2, gx=636, gy=598, ll_lon=7.84375, ll_lat=49.833333,
        bsmr_idx=0, blk_idx=0, par_idx=0, px=0, py=0, **features,
    )  # fmt: skip


def _blob(rnd: random.Random, radius: int, n: int = 40) -> list[tuple[int, int]]:
    x, y = rnd.randrange(radius, 4096 - radius), rnd.randrange(radius, 4096 - radius)
    half = [(x - radius + 2 * radius * i // n, y - rnd.randrange(1, radius)) for i in range(n)]
    return [*half, *((px, 2 * y - py) for px, py in reversed(half))]


def _polygons(n: int) -> list[ClippedPolygon]:
    rnd = random.Random(1)
    return [ClippedPolygon(points=_blob(rnd, 60), code=0x0120, slot=3) for _ in range(n)]


def _roads(n: int, **kw) -> list[ClippedRoad]:
    rnd = random.Random(2)
    out = []
    for _ in range(n):
        x, y = rnd.randrange(3900), rnd.randrange(3900)
        out.append(ClippedRoad([(x, y), (x + 90, y + 40), (x + 150, y + 170)], 4, 7, False, False, False, **kw))
    return out


def test_frames_refuse_to_overflow_16_bit_offsets() -> None:
    # The .exe v0.0.2a stopped here with struct.error: 'H' format requires 0 <= number <= 65535
    with pytest.raises(ParcelTooLarge):
        build_background_frame(_polygons(1200), [])
    lines = [ClippedBgLine(points=p.points, code=0x0200, slot=9) for p in _polygons(1200)]
    with pytest.raises(ParcelTooLarge):
        build_background_frame([], lines)
    with pytest.raises(ParcelTooLarge):
        build_road_frame_with_links(_roads(3000), routable=True)


@pytest.mark.parametrize("routable", [False, True])
def test_overfull_parcels_are_thinned_out_by_importance(routable: bool) -> None:
    big = ClippedPolygon(points=[(0, 0), (4096, 0), (4096, 4096), (0, 4096)], code=0x0120, slot=3)
    main = ClippedRoad([(0, 10), (4000, 10)], 12, 0, False, False, False, name="A 1")
    street = ClippedRoad([(5, 50), (25, 50)], 4, 7, False, False, False, name="Gasse")
    places = [ClippedPlace(x=5, y=5, name=f"Weiler {i}", place="hamlet") for i in range(3000)]
    places.append(ClippedPlace(x=9, y=9, name="Mainz", place="city"))
    pdata = _parcel(polygons=[*_polygons(1500), big], roads=[*_roads(4000), street, main], places=places)
    raw, trimmed, links, _next = build_parcel_bytes_with_links(pdata, routable=routable, country_codes=(3,))
    assert trimmed
    assert MAX_PARCEL_BYTES * 0.9 < len(raw) <= MAX_PARCEL_BYTES  # the space is used
    assert len(raw) % LOG_SIZE == 0
    assert b"Mainz".upper() in raw.upper()
    background = raw.count(struct.pack(">H", 0x0120))
    assert background >= 40  # areas keep a share next to the roads
    if routable:
        assert {"A 1", "Gasse"} <= {lnk.name for lnk in links}  # named before unnamed roads of the same class
        assert [lnk.link_id for lnk in links] == sorted(lnk.link_id for lnk in links)
    # Offsets and sizes of the three data frames stay inside the parcel
    base = struct.unpack_from(">H", raw, 0)[0] * 2
    assert 0 < base < len(raw)


def test_only_small_areas_go_if_that_is_enough() -> None:
    pdata = _parcel(polygons=_polygons(2000), roads=_roads(200))
    raw, trimmed, links, _next = build_parcel_bytes_with_links(pdata, routable=True)
    assert trimmed and len(links) == 200 and len(raw) <= MAX_PARCEL_BYTES


def test_dense_area_builds_a_whole_disc() -> None:
    ds = _town_grid()
    rnd = random.Random(3)
    for _ in range(2500):  # star-shaped woods of about 150 m in one town
        x, y = 7.80 + rnd.random() * 0.02, 49.83 + rnd.random() * 0.012
        ring = [(math.tau * i / 40, 1e-3 * (1 + i % 2)) for i in range(40)]
        ring = [(x + r * math.cos(a), y + 0.6 * r * math.sin(a)) for a, r in ring]
        ds.polygons.append(PolygonFeature([[*ring, ring[0]]], "forest"))
    alldata, files, stats = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, country="DE", dataset=ds)
    assert stats.trimmed_parcels > 0 and stats.max_parcel_bytes <= MAX_PARCEL_BYTES
    assert alldata and files["REGION.KWI"]


def test_point_arrays_behave_like_lists() -> None:
    pts = [(1, -2), (300000000, 4), (5, 6)]
    arr = PointArray.of(pts)
    assert list(arr) == pts and arr == pts and len(arr) == 3
    assert (arr[0], arr[-1], arr[1:]) == (pts[0], pts[-1], pts[1:])
    with pytest.raises(IndexError):
        arr[3]
    deg = LonLatArray.of([(78662000, 498454000)])
    assert deg[0] == pytest.approx((7.8662, 49.8454), abs=1e-12) and list(deg) == [deg[0]]
    assert len(arr.raw) == 8 * len(arr)


def _pbf_blob(*groups: bytes, strings: tuple[str, ...] = ("",)) -> bytes:
    table = b"".join(_pb_bytes(1, s.encode()) for s in strings)
    block = _pb_bytes(1, table) + b"".join(_pb_bytes(2, g) for g in groups)
    blob = _pb_varint(2, len(block)) + _pb_bytes(3, zlib.compress(block))
    head = _pb_bytes(1, b"OSMData") + _pb_varint(3, len(blob))
    return struct.pack(">I", len(head)) + head + blob


def _deltas(values: list[int]) -> bytes:
    return b"".join(_encode_svarint(v - p) for v, p in zip(values, [0, *values]))


@pytest.mark.parametrize("workers", [1, 2])
def test_pbf_reader_finds_nodes_in_any_order(tmp_path: Path, workers: int) -> None:
    """Node IDs are unsorted across blobs, negative or beyond 32 bits, dense or plain; one node is missing."""
    rnd = random.Random(4)
    ids = [*range(-50, 0), *range(1, 900), *(2**33 + i for i in range(50))]
    rnd.shuffle(ids)
    pos = {i: (rnd.randrange(70_000_000, 80_000_000), rnd.randrange(490_000_000, 500_000_000)) for i in ids}
    blobs = []
    for start in range(0, len(ids), 200):
        part = sorted(ids[start : start + 200])
        dense, plain = part[:150], part[150:]
        group = _pb_bytes(1, _deltas(dense)) + _pb_bytes(8, _deltas([pos[i][1] for i in dense]))
        group += _pb_bytes(9, _deltas([pos[i][0] for i in dense]))
        nodes = b"".join(
            _pb_bytes(1, b"\x08" + _encode_svarint(i) + b"\x40" + _encode_svarint(pos[i][1]) + b"\x48" + _encode_svarint(pos[i][0]))
            for i in plain
        )
        blobs.append(_pbf_blob(_pb_bytes(2, group), nodes))
    want, ways = [], b""
    for w in range(120):
        refs = rnd.sample(ids, 6)
        if w == 7:
            refs.insert(3, 123456789)  # not in the file, so this way is left out
        else:
            want.append([(pos[i][0] / 1e7, pos[i][1] / 1e7) for i in refs])
        way = _pb_varint(1, w + 1) + _pb_bytes(2, b"\x01") + _pb_bytes(3, b"\x02") + _pb_bytes(8, _deltas(refs))
        ways += _pb_bytes(3, way)
    blobs.append(_pbf_blob(ways, strings=("", "highway", "residential")))
    path = tmp_path / "nodes.osm.pbf"
    path.write_bytes(b"".join(blobs))
    with WorkerPool(workers) as pool:
        roads = read_osm(path, pool=pool).roads
    assert len(roads) == len(want)
    for road, points in zip(roads, want):
        assert [c for p in road.coords for c in p] == pytest.approx([c for p in points for c in p], abs=1e-9)


def test_two_workers_write_the_same_disc() -> None:
    def build(workers: int) -> dict[str, bytes]:
        ds = _town_grid()
        rnd = random.Random(5)
        for i, road in enumerate(ds.roads):
            road.name = f"Straße {i % 40}"
        ds.addresses = [
            AddressPoint(7.6 + rnd.random() * 0.35, 49.75 + rnd.random() * 0.2, f"Straße {i % 40}", str(i % 90 + 1))
            for i in range(600)
        ]
        with WorkerPool(workers) as pool:
            assert pool.workers == workers
            tiled = tile_dataset(ds, pool=pool)
            alldata, files, _stats = build_kiwi_disc_files(
                tiled, bbox=ds.bbox, country="DE", dataset=ds, pool=pool
            )
            alldata, files, _comp = compress_disc_files(alldata, files, pool=pool)
        return {"ALLDATA.KWI": alldata, **files}

    one, two = build(1), build(2)
    assert one.keys() == two.keys()
    assert [name for name in one if one[name] != two[name]] == []


def test_small_inputs_start_no_processes() -> None:
    with WorkerPool(None, input_bytes=1000) as pool:
        assert pool.workers == 1
        assert list(pool.map(abs, [-1, 2])) == [1, 2]
    assert not multiprocessing.active_children()


def test_nearest_point_equals_a_full_search() -> None:
    rnd = random.Random(6)
    for n in (1, 5, 400):
        pts = [(rnd.uniform(49, 51), rnd.uniform(6, 8.5)) for _ in range(n)]
        near = NearestPoint(pts)
        for _ in range(100):
            y, x, k = rnd.uniform(48.8, 51.2), rnd.uniform(5.8, 8.7), rnd.choice((0.64, 1.0))
            best = min(range(n), key=lambda i: ((y - pts[i][0]) ** 2 + ((x - pts[i][1]) * k) ** 2, i))
            assert near.find(y, x, k) == best


def test_stale_work_directories_are_removed(tmp_path: Path) -> None:
    # A process that is killed leaves its directory; one that still runs keeps it
    code = f"""
import os, sys; sys.path.insert(0, {str(ROOT / "src")!r})
from pathlib import Path
from osm2rnse.workdir import WorkDir
work = WorkDir(Path({str(tmp_path)!r})); (work.path / "disc.iso").write_bytes(b"x"); os._exit(1)
"""
    subprocess.run([sys.executable, "-c", code], check=False)
    (stale,) = (p for p in (tmp_path / WORK_DIR_NAME).iterdir() if p.is_dir())
    live = WorkDir(tmp_path)
    assert not stale.exists() and live.path.is_dir()
    with work_dir(tmp_path) as other:
        assert live.path.is_dir() and other.parent == live.path.parent
    live.close()
    assert not (tmp_path / WORK_DIR_NAME).exists()


@pytest.fixture
def served(tmp_path: Path):
    server, state = gui.create_server(host="127.0.0.1", port=0, project_root=tmp_path)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", state
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def _post(url: str, data: bytes, headers: dict[str, str] | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def test_browse_returns_the_real_path(served, tmp_path: Path, monkeypatch) -> None:
    base, _state = served
    pbf = tmp_path / "Rheinland-Pfalz größer.osm.pbf"
    pbf.write_bytes(b"12345")
    monkeypatch.setattr(gui, "pick_local_file", lambda: str(pbf))
    assert _post(f"{base}/api/browse", b"{}") == {"path": str(pbf), "size_bytes": 5}
    assert not list(tmp_path.rglob(f"{WORK_DIR_NAME}/*"))  # nothing was copied
    monkeypatch.setattr(gui, "pick_local_file", lambda: "")
    assert _post(f"{base}/api/browse", b"{}") == {"path": "", "size_bytes": 0}

    def unavailable() -> str:
        raise OSError("No file dialog available here")

    monkeypatch.setattr(gui, "pick_local_file", unavailable)
    for headers, status in (({"Content-Type": "application/json"}, 400), ({"Content-Type": "text/plain"}, 415)):
        with pytest.raises(urllib.error.HTTPError) as err:
            _post(f"{base}/api/browse", b"{}", headers)
        assert err.value.code == status


def test_file_dialog_falls_back(monkeypatch) -> None:
    def fail(*_args) -> str:
        raise OSError("no display")

    monkeypatch.setattr(gui, "_run_tk_dialog", fail)
    monkeypatch.setattr(gui, "_run_dialog_command", lambda cmd, cancelled: "/maps/x.gpkg")
    monkeypatch.setattr(gui.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert gui.pick_local_file() == "/maps/x.gpkg"
    monkeypatch.setattr(gui, "_run_dialog_command", fail)
    with pytest.raises(OSError, match="enter the path"):
        gui.pick_local_file()


def test_uploads_stay_next_to_the_output_and_are_deleted(served, tmp_path: Path) -> None:
    base, state = served
    out_dir = tmp_path / "Karten"
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    headers = {"X-Filename": pbf.name, "X-Output-Dir": urllib.request.quote(str(out_dir))}
    uid = _post(f"{base}/api/upload", pbf.read_bytes(), headers)["upload_id"]
    copy = state.uploads[uid]
    assert copy.is_relative_to(out_dir / WORK_DIR_NAME) and copy.read_bytes() == pbf.read_bytes()
    body = {"upload_id": uid, "output_dir": str(out_dir), "output_name": "m", "iso_backend": "pure", "output_format": "both"}
    job = _post(f"{base}/api/build", json.dumps(body).encode())
    with urllib.request.urlopen(f"{base}/api/events/{job['job_id']}", timeout=60) as resp:
        snap = json.loads(resp.read().decode().strip().split("data: ")[-1])
    assert snap["status"] == "completed", snap["error"]
    assert not copy.exists() and uid not in state.uploads
    state.cleanup()
    assert not (out_dir / WORK_DIR_NAME).exists()
    assert (out_dir / "m.iso").is_file()


def test_gui_has_browse_button_and_size_hint() -> None:
    for needle in ('id="browse-btn"', "/api/browse", "200 * 1024 * 1024", 'id="upload-anyway"'):
        assert needle in gui._INDEX_HTML, needle


def test_frozen_exe_can_start_workers() -> None:
    ps1 = (ROOT / "scripts/build_windows_exe.ps1").read_text(encoding="ascii")
    assert ps1.index("multiprocessing.freeze_support()") < ps1.index("from osm2rnse.gui import main")
    for module in ("cli", "gui"):
        body = (ROOT / f"src/osm2rnse/{module}.py").read_text(encoding="utf-8").split("def main(")[1]
        assert "freeze_support()" in body.splitlines()[1]
