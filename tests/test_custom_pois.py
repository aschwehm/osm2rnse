"""Unit and integration tests for custom POIs with custom coloured icons (Feature 4)."""

from __future__ import annotations

import base64
import json
import struct
import threading
import urllib.request
import zlib
from pathlib import Path

import pytest
from test_osm2rnse import _make_synthetic_pbf

from osm2rnse.cli import main as cli_main
from osm2rnse.custom_pois import (
    ALL_ICON_PRESETS,
    CUSTOM_GROUP_CODE,
    MAX_CUSTOM_CATEGORIES,
    CustomPoiEntry,
    CustomPoiSet,
    RgbaImage,
    _split_cli_spec,
    custom_category_code,
    decode_bmp,
    decode_icon_bytes,
    decode_png,
    encode_png_rgba,
    load_custom_pois,
    load_custom_pois_bytes,
    merge_custom_pois,
    parse_custom_poi_cli_specs,
    resize_rgba,
    resolve_icon_spec,
)
from osm2rnse.gui import _INDEX_HTML, create_server
from osm2rnse.osm_reader import OsmDataset, PlaceFeature, PoiFeature
from osm2rnse.poi_writer import build_poi_index_files
from osm2rnse.verpara_writer import (
    DEFAULT_POI_ICONS,
    PALETTE_COLORS,
    build_verpara_kwi,
    render_custom_icon_preview_png,
)


def _png_chunk(ctype: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)


def _make_indexed_png() -> bytes:
    """Create a tiny 2x2 indexed PNG (color type 3) with PLTE and tRNS."""
    ihdr = struct.pack(">IIBBBBB", 2, 2, 8, 3, 0, 0, 0)
    plte = bytes([255, 0, 0, 0, 255, 0, 0, 0, 255])  # 0=red, 1=green, 2=blue
    trns = bytes([255, 128, 0])  # red opaque, green half, blue transparent
    raw = bytes([0, 0, 1, 0, 2, 0])  # row0: [0,1], row1: [2,0]
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"PLTE", plte)
        + _png_chunk(b"tRNS", trns)
        + _png_chunk(b"IDAT", zlib.compress(raw))
        + _png_chunk(b"IEND", b"")
    )


def _make_filtered_rgb_png() -> bytes:
    """Create a 3x2 8-bit RGB PNG using Sub (1) and Paeth (4) scanline filters."""
    ihdr = struct.pack(">IIBBBBB", 3, 2, 8, 2, 0, 0, 0)
    # Row 0 actual: (10,20,30), (30,40,50), (60,70,80) -> Sub filter: (10,20,30), (20,20,20), (30,30,30)
    row0 = bytes([1, 10, 20, 30, 20, 20, 20, 30, 30, 30])
    # Row 1 actual: (10,20,30), (30,40,50), (60,70,80) -> Up filter (type 2) with all zeros
    row1 = bytes([2, 0, 0, 0, 0, 0, 0, 0, 0, 0])
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(row0 + row1))
        + _png_chunk(b"IEND", b"")
    )


def _make_bmp_24(w: int, h: int, rgb: tuple[int, int, int]) -> bytes:
    """Create an uncompressed 24-bit bottom-up BMP."""
    row_stride = ((w * 24 + 31) // 32) * 4
    pixel_data = bytearray()
    b, g, r = rgb[2], rgb[1], rgb[0]
    for _ in range(h):
        row = bytes([b, g, r]) * w
        pixel_data.extend(row.ljust(row_stride, b"\x00"))
    file_size = 54 + len(pixel_data)
    fh = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    ih = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(pixel_data), 2835, 2835, 0, 0)
    return fh + ih + bytes(pixel_data)


def _make_bmp_32_topdown(w: int, h: int, rgba: tuple[int, int, int, int]) -> bytes:
    """Create an uncompressed 32-bit top-down BGRA BMP."""
    r, g, b, a = rgba
    pixel_data = bytes([b, g, r, a]) * (w * h)
    file_size = 54 + len(pixel_data)
    fh = struct.pack("<2sIHHI", b"BM", file_size, 0, 0, 54)
    ih = struct.pack("<IiiHHIIiiII", 40, w, -h, 1, 32, 0, len(pixel_data), 2835, 2835, 0, 0)
    return fh + ih + pixel_data


def _parse_verpara_palette_and_icon_codes(blob: bytes) -> tuple[list[int], list[int]]:
    """Parse VERPARA.KWI section 1 palette 2 and layer-0 icon category codes."""
    s1_off_w = struct.unpack_from(">I", blob, 0x2C)[0]
    s1_off = s1_off_w * 2
    ic_off_w = struct.unpack_from(">I", blob, s1_off + 20)[0]
    pal_base = s1_off + 28
    # Palette 2 is the icon color palette
    pal2 = list(struct.unpack_from(">256I", blob, pal_base + 2 * 256 * 4))
    ic_base = s1_off + ic_off_w * 2
    # First group entry starts at ic_base + 6
    n_codes = struct.unpack_from(">H", blob, ic_base + 6 + 16)[0]
    codes = list(struct.unpack_from(f">{n_codes}H", blob, ic_base + 6 + 18))
    return pal2, codes


# ---------------------------------------------------------------------------
# 1. CSV / GPX / GeoJSON parsing tests
# ---------------------------------------------------------------------------


def test_csv_parsing_comma_semicolon_bom_and_headerless() -> None:
    bom_csv = (
        "\ufeffname;lat;lon;street;phone;category\n"
        "Alpha Spot;49.8458;7.8668;Hauptstr 1;+49671111;Favs\n"
        "Bad Coord;999;7.8;Invalid;;\n"
    ).encode("utf-8")
    pois = load_custom_pois_bytes(bom_csv, "spots.csv")
    assert len(pois) == 1
    assert pois[0].name == "Alpha Spot"
    assert pois[0].lat == pytest.approx(49.8458)
    assert pois[0].lon == pytest.approx(7.8668)
    assert pois[0].address == "Hauptstr 1"
    assert pois[0].phone == "+49671111"
    assert pois[0].category == "Favs"

    # Headerless CSV (name,lat,lon)
    raw = b"Quick Pin,49.85,7.87\n"
    pois2 = load_custom_pois_bytes(raw, "raw.csv")
    assert len(pois2) == 1 and pois2[0].name == "Quick Pin"


def test_gpx_and_geojson_parsing() -> None:
    gpx = (
        b'<?xml version="1.0" encoding="UTF-8"?>'
        b'<gpx xmlns="http://www.topografix.com/GPX/1/1" version="1.1">'
        b'<wpt lat="49.846" lon="7.865"><name>Charger One</name><desc>Salinenstr 5</desc></wpt>'
        b"</gpx>"
    )
    gpx_pois = load_custom_pois_bytes(gpx, "chargers.gpx")
    assert len(gpx_pois) == 1
    assert gpx_pois[0].name == "Charger One"
    assert gpx_pois[0].address == "Salinenstr 5"

    geojson = json.dumps(
        {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [7.867, 49.844]},
                    "properties": {"name": "Photo Point", "phone": "+491234", "street": "Ring 2"},
                },
                {
                    "type": "Feature",
                    "geometry": {"type": "LineString", "coordinates": [[7.8, 49.8], [7.9, 49.9]]},
                    "properties": {"name": "Ignored Line"},
                },
            ],
        }
    ).encode("utf-8")
    gj_pois = load_custom_pois_bytes(geojson, "points.geojson")
    assert len(gj_pois) == 1
    assert gj_pois[0].name == "Photo Point"
    assert gj_pois[0].lat == pytest.approx(49.844)
    assert gj_pois[0].lon == pytest.approx(7.867)
    assert gj_pois[0].phone == "+491234"


# ---------------------------------------------------------------------------
# 2. Pure-Python PNG / BMP decoding & resizing tests
# ---------------------------------------------------------------------------


def test_png_encode_decode_roundtrip_and_indexed_and_filters() -> None:
    src = RgbaImage(2, 2, bytes([255, 0, 0, 255, 0, 255, 0, 128, 0, 0, 255, 0, 12, 34, 56, 255]))
    decoded = decode_png(encode_png_rgba(src))
    assert decoded == src

    idx_img = decode_png(_make_indexed_png())
    assert (idx_img.width, idx_img.height) == (2, 2)
    assert list(idx_img.pixels[:4]) == [255, 0, 0, 255]
    assert list(idx_img.pixels[4:8]) == [0, 255, 0, 128]
    assert list(idx_img.pixels[8:12]) == [0, 0, 255, 0]

    flt_img = decode_png(_make_filtered_rgb_png())
    assert (flt_img.width, flt_img.height) == (3, 2)
    assert list(flt_img.pixels[8:12]) == [60, 70, 80, 255]
    assert list(flt_img.pixels[20:24]) == [60, 70, 80, 255]


def test_bmp_24_and_32_decoding_and_resize() -> None:
    b24 = decode_bmp(_make_bmp_24(4, 3, (120, 40, 200)))
    assert (b24.width, b24.height) == (4, 3)
    assert list(b24.pixels[:4]) == [120, 40, 200, 255]

    b32 = decode_icon_bytes(_make_bmp_32_topdown(4, 4, (10, 200, 50, 180)))
    assert (b32.width, b32.height) == (4, 4)
    assert list(b32.pixels[:4]) == [10, 200, 50, 180]

    down = resize_rgba(b32, 2, 2)
    assert (down.width, down.height) == (2, 2)
    assert list(down.pixels[:4]) == [10, 200, 50, 180]
    up = resize_rgba(down, 6, 6)
    assert (up.width, up.height) == (6, 6)
    assert list(up.pixels[:4]) == [10, 200, 50, 180]


# ---------------------------------------------------------------------------
# 3. VERPARA.KWI sprite quantization & backwards compatibility
# ---------------------------------------------------------------------------


def test_verpara_backwards_compatible_and_custom_icons() -> None:
    baseline = build_verpara_kwi()
    assert build_verpara_kwi(custom_icons=None) == baseline
    assert build_verpara_kwi(custom_icons={}) == baseline

    # Build a multi-colour 24x24 RGBA image (> 6 distinct colours + transparent corners)
    w = h = 24
    px = bytearray(w * h * 4)
    for y in range(h):
        for x in range(w):
            if (x - 11.5) ** 2 + (y - 11.5) ** 2 <= 10.5**2:
                idx = (y * w + x) * 4
                px[idx : idx + 4] = bytes(((x * 11) % 256, (y * 11) % 256, 180, 255))
    custom_img = RgbaImage(w, h, bytes(px))

    c1 = custom_category_code(0)
    c2 = custom_category_code(1)
    c3 = custom_category_code(2)
    blob = build_verpara_kwi(
        custom_icons={
            c1: "purple-circle",
            c2: "circle:#12AB34",
            c3: custom_img,
        }
    )
    assert len(blob) % 2048 == 0
    pal2, codes = _parse_verpara_palette_and_icon_codes(blob)
    # First 6 palette colors must remain untouched
    assert pal2[:6] == PALETTE_COLORS
    # Purple (0x8A2BE2) and #12AB34 must be allocated in slots 6..255
    assert 0x8A2BE2 in pal2[6:]
    assert 0x12AB34 in pal2[6:]
    # All default + custom codes present in sorted order
    assert codes == sorted([*DEFAULT_POI_ICONS.keys(), c1, c2, c3])

    # Preview PNG helper produces a valid 52x54 RGBA PNG
    preview_png = render_custom_icon_preview_png("purple-circle")
    preview_img = decode_png(preview_png)
    assert (preview_img.width, preview_img.height) == (52, 54)


# ---------------------------------------------------------------------------
# 4. POI index integration (ARGSR / ARSSR / POIDT / POISR)
# ---------------------------------------------------------------------------


def _mini_dataset() -> OsmDataset:
    return OsmDataset(
        places=[PlaceFeature(lon=7.8662, lat=49.8454, name="Bad Kreuznach", place="town", population=50000)],
        pois=[PoiFeature(lon=7.8660, lat=49.8450, name="Cafe Central", ctgy=0x1080)],
        bbox=(7.80, 49.80, 7.92, 49.89),
    )


def test_poi_indices_include_custom_categories_and_keep_baseline() -> None:
    ds_base = _mini_dataset()
    files_base, stats_base = build_poi_index_files(ds_base, countries=("DE",))
    assert stats_base.pois == 1
    assert b"Eigene Ziele" not in files_base["IDX/ARGSR001.IDX"]

    ds_custom = _mini_dataset()
    csets = [
        CustomPoiSet(
            name="Lieblingsorte",
            pois=[CustomPoiEntry("Kornmarkt Treff", 49.8458, 7.8668, address="Kornmarkt 1", phone="+4967112345")],
            icon="purple-circle",
        ),
        CustomPoiSet(
            name="Ladepunkte",
            pois=[CustomPoiEntry("Schnelllader", 49.8462, 7.8654)],
            icon="charger",
        ),
    ]
    assigned = merge_custom_pois(ds_custom, csets)
    assert [s.ctgy for s in assigned] == [0x8080, 0x8100]

    files, stats = build_poi_index_files(ds_custom, countries=("DE",))
    assert stats.pois == 3
    argsr = files["IDX/ARGSR001.IDX"]
    assert b"Eigene Ziele" in argsr
    assert b"Lieblingsorte" in argsr
    assert b"Ladepunkte" in argsr
    assert struct.pack(">H", CUSTOM_GROUP_CODE) in argsr
    assert struct.pack(">H", 0x8080) in argsr
    assert struct.pack(">H", 0x8100) in argsr
    assert b"Kornmarkt Treff" in files["IDX/POIDT001.IDX"]
    poisr_key = next(k for k in files if k.startswith("IDX/POISR"))
    assert b"SCHNELLLADER" in files[poisr_key]


# ---------------------------------------------------------------------------
# 5. CLI spec parsing & end-to-end CLI build
# ---------------------------------------------------------------------------


def test_cli_spec_splitting_and_validation(tmp_path: Path) -> None:
    assert _split_cli_spec(r"C:\maps\spots.csv:Favs:purple-circle") == (
        r"C:\maps\spots.csv",
        "Favs",
        "purple-circle",
    )
    assert _split_cli_spec("/tmp/a.gpx:Chargers:circle:#112233") == (
        "/tmp/a.gpx",
        "Chargers",
        "circle:#112233",
    )

    csv_file = tmp_path / "favs.csv"
    csv_file.write_text("name,lat,lon\nSpot A,49.845,7.866\n", encoding="utf-8")
    sets = parse_custom_poi_cli_specs(
        [f"{csv_file}:My Favs:preset:yellow-circle"],
    )
    assert len(sets) == 1
    assert sets[0].name == "My Favs"
    assert sets[0].icon == "yellow-circle"
    assert sets[0].ctgy == 0x8080

    assert resolve_icon_spec("circle:#ff00aa") == "circle:#ff00aa"
    with pytest.raises(ValueError):
        custom_category_code(MAX_CUSTOM_CATEGORIES)


def test_cli_build_with_custom_poi_and_no_pois_error(tmp_path: Path) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    csv_file = tmp_path / "spots.csv"
    csv_file.write_text("name,lat,lon\nCustom Spot,49.8455,7.8665\n", encoding="utf-8")
    out_iso = tmp_path / "out.iso"

    with pytest.raises(SystemExit):
        cli_main([str(pbf), "-o", str(out_iso), "--no-pois", "--custom-pois", str(csv_file)])

    rc = cli_main(
        [
            str(pbf),
            "-o",
            str(out_iso),
            "--workers",
            "1",
            "--iso-backend",
            "pure",
            "--custom-poi",
            f"{csv_file}:My Spots:blue-circle",
        ]
    )
    assert rc == 0
    iso_bytes = out_iso.read_bytes()
    assert b"My Spots" in iso_bytes
    assert b"Custom Spot" in iso_bytes


# ---------------------------------------------------------------------------
# 6. GUI endpoints & HTML controls
# ---------------------------------------------------------------------------


@pytest.fixture
def gui_base_url(tmp_path: Path):
    server, state = create_server(host="127.0.0.1", port=0, project_root=tmp_path)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def _http_get_json(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def _http_post(url: str, data: bytes, headers: dict[str, str]) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read())


def test_gui_custom_pois_endpoints_and_build(gui_base_url: str, tmp_path: Path) -> None:
    for needle in ('id="cpoi-wrap"', 'id="cpoi-path"', 'id="cpoi-icon"', 'id="cpoi-preview"', 'id="cpoi-add"'):
        assert needle in _INDEX_HTML, needle

    presets = _http_get_json(f"{gui_base_url}/api/custom-pois/presets")["presets"]
    assert len(presets) == len(ALL_ICON_PRESETS)
    assert presets[0]["preview_url"].startswith("data:image/png;base64,")
    png_raw = base64.b64decode(presets[0]["preview_url"].split(",", 1)[1])
    assert decode_png(png_raw).width == 52

    # Upload CSV + custom PNG icon, inspect, then build ISO
    csv_bytes = b"name,lat,lon\nGUI Custom Target,49.8456,7.8664\n"
    up_poi = _http_post(f"{gui_base_url}/api/upload", csv_bytes, {"X-Filename": "gui_spots.csv"})
    icon_png = encode_png_rgba(RgbaImage(16, 16, bytes([180, 40, 220, 255]) * 256))
    up_icon = _http_post(f"{gui_base_url}/api/upload", icon_png, {"X-Filename": "badge.png"})

    inspected = _http_post(
        f"{gui_base_url}/api/custom-pois/inspect",
        json.dumps({"upload_id": up_poi["upload_id"], "icon_upload_id": up_icon["upload_id"], "name": "GUI Set"}).encode(),
        {"Content-Type": "application/json"},
    )
    assert inspected["poi_count"] == 1
    assert inspected["suggested_name"] == "GUI Set"
    assert inspected["preview_url"].startswith("data:image/png;base64,")

    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    up_pbf = _http_post(f"{gui_base_url}/api/upload", pbf.read_bytes(), {"X-Filename": "mini.osm.pbf"})
    body = {
        "upload_id": up_pbf["upload_id"],
        "iso_backend": "pure",
        "output_dir": str(tmp_path / "out"),
        "output_name": "gui_cpoi_map",
        "custom_pois": [
            {
                "upload_id": up_poi["upload_id"],
                "icon_upload_id": up_icon["upload_id"],
                "name": "GUI Set",
            }
        ],
    }
    job = _http_post(
        f"{gui_base_url}/api/build",
        json.dumps(body).encode(),
        {"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(f"{gui_base_url}/api/events/{job['job_id']}", timeout=60) as resp:
        events = resp.read().decode()
    snap = json.loads(events.strip().split("data: ")[-1])
    assert snap["status"] == "completed", snap["error"]
    iso_bytes = (tmp_path / "out/gui_cpoi_map.iso").read_bytes()
    assert b"GUI Set" in iso_bytes
    assert b"GUI Custom Target" in iso_bytes


def test_png_security_and_edge_cases(tmp_path: Path) -> None:
    import zlib
    from osm2rnse.custom_pois import decode_bmp, decode_png, load_custom_pois

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        return struct.pack(">I4s", len(payload), ctype) + payload + struct.pack(">I", zlib.crc32(ctype + payload) & 0xFFFFFFFF)

    # 1. PNG zlib decompression bomb (1x1 image whose IDAT expands to 64 KiB) must be rejected
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    bomb_idat = zlib.compress(b"\x00" * 65536)
    bomb_png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", bomb_idat) + _chunk(b"IEND", b"")
    with pytest.raises(ValueError, match="exceeds declared dimensions"):
        decode_png(bomb_png)

    # 2. Invalid (color_type, bit_depth) combination (RGBA with 1-bit depth) must be rejected
    bad_ihdr = struct.pack(">IIBBBBB", 2, 2, 1, 6, 0, 0, 0)
    bad_png = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", bad_ihdr) + _chunk(b"IDAT", zlib.compress(b"\x00\x00")) + _chunk(b"IEND", b"")
    with pytest.raises(ValueError, match="Invalid PNG bit depth"):
        decode_png(bad_png)

    # 3. BMP with pixel_offset overlapping DIB header must be rejected
    bad_bmp = bytearray(128)
    bad_bmp[0:2] = b"BM"
    struct.pack_into("<I", bad_bmp, 10, 20)  # < 14 + 40
    struct.pack_into("<IiiHHI", bad_bmp, 14, 40, 2, 2, 1, 24, 0)
    with pytest.raises(ValueError, match="Invalid BMP pixel offset"):
        decode_bmp(bytes(bad_bmp))

    # 4. GeoJSON with non-list features raises ValueError (not TypeError)
    bad_gj = tmp_path / "bad.geojson"
    bad_gj.write_text('{"type": "FeatureCollection", "features": {"bad": 1}}', encoding="utf-8")
    with pytest.raises(ValueError, match="features must be a list"):
        load_custom_pois(bad_gj)

    # 5. build_kiwi_disc_files() directly includes custom POI icons in VERPARA.KWI
    from osm2rnse.kiwi_geo import tile_dataset
    from osm2rnse.kiwi_writer import build_kiwi_disc_files
    from osm2rnse.osm_reader import OsmDataset, RoadFeature

    ds = OsmDataset(roads=[RoadFeature([(7.86, 49.84), (7.87, 49.85)], highway="residential", name="Main")])
    csv_f = tmp_path / "c.csv"
    csv_f.write_text("name,lat,lon\nSpot,49.845,7.865\n", encoding="utf-8")
    sets = parse_custom_poi_cli_specs([f"{csv_f}:DirectLib:purple-circle"])
    assigned = merge_custom_pois(ds, sets)
    tiled = tile_dataset(ds, levels=(0, 2))
    _ad, extra, _st = build_kiwi_disc_files(tiled, routing=True, dataset=ds, pois=True, enable_tmc=False)
    assert struct.pack(">H", assigned[0].ctgy) in extra["VERPARA.KWI"]
