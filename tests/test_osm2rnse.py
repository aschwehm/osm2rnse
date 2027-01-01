"""Unit tests for osm2rnse (PBF parsing, GPKG parsing, clipping, encoding, KIWI binary serialization)."""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import sys
import threading
import time
import urllib.request
import zlib
from pathlib import Path

from osm2rnse.compress_bpe import (
    BCMP_BLOCK_SIZE,
    build_05_cmp,
    compress_expbpe_block,
    compress_file_expbpe,
    decode_expbpe,
    decompress_bcmp_stream,
)
from osm2rnse.countries import COUNTRIES, country_at, map_countries
from osm2rnse.gui import create_server
from osm2rnse.iso_builder import build_iso, compress_disc_files, resolve_iso_backend
from osm2rnse.iso_pure import build_pure_iso

from osm2rnse.index_writer import (
    FMCDT_HDR_WORDS,
    _build_flat_or_1level_trie,
    _street_key_table,
    build_address_index_files,
    build_fmcdt_idx,
    build_indexdat_kwi,
    build_sadsr_idx,
    build_srt1_record,
    build_znsadsrc_idx,
    build_zonesel_idx,
)
from osm2rnse.kiwi_geo import (
    LEVEL_BY_ID,
    ClippedBgLine,
    ClippedPlace,
    ClippedPolygon,
    ClippedRoad,
    ClippedRoadLabel,
    ClippedShield,
    ParcelData,
    _polyline_midpoint_and_angle,
    _quantize_ccw_polygon,
    quantize_polyline,
    clip_polygon,
    clip_polyline,
    douglas_peucker,
    grid_index_for_lonlat,
    locate_parcel,
    tile_dataset,
    wgs84_to_parcel_local,
)
from osm2rnse.kiwi_writer import (
    build_background_frame,
    build_kiwi_disc_files,
    build_multilink,
    build_name_frame,
    build_name_st1,
    build_name_st5,
    build_parcel_bytes,
    build_parcel_bytes_with_links,
    build_road_frame,
    build_road_frame_with_links,
    build_routable_multilink,
    chunk_deltas,
    detect_country_code,
    encode_dsa,
    encode_geonum,
    encode_latin1,
    write_alldata,
)
from osm2rnse.osm_reader import (
    AddressPoint,
    OsmDataset,
    PlaceFeature,
    PoiFeature,
    PolygonFeature,
    RoadFeature,
    _classify_poi,
    decode_gpkg_geom,
    dedupe_pois,
    drop_customer_parking,
    is_included_parking,
    parse_hstore_tags,
    parse_maxspeed,
    read_osm,
    road_maxspeed,
    road_oneway,
    split_roads_at_junctions,
)
from osm2rnse.poi_writer import (
    build_argsr_idx,
    build_arssr_idx,
    build_poi_indexdat_kwi,
    build_poidt_idx,
    encode_phone_bcd,
    morton_mesh_code,
)
from osm2rnse.verpara_writer import (
    DEFAULT_POI_ICONS,
    build_pct2mng_kwi,
    build_verpara_kwi,
    shield_code,
)
from osm2rnse.region_writer import (
    RegionPartition,
    RoutableLink,
    _to_cell_units,
    assign_upper_classes,
    build_region_kwi,
    partition_l0_parcels,
)
from osm2rnse.sd_builder import FAT_START_LBA, build_sd_image

FIXTURES_OSM = Path(__file__).resolve().parent.parent / "fixtures" / "osm"


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _encode_svarint(val: int) -> bytes:
    zz = (val << 1) ^ (val >> 63) if val < 0 else (val << 1)
    return _encode_varint(zz)


def _pb_bytes(field_num: int, data: bytes) -> bytes:
    return _encode_varint((field_num << 3) | 2) + _encode_varint(len(data)) + data


def _pb_varint(field_num: int, val: int) -> bytes:
    return _encode_varint((field_num << 3) | 0) + _encode_varint(val)


def _make_synthetic_pbf(path: Path) -> None:
    """Build a minimal valid .osm.pbf with DenseNodes, a highway Way, a water Way, and a multipolygon."""
    strings = [
        "", "highway", "residential", "name", "Teststraße", "oneway", "yes",
        "natural", "water", "place", "town", "Vaduz", "type", "multipolygon", "outer",
    ]
    idx = {s: i for i, s in enumerate(strings)}
    st_bytes = b"".join(_pb_bytes(1, s.encode("utf-8")) for s in strings)

    # Nodes (in 100-nanodegree units): 47.1410, 9.5209 area
    # id: 1, 2, 3, 4, 5
    lats_raw = [471410000, 471420000, 471420000, 471410000, 471415000]
    lons_raw = [95209000, 95209000, 95219000, 95219000, 95214000]
    ids_delta = b"".join(_encode_svarint(1) for _ in range(5))
    lats_delta = b"".join(_encode_svarint(lats_raw[i] - (lats_raw[i - 1] if i else 0)) for i in range(5))
    lons_delta = b"".join(_encode_svarint(lons_raw[i] - (lons_raw[i - 1] if i else 0)) for i in range(5))
    # Node 5 gets place=town, name=Vaduz; nodes 1..4 have no tags (0)
    kvs = [0, 0, 0, 0, idx["place"], idx["town"], idx["name"], idx["Vaduz"], 0]
    kvs_bytes = b"".join(_encode_varint(x) for x in kvs)
    dense = (
        _pb_bytes(1, ids_delta)
        + _pb_bytes(8, lats_delta)
        + _pb_bytes(9, lons_delta)
        + _pb_bytes(10, kvs_bytes)
    )
    grp_nodes = _pb_bytes(2, dense)

    # Way 10: highway=residential, name=Teststraße, oneway=yes, refs=[1, 2]
    w10_keys = b"".join(_encode_varint(idx[k]) for k in ("highway", "name", "oneway"))
    w10_vals = b"".join(_encode_varint(idx[v]) for v in ("residential", "Teststraße", "yes"))
    w10_refs = _encode_svarint(1) + _encode_svarint(1)
    w10 = _pb_varint(1, 10) + _pb_bytes(2, w10_keys) + _pb_bytes(3, w10_vals) + _pb_bytes(8, w10_refs)

    # Way 11: untagged outer ring refs=[1, 2, 3, 4, 1] for multipolygon Relation 20
    w11_refs = _encode_svarint(1) + _encode_svarint(1) + _encode_svarint(1) + _encode_svarint(1) + _encode_svarint(-3)
    w11 = _pb_varint(1, 11) + _pb_bytes(8, w11_refs)
    grp_ways = _pb_bytes(3, w10) + _pb_bytes(3, w11)

    # Relation 20: type=multipolygon, natural=water, member way 11 role=outer
    r20_keys = b"".join(_encode_varint(idx[k]) for k in ("type", "natural"))
    r20_vals = b"".join(_encode_varint(idx[v]) for v in ("multipolygon", "water"))
    r20_roles = _encode_varint(idx["outer"])
    r20_mems = _encode_svarint(11)
    r20_types = _encode_varint(1)
    r20 = (
        _pb_varint(1, 20)
        + _pb_bytes(2, r20_keys)
        + _pb_bytes(3, r20_vals)
        + _pb_bytes(8, r20_roles)
        + _pb_bytes(9, r20_mems)
        + _pb_bytes(10, r20_types)
    )
    grp_rels = _pb_bytes(4, r20)

    pblock = _pb_bytes(1, st_bytes) + _pb_bytes(2, grp_nodes) + _pb_bytes(2, grp_ways) + _pb_bytes(2, grp_rels)
    comp = zlib.compress(pblock)
    blob = _pb_varint(2, len(pblock)) + _pb_bytes(3, comp)
    bhdr = _pb_bytes(1, b"OSMData") + _pb_varint(3, len(blob))
    path.write_bytes(struct.pack(">I", len(bhdr)) + bhdr + blob)


def _make_synthetic_gpkg(path: Path) -> None:
    """Build a minimal GeoPackage with GP header + WKB Point, LineString, and Polygon."""
    conn = sqlite3.connect(path)
    cur = conn.cursor()
    cur.execute("CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT)")
    cur.execute("INSERT INTO gpkg_contents VALUES ('points', 'features')")
    cur.execute("INSERT INTO gpkg_contents VALUES ('lines', 'features')")
    cur.execute("INSERT INTO gpkg_contents VALUES ('multipolygons', 'features')")

    cur.execute("CREATE TABLE points (id INTEGER PRIMARY KEY, geom BLOB, name TEXT, place TEXT)")
    cur.execute("CREATE TABLE lines (id INTEGER PRIMARY KEY, geom BLOB, name TEXT, highway TEXT, waterway TEXT, railway TEXT, other_tags TEXT)")
    cur.execute("CREATE TABLE multipolygons (id INTEGER PRIMARY KEY, geom BLOB, name TEXT, landuse TEXT, natural TEXT, leisure TEXT, building TEXT, other_tags TEXT)")

    def gp_wrap(wkb: bytes) -> bytes:
        return b"GP\x00\x01" + struct.pack("<i", 4326) + wkb

    pt_wkb = struct.pack("<BIdd", 1, 1, 7.8672, 49.8414)
    cur.execute("INSERT INTO points (geom, name, place) VALUES (?, ?, ?)", (gp_wrap(pt_wkb), "Bad Kreuznach", "town"))

    line_wkb = struct.pack("<BII", 1, 2, 2) + struct.pack("<dddd", 7.860, 49.840, 7.870, 49.845)
    cur.execute(
        "INSERT INTO lines (geom, name, highway, other_tags) VALUES (?, ?, ?, ?)",
        (gp_wrap(line_wkb), "Salinenstraße", "primary", '"ref"=>"B 48","oneway"=>"yes"'),
    )

    ring = [(7.86, 49.84), (7.87, 49.84), (7.87, 49.85), (7.86, 49.85), (7.86, 49.84)]
    poly_wkb = struct.pack("<BIII", 1, 3, 1, len(ring)) + b"".join(struct.pack("<dd", x, y) for x, y in ring)
    cur.execute(
        "INSERT INTO multipolygons (geom, name, natural) VALUES (?, ?, ?)",
        (gp_wrap(poly_wkb), "Nahe", "water"),
    )
    conn.commit()
    conn.close()


def test_pbf_reader_synthetic(tmp_path: Path) -> None:
    pbf = tmp_path / "test.osm.pbf"
    _make_synthetic_pbf(pbf)
    ds = read_osm(pbf)
    assert len(ds.roads) == 1
    assert ds.roads[0].highway == "residential"
    assert ds.roads[0].name == "Teststraße"
    assert ds.roads[0].oneway == 1
    assert len(ds.polygons) == 1
    assert ds.polygons[0].kind == "water"
    assert len(ds.places) == 1
    assert ds.places[0].name == "Vaduz"


def test_gpkg_reader_synthetic_and_wkb(tmp_path: Path) -> None:
    gpkg = tmp_path / "test.gpkg"
    _make_synthetic_gpkg(gpkg)
    ds = read_osm(gpkg)
    assert len(ds.roads) == 1
    assert ds.roads[0].ref == "B 48"
    assert ds.roads[0].oneway == 1
    assert len(ds.polygons) == 1
    assert ds.polygons[0].kind == "water"
    assert len(ds.places) == 1
    assert ds.places[0].name == "Bad Kreuznach"

    tags = parse_hstore_tags('"ref"=>"B 48","oneway"=>"yes"')
    assert tags == {"ref": "B 48", "oneway": "yes"}
    assert decode_gpkg_geom(b"GP\x00\x10\x00\x00\x00\x00") is None


def test_real_fixtures_if_present() -> None:
    bk = FIXTURES_OSM / "bad_kreuznach.gpkg"
    if bk.exists():
        ds = read_osm(bk)
        assert len(ds.roads) > 5000
        assert len(ds.polygons) > 500
    li = FIXTURES_OSM / "liechtenstein.osm.pbf"
    if li.exists():
        ds = read_osm(li)
        assert len(ds.roads) > 2000
        assert any(p.name == "Vaduz" for p in ds.places)


def test_kiwi_coordinates_and_clipping() -> None:
    # Geonum 24-bit encoding check (Wolfsburg N52.435, E10.7775)
    g_lat = encode_geonum(52.435)
    g_neg = encode_geonum(-31.625)
    assert len(g_lat) == 3
    assert (int.from_bytes(g_neg, "big") >> 23) == 1
    assert (int.from_bytes(g_lat, "big") >> 23) == 0

    # Grid locating for Bad Kreuznach Level 0 & Level 2
    l0 = LEVEL_BY_ID[0]
    gx0, gy0 = grid_index_for_lonlat(7.8672, 49.8414, l0)
    bsmr0, blk0, par0, px0, py0, ll_lon0, ll_lat0 = locate_parcel(gx0, gy0, l0)
    assert bsmr0 == 424
    assert blk0 == 7
    assert par0 == 1583
    lx, ly = wgs84_to_parcel_local(7.8672, 49.8414, ll_lon0, ll_lat0, l0)
    assert 0.0 <= lx <= 4096.0
    assert 0.0 <= ly <= 4096.0

    # Liang-Barsky polyline clipping across parcel boundary
    chains = clip_polyline([(-1000.0, 2048.0), (5000.0, 2048.0)])
    assert len(chains) == 1
    assert chains[0][0] == (0.0, 2048.0)
    assert chains[0][-1] == (4096.0, 2048.0)

    # Multi-entry polyline clipping splits into 2 chains
    chains2 = clip_polyline([(100.0, 100.0), (100.0, 5000.0), (500.0, 5000.0), (500.0, 100.0)])
    assert len(chains2) == 2

    # Sutherland-Hodgman polygon clipping (including concave corner that creates boundary spike)
    clipped = clip_polygon([(-500.0, 1000.0), (2000.0, 1000.0), (2000.0, 5000.0), (-500.0, 5000.0)])
    assert len(clipped) == 4
    assert all(0.0 <= x <= 4096.0 and 0.0 <= y <= 4096.0 for x, y in clipped)

    # Boundary spike cleanup in _quantize_ccw_polygon
    from osm2rnse.kiwi_geo import _quantize_ccw_polygon
    spike_ring = clip_polygon([(300.0, 3200.0), (300.0, 3400.0), (-100.0, 3300.0), (-100.0, 5000.0), (-20.0, 3200.0)])
    q_spike = _quantize_ccw_polygon(spike_ring, eps=1.0)
    assert (0, 4096) not in q_spike

    # Douglas-Peucker simplification
    simp = douglas_peucker([(0.0, 0.0), (50.0, 0.2), (100.0, 0.0)], eps=1.0)
    assert simp == [(0.0, 0.0), (100.0, 0.0)]


def test_kiwi_binary_serialization() -> None:
    deltas = chunk_deltas(300, -150)
    assert sum(d[0] for d in deltas) == 300
    assert sum(d[1] for d in deltas) == -150
    assert all(-127 <= d[0] <= 127 and -127 <= d[1] <= 127 for d in deltas)

    # DSA encoding
    assert encode_dsa(0x1800) == (3 << 8)
    assert encode_dsa(0x1820) == ((3 << 8) | 1)

    # MultiLink splits long polylines safely below 10-bit nip limit
    long_pts = [(i * 5 % 4096, (i * 17) % 4096) for i in range(1200)]
    mls = build_multilink(long_pts, rtype=4)
    assert len(mls) >= 2

    # Full end-to-end ALLDATA.KWI build from tiny dataset
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.86, 49.84), (7.87, 49.845)], highway="primary", name="B 48", oneway=True),
            RoadFeature(coords=[(7.865, 49.838), (7.868, 49.844)], highway="residential", name="Mühlweg"),
        ],
        polygons=[
            PolygonFeature(
                rings=[[(7.861, 49.841), (7.866, 49.841), (7.866, 49.844), (7.861, 49.844), (7.861, 49.841)]],
                kind="water",
            )
        ],
        places=[PlaceFeature(lon=7.8672, lat=49.8414, name="Bad Kreuznach", place="town")],
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4))
    assert set(tiled.keys()) == {0, 2, 4}
    alldata, stats = write_alldata(tiled, title="TEST MAP", bbox=(7.85, 49.83, 7.88, 49.85))
    assert len(alldata) >= 10 * 2048
    assert alldata[0x00C:0x01F] == b"AFEU:2.45,AGEU:2.45"
    assert b"TEST MAP" in alldata[0x120:0x1A0]
    assert stats.total_parcels >= 3

    # Direct parcel serialization sanity
    p = ParcelData(
        level=0, gx=2547, gy=2392, ll_lon=7.84375, ll_lat=49.833333,
        bsmr_idx=424, blk_idx=7, par_idx=1583, px=47, py=24,
        roads=[ClippedRoad(points=[(100, 100), (800, 800)], dc=10, rtype=1, oneway=True, tunnel=False, bridge=False)],
        polygons=[ClippedPolygon(points=[(200, 200), (600, 200), (600, 600), (200, 600), (200, 200)], slot=1, code=0x0123)],
        bg_lines=[ClippedBgLine(points=[(50, 50), (900, 900)], slot=7, code=0x0242)],
        places=[ClippedPlace(x=500, y=500, name="MÜHLHEIM", place="town")],
    )
    pbytes, trimmed = build_parcel_bytes(p)
    assert not trimmed
    assert len(pbytes) % 32 == 0
    assert struct.unpack_from(">H", pbytes, 0)[0] * 2 == 124
    # Road / bkgd / name frames are non-empty
    assert len(build_road_frame(p.roads)) > 100
    assert len(build_background_frame(p.polygons, p.bg_lines)) > 130
    assert b"M\xdcHLHEIM" in build_name_frame(p.places, [], [ClippedShield(x=400, y=400, ref="B48")])


def test_3b_labels_angles_transliteration_and_degenerate_filtering(tmp_path: Path) -> None:
    # 1) Latin-1 transliteration fallback
    assert encode_latin1("Mühlweg – Straße") == b"M\xfchlweg - Stra\xdfe"
    assert encode_latin1("Česká Łódź") == b"Cesk\xe1 L\xf3dz" or encode_latin1("Česká Łódź") == b"Cesk\xe1 Lodz"

    # 2) Longest straight-run midpoint & calibrated st=5 angle calculation
    #    - 0 deg (E): ang9 = 90
    #    - 45 deg (NE): ang9 = 45
    #    - 90 deg (N): ang9 = 0
    #    - 135 deg (NW): ang9 = 135
    cases = [
        ([(500, 500), (1000, 500)], 0.0, 90),     # East
        ([(500, 500), (1000, 1000)], 45.0, 45),   # NE
        ([(500, 500), (500, 1000)], 90.0, 0),     # North
        ([(1000, 500), (500, 1000)], -45.0, 135), # NW (folded into (-90, 90] as -45 deg)
    ]
    for pts, expected_math_deg, expected_ang9 in cases:
        mx, my, ang, total_len = _polyline_midpoint_and_angle(pts)
        assert abs(ang - expected_math_deg) < 1e-6, (pts, ang, expected_math_deg)
        assert total_len >= 499.0
        st5 = build_name_st5("TEST STRASSE", mx, my, angle_deg=ang)
        ang_word = struct.unpack_from(">H", st5, 12)[0]
        assert (ang_word >> 9) == 0x0B
        assert (ang_word & 0x1FF) == expected_ang9

    # Aspect ratio correction: dx_parcel=1000, dy_parcel=500 with aspect=0.5 -> metric 45 deg NE (ang9=45)
    _mx, _my, aspect_ang, _tlen = _polyline_midpoint_and_angle([(1000, 1000), (2000, 1500)], aspect=0.5)
    assert abs(aspect_ang - 45.0) < 1e-6
    assert (struct.unpack_from(">H", build_name_st5("ASPECT", 1500, 1250, angle_deg=aspect_ang), 12)[0] & 0x1FF) == 45

    # L-shaped road picks the longest straight leg rather than cutting across the 90-deg corner
    l_shape = [(400, 400), (400, 1600), (1000, 1600)]
    lx, ly, lang, _ = _polyline_midpoint_and_angle(l_shape)
    assert lx == 400 and 900 <= ly <= 1100
    assert abs(lang - 90.0) < 1e-6

    # build_name_frame emits clean UPPERCASE st=5 labels matching reference DVD style
    nf = build_name_frame([], [ClippedRoadLabel(x=1500, y=1500, angle_deg=45.0, name="Gensinger Straße")])
    assert b"GENSINGER STRASSE" in nf

    # 3) Road shield st=1 serialization
    st1 = build_name_st1("2113\tB41", 1000, 1000)
    assert b"2113\tB41" in st1
    assert struct.unpack_from(">H", st1, 4)[0] == 0x01FE

    # 4) Degenerate polyline & polygon filtering
    assert quantize_polyline([(100.0, 100.0), (100.5, 100.5)], eps=1.0) == []
    assert _quantize_ccw_polygon([(100.0, 100.0), (102.0, 100.0), (102.0, 102.0)], eps=1.0) == []

    # 5) PBF street name extraction + curved short-segment road label placement + dedup/spacing
    pbf = tmp_path / "vaduz_like.osm.pbf"
    _make_synthetic_pbf(pbf)
    ds = read_osm(pbf)
    assert any(r.name == "Teststraße" for r in ds.roads)

    # Curved multi-segment residential street & duplicate parallel street within collision radius
    ds_lbl = OsmDataset(
        roads=[
            RoadFeature(
                coords=[(9.515 + i * 0.0003, 47.140 + i * 0.0002) for i in range(10)],
                highway="primary",
                name="Landstrasse",
                ref="16",
            ),
            RoadFeature(
                coords=[(9.515 + i * 0.0003, 47.1402 + i * 0.0002) for i in range(10)],
                highway="residential",
                name="Landstrasse",
            ),
            RoadFeature(
                coords=[(9.516, 47.1405), (9.5165, 47.1408)],
                highway="residential",
                name="NearOther",
            ),
        ]
    )
    tiled = tile_dataset(ds_lbl, levels=(0, 2))
    l0_parcels = list(tiled[0].values())
    assert l0_parcels
    all_labels = [lbl.name for p in l0_parcels for lbl in p.road_labels]
    assert all_labels.count("Landstrasse") == 1
    assert "NearOther" not in all_labels  # filtered by collision spacing
    all_shields = [sh.ref for p in l0_parcels for sh in p.shields]
    assert all_shields == []  # non-A/B road '16' does not emit unsupported VERPARA shields

    # German B-road with valid shield suppresses duplicate st=5 text label
    ds_sh = OsmDataset(
        roads=[
            RoadFeature(
                coords=[(7.860 + i * 0.0005, 49.840 + i * 0.0003) for i in range(10)],
                highway="primary",
                name="B 41",
                ref="B 41",
            )
        ]
    )
    sh_parcels = list(tile_dataset(ds_sh, levels=(0,))[0].values())
    assert any(sh.ref == "B41" for p in sh_parcels for sh in p.shields)
    assert not any(lbl.name == "B 41" for p in sh_parcels for lbl in p.road_labels)


def test_4a_junction_splitting_preserves_labels_and_graph() -> None:
    # Two roads intersecting at (7.865, 49.840) + an isolated closed loop
    r_main = RoadFeature(
        coords=[(7.860, 49.840), (7.865, 49.840), (7.870, 49.840)],
        highway="primary",
        name="Hauptstraße",
        ref="B 48",
        oneway=True,
    )
    r_cross = RoadFeature(
        coords=[(7.865, 49.838), (7.865, 49.840), (7.865, 49.842)],
        highway="residential",
        name="Seitenweg",
    )
    r_loop = RoadFeature(
        coords=[(7.861, 49.841), (7.862, 49.841), (7.862, 49.842), (7.861, 49.841)],
        highway="residential",
        name="Ringweg",
    )
    split = split_roads_at_junctions([r_main, r_cross, r_loop])
    assert len(split) == 6
    assert all(s.coords[0] != s.coords[-1] for s in split)
    main_segs = [s for s in split if s.name == "Hauptstraße"]
    assert len(main_segs) == 2
    assert all(s.oneway and s.ref == "B 48" and s.highway == "primary" for s in main_segs)

    # Labels still use full unsplit road length & exact Issue #6 angle even when split densely
    dense_main = RoadFeature(
        coords=[(7.855 + i * 0.001, 49.840) for i in range(12)],
        highway="primary",
        name="Lange Straße",
    )
    crosses = [
        RoadFeature(coords=[(7.855 + i * 0.001, 49.839), (7.855 + i * 0.001, 49.841)], highway="residential")
        for i in range(1, 11)
    ]
    tiled = tile_dataset(OsmDataset(roads=[dense_main, *crosses]), levels=(0,))
    p = next(iter(tiled[0].values()))
    assert any(lbl.name == "Lange Straße" and abs(lbl.angle_deg) < 1e-6 for lbl in p.road_labels)
    assert len(p.roads) >= 11


def test_4a_routable_multilink_addl6_country_and_density_guard() -> None:
    # Country detection & override
    assert detect_country_code(7.8672, 49.8414, "auto") == 3
    assert detect_country_code(9.5209, 47.1410, "auto") == 11
    assert detect_country_code(7.8672, 49.8414, "LI") == 11
    assert detect_country_code(9.5209, 47.1410, "DE") == 3

    # Country polygon 0x0131 in BASIC[1] slot 16
    for code, expected_val in ((3, 3000), (11, 11000)):
        bg = build_background_frame([], [], country_codes=(code,))
        slot16_off_w, slot16_sz_w = struct.unpack_from(">HH", bg, 2 + 16 * 4)
        assert slot16_off_w != 0xFFFF
        assert slot16_sz_w == 14
        unit = bg[slot16_off_w * 2 : slot16_off_w * 2 + 28]
        assert struct.unpack_from(">HHHHHH", unit, 0) == (1, 3, 0x8001, 11, 4, 0x0131)
        assert struct.unpack_from(">H", unit, 12)[0] == 0x0807
        assert struct.unpack_from(">H", unit, 26)[0] == expected_val

    # Routable MultiLink lattr (0x08D0 major vs 0x08C0 local), ADDL[6] af542305, delta-split link_ids
    long_pts = [(i * 5 % 4096, (i * 17) % 4096) for i in range(1200)]
    roads = [
        ClippedRoad(points=long_pts, dc=10, rtype=1, oneway=True, tunnel=False, bridge=False),
        ClippedRoad(points=[(100, 100), (400, 400)], dc=7, rtype=6, oneway=False, tunnel=False, bridge=False),
    ]
    rframe, rlinks, next_lid = build_road_frame_with_links(
        roads, routable=True, start_link_id=0x00010001, gx=10, gy=20
    )
    assert next_lid == 0x00010001 + len(rlinks)
    assert len(rlinks) >= 3
    assert all(lnk.points[0][0] >= 10 * 4096 and lnk.points[0][1] >= 20 * 4096 for lnk in rlinks)
    # ADDL[6] check
    a6_off_w, a6_sz_w = struct.unpack_from(">HH", rframe, 8 + 16 * 4 + 6 * 4)
    assert a6_off_w != 0xFFFF and a6_sz_w > 18
    a6_off = a6_off_w * 2
    assert struct.unpack_from(">I", rframe, a6_off + 12)[0] == 0xAF542305
    base_lid, span = struct.unpack_from(">IH", rframe, a6_off + 36)
    assert base_lid == 0x00010001
    assert span == len(rlinks) - 1

    # Major road class lattr in DC[10] (bit 0x0400 set for main rtype<=2 MultiLinks carrying Highway/RG data)
    dc10_off_w, _ = struct.unpack_from(">HH", rframe, 8 + 10 * 4)
    ml0_off = dc10_off_w * 2 + 2
    assert struct.unpack_from(">H", rframe, ml0_off + 14)[0] == ((1 << 12) | 0x0CD0)

    # Density guard must only emit links from final accepted pass
    many_roads = [
        ClippedRoad(
            points=[(100 + i * 2, 100), (100 + i * 2, 2500)],
            dc=4 if i < 1450 else 10,
            rtype=7 if i < 1450 else 1,
            oneway=False,
            tunnel=False,
            bridge=False,
        )
        for i in range(1500)
    ]
    pdata = ParcelData(
        level=0, gx=2547, gy=2392, ll_lon=7.84375, ll_lat=49.833333,
        bsmr_idx=424, blk_idx=7, par_idx=1583, px=47, py=24, roads=many_roads,
    )
    pbytes, trimmed, final_links, final_lid = build_parcel_bytes_with_links(
        pdata, routable=True, start_link_id=0x00020001, country_codes=(3,), region_key=0x08000002
    )
    assert trimmed
    assert sum(lnk.rtype == 1 for lnk in final_links) == 50  # all major roads stay, minor ones fill the rest
    assert 700 < len(final_links) < 1500
    assert final_lid == 0x00020001 + len(final_links)
    assert struct.unpack_from(">I", pbytes, 36)[0] == 0x08000002


def test_4a_region_writer_single_and_multi_region() -> None:
    # Single-region fast path
    bbox = (7.84, 49.83, 7.88, 49.86)
    links = [
        RoutableLink(link_id=0x10001, points=[(2547 * 4096 + 500, 2392 * 4096 + 500), (2547 * 4096 + 1500, 2392 * 4096 + 500)], rtype=1, oneway=True),
        RoutableLink(link_id=0x10002, points=[(2547 * 4096 + 1500, 2392 * 4096 + 500), (2547 * 4096 + 1500, 2392 * 4096 + 1500)], rtype=6, oneway=False),
    ]
    part0 = RegionPartition(region_idx=0, parcel_keys=[(2547, 2392)], bbox=bbox)
    reg_bytes, stats = build_region_kwi({0: links}, [part0], bbox)
    assert stats.num_regions == 1
    assert stats.total_nodes == 3
    assert stats.total_boundary_nodes == 0
    assert stats.total_links == 2
    assert struct.unpack_from(">H", reg_bytes, 0)[0] == 0x0041
    assert struct.unpack_from(">I", reg_bytes, 4)[0] == 5

    # Verify Slot 0, Slot 1, Slot 2, Slot 7, Slot 9 in block 0 (at sector 1 = 0x800)
    blk = reg_bytes[2048:]
    assert struct.unpack_from(">HH", blk, 0) == (0x0037, 0)
    s2_off_w, s2_sz_w = struct.unpack_from(">IH", blk, 8 + 2 * 6)
    s2_off = s2_off_w * 2
    assert struct.unpack_from(">3H", blk, s2_off) == (3, 0, 2)
    lid0, _sp, _cls, dir0 = struct.unpack_from(">IHHH", blk, s2_off + 6)
    lid1, _sp, _cls, dir1 = struct.unpack_from(">IHHH", blk, s2_off + 6 + 18)
    assert (lid0, lid1) == (0x10001, 0x10002)
    assert dir0 >> 14 == 2 and dir1 >> 14 == 3  # along the points, both ways

    # Multi-region partitioning + boundary nodes first with bit 25 + Word 3
    l0_parcels: dict[tuple[int, int], ParcelData] = {}
    for px_i in range(6):
        gx = 2547 + px_i
        gy = 2392
        roads = [
            ClippedRoad(
                points=[(j * 4, 100), (j * 4, 2000)],
                dc=7, rtype=6, oneway=False, tunnel=False, bridge=False,
            )
            for j in range(1, 900)
        ] + [
            # Shared boundary crossing at x=4096 / x=0
            ClippedRoad(points=[(0, 500), (4096, 500)], dc=10, rtype=1, oneway=False, tunnel=False, bridge=False)
        ]
        l0_parcels[(gx, gy)] = ParcelData(
            level=0, gx=gx, gy=gy, ll_lon=7.84 + px_i * 0.03125, ll_lat=49.833333,
            bsmr_idx=424, blk_idx=7, par_idx=1583, px=47 + px_i, py=24, roads=roads,
        )
    parts, p2r = partition_l0_parcels(l0_parcels)
    assert len(parts) >= 2
    assert len(p2r) == 6

    # Explicit 2-region shared boundary check
    shared_pt = (2548 * 4096, 2392 * 4096 + 500)
    l_r0 = [RoutableLink(link_id=0x10001, points=[(2547 * 4096 + 100, 2392 * 4096 + 500), shared_pt], rtype=1, oneway=False)]
    l_r1 = [RoutableLink(link_id=0x10002, points=[shared_pt, (2548 * 4096 + 100, 2392 * 4096 + 500)], rtype=1, oneway=False)]
    m_parts = [
        RegionPartition(region_idx=0, parcel_keys=[(2547, 2392)], bbox=(7.84, 49.83, 7.86, 49.86)),
        RegionPartition(region_idx=1, parcel_keys=[(2548, 2392)], bbox=(7.86, 49.83, 7.88, 49.86)),
    ]
    m_bytes, m_stats = build_region_kwi({0: l_r0, 1: l_r1}, m_parts, bbox)
    assert m_stats.num_regions == 2
    assert m_stats.total_boundary_nodes == 2  # shared_pt duplicated on both sides
    assert struct.unpack_from(">I", m_bytes, 4)[0] == 6
    # Verify boundary node is index 0 in block 0 with bit 25 set and 4-word Slot 1 entry
    blk0 = m_bytes[2048:]
    s0_0 = struct.unpack_from(">IH", blk0, 8)[0] * 2
    s1_0 = struct.unpack_from(">IH", blk0, 14)[0] * 2
    assert struct.unpack_from(">9H", blk0, s0_0)[5] == 1  # n_boundary = 1
    n0_w = struct.unpack_from(">I", blk0, s0_0 + 18)[0]
    assert (n0_w >> 25) & 1 == 1
    assert struct.unpack_from(">4H", blk0, s1_0)[3] == 0  # Word 3 region index


def test_4a_index_writer_and_full_disc_files() -> None:
    idx_dat = build_indexdat_kwi((7.84, 49.83, 7.88, 49.86))
    assert idx_dat[:4] == b"DCTR"
    assert len(idx_dat) % 2048 == 0
    assert b"DSRCFSLZFNME" in idx_dat
    assert b"IDX\\ZONESEL.IDX" in idx_dat

    zonesel = build_zonesel_idx()
    assert zonesel[:4] == b"DFSR"
    assert b"SRSZ" in zonesel
    assert b"Deutschland" in zonesel
    assert b"Liechtenstein" in zonesel

    # Full build_kiwi_disc_files check
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(9.515, 47.140), (9.520, 47.140), (9.525, 47.140)], highway="primary", name="Landstrasse"),
            RoadFeature(coords=[(9.520, 47.138), (9.520, 47.140), (9.520, 47.142)], highway="residential", name="Dorfweg"),
        ],
        places=[PlaceFeature(lon=9.5209, lat=47.1410, name="Vaduz", place="town")],
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    alldata, extra, stats = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, country="auto")
    assert set(extra.keys()) == {
        "REGION.KWI", "INDEXDAT.KWI", "IDX/ZONESEL.IDX", "VERPARA.KWI", "PCT2MNG.KWI", "EXPCTVGA.KWI", "PCTVGA.KWI",
        "SPW.CFG",
    }
    assert stats.routable_links >= 4
    assert stats.region_stats is not None and stats.region_stats.num_regions == 1
    # Check mhr[1], mhr[2], and mhr[30] in ALLDATA.KWI
    assert struct.unpack_from(">IH12s", alldata, 0x800 + 18) == (0, 5, b"REGION.KWI\x00\x00")
    assert struct.unpack_from(">IH12s", alldata, 0x800 + 36) == (0, 4, b"INDEXDAT.KWI")
    assert struct.unpack_from(">IH12s", alldata, 0x800 + 30 * 18) == (0, 1, b"PCT2MNG.KWI\x00")
    alldata_nopoi, extra_nopoi, _ = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, country="auto", pois=False)
    assert set(extra_nopoi.keys()) == {"REGION.KWI", "INDEXDAT.KWI", "IDX/ZONESEL.IDX", "SPW.CFG"}
    assert struct.unpack_from(">I", alldata_nopoi, 0x800 + 30 * 18)[0] == 0xFFFFFFFF


def test_4b_address_search_indices_and_link_snapping() -> None:
    # 1) INDEXDAT.KWI: FSLZ + FSAD + FPOI tags and +0x40 DFDA->DFCF->DFC1->DFM2 area chain
    idx_dat = build_indexdat_kwi((7.84, 49.83, 7.88, 49.86), include_fsad=True)
    assert idx_dat[:4] == b"DCTR"
    assert len(idx_dat) % 2048 == 0
    for tag, path in (
        (b"FSLZ", b"IDX\\ZONESEL.IDX"),
        (b"FSAD", b"IDX\\ZNSADSRC.IDX"),
        (b"FPOI", b"IDX\\ZNPOISRC.IDX"),
    ):
        assert b"DSRC" + tag + b"FNME" in idx_dat
        assert path in idx_dat

    area_w, n_entries, stride, first_w = struct.unpack_from(">4I", idx_dat, 0x40)
    assert n_entries == 3 and stride == 50
    assert area_w == first_w + 50 * 3
    area_off = area_w * 2
    assert idx_dat[area_off : area_off + 4] == b"DFDA"
    assert idx_dat[area_off + 16 : area_off + 20] == b"DFCF"
    assert idx_dat[area_off + 0x3C : area_off + 0x40] == b"DFCF"
    assert idx_dat[area_off + 0x3C + 16 : area_off + 0x3C + 20] == b"DFC1"
    assert idx_dat[area_off + 0x9C : area_off + 0xA0] == b"DFC1"
    assert idx_dat[area_off + 0x9C + 16 : area_off + 0x9C + 20] == b"DFM2"
    assert struct.unpack_from(">I", idx_dat, area_off + 0x9C + 20)[0] == FMCDT_HDR_WORDS
    assert b"IDX\\FMCDT001.IDX" in idx_dat[area_off + 0x9C : area_off + 0x100]

    # 2) IDX/FMCDT001.IDX: DFM2, SRBT, ARCD = 0x1E000000 | word_offset
    fmcdt = build_fmcdt_idx([b"ALTENBAMBERG", b"BAD KREUZNACH"])
    assert fmcdt[:4] == b"DFM2"
    assert 8 + struct.unpack_from(">I", fmcdt, 8)[0] == FMCDT_HDR_WORDS
    assert fmcdt[16:20] == b"SRBT"
    assert fmcdt[44:48] == b"ARCD"
    # Verify ARCD leaf mapping points directly to packed name records
    table_w = struct.unpack_from(">I", fmcdt, 16 + 0x5C + 40 + 22)[0]
    data_w = struct.unpack_from(">I", fmcdt, 16 + 0x5C + 40 + 3 * 22)[0]
    leaf_off = table_w * 2 + 4 + 10  # skip top count(4) + 1 top entry(10)
    assert struct.unpack_from(">I", fmcdt, leaf_off)[0] == 2
    arcd0, _, off0_w, _ = struct.unpack_from(">IBIB", fmcdt, leaf_off + 4)
    arcd1, _, off1_w, _ = struct.unpack_from(">IBIB", fmcdt, leaf_off + 14)
    assert arcd0 == (0x1E000000 | off0_w) and off0_w == 0
    assert arcd1 == (0x1E000000 | off1_w) and off1_w > 0
    rec1_off = data_w * 2 + off1_w * 2
    name1_len = fmcdt[rec1_off + 2]
    assert fmcdt[rec1_off + 3 : rec1_off + 3 + name1_len] == b"BAD KREUZNACH"

    # 3) IDX/ZNSADSRC.IDX & IDX/ZNPOISRC.IDX
    znsad = build_znsadsrc_idx([(1, "IDX\\SADSR001.IDX")])
    znpoi = build_znsadsrc_idx([(1, "IDX\\SADSR001.IDX")], own_path="IDX\\ZNPOISRC.IDX")
    for buf, own_path in ((znsad, b"IDX\\ZNSADSRC.IDX"), (znpoi, b"IDX\\ZNPOISRC.IDX")):
        assert buf[:4] == b"DFSA"
        assert buf[16:20] == b"SRZN"
        assert own_path in buf
        assert b"IDX\\SADSR001.IDX" in buf

    # 4) Full build_kiwi_disc_files with dataset: SADSR005.IDX (DE=5) SRT1 has non-zero snapped LKID + matching ARCD
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.855, 49.838), (7.860, 49.838), (7.865, 49.838)], highway="primary", name="Hasengasse"),
            RoadFeature(coords=[(7.870, 49.842), (7.870, 49.845), (7.870, 49.848)], highway="residential", name="Brückes"),
        ],
        places=[PlaceFeature(lon=7.8662, lat=49.8454, name="Bad Kreuznach", place="town")],
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    _alldata, extra, stats = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, country="DE", dataset=ds)
    assert {
        "REGION.KWI",
        "INDEXDAT.KWI",
        "IDX/ZONESEL.IDX",
        "IDX/ZNSADSRC.IDX",
        "IDX/ZNPOISRC.IDX",
        "IDX/FMCDT001.IDX",
        "IDX/SADSR005.IDX",
    }.issubset(extra.keys())
    assert stats.address_stats is not None
    assert stats.address_stats.cities == 1
    assert stats.address_stats.streets == 2

    sadsr = extra["IDX/SADSR005.IDX"]
    assert sadsr[:4] == b"DFSR"
    assert b"SRMX" in sadsr and b"SRHA" in sadsr
    srt1_pos = sadsr.rindex(b"SRT1")
    srt1_count = struct.unpack_from(">I", sadsr, srt1_pos + 76)[0]
    srt1_recs_w = struct.unpack_from(">I", sadsr, srt1_pos + 148)[0]
    assert srt1_count >= 2
    lids = []
    arcds = []
    for i in range(srt1_count):
        rec_off = srt1_recs_w * 2 + i * 20
        arcd = struct.unpack_from(">I", sadsr, rec_off + 4)[0]
        lid = struct.unpack_from(">I", sadsr, rec_off + 14)[0]
        arcds.append(arcd)
        lids.append(lid)
    assert all((a >> 24) == 0x1E for a in arcds)
    assert all(lid > 0 for lid in lids)
    assert len(set(lids)) >= 2


def test_4c_sd_image_mbr_fat16_and_0x96_pvd(tmp_path: Path) -> None:
    # Synthetic minimal ISO-9660 file containing CD001 PVD at LBA 16
    iso_size = 40 * 2048
    iso_data = bytearray(iso_size)
    pvd_off = 16 * 2048
    iso_data[pvd_off] = 1
    iso_data[pvd_off + 1 : pvd_off + 6] = b"CD001"
    iso_data[pvd_off + 6] = 1
    struct.pack_into("<I", iso_data, pvd_off + 80, 40)
    struct.pack_into(">I", iso_data, pvd_off + 84, 40)
    iso_data[-2048:] = b"\xA5" * 2048

    iso_path = tmp_path / "test.iso"
    iso_path.write_bytes(iso_data)
    sd_path = tmp_path / "test_sd.img"

    stats = build_sd_image(iso_path, sd_path, fat_mb=16, label="RNSE_MEDIA")
    assert stats.fat_start_lba == FAT_START_LBA == 2048
    assert stats.fat_type == 0x06
    assert stats.part2_type == 0x96
    assert stats.part2_start_lba == 2048 + 16 * 2048
    assert stats.part2_start_lba % 2048 == 0  # 1-MiB and 2048-byte aligned
    assert stats.image_bytes % (512 * 1024) == 0

    img = sd_path.read_bytes()
    assert len(img) == stats.image_bytes
    assert img[510:512] == b"\x55\xAA"

    # MBR Partition 1 (FAT16) & Partition 2 (0x96)
    p1_type = img[446 + 4]
    p1_lba, p1_secs = struct.unpack_from("<II", img, 446 + 8)
    assert p1_type == 0x06 and p1_lba == 2048 and p1_secs == 16 * 2048

    p2_type = img[462 + 4]
    p2_lba, p2_secs = struct.unpack_from("<II", img, 462 + 8)
    assert p2_type == 0x96 and p2_lba == stats.part2_start_lba and p2_secs == iso_size // 512

    # FAT16 boot sector + FAT + root dir label
    fat_off = p1_lba * 512
    assert img[fat_off + 3 : fat_off + 11] == b"MSDOS5.0"
    assert img[fat_off + 43 : fat_off + 54] == b"RNSE_MEDIA "
    assert img[fat_off + 54 : fat_off + 62] == b"FAT16   "
    assert img[fat_off + 510 : fat_off + 512] == b"\x55\xAA"
    assert img[fat_off + 512 : fat_off + 516] == b"\xF8\xFF\xFF\xFF"
    fat_sz_secs = struct.unpack_from("<H", img, fat_off + 22)[0]
    root_off = fat_off + (1 + 2 * fat_sz_secs) * 512
    assert img[root_off : root_off + 12] == b"RNSE_MEDIA \x08"

    # Partition 2 raw ISO + exact CD001 PVD location
    part2_off = p2_lba * 512
    assert part2_off % 2048 == 0
    assert img[part2_off + 16 * 2048 + 1 : part2_off + 16 * 2048 + 6] == b"CD001"
    assert img[part2_off : part2_off + iso_size] == iso_data


def test_5c_expbpe_block_roundtrip_variants() -> None:
    # 1) Empty block
    assert decode_expbpe(compress_expbpe_block(b"")) == b""

    # 2) Highly repetitive data (full 64 KiB block)
    rep = (b"ALLDATA_KIWI_TEST_0123456789ABCDEF" * 2048)[:BCMP_BLOCK_SIZE]
    comp_rep = compress_expbpe_block(rep)
    assert len(comp_rep) < len(rep) // 4
    assert len(comp_rep) <= 65535
    assert decode_expbpe(comp_rep) == rep

    # 3) Random / incompressible sub-64KiB and full 64KiB blocks
    rnd_small = os.urandom(5000)
    comp_rnd_small = compress_expbpe_block(rnd_small)
    assert len(comp_rnd_small) <= 65535
    assert decode_expbpe(comp_rnd_small) == rnd_small

    rnd_64k = os.urandom(BCMP_BLOCK_SIZE)
    comp_rnd_64k = compress_expbpe_block(rnd_64k)
    assert decode_expbpe(comp_rnd_64k) == rnd_64k

    # 4) Multi-block (> 64 KiB) with non-64 KiB tail & 64 KiB-multiple guard
    multi = (b"STREET_NAME=HASENGASSE\x00" * 5000) + os.urandom(3123)
    assert len(multi) > BCMP_BLOCK_SIZE and len(multi) % BCMP_BLOCK_SIZE != 0
    cf = compress_file_expbpe("TEST.KWI", multi)
    assert cf.compressed is True
    assert cf.n_blocks == (len(multi) + BCMP_BLOCK_SIZE - 1) // BCMP_BLOCK_SIZE
    assert cf.last_block_bytes == len(multi) % BCMP_BLOCK_SIZE
    assert all(1 <= sz <= 65535 for sz in cf.block_comp_sizes)
    assert len(cf.data) % 2048 == 0
    assert (
        decompress_bcmp_stream(
            cf.data,
            cf.n_blocks,
            cf.last_block_bytes,
            cf.block_sector_offsets,
            cf.block_comp_sizes,
        )
        == multi
    )

    # 5) Exact 64 KiB multiple is safely tail-padded so w2 != 0; incompressible 64 KiB falls back to flag=0
    exact_64k = b"\xAA\xBB" * (BCMP_BLOCK_SIZE // 2)
    cf_exact = compress_file_expbpe("EXACT.KWI", exact_64k)
    assert cf_exact.compressed is True
    assert cf_exact.last_block_bytes == 2048

    cf_incomp = compress_file_expbpe("RND64K.KWI", rnd_64k, pad_if_64k_multiple=False)
    assert cf_incomp.compressed is False
    assert cf_incomp.data == rnd_64k


def test_5c_05_cmp_bcmp_roundtrip_and_iso_lba_order(tmp_path: Path) -> None:
    scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from analyze_cdread import parse_05_cmp, parse_iso9660  # type: ignore[import-not-found]

    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.855, 49.838), (7.860, 49.838), (7.865, 49.838)], highway="primary", name="Hasengasse"),
            RoadFeature(coords=[(7.870, 49.842), (7.870, 49.845), (7.870, 49.848)], highway="residential", name="Brückes"),
        ],
        places=[PlaceFeature(lon=7.8662, lat=49.8454, name="Bad Kreuznach", place="town")],
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    alldata_raw, extra_raw, _ = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, country="DE", dataset=ds)

    comp_alldata, comp_extra, cstats = compress_disc_files(alldata_raw, extra_raw)
    assert "05.CMP" in comp_extra
    assert cstats.total_after_with_cmp_bytes < cstats.total_before_bytes

    parsed = parse_05_cmp(comp_extra["05.CMP"])
    assert "/ALLDATA.KWI" in parsed and parsed["/ALLDATA.KWI"].compressed
    assert "/REGION.KWI" in parsed and parsed["/REGION.KWI"].compressed
    assert "/INDEXDAT.KWI" in parsed and parsed["/INDEXDAT.KWI"].compressed
    assert "/IDX/SADSR005.IDX" in parsed and parsed["/IDX/SADSR005.IDX"].compressed

    # Verify round-trip decompression matches uncompressed originals (up to optional 2048-B 64K guard pad)
    for iso_p, comp_bytes, orig_bytes in (
        ("/ALLDATA.KWI", comp_alldata, alldata_raw),
        ("/REGION.KWI", comp_extra["REGION.KWI"], extra_raw["REGION.KWI"]),
        ("/INDEXDAT.KWI", comp_extra["INDEXDAT.KWI"], extra_raw["INDEXDAT.KWI"]),
        ("/IDX/SADSR005.IDX", comp_extra["IDX/SADSR005.IDX"], extra_raw["IDX/SADSR005.IDX"]),
    ):
        ce = parsed[iso_p]
        dec = decompress_bcmp_stream(
            comp_bytes,
            ce.n_blocks,
            ce.last_block_bytes,
            ce.block_sector_offsets,
            ce.block_comp_sizes,
        )
        assert dec[: len(orig_bytes)] == orig_bytes

    # Build ISO and verify 05.CMP has lower physical LBA than every compressed file and PAD.BIN is last
    iso_path = tmp_path / "compressed.iso"
    build_iso(comp_alldata, iso_path, extra_files=comp_extra)
    with iso_path.open("rb") as f:
        _vol, iso_entries, _dsf, _dfn = parse_iso9660(f)
    by_path = {e.path: e for e in iso_entries if not e.is_dir}
    cmp_lba = by_path["/05.CMP"].lba
    pad_lba = by_path["/PAD.BIN"].lba
    for p_name in parsed:
        assert by_path[p_name].lba > cmp_lba
        assert by_path[p_name].lba < pad_lba


def test_5c_pbf_bbox_streaming_filter(tmp_path: Path) -> None:
    # Build a synthetic PBF with features inside AND outside a bbox
    pbf = tmp_path / "multi.osm.pbf"
    strings = [
        "", "highway", "residential", "name", "InsideRoad", "OutsideRoad",
        "place", "town", "InsideCity", "OutsideCity",
    ]
    idx = {s: i for i, s in enumerate(strings)}
    st_bytes = b"".join(_pb_bytes(1, s.encode("utf-8")) for s in strings)

    # Nodes 1,2 inside (9.520, 47.141); Nodes 3,4 far away (11.500, 48.100); Node 5 boundary-crossing with Node 2
    lats_raw = [471410000, 471420000, 481000000, 481050000, 485000000]
    lons_raw = [95200000, 95210000, 115000000, 115050000, 116000000]
    ids_d = b"".join(_encode_svarint(1) for _ in range(5))
    lats_d = b"".join(_encode_svarint(lats_raw[i] - (lats_raw[i - 1] if i else 0)) for i in range(5))
    lons_d = b"".join(_encode_svarint(lons_raw[i] - (lons_raw[i - 1] if i else 0)) for i in range(5))
    kvs = [
        idx["place"], idx["town"], idx["name"], idx["InsideCity"], 0,
        0,
        idx["place"], idx["town"], idx["name"], idx["OutsideCity"], 0,
        0,
        0,
    ]
    dense = (
        _pb_bytes(1, ids_d)
        + _pb_bytes(8, lats_d)
        + _pb_bytes(9, lons_d)
        + _pb_bytes(10, b"".join(_encode_varint(x) for x in kvs))
    )
    w_in = (
        _pb_varint(1, 10)
        + _pb_bytes(2, _encode_varint(idx["highway"]) + _encode_varint(idx["name"]))
        + _pb_bytes(3, _encode_varint(idx["residential"]) + _encode_varint(idx["InsideRoad"]))
        + _pb_bytes(8, _encode_svarint(2) + _encode_svarint(3))  # nodes [2, 5] crossing far outside pad!
    )
    w_out = (
        _pb_varint(1, 11)
        + _pb_bytes(2, _encode_varint(idx["highway"]) + _encode_varint(idx["name"]))
        + _pb_bytes(3, _encode_varint(idx["residential"]) + _encode_varint(idx["OutsideRoad"]))
        + _pb_bytes(8, _encode_svarint(3) + _encode_svarint(1))  # nodes [3, 4] entirely outside
    )
    pblock = _pb_bytes(1, st_bytes) + _pb_bytes(2, _pb_bytes(2, dense)) + _pb_bytes(2, _pb_bytes(3, w_in) + _pb_bytes(3, w_out))
    comp = zlib.compress(pblock)
    blob = _pb_varint(2, len(pblock)) + _pb_bytes(3, comp)
    bhdr = _pb_bytes(1, b"OSMData") + _pb_varint(3, len(blob))
    pbf.write_bytes(struct.pack(">I", len(bhdr)) + bhdr + blob)

    ds_full = read_osm(pbf)
    assert {r.name for r in ds_full.roads} == {"InsideRoad", "OutsideRoad"}
    assert {p.name for p in ds_full.places} == {"InsideCity", "OutsideCity"}

    ds_bbox = read_osm(pbf, bbox=(9.50, 47.13, 9.54, 47.15))
    assert [r.name for r in ds_bbox.roads] == ["InsideRoad"]
    assert len(ds_bbox.roads[0].coords) == 2  # boundary endpoint node 5 resolved cleanly
    assert [p.name for p in ds_bbox.places] == ["InsideCity"]

    li = FIXTURES_OSM / "liechtenstein.osm.pbf"
    if li.exists():
        ds_li = read_osm(li, bbox=(9.51, 47.13, 9.53, 47.15))
        assert 400 < len(ds_li.roads) < 1000
        assert any(p.name == "Vaduz" for p in ds_li.places)


def test_5e_pure_iso9660_writer_pvd_dirs_and_05_cmp_order(tmp_path: Path, monkeypatch) -> None:
    scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from analyze_cdread import parse_05_cmp, parse_iso9660  # type: ignore[import-not-found]

    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.855, 49.838), (7.860, 49.838), (7.865, 49.838)], highway="primary", name="Hasengasse"),
            RoadFeature(coords=[(7.870, 49.842), (7.870, 49.845), (7.870, 49.848)], highway="residential", name="Brückes"),
        ],
        places=[PlaceFeature(lon=7.8662, lat=49.8454, name="Bad Kreuznach", place="town")],
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    alldata_raw, extra_raw, _ = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, country="DE", dataset=ds)

    # Verify auto-fallback selects "pure" when xorriso is unavailable
    monkeypatch.setattr("shutil.which", lambda _cmd: None)
    assert resolve_iso_backend("auto") == "pure"

    iso_path = tmp_path / "pure.iso"
    build_iso(alldata_raw, iso_path, extra_files=extra_raw, compress=True, backend="auto")

    with iso_path.open("rb") as f:
        f.seek(16 * 2048)
        pvd = f.read(2048)
        assert pvd[0:6] == b"\x01CD001"
        assert pvd[40:72].rstrip(b" ") == b"86271_V574D1"
        f.seek(0)
        vol, entries, _dsf, _dfn = parse_iso9660(f)
        assert vol == "86271_V574D1"
        by_path = {e.path: e for e in entries}
        assert by_path["/IDX"].is_dir
        assert by_path["/05.CMP"].lba < by_path["/ALLDATA.KWI"].lba
        assert by_path["/ALLDATA.KWI"].lba < by_path["/PAD.BIN"].lba
        assert by_path["/IDX/FMCDT001.IDX"].lba < by_path["/PAD.BIN"].lba

        f.seek(by_path["/05.CMP"].lba * 2048)
        parsed_cmp = parse_05_cmp(f.read(by_path["/05.CMP"].size))
        f.seek(by_path["/ALLDATA.KWI"].lba * 2048)
        ad_comp = f.read(by_path["/ALLDATA.KWI"].size)
        ce = parsed_cmp["/ALLDATA.KWI"]
        ad_dec = decompress_bcmp_stream(
            ad_comp, ce.n_blocks, ce.last_block_bytes, ce.block_sector_offsets, ce.block_comp_sizes
        )
        assert ad_dec[: len(alldata_raw)] == alldata_raw


def test_5e_gui_http_server_upload_build_and_download(tmp_path: Path) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    out_dir = tmp_path / "out"

    server, state = create_server(host="127.0.0.1", port=0, project_root=tmp_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(f"{base}/") as resp:
            assert resp.status == 200
            html_body = resp.read().decode("utf-8")
            assert "osm2rnse" in html_body
            assert "Start Conversion" in html_body

        with urllib.request.urlopen(f"{base}/api/defaults") as resp:
            assert resp.status == 200
            defaults = json.loads(resp.read().decode("utf-8"))
            assert "default_output_dir" in defaults
            assert len(defaults["presets"]) >= 3

        # Stream-upload synthetic PBF
        up_req = urllib.request.Request(
            f"{base}/api/upload",
            data=pbf.read_bytes(),
            headers={"X-Filename": "mini.osm.pbf", "Content-Type": "application/octet-stream"},
            method="POST",
        )
        with urllib.request.urlopen(up_req) as resp:
            assert resp.status == 200
            up_data = json.loads(resp.read().decode("utf-8"))
            assert up_data["filename"] == "mini.osm.pbf"
            uid = up_data["upload_id"]

        # Trigger build with pure-Python ISO backend + EXPBPE compression
        build_payload = json.dumps(
            {
                "upload_id": uid,
                "output_format": "iso",
                "output_dir": str(out_dir),
                "output_name": "gui_test_map",
                "title": "GUI_TEST",
                "country": "LI",
                "routing": True,
                "address_search": True,
                "compress": True,
                "iso_backend": "pure",
            }
        ).encode("utf-8")
        b_req = urllib.request.Request(
            f"{base}/api/build",
            data=build_payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(b_req) as resp:
            assert resp.status in (200, 202)
            jid = json.loads(resp.read().decode("utf-8"))["job_id"]

        snap = None
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/api/jobs/{jid}") as resp:
                snap = json.loads(resp.read().decode("utf-8"))
            if snap["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)

        assert snap is not None and snap["status"] == "completed", f"Unexpected snap: {snap}"
        assert snap["stats"]["iso_backend"] == "pure"
        assert snap["stats"]["parcels"] >= 1
        assert snap["stats"]["compression"] is not None
        assert "iso" in snap["artifacts"]

        # Verify downloaded ISO header (first 40 KiB) contains CD001 PVD at LBA 16
        dl_url = base + snap["artifacts"]["iso"]["download_url"]
        dl_req = urllib.request.Request(dl_url, method="GET")
        with urllib.request.urlopen(dl_req) as resp:
            assert resp.status == 200
            head = resp.read(18 * 2048)
            assert head[16 * 2048 : 16 * 2048 + 6] == b"\x01CD001"
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def test_7a_sadsr_trie_base_w_offset() -> None:
    """_build_flat_or_1level_trie adds trie_base_w to NEXT leaf offsets in SRHA_extra."""
    items = [(f"STREET{i:03d}".encode("ascii"), i * 10, i) for i in range(45)]
    # Mix initial letters so a 1-level trie is emitted
    items[0] = (b"ASTREET", 0, 0)
    items[44] = (b"GSTREET", 440, 44)
    trie_base_w = 0x120
    trie_bytes, root_words, root_seln = _build_flat_or_1level_trie(
        items, base_word_off=50, threshold=40, trie_base_w=trie_base_w
    )
    assert root_seln == 3
    next_ptr = struct.unpack_from(">I", trie_bytes, 15)[0]
    assert next_ptr == trie_base_w + root_words


def test_7b_osm_housenumbers_and_srt1_34b_mixed() -> None:
    """Real OSM addr:housenumber extraction (.gpkg/.pbf) and mixed 20B/34B SRT1 encoding."""
    # Verify build_srt1_record byte layouts: 34 B (ZIPN+STAD), 28 B (STAD only), 20 B bare
    rec34_p = build_srt1_record(True, 0x1E000010, 49.84, 7.86, 0x10001, b"55543", 1, 15)
    rec34_s = build_srt1_record(False, 0x1E000010, 49.84, 7.86, 0x10002, b"55543", 17, 25)
    rec28 = build_srt1_record(True, 0x1E000010, 49.84, 7.86, 0x10003, None, 2, 8)
    rec20 = build_srt1_record(True, 0x1E000020, 49.84, 7.86, 0x10004)
    assert len(rec34_p) == 34 and len(rec34_s) == 34 and len(rec28) == 28 and len(rec20) == 20
    assert rec34_p[2] == 0x84 and rec34_s[2] == 0x04 and rec20[2] == 0x80
    assert rec34_p[18:20] == b"\x05\x05" and rec34_p[20:25] == b"55543"
    assert struct.unpack_from(">II", rec34_p, 25) == (1, 15)
    assert rec28[18] == 0x04 and struct.unpack_from(">II", rec28, 19) == (2, 8)

    # Verify real extraction on optional local fixtures when present
    bk_fixture = FIXTURES_OSM / "bad_kreuznach.gpkg"
    li_fixture = FIXTURES_OSM / "liechtenstein.osm.pbf"
    if bk_fixture.exists():
        gpkg = read_osm(bk_fixture)
        assert len(gpkg.addresses) > 1000
    if li_fixture.exists():
        pbf = read_osm(li_fixture)
        assert len(pbf.addresses) > 500

    tiny = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.860, 49.840), (7.865, 49.840)], highway="residential", name="Main Street"),
            RoadFeature(coords=[(7.860, 49.841), (7.865, 49.841)], highway="residential", name="Bare Lane"),
        ],
        bg_lines=[],
        polygons=[],
        places=[PlaceFeature(lon=7.862, lat=49.840, place="town", name="Teststadt")],
        addresses=[
            AddressPoint(lon=7.862, lat=49.840, street="Main Street", housenumber="12", postcode="55543"),
            AddressPoint(lon=7.863, lat=49.840, street="Main Street", housenumber="18a", postcode="55543"),
        ],
        bbox=(7.855, 49.835, 7.870, 49.845),
    )
    spec0 = LEVEL_BY_ID[0]
    gx, gy = grid_index_for_lonlat(7.862, 49.840, spec0)
    ll_lon, ll_lat = locate_parcel(gx, gy, spec0)[5:7]
    lx0, ly0 = wgs84_to_parcel_local(7.860, 49.840, ll_lon, ll_lat, spec0)
    lx1, ly1 = wgs84_to_parcel_local(7.865, 49.840, ll_lon, ll_lat, spec0)
    p0 = (gx * 4096 + int(round(lx0)), gy * 4096 + int(round(ly0)))
    p1 = (gx * 4096 + int(round(lx1)), gy * 4096 + int(round(ly1)))
    links = [RoutableLink(link_id=0x10001, points=[p0, p1], rtype=6, oneway=False, name="Main Street")]
    sadsr, _nc, _ns, _nl, hn_cnt, _ = build_sadsr_idx(tiny, links=links)
    assert hn_cnt == 1  # the global street list shares the record of the city

    # Verify SRT1 table header has max_w == 17 words (34 B) and valid BFRL/NFRL link words
    i_srt1 = sadsr.find(b"SRT1")
    k1 = sadsr.find(b"KBST", i_srt1)
    k2 = sadsr.find(b"KBST", k1 + 4)
    _dw, _, recs_w, _, max_w, rec_cnt, _, _ = struct.unpack_from(">IIIIIIII", sadsr, k2 + 4)
    assert max_w == 17 and rec_cnt == 2
    off = len(sadsr) - recs_w * 2
    seen_lengths = set()
    prev_w = 0
    for idx in range(rec_cnt):
        bfrl, nfrl = sadsr[off], sadsr[off + 1]
        assert bfrl == prev_w
        if idx < rec_cnt - 1:
            assert nfrl in (10, 14, 17)
            w = nfrl
        else:
            assert nfrl == 0
            w = (len(sadsr) - off) // 2
        seen_lengths.add(w * 2)
        prev_w = w
        off += w * 2
    assert off == len(sadsr)
    assert 34 in seen_lengths and 20 in seen_lengths


def test_8a_routable_multilink_end_flag_0x0020() -> None:
    """ALLDATA MultiLink conn_info includes Bit 5 (0x0020) end flag to avoid 16x distance bug."""
    recs, next_lid = build_routable_multilink([(100, 100), (500, 500)], rtype=6, oneway=False, start_link_id=0x12345)
    assert next_lid == 0x12346 and len(recs) == 1
    ml = bytes(recs[0][2])
    # Trailer = 16 B, addl = 6 B, conn_info = 16 B immediately before addl+trailer
    conn_info = ml[-38:-22]
    fl0, fl1 = struct.unpack_from(">H", conn_info, 4)[0], struct.unpack_from(">H", conn_info, 12)[0]
    assert fl0 == 0x4021 and (fl0 & 0x0020) != 0
    assert fl1 == 0x0021 and (fl1 & 0x0020) != 0


def test_8b_region_writer_shared_boundary_links_and_sum_deg() -> None:
    """Multi-region REGION.KWI puts shared boundary nodes first with foreign links and sum_deg."""
    shared = (2048, 2048)
    l0 = RoutableLink(link_id=0x10001, points=[(1000, 2048), shared], rtype=6, oneway=False)
    l1 = RoutableLink(link_id=0x10002, points=[shared, (3000, 2048)], rtype=6, oneway=False)
    parts = [
        RegionPartition(0, [(0, 0)], (7.0, 49.0, 7.5, 49.5)),
        RegionPartition(1, [(1, 0)], (7.5, 49.0, 8.0, 49.5)),
    ]
    rkwi, stats = build_region_kwi({0: [l0], 1: [l1]}, parts, (7.0, 49.0, 8.0, 49.5))
    assert stats.num_regions == 2 and stats.total_boundary_nodes == 2  # shared node counted in both regions

    # Parse Level-2 region 0 and region 1 blocks from REGION.KWI header table (0xA0 + 4 upper-level rows)
    for reg_idx, own_id, foreign_id, far_reg in [(0, 0x10001, 0x10002, 1), (1, 0x10002, 0x10001, 0)]:
        dsa, sz32 = struct.unpack_from(">IH", rkwi, 0xA0 + (4 + reg_idx) * 24 + 18)
        blk_off = (dsa >> 8) * 2048
        blk = rkwi[blk_off : blk_off + sz32 * 32]
        slots = [struct.unpack_from(">IH", blk, 8 + s * 6) for s in range(15)]
        s0_off = slots[0][0] * 2
        s1_off = slots[1][0] * 2
        s2_off = slots[2][0] * 2
        _, n_nodes, sum_deg_2, _, _, n_bound, sum_deg_6, _, _ = struct.unpack_from(">9H", blk, s0_off)
        assert n_nodes == 2 and n_bound == 1
        assert sum_deg_2 == sum_deg_6 == 3  # boundary node deg=2 (own+foreign), interior node deg=1

        # Node 0 (boundary): deg=2 -> two 4-word Slot 1 entries referencing both reg 0 and reg 1
        word0 = struct.unpack_from(">I", blk, s0_off + 18)[0]
        assert ((word0 >> 25) & 1) == 1 and ((word0 >> 21) & 0xF) + 1 == 2
        s1_rec0 = struct.unpack_from(">4H", blk, s1_off)
        s1_rec1 = struct.unpack_from(">4H", blk, s1_off + 8)
        assert {s1_rec0[3], s1_rec1[3]} == {reg_idx, far_reg}

        # Slot 2 contains both own link and foreign cross-boundary link, both starting/anchored on local nodes
        _h0, _h1, cnt = struct.unpack_from(">3H", blk, s2_off)
        assert cnt == 2
        s2_lids = [struct.unpack_from(">I", blk, s2_off + 6 + k * 18)[0] for k in range(cnt)]
        assert set(s2_lids) == {own_id, foreign_id}
        for k in range(cnt):
            start_node = struct.unpack_from(">H", blk, s2_off + 6 + k * 18 + 12)[0]
            assert 0 <= start_node < n_nodes


def test_10_verpara_pct2mng_and_shield_codes() -> None:
    """Clean-room VERPARA.KWI, PCT2MNG.KWI, shield_code mapping, and st=1 serialization."""
    assert shield_code("B6") == 2112
    assert shield_code("B 41") == 2113
    assert shield_code("B420") == 2114
    assert shield_code("B1234") == 2115
    assert shield_code("A7") == 2132
    assert shield_code("A 61") == 2133
    assert shield_code("A620") == 2134
    assert shield_code("L 108") is None
    assert shield_code("K12") is None
    assert shield_code("16") is None
    assert shield_code(None) is None

    verpara = build_verpara_kwi()
    assert len(verpara) % 2048 == 0 and len(verpara) > 2048
    assert verpara[:4] == b"\x00\x20\x00\x02"
    assert len(DEFAULT_POI_ICONS) == 8
    for code in DEFAULT_POI_ICONS:
        assert struct.pack(">H", code) in verpara
    for sc in (2112, 2113, 2114, 2115, 2132, 2133, 2134):
        assert struct.pack(">H", sc) in verpara

    pct2mng = build_pct2mng_kwi()
    assert pct2mng[:12] == struct.pack(">6H", 3, 12, 1, 0, 10, 1)
    assert b"VERPARA.KWI" in pct2mng

    nf = build_name_frame([], [], [ClippedShield(x=1000, y=1000, ref="A 61"), ClippedShield(x=1200, y=1200, ref="L108")])
    assert b"2133\tA61" in nf
    assert b"L108" not in nf


def test_10_osm_poi_extraction_and_parking_filter(tmp_path: Path) -> None:
    """Smart parking filter and OSM POI extraction from .gpkg and .osm.pbf."""
    assert not is_included_parking({"amenity": "parking", "parking": "surface"})
    assert not is_included_parking({"amenity": "parking", "capacity": "25"})
    assert not is_included_parking({"amenity": "parking", "name": "Kundenparkplatz", "access": "customers"})
    assert not is_included_parking({"amenity": "parking", "name": "Privat", "access": "private"})
    assert is_included_parking({"amenity": "parking", "capacity": "50"})
    for kind in ("multi-storey", "underground"):
        assert not is_included_parking({"amenity": "parking", "parking": kind})  # residents' garage
        assert is_included_parking({"amenity": "parking", "parking": kind, "fee": "yes"})
        assert is_included_parking({"amenity": "parking", "parking": kind, "access": "yes"})
        assert is_included_parking({"amenity": "parking", "parking": kind, "name": "City"})
    assert is_included_parking({"amenity": "parking", "name": "Parkplatz Stadtmitte"})

    # Reject unnamed/rail/private fuel pads and default fast_food/cafe clutter
    assert _classify_poi({"amenity": "fuel"}) is None
    assert _classify_poi({"amenity": "fuel", "name": "DB Betankung", "railway": "fuel"}) is None
    assert _classify_poi({"amenity": "fuel", "operator": "Aral", "access": "private"}) is None
    assert _classify_poi({"amenity": "fuel", "brand": "Aral"})[0] == 0x3200
    assert _classify_poi({"amenity": "fast_food", "name": "Snack"}) is None
    assert _classify_poi({"amenity": "restaurant", "name": "Zur Post"})[0] == 0x1080

    bk_fixture = FIXTURES_OSM / "bad_kreuznach.gpkg"
    li_fixture = FIXTURES_OSM / "liechtenstein.osm.pbf"
    if bk_fixture.exists():
        gpkg_ds = read_osm(bk_fixture)
        assert len(gpkg_ds.pois) >= 200
        assert {p.ctgy for p in gpkg_ds.pois} >= {0x1080, 0x2080, 0x3100, 0x3200, 0x4200, 0x7200, 0x7480, 0x7500}
    if li_fixture.exists():
        pbf_ds = read_osm(li_fixture)
        assert len(pbf_ds.pois) >= 100

    # Synthetic GPKG POI point check
    gpkg_path = tmp_path / "poi_syn.gpkg"
    conn = sqlite3.connect(gpkg_path)
    conn.execute("CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT)")
    conn.execute("INSERT INTO gpkg_contents VALUES ('points', 'features')")
    conn.execute("CREATE TABLE points (id INTEGER, geom BLOB, name TEXT, place TEXT, other_tags TEXT)")
    pt_wkb = b"GP\x00\x00" + struct.pack("<I", 0) + struct.pack("<BIdd", 1, 1, 7.865, 49.842)
    conn.execute(
        "INSERT INTO points VALUES (1, ?, 'Hirsch Apotheke', NULL, ?)",
        (pt_wkb, '"amenity"=>"pharmacy","addr:street"=>"Mannheimer Straße","addr:housenumber"=>"10","phone"=>"+49 671 1234"'),
    )
    conn.execute(
        "INSERT INTO points VALUES (2, ?, NULL, NULL, ?)",
        (pt_wkb, '"amenity"=>"parking","parking"=>"surface"'),
    )
    conn.commit()
    conn.close()
    syn_ds = read_osm(gpkg_path)
    assert len(syn_ds.pois) == 1
    assert syn_ds.pois[0].ctgy == 0x7500 and syn_ds.pois[0].address == "Mannheimer Straße 10"


def test_10_poi_idx_builders_and_gui_toggle(tmp_path: Path) -> None:
    """ARGSR/ARSSR/POIDT/INDEXDAT structural integrity and GUI POIs toggle."""
    tel_bcd = encode_phone_bcd("+49 671 123")
    assert tel_bcd[0] >> 4 == 9  # count nibble = 9 ('+' + 8 digits)
    assert morton_mesh_code(round(49.8414 * 28800), round(7.8672 * 28800), 5) % (1 << 10) == 0

    argsr = build_argsr_idx()
    assert argsr[:4] == b"DFSR" and b"SRAG" in argsr and b"%50%400%1" in argsr

    # Empty POI list safely produces valid headers
    empty_poidt = build_poidt_idx([])
    empty_arssr, empty_meshes = build_arssr_idx([])
    assert empty_poidt[:4] == b"PINR" and empty_meshes == 0 and empty_arssr[:4] == b"DFSM"

    # Full POI dataset wiring
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.860, 49.840), (7.870, 49.840)], highway="primary", name="Main Street", ref="B 41"),
        ],
        places=[PlaceFeature(lon=7.865, lat=49.840, name="Bad Kreuznach", place="town")],
        pois=[
            PoiFeature(lon=7.865, lat=49.840, name="Rathaus-Apotheke", ctgy=0x7500, address="Main Street 5", phone="+49 671 999"),
            PoiFeature(lon=7.866, lat=49.841, name="Aral Tankstelle", ctgy=0x3200),
        ],
        bbox=(7.855, 49.835, 7.875, 49.845),
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    alldata, extra, stats = build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, dataset=ds, pois=True)
    for req in ("VERPARA.KWI", "PCT2MNG.KWI", "IDX/ARGSR001.IDX", "IDX/ARSSR001.IDX", "IDX/POIDT001.IDX"):
        assert req in extra
    assert stats.poi_stats is not None and stats.poi_stats.pois == 2 and stats.poi_stats.meshes >= 1
    assert b"DSRCFARG" in extra["INDEXDAT.KWI"] and b"DFSMFMES" in extra["INDEXDAT.KWI"] and b"PINRPKNR" in extra["INDEXDAT.KWI"]

    # Verify POIO pointers inside ARSSR point into POIDT data section
    poidt = extra["IDX/POIDT001.IDX"]
    arssr = extra["IDX/ARSSR001.IDX"]
    desc_w = struct.unpack_from(">I", poidt, 28)[0]
    poidt_data_off = 0x30 * 2 + desc_w * 2
    assert poidt[poidt_data_off : poidt_data_off + 2] == b"\x00\x00"  # first record BFRL=0
    assert b"Rathaus-Apotheke" in poidt and b"Main Street 5" in poidt
    assert b"DFSR" in arssr and len(build_poi_indexdat_kwi(ds.bbox)) % 2048 == 0

    # GUI HTML + POST /api/build with pois toggle
    out_dir = tmp_path / "gui_out"
    gpkg_in = tmp_path / "tiny.gpkg"
    conn = sqlite3.connect(gpkg_in)
    conn.execute("CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT)")
    conn.execute("INSERT INTO gpkg_contents VALUES ('lines', 'features')")
    conn.execute("INSERT INTO gpkg_contents VALUES ('points', 'features')")
    conn.execute("CREATE TABLE lines (id INTEGER, geom BLOB, name TEXT, highway TEXT, waterway TEXT, railway TEXT, other_tags TEXT)")
    conn.execute("CREATE TABLE points (id INTEGER, geom BLOB, name TEXT, place TEXT, other_tags TEXT)")
    wkb_line = b"GP\x00\x00" + struct.pack("<I", 0) + struct.pack("<BII", 1, 2, 2) + struct.pack("<4d", 7.86, 49.84, 7.87, 49.84)
    wkb_pt = b"GP\x00\x00" + struct.pack("<I", 0) + struct.pack("<BIdd", 1, 1, 7.865, 49.84)
    conn.execute("INSERT INTO lines VALUES (1, ?, 'Main', 'primary', NULL, NULL, '\"ref\"=>\"B 41\"')", (wkb_line,))
    conn.execute("INSERT INTO points VALUES (1, ?, 'Town', 'town', NULL)", (wkb_pt,))
    conn.execute("INSERT INTO points VALUES (2, ?, 'Jet', NULL, '\"amenity\"=>\"fuel\"')", (wkb_pt,))
    conn.commit()
    conn.close()

    server, state = create_server(host="127.0.0.1", port=0, project_root=tmp_path)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        with urllib.request.urlopen(f"{base}/") as resp:
            html = resp.read().decode("utf-8")
            assert "opt-pois" in html and "POIs &amp; Road Shields" in html

        req = urllib.request.Request(
            f"{base}/api/build",
            data=json.dumps({
                "input_path": str(gpkg_in),
                "output_format": "iso",
                "output_dir": str(out_dir),
                "output_name": "gui_poi_test",
                "routing": True,
                "address_search": True,
                "pois": True,
                "iso_backend": "pure",
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            jid = json.loads(resp.read().decode("utf-8"))["job_id"]

        snap = {}
        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            with urllib.request.urlopen(f"{base}/api/jobs/{jid}") as resp:
                snap = json.loads(resp.read().decode("utf-8"))
            if snap["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.05)
        assert snap.get("status") == "completed"
        assert snap["stats"]["pois"] == 1
    finally:
        server.shutdown()
        server.server_close()
        state.cleanup()


def _u32(data: bytes, word: int) -> int:
    return int.from_bytes(data[2 * word : 2 * word + 4], "big")


def _dfsr_sections(data: bytes, at_w: int = 0) -> dict[bytes, list[int]]:
    """Section tag -> file word offsets of its blobs [key desc, key, rec desc, recs, (next DFSR)]."""
    assert data[2 * at_w : 2 * at_w + 4] == b"DFSR"
    count, stride, first = (_u32(data, at_w + 2 * i) for i in (1, 2, 3))
    out: dict[bytes, list[int]] = {}
    for i in range(count):
        raw = data[2 * (at_w + first + i * stride) : 2 * (at_w + first + (i + 1) * stride)]
        ptrs, pos = [], raw.find(b"\x00\x08IDX\\")
        while pos >= 0:
            ptrs.append(int.from_bytes(raw[pos - 4 : pos], "big"))
            pos = raw.find(b"\x00\x08IDX\\", pos + 1)
        out[raw[:4]] = ptrs
    return out


def _build_search_files(pois: bool = True) -> dict[str, bytes]:
    def road(name, *coords):
        return RoadFeature(coords=list(coords), highway="residential", name=name)

    ds = OsmDataset(
        roads=[
            road("Main Street", (7.860, 49.840), (7.865, 49.840), (7.870, 49.840)),
            road("Cross Lane", (7.865, 49.837), (7.865, 49.840), (7.865, 49.843)),
            road("Loop Way", (7.860, 49.840), (7.860, 49.843), (7.865, 49.843), (7.870, 49.843), (7.870, 49.840)),
            road("Lonely Road", (7.858, 49.836), (7.859, 49.836)),
        ],
        places=[
            PlaceFeature(lon=7.865, lat=49.840, name="Bad Kreuznach", place="town"),
            PlaceFeature(lon=7.859, lat=49.836, name="Winzenheim", place="village"),
        ],
        pois=[
            PoiFeature(lon=7.865, lat=49.840, name="Adler-Apotheke", ctgy=0x7500),
            PoiFeature(lon=7.866, lat=49.841, name="Aral", ctgy=0x3200),
            PoiFeature(lon=7.859, lat=49.836, name="Zur Post", ctgy=0x1080),
        ],
        bbox=(7.855, 49.835, 7.875, 49.845),
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4), split_junctions=True)
    return build_kiwi_disc_files(tiled, bbox=ds.bbox, routing=True, dataset=ds, pois=pois)[1]


def test_14_poi_audit_rules_and_dedupe() -> None:
    """Closed, private, staff-only, rail and miniature objects never become POIs; duplicates collapse."""
    for tags in (
        {"amenity": "restaurant", "name": "Alt", "disused": "yes"},
        {"amenity": "restaurant", "name": "Neu", "construction": "yes"},
        {"amenity": "restaurant", "name": "Kantine", "access": "employees"},
        {"amenity": "fuel", "name": "Betriebstankstelle", "brand": "Aral"},
        {"amenity": "parking", "name": "Anwohner", "access": "private"},
        {"railway": "station", "name": "Parkeisenbahn", "station": "miniature"},
        {"railway": "station"},
    ):
        assert _classify_poi(tags) is None, tags
    assert _classify_poi({"railway": "halt", "name": "Bad Münster"})[0] == 0x4200

    def poi(name, lat, ctgy=0x1080):
        return PoiFeature(lon=7.86, lat=lat, name=name, ctgy=ctgy)

    m = 1 / 111_320  # one metre of latitude
    kept = dedupe_pois([poi("Mizu", 49.0), poi("Mizu - Japanese Grill", 49.0 + 17 * m), poi("Mizu", 49.0 + 90 * m)])
    assert len(kept) == 2
    assert len(dedupe_pois([poi("Aral", 49.0, 0x3200), poi("Aral", 49.0, 0x1080)])) == 2
    pub, own, public = poi("Dorfschänke", 49.0), poi("Dorfschänke", 49.0 + 60 * m, 0x3100), poi("Kirche", 49.0, 0x3100)
    assert drop_customer_parking([pub, own, public]) == [pub, public]


def test_14_poisr_levels_point_to_poidt_records() -> None:
    """All four POISR levels list the right names and their records address real POIDT records."""
    files = _build_search_files()
    poisr, poidt = files["IDX/POISR005.IDX"], files["IDX/POIDT001.IDX"]
    assert b"POISR005.IDX" in files["IDX/ZNPOISRC.IDX"] and b"SADSR" not in files["IDX/ZNPOISRC.IDX"]
    poidt_data_w = 0x30 + _u32(poidt, 14)

    def names(sec: list[int], root_w: int = 0) -> list[str]:
        """Walk the records below one trie root and check each POIDT pointer."""
        first, count = _u32(poisr, sec[1] + root_w), _u32(poisr, sec[1] + root_w + 2)
        pos, out = 2 * (sec[3] + first), []
        for i in range(count):
            assert (poisr[pos] == 0) == (i == 0) and (poisr[pos + 1] == 0) == (i == count - 1)
            body = poisr[pos + 2 :]  # 01 ARCD FGFZ STFG[3] CTGY RLXY 30 NXST NXCT KYCH
            nxst, nxct = struct.unpack_from(">II", body, 18)
            key = body[27 : 27 + body[26]].decode("latin-1")
            assert nxct == 1 and key[:4].encode() in poidt[2 * (poidt_data_w + nxst) :][:60].upper()
            out.append(key)
            pos += 2 * poisr[pos + 1]
        return out

    top = _dfsr_sections(poisr)
    assert list(top) == [b"SRMX", b"SRHA", b"SRHG"]
    everything = names(top[b"SRMX"])
    assert len(everything) == 3 and everything[0].startswith("ADLER") and everything[1:] == ["ARAL", "ZUR POST"]
    in_city, in_cat = _dfsr_sections(poisr, top[b"SRHA"][4]), _dfsr_sections(poisr, top[b"SRHG"][2])
    assert list(in_city) == [b"SRMX", b"SRHG"] and list(in_cat) == [b"SRMX", b"SRHA"]
    # The town also lists the POI of the village next to it; the village (second root) only its own
    assert names(in_city[b"SRMX"]) == everything and names(in_city[b"SRMX"], 7) == ["ZUR POST"]
    assert [names(in_cat[b"SRMX"], 7 * i) for i in range(3)] == [["ZUR POST"], ["ARAL"], everything[:1]]
    cell = _dfsr_sections(poisr, in_city[b"SRHG"][2])
    assert cell == _dfsr_sections(poisr, in_cat[b"SRHA"][4]) and list(cell) == [b"SRMX"]
    assert names(cell[b"SRMX"]) == ["ZUR POST"]


def test_15_intersections_resolve_street_to_point() -> None:
    """STID + ARCD of a street record lead to its cross streets, each with exactly one ITSDT point."""
    files = _build_search_files()
    itssr, itsdt = files["IDX/ITSSR005.IDX"], files["IDX/ITSDT005.IDX"]
    assert b"ITSSR005.IDX" in files["IDX/ZNITSSRC.IDX"]
    top = _dfsr_sections(itssr)[b"SRBT"]
    cross = _dfsr_sections(itssr, top[4])[b"SRAL"]
    points_w = 0x30 + _u32(itsdt, 14)

    found: dict[int, dict[str, list[tuple[float, float]]]] = {}
    for i in range(_u32(itssr, top[1])):
        stid, kind, rec_w = struct.unpack_from(">IBI", itssr, 2 * top[1] + 4 + 10 * i)
        _links, rec_stid, trie_w, flag, _arcd = struct.unpack_from(">BIIBI", itssr, 2 * (top[3] + rec_w))
        assert kind == 0x20 and rec_stid == stid and flag == 1
        first, count = _u32(itssr, cross[1] + trie_w), _u32(itssr, cross[1] + trie_w + 2)
        pos = 2 * (cross[3] + first)
        for _ in range(count):
            end = pos + 5 + itssr[pos + 4]
            name = itssr[pos + 5 : end].decode("latin-1")
            if itssr[pos + 2] & 8:
                end += 1 + itssr[end]
            row, poic = struct.unpack_from(">IH", itssr, end)
            assert poic == 1
            rec = 2 * (points_w + row)
            lat, lon = (int.from_bytes(itsdt[rec + o : rec + o + 3], "big") / 28800 for o in (2, 5))
            found.setdefault(stid, {}).setdefault(name, []).append((round(lat, 3), round(lon, 3)))
            pos += 2 * itssr[pos + 1]

    # Global street IDs in key order: 1 Cross Lane, 2 Lonely Road (no intersection), 3 Loop Way, 4 Main Street
    assert found == {
        1: {"LOOP WAY": [(49.843, 7.865)], "MAIN STREET": [(49.84, 7.865)]},
        3: {"CROSS LANE": [(49.843, 7.865)], "MAIN STREET": [(49.84, 7.86), (49.84, 7.87)]},
        4: {"CROSS LANE": [(49.84, 7.865)], "LOOP WAY": [(49.84, 7.86), (49.84, 7.87)]},
    }


def test_15_street_key_table_splits_into_pages() -> None:
    table, root_w, root_n = _street_key_table({i: 7 * i for i in range(1, 0x1999 + 3)})
    assert (root_w, root_n) == (0x7FFF, 2)
    last_of_first, kind, page_w = struct.unpack_from(">IBI", table, 4)
    assert (last_of_first, kind) == (0x1999, 0x10) and _u32(table, page_w) == 0x1999
    page2_w = struct.unpack_from(">IBI", table, 14)[2]
    assert struct.unpack_from(">IIBI", table, 2 * page2_w) == (2, 0x199A, 0x20, 7 * 0x199A)


def test_15_indexdat_entries_and_poig() -> None:
    """INDEXDAT lists ITSDT before POIDT; the index headers store that position. No POIs: intersections stay."""
    files = _build_search_files()
    idx = files["INDEXDAT.KWI"]
    assert idx.index(b"PINRPKIT") < idx.index(b"PINRPKNR") and idx.index(b"DSRCFITS") < idx.index(b"DSRCFPOI")
    bare = _build_search_files(pois=False)["INDEXDAT.KWI"]
    assert b"DSRCFITS" in bare and b"PINRPKIT" in bare and b"FPOI" not in bare and b"PKNR" not in bare
    for name, tag, poig in (("ITSSR", b"SRAL", 1), ("POISR", b"SRMX", 2)):
        data = files[f"IDX/{name}005.IDX"]
        assert _u32(data, data.index(tag) // 2 + 2 * 20) == poig


def test_15_multilink_connections_end_with_all_ones() -> None:
    """Any other link ID there sends the firmware's road walk after "Kreuzung" into an endless loop."""
    ml = build_routable_multilink([(0, 0), (50, 50)], rtype=5)[0][0][2]
    conn = 28 + 2 * struct.unpack_from(">H", ml, 6)[0]
    assert [struct.unpack_from(">I", ml, conn + o)[0] & 0x1FFFFFF for o in (0, 8)] == [0x1FFFFFF] * 2


def test_6c_maxspeed_and_oneway_tags() -> None:
    speeds = {
        "50": 50, "100 km/h": 100, "30 mph": 48, "DE:urban": 50, "DE:rural": 100, "DE:motorway": 130, "none": 130,
        "walk": 10, "DE:living_street": 10, "DE:zone:30": 30, "CH:rural": 80, "80;60": 80, "signals": None, "0": None, None: None,
    }
    assert {k: parse_maxspeed(k) for k in speeds} == speeds
    assert road_maxspeed({"maxspeed": "signals", "source:maxspeed": "DE:rural"}) == 100
    assert road_maxspeed({}) is None

    assert road_oneway({"oneway": "yes"}, "primary") == 1
    assert road_oneway({"oneway": "-1"}, "primary") == -1
    assert road_oneway({"oneway": "no"}, "motorway") == 0
    assert road_oneway({}, "motorway") == 1
    assert road_oneway({"junction": "roundabout"}, "tertiary") == 1
    assert road_oneway({}, "residential") == 0


def _region_records(links: list[RoutableLink]) -> list[tuple[int, ...]]:
    bbox = (7.84, 49.83, 7.88, 49.86)
    data, _ = build_region_kwi({0: links}, [RegionPartition(0, [(2547, 2392)], bbox)], bbox)
    s2 = 2048 + 2 * struct.unpack_from(">I", data, 2048 + 8 + 2 * 6)[0]
    return [struct.unpack_from(">IHHHHHHH", data, s2 + 6 + 18 * i) for i in range(struct.unpack_from(">H", data, s2 + 4)[0])]


def test_6c_slot2_direction_roundabout_and_speed() -> None:
    x, y = 2547 * 4096 + 500, 2392 * 4096 + 500
    pts = [(x + 400 * i, y + 100 * (i % 2)) for i in range(5)]
    links = [
        RoutableLink(0x10001, pts[0:2], rtype=3, oneway=0, speed=50),
        RoutableLink(0x10002, pts[1:3], rtype=3, oneway=1, speed=100),
        RoutableLink(0x10003, pts[2:4], rtype=3, oneway=-1, speed=30),
        RoutableLink(0x10004, pts[3:5], rtype=3, oneway=1, link_type=0, speed=50),
    ]
    recs = _region_records(links)
    assert [r[0] for r in recs] == [0x10001, 0x10002, 0x10003, 0x10004]
    assert [r[3] >> 14 for r in recs] == [3, 2, 1, 2]  # both, along, against, along
    assert [(r[3] >> 4) & 7 for r in recs] == [1, 1, 1, 0]  # link type 0 = roundabout
    assert [r[7] >> 11 for r in recs] == [1, 1, 1, 0]
    rural = [(r[7] >> 4) & 0x7F for r in recs]
    # Type 3 runs at 35 km/h in town and 67 outside: 100 km/h is all rural, 30 km/h all urban.
    assert rural[1] == 100 and rural[2] == 0 and 0 < rural[0] < 100
    kmh = 1 / (rural[0] / 100 / 67 + (1 - rural[0] / 100) / 35)
    assert abs(kmh - 0.75 * 50) < 1


def _town_grid() -> OsmDataset:
    """Primary roads over about 25 x 20 km with side streets, so that all routing levels have content."""
    roads = []
    xs, ys = [7.6 + 0.05 * i for i in range(8)], [49.75 + 0.04 * i for i in range(6)]
    for x in xs:
        roads += [RoadFeature([(x, a), (x + 0.004, (a + b) / 2), (x, b)], "primary", ref="B 1") for a, b in zip(ys, ys[1:])]
    for y in ys:
        roads += [RoadFeature([(a, y), ((a + b) / 2, y + 0.004), (b, y)], "motorway", ref="A 1", oneway=0) for a, b in zip(xs, xs[1:])]
        roads += [RoadFeature([(x, y), (x + 0.01, y + 0.01)], "residential") for x in xs]
    ds = OsmDataset(roads=roads, places=[PlaceFeature(name="Mitte", place="town", lon=7.8, lat=49.83)])
    ds.bbox = (7.59, 49.74, 7.97, 49.97)
    return ds


def _region_slots(data: bytes) -> dict[tuple[int, int], dict[int, bytes]]:
    """Return {(level, region): {slot: bytes}}."""
    out = {}
    entry = 0xA0
    for k in range(struct.unpack_from(">H", data, 10)[0]):
        lvl, n = struct.unpack_from(">HH", data, 50 + 16 * k)
        for r in range(n):
            dsa, size = struct.unpack_from(">IH", data, entry + 12 + 6)
            entry += 24
            if dsa == 0xFFFFFFFF:
                continue
            blk = data[(dsa >> 8) * 2048 + (dsa & 63) * 32 :][: size * 32]
            dirs = [struct.unpack_from(">IH", blk, 8 + 6 * s) for s in range(15)]
            out[(lvl >> 10) & 63, r] = {s: blk[2 * o : 2 * o + 2 * z] for s, (o, z) in enumerate(dirs) if o != 0xFFFFFFFF}
    return out


def test_6c_hierarchy_slots() -> None:
    ds = _town_grid()
    _, extra, _ = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, dataset=ds)
    regions = _region_slots(extra["REGION.KWI"])
    assert {2, 4} <= {lvl for lvl, _ in regions}
    climbing = 0
    for (lvl, _), slots in regions.items():
        s0, s1 = slots[0], slots[1]
        seen = 0
        for k in range(struct.unpack_from(">H", s0, 2)[0]):
            node = struct.unpack_from(">I", s0, 18 + 6 * k)[0]
            up = (node >> 27) & 7
            if not up:
                continue
            # A node with upper levels names its first Slot 3 record after its links; without it no route leaves the level.
            words = 4 if (node >> 25) & 1 else 3
            after = 2 * (node & 0x3FFFF) + 2 * words * (((node >> 21) & 15) + 1)
            assert struct.unpack_from(">H", s1, after)[0] == seen
            seen += up
        if 3 in slots:
            assert struct.unpack_from(">H", slots[3])[0] == seen
        climbing += seen if lvl == 2 else 0
        recs = [struct.unpack_from(">IH", slots[2], 6 + 18 * i) for i in range(struct.unpack_from(">H", slots[2], 4)[0])]
        recs.sort()
        assert all(a + span < b for (a, span), (b, _) in zip(recs, recs[1:]))  # upper links cover disjoint ID ranges
    assert climbing > 0


def test_6c_spurs_do_not_split_the_upper_net() -> None:
    a, b, c, d = (0, 0), (1000, 10), (1000, 1000), (9000, 9000)
    ring = [RoutableLink(i, p, rtype=0, oneway=0, route_class=3) for i, p in enumerate(([a, b], [b, c], [c, a]), 1)]
    stub = RoutableLink(9, [d, (9500, 9010)], rtype=0, oneway=0, route_class=3)
    side_road = RoutableLink(10, [c, d], rtype=6, oneway=0)
    assign_upper_classes({0: [*ring, stub, side_road]})
    assert all(lnk.route_class == 3 for lnk in ring)
    assert stub.route_class < 3


def test_6c_no_point_on_a_map_border() -> None:
    for lvl in (2, 4, 6):
        border = 4096 // 4 ** ((lvl - 2) // 2)
        for pt in ((2547 * 4096, 2392 * 4096), (2560 * 4096, 2400 * 4096), (2547 * 4096 + 77, 2392 * 4096 + 99)):
            assert all(v % border for v in _to_cell_units(pt, lvl))


def test_6c_map_links_above_l0() -> None:
    pts = [(100, 100), (150, 130), (200, 170), (260, 200), (330, 260)]
    single = build_multilink(pts, rtype=3, link_id=0x20001)[0]
    joined = build_multilink(pts, rtype=3, link_id=0x20001, span=5, nodes=((1, 2), (3, 4)))[0]
    # 0x40 says "one link only"; on a longer span it crashes the firmware
    assert struct.unpack_from(">H", single, 14)[0] & 0xFFF == 0x8C0
    assert struct.unpack_from(">H", joined, 14)[0] & 0xFFF == 0x880
    n_nodes, shape_w, addl_w = struct.unpack_from(">HHH", joined, 4)
    assert (n_nodes, struct.unpack_from(">IH", joined, 16)) == (4, (0x20001, 5))
    assert len(joined) == 2 * (struct.unpack_from(">H", joined)[0] & 0xFFF) == 22 + 2 * shape_w + 8 * n_nodes + 2 * addl_w
    conn = [struct.unpack_from(">IHH", joined, 22 + 2 * shape_w + 8 * i) for i in range(n_nodes)]
    nodes = []
    for _key, _info, ref in conn:  # connection -> table entry -> shape of the node
        nodes.append(struct.unpack_from(">HH", joined, 2 * struct.unpack_from(">H", joined, 2 * ref)[0] + 2))
    assert nodes == [pts[0], pts[1], pts[3], pts[4]]
    assert [struct.unpack_from(">H", joined, 2 * ref + 2)[0] for _k, _i, ref in conn[1:-1]] == [2, 4]  # link numbers
    # without a link ID nothing announces the extra data
    plain = build_multilink(pts, rtype=3)[0]
    assert struct.unpack_from(">H", plain, 14)[0] & 0xFFF == 0 and struct.unpack_from(">H", plain, 8)[0] == 0


def test_6c_countries() -> None:
    towns = {
        "DE": [(7.867, 49.841), (9.175, 47.663), (7.815, 48.573)], "AT": [(16.37, 48.21), (9.6, 47.238)],
        "CH": [(8.54, 47.37), (9.175, 47.645)], "LI": [(9.521, 47.141), (9.546, 47.231)], "FR": [(2.35, 48.85), (7.75, 48.58)],
        "NL": [(4.9, 52.37), (6.016, 50.771)], "BE": [(4.35, 50.85)], "LU": [(6.13, 49.61)],
    }
    for iso, places in towns.items():
        assert [country_at(*p) for p in places] == [iso] * len(places)
    codes = {iso: detect_country_code(*places[0]) for iso, places in towns.items()}
    assert codes == {"DE": 3, "AT": 8, "CH": 7, "LI": 11, "FR": 2, "NL": 5, "BE": 4, "LU": 6}
    assert len({c.zone for c in COUNTRIES.values()}) == len(COUNTRIES)
    assert map_countries(None, (7.8, 49.8, 7.9, 49.9), "ch") == ("CH",)
    try:
        map_countries(None, None, "XX")
    except ValueError:
        pass
    else:
        raise AssertionError("unknown country accepted")


def test_6c_two_countries_on_one_disc() -> None:
    def village(name: str, lon: float, lat: float) -> tuple[PlaceFeature, RoadFeature]:
        return PlaceFeature(name=name, place="village", lon=lon, lat=lat), RoadFeature(
            [(lon, lat), (lon + 0.002, lat + 0.001)], "residential", name=f"{name}gasse"
        )

    made = [village("Ruggell", 9.526, 47.239), village("Äschen", 9.522, 47.212), village("Feldkirch", 9.6, 47.238)]
    ds = OsmDataset(roads=[r for _, r in made], places=[p for p, _ in made])
    ds.bbox = (9.5, 47.2, 9.62, 47.26)
    assert map_countries(ds, ds.bbox) == ("LI", "AT")
    ds.pois = [PoiFeature(name="Gasthaus", ctgy=0x1080, lon=9.5262, lat=47.2391)]
    _, extra, stats = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, dataset=ds)
    # both zones are listed, the one without points of interest too (LI=9, AT=1 matching OEM DVD2)
    assert b"POISR009.IDX" in extra["IDX/ZNPOISRC.IDX"] and b"SADSR001.IDX" in extra["IDX/ZNPOISRC.IDX"]
    assert stats.address_stats.zones == 2 and stats.address_stats.cities == 3
    assert b"FELDKIRCH" in extra["IDX/SADSR001.IDX"] and b"RUGGELL" not in extra["IDX/SADSR001.IDX"]
    assert b"RUGGELL" in extra["IDX/SADSR009.IDX"] and b"FELDKIRCH" not in extra["IDX/SADSR009.IDX"]
    assert (COUNTRIES["DE"].zone, COUNTRIES["AT"].zone, COUNTRIES["CH"].zone, COUNTRIES["LI"].zone) == (5, 1, 4, 9)
    assert COUNTRIES["FR"].zone != COUNTRIES["DE"].zone
    zones = extra["IDX/ZONESEL.IDX"]
    assert "Österreich".encode("latin-1") in zones and b"Liechtenstein" in zones and b"Deutschland" not in zones
    # Both countries point into the shared name file: every ARCD must hit the name of its own city
    names = extra["IDX/FMCDT001.IDX"]
    first = names.index("ÄSCHEN".encode("latin-1")) - 3
    for lat, lon, arcd in stats.address_stats.city_coords_arcd:
        name = next(p.name for p in ds.places if (p.lat, p.lon) == (lat, lon)).upper().encode("latin-1")
        at = first + 2 * (arcd & 0xFFFFFF)
        assert names[at + 2 : at + 3 + len(name)] == bytes([len(name)]) + name
