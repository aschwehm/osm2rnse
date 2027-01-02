"""Tests for v0.1.3: Multi-country Europe builds (merge_datasets / read_osm_multi) and Saved GUI Profiles / 1-Click SD Refresh."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from osm2rnse import cli, profiles
from osm2rnse.gui import create_server
from osm2rnse.iso_builder import build_iso
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import (
    AddressPoint,
    BackgroundLineFeature,
    HighwayFacility,
    OsmDataset,
    PlaceFeature,
    PoiFeature,
    PolygonFeature,
    RoadFeature,
    TmcLocation,
    merge_datasets,
    read_osm_multi,
)
from osm2rnse.sd_builder import build_sd_image


def _make_gpkg(path: Path, roads: list[tuple[str, str, list[tuple[float, float]]]], places: list[tuple[str, str, float, float]]) -> Path:
    """Write a minimal valid GeoPackage (.gpkg) with lines + points for fast multi-file tests."""
    import struct

    def gpkg_geom(wkb: bytes) -> bytes:
        # GP header: magic 'GP', version 0, flags 0x01 (little-endian, no envelope), srs_id 4326
        return b"GP\x00\x01" + struct.pack("<I", 4326) + wkb

    def wkb_linestring(pts: list[tuple[float, float]]) -> bytes:
        return struct.pack("<BII", 1, 2, len(pts)) + b"".join(struct.pack("<dd", x, y) for x, y in pts)

    def wkb_point(lon: float, lat: float) -> bytes:
        return struct.pack("<BIdd", 1, 1, lon, lat)

    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT, identifier TEXT, description TEXT, "
        "last_change TEXT, min_x REAL, min_y REAL, max_x REAL, max_y REAL, srs_id INTEGER)"
    )
    conn.execute(
        "CREATE TABLE gpkg_geometry_columns (table_name TEXT, column_name TEXT, geometry_type_name TEXT, "
        "srs_id INTEGER, z INTEGER, m INTEGER)"
    )
    conn.execute("CREATE TABLE lines (fid INTEGER PRIMARY KEY, geom BLOB, highway TEXT, waterway TEXT, railway TEXT, name TEXT, ref TEXT, other_tags TEXT)")
    conn.execute("CREATE TABLE points (fid INTEGER PRIMARY KEY, geom BLOB, name TEXT, place TEXT, other_tags TEXT)")
    conn.execute("INSERT INTO gpkg_contents VALUES ('lines','features','lines','','',0,0,0,0,4326)")
    conn.execute("INSERT INTO gpkg_contents VALUES ('points','features','points','','',0,0,0,0,4326)")
    conn.execute("INSERT INTO gpkg_geometry_columns VALUES ('lines','geom','LINESTRING',4326,0,0)")
    conn.execute("INSERT INTO gpkg_geometry_columns VALUES ('points','geom','POINT',4326,0,0)")
    for i, (hw, name, pts) in enumerate(roads, 1):
        conn.execute("INSERT INTO lines VALUES (?, ?, ?, NULL, NULL, ?, NULL, NULL)", (i, gpkg_geom(wkb_linestring(pts)), hw, name))
    for i, (name, place, lon, lat) in enumerate(places, 1):
        conn.execute("INSERT INTO points VALUES (?, ?, ?, ?, ?)", (i, gpkg_geom(wkb_point(lon, lat)), name, place, None))
    conn.commit()
    conn.close()
    return path


def test_merge_datasets_deduplicates_border_overlaps() -> None:
    """Overlapping border roads (even reversed), places, addresses, POIs, and facilities deduplicate cleanly."""
    border_pts = [(9.52, 47.14), (9.54, 47.15), (9.56, 47.16)]
    even_border = [(9.50, 47.12), (9.51, 47.13), (9.52, 47.14), (9.53, 47.15)]
    ds_ch = OsmDataset(
        roads=[
            RoadFeature(border_pts, "primary", name="Grenzstrasse", ref="B 1", oneway=0),
            RoadFeature(even_border, "secondary", name="Vierpunktweg", oneway=0),
            RoadFeature([(9.48, 47.13), (9.52, 47.14)], "secondary", name="Churerstrasse"),
        ],
        bg_lines=[BackgroundLineFeature([(9.51, 47.10), (9.52, 47.18)], "river", "Rhein")],
        polygons=[PolygonFeature([[(9.50, 47.13), (9.53, 47.13), (9.53, 47.16), (9.50, 47.13)]], "forest")],
        places=[
            PlaceFeature(9.521, 47.141, "Vaduz", "town", population=5000),
            PlaceFeature(9.490, 47.135, "Sevelen", "village", population=4500),
        ],
        addresses=[AddressPoint(9.521, 47.141, "Grenzstrasse", "1", city="Vaduz")],
        pois=[PoiFeature(9.521, 47.141, "Hotel Krone", 0x1080)],
        barriers=[(9.525, 47.145)],
        tmc=[TmcLocation(51, 9, 100, "P", lon=9.50, lat=47.14, name="Sevelen")],
        city_areas=[PolygonFeature([[(9.50, 47.12), (9.56, 47.12), (9.56, 47.17), (9.50, 47.12)]], "city", name="Vaduz")],
        highway_facilities=[HighwayFacility(9.51, 47.14, "exit", ref="7", name="Sevelen")],
        bbox=(9.47, 47.10, 9.57, 47.18),
    )
    ds_li = OsmDataset(
        roads=[
            # Same two-way border roads (odd & even length) reversed in adjacent country extract
            RoadFeature(list(reversed(border_pts)), "primary", name="Grenzstrasse", ref="B 1", oneway=0),
            RoadFeature(list(reversed(even_border)), "secondary", name="Vierpunktweg", oneway=0),
            RoadFeature([(9.56, 47.16), (9.60, 47.17)], "secondary", name="Landstrasse"),
        ],
        bg_lines=[BackgroundLineFeature([(9.51, 47.10), (9.52, 47.18)], "river", "Rhein")],
        polygons=[PolygonFeature([[(9.50, 47.13), (9.53, 47.13), (9.53, 47.16), (9.50, 47.13)]], "forest")],
        places=[
            PlaceFeature(9.521, 47.141, "Vaduz", "town", population=5800),  # higher population wins
            PlaceFeature(9.595, 47.235, "Feldkirch", "town", population=35000),
        ],
        addresses=[AddressPoint(9.521, 47.141, "Grenzstrasse", "1", city="Vaduz")],
        pois=[PoiFeature(9.521, 47.141, "Hotel Krone", 0x1080)],
        barriers=[(9.525, 47.145)],
        tmc=[TmcLocation(30, 1, 200, "P", lon=9.53, lat=47.15, name="Vaduz")],
        city_areas=[PolygonFeature([[(9.50, 47.12), (9.56, 47.12), (9.56, 47.17), (9.50, 47.12)]], "city", name="Vaduz")],
        highway_facilities=[HighwayFacility(9.51, 47.14, "exit", ref="7", name="Sevelen")],
        bbox=(9.51, 47.12, 9.63, 47.25),
    )

    merged = merge_datasets([ds_ch, ds_li])
    assert len(merged.roads) == 4  # 2 deduplicated border roads (3-pt + 4-pt reversed) + 2 unique
    assert len(merged.bg_lines) == 1
    assert len(merged.polygons) == 1
    assert len(merged.places) == 3
    vaduz = next(p for p in merged.places if p.name == "Vaduz")
    assert vaduz.population == 5800
    assert len(merged.addresses) == 1
    assert len(merged.pois) == 1
    assert len(merged.barriers) == 1
    assert len(merged.tmc) == 2
    assert len(merged.city_areas) == 1
    assert len(merged.highway_facilities) == 1
    assert merged.bbox == (9.47, 47.10, 9.63, 47.25)

    # Full cross-border KIWI build detects multiple countries automatically (CH + LI + AT)
    tiled = tile_dataset(merged, split_junctions=True)
    alldata, extras, stats = build_kiwi_disc_files(tiled, bbox=merged.bbox, routing=True, country="auto", dataset=merged)
    assert len(alldata) > 0
    assert stats.sds_stats is not None and stats.sds_stats.countries >= 2
    assert "IDX/ZONESEL.IDX" in extras


def test_read_osm_multi_gpkg_and_cli(tmp_path: Path) -> None:
    """read_osm_multi and CLI accept multiple input files seamlessly."""
    g1 = _make_gpkg(
        tmp_path / "de_part.gpkg",
        [("primary", "Grenzallee", [(10.10, 47.55), (10.15, 47.55)])],
        [("Oberstdorf", "town", 10.12, 47.55)],
    )
    g2 = _make_gpkg(
        tmp_path / "at_part.gpkg",
        [("primary", "Grenzallee", [(10.15, 47.55), (10.20, 47.55)])],
        [("Reutte", "town", 10.18, 47.55)],
    )
    ds = read_osm_multi([g1, g2])
    assert len(ds.roads) == 2
    assert {p.name for p in ds.places} == {"Oberstdorf", "Reutte"}

    out_iso = tmp_path / "de_at.iso"
    rc = cli.main([str(g1), str(g2), "-o", str(out_iso), "--country", "auto", "--iso-backend", "pure", "--workers", "1"])
    assert rc == 0
    assert out_iso.is_file() and out_iso.stat().st_size > 0


def test_profiles_crud_and_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Saved profiles CRUD, case-insensitive lookup, corrupt JSON safety, and CLI --save-profile/--profile."""
    store = tmp_path / "profiles.json"
    assert profiles.list_profiles(store) == []

    saved = profiles.save_profile(
        "DACH Holiday",
        {
            "input_paths": ["/maps/bayern.osm.pbf", "/maps/austria.osm.pbf"],
            "geofabrik_regions": ["germany/bayern", "austria"],
            "country": "auto",
            "title": "DACH_2027",
            "bbox": [9.0, 46.5, 13.5, 49.0],
            "compress": True,
            "sd_target": "/tmp/card.img",
        },
        store,
    )
    assert saved["name"] == "DACH Holiday"
    assert saved["input_paths"] == ["/maps/bayern.osm.pbf", "/maps/austria.osm.pbf"]
    assert saved["geofabrik_regions"] == ["germany/bayern", "austria"]
    assert saved["compress"] is True
    assert profiles.get_profile("dach holiday", store)["title"] == "DACH_2027"  # type: ignore[index]

    # Overwriting with different case replaces cleanly without duplicating
    profiles.save_profile("dach holiday", {"title": "DACH_NEW"}, store)
    assert len(profiles.list_profiles(store)) == 1
    assert profiles.list_profiles(store)[0]["title"] == "DACH_NEW"

    # Reject invalid names
    with pytest.raises(ValueError):
        profiles.save_profile("   ", {}, store)
    with pytest.raises(ValueError):
        profiles.save_profile("bad/name", {}, store)

    assert profiles.delete_profile("DACH HOLIDAY", store) is True
    assert profiles.delete_profile("DACH HOLIDAY", store) is False

    # Corrupt JSON & malformed field types (null/NaN bbox, bad sd_fat_mb) must recover safely
    store.write_text("{corrupt", encoding="utf-8")
    assert profiles.list_profiles(store) == []
    store.write_text(
        json.dumps({"profiles": {"Ok": {"bbox": [None, 1, 2, 3], "sd_fat_mb": [], "title": "SAFE"}}}),
        encoding="utf-8",
    )
    loaded = profiles.list_profiles(store)
    assert len(loaded) == 1 and loaded[0]["bbox"] is None and loaded[0]["sd_fat_mb"] == 16

    # CLI --save-profile & --list-profiles & --profile
    monkeypatch.setattr(profiles, "default_profiles_path", lambda: store)
    g1 = _make_gpkg(tmp_path / "mini.gpkg", [("primary", "Main", [(7.86, 49.84), (7.88, 49.84)])], [("Town", "town", 7.87, 49.84)])
    out_iso = tmp_path / "prof.iso"
    assert cli.main([str(g1), "-o", str(out_iso), "--title", "MY_PROF", "--save-profile", "MyTest", "--iso-backend", "pure", "--workers", "1"]) == 0
    assert cli.main(["--list-profiles"]) == 0
    assert profiles.get_profile("MyTest", store)["title"] == "MY_PROF"  # type: ignore[index]


def test_gui_profiles_api_and_1click_sd_refresh(tmp_path: Path) -> None:
    """GUI /api/profiles CRUD, multi-input /api/build, and /api/profiles/refresh-sd keep Partition 1 bit-identical."""
    g1 = _make_gpkg(tmp_path / "a.gpkg", [("primary", "Weg A", [(7.86, 49.84), (7.88, 49.84)])], [("OrtA", "town", 7.87, 49.84)])
    g2 = _make_gpkg(tmp_path / "b.gpkg", [("primary", "Weg B", [(7.88, 49.84), (7.90, 49.84)])], [("OrtB", "town", 7.89, 49.84)])

    # Build an initial compact SD card .img so we can test 1-Click Partition 2 refresh
    init_iso = tmp_path / "init.iso"
    ds0 = read_osm_multi([g1])
    ad0, ex0, _ = build_kiwi_disc_files(tile_dataset(ds0), bbox=ds0.bbox, dataset=ds0)
    build_iso(ad0, init_iso, extra_files=ex0, backend="pure", min_sectors=0)
    sd_img = tmp_path / "rnse_card.img"
    sd_stats = build_sd_image(init_iso, sd_img, fat_mb=16, fs="fat16")
    # Extend raw image by 2 MiB to simulate a real SD card with room behind Partition 1
    with sd_img.open("ab") as fh:
        fh.write(b"\x00" * (2 * 1024 * 1024))
    p1_end = sd_stats.part2_start_lba * 512
    p1_before = sd_img.read_bytes()[512:p1_end]

    srv, state = create_server("127.0.0.1", 0, project_root=tmp_path, workers=1)
    state.profiles_path = tmp_path / "gui_profiles.json"
    port = srv.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        def post(ep: str, body: dict) -> dict:
            req = urllib.request.Request(
                base + ep,
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                return json.loads(resp.read().decode())

        def get(ep: str) -> dict:
            with urllib.request.urlopen(base + ep) as resp:
                return json.loads(resp.read().decode())

        # 1. Save multi-input profile
        res = post(
            "/api/profiles",
            {
                "name": "Commute",
                "input_paths": [str(g1), str(g2)],
                "title": "COMMUTE",
                "country": "DE",
                "sd_target": str(sd_img),
                "sd_fit_data": True,
            },
        )
        assert res["profile"]["name"] == "Commute"
        assert len(get("/api/profiles")["profiles"]) == 1

        # 2. Refresh without strict boolean confirm=True must fail with 400 (including truthy string "false")
        for bad_confirm in (False, "false", 1):
            with pytest.raises(urllib.error.HTTPError) as exc:
                post("/api/profiles/refresh-sd", {"name": "Commute", "confirm": bad_confirm})
            assert exc.value.code == 400

        # 3. 1-Click SD Refresh (dry_run=False, confirm=True) builds merged map & updates Partition 2
        started = post(
            "/api/profiles/refresh-sd",
            {"name": "Commute", "confirm": True, "redownload": False, "output_dir": str(tmp_path / "out")},
        )
        jid = started["job_id"]
        deadline = time.time() + 30.0
        snap = {}
        while time.time() < deadline:
            snap = get(f"/api/jobs/{jid}")
            if snap["status"] in ("completed", "failed", "cancelled"):
                break
            time.sleep(0.1)
        assert snap["status"] == "completed", snap.get("error") or snap.get("logs")
        assert snap["stats"]["places"] == 2
        # Partition 1 (FAT + MP3 area) MUST be 100% bit-identical!
        assert sd_img.read_bytes()[512:p1_end] == p1_before

        # 4. Delete profile
        del_res = post("/api/profiles/delete", {"name": "Commute"})
        assert del_res["profiles"] == []
    finally:
        srv.shutdown()
        srv.server_close()
        state.cleanup()
