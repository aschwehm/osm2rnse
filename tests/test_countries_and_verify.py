"""Tests for v0.1.4: Expanded 24 European Countries and Pre-Flash Quality Verifier."""

from __future__ import annotations

import json
import struct
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from osm2rnse import cli
from osm2rnse.countries import COUNTRIES, COUNTRY_METADATA, country_at, map_countries
from osm2rnse.gui import create_server
from osm2rnse.iso_builder import build_iso, compress_disc_files
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files, build_metadata, build_spw_cfg
from osm2rnse.osm_reader import OsmDataset, PlaceFeature, PoiFeature, RoadFeature
from osm2rnse.sd_builder import build_sd_image
from osm2rnse.tmc_writer import TMC_COUNTRIES
from osm2rnse.verifier import verify_disc
from osm2rnse.verpara_writer import shield_code


def _sample_dataset(lon: float = 12.496, lat: float = 41.903, city: str = "Roma", street: str = "Via del Corso") -> OsmDataset:
    roads = [
        RoadFeature(
            coords=[(lon - 0.004, lat), (lon, lat), (lon + 0.004, lat)],
            highway="primary",
            name=street,
            ref="SS1",
            maxspeed=50,
            oneway=False,
        ),
        RoadFeature(
            coords=[(lon, lat - 0.004), (lon, lat), (lon, lat + 0.004)],
            highway="residential",
            name=f"{street} Nord",
            maxspeed=30,
            oneway=False,
        ),
    ]
    places = [PlaceFeature(name=city, place="city", lon=lon, lat=lat)]
    pois = [PoiFeature(name=f"Fuel {city}", ctgy=0x3200, lon=lon + 0.001, lat=lat + 0.001)]
    return OsmDataset(
        roads=roads,
        places=places,
        pois=pois,
        bbox=(lon - 0.01, lat - 0.01, lon + 0.01, lat + 0.01),
    )


def test_all_24_countries_tables_consistent() -> None:
    assert len(COUNTRIES) == 24
    assert set(COUNTRIES) == set(COUNTRY_METADATA)
    assert len({c.zone for c in COUNTRIES.values()}) == 24
    assert set(c.zone for c in COUNTRIES.values()) == set(range(1, 25))
    assert len({c.code for c in COUNTRIES.values()}) == 24
    assert len({c.plate for c in COUNTRIES.values()}) == 24
    assert {iso for iso, _, _ in TMC_COUNTRIES.values()} == set(COUNTRIES)

    for iso, c in COUNTRIES.items():
        assert len(c.names) == 8
        assert 1 <= len(c.plate) <= 3 and c.plate.isascii()
        for nm in c.names:
            nm.encode("latin-1")
        iso3, lang, _lht = COUNTRY_METADATA[iso]
        assert len(iso3) == 3 and len(lang) == 3


def test_country_at_all_24_capitals_and_islands() -> None:
    points: dict[str, list[tuple[float, float]]] = {
        "DE": [(13.405, 52.520), (8.682, 50.110)],
        "AT": [(16.373, 48.208), (11.392, 47.268)],
        "CH": [(7.447, 46.948), (8.541, 47.377)],
        "LI": [(9.521, 47.141)],
        "FR": [(2.352, 48.856), (8.738, 41.919)],  # Paris + Ajaccio (Corsica)
        "NL": [(4.904, 52.368)],
        "BE": [(4.352, 50.850)],
        "LU": [(6.131, 49.611)],
        "IT": [(12.496, 41.903), (9.190, 45.464), (13.361, 38.116), (9.122, 39.223)],  # Rome, Milan, Palermo, Cagliari
        "ES": [(-3.704, 40.417), (2.173, 41.385), (2.650, 39.569), (-15.413, 28.124)],  # Madrid, Barcelona, Palma, Gran Canaria
        "PT": [(-9.139, 38.722), (-8.629, 41.158)],  # Lisbon, Porto
        "DK": [(12.568, 55.676), (12.614, 56.036), (14.918, 55.128), (10.204, 56.163), (10.402, 55.404)],  # Copenhagen, Helsingor, Bornholm, Aarhus, Odense
        "SE": [(18.069, 59.329), (13.004, 55.605)],  # Stockholm, Malmo
        "NO": [(10.752, 59.914), (5.322, 60.391)],  # Oslo, Bergen
        "FI": [(24.938, 60.170), (23.761, 61.498)],  # Helsinki, Tampere
        "GB": [(-0.128, 51.507), (-3.188, 55.953), (-5.930, 54.597), (-7.309, 54.997), (-7.638, 54.345)],  # London, Edinburgh, Belfast, Derry, Enniskillen
        "IE": [(-6.260, 53.350), (-8.476, 51.899)],  # Dublin, Cork
        "PL": [(21.012, 52.230), (19.945, 50.065)],  # Warsaw, Krakow
        "CZ": [(14.438, 50.075), (16.607, 49.195)],  # Prague, Brno
        "SK": [(17.108, 48.149), (21.261, 48.716)],  # Bratislava, Kosice
        "HU": [(19.040, 47.498), (21.627, 47.532)],  # Budapest, Debrecen
        "SI": [(14.506, 46.057), (15.646, 46.555)],  # Ljubljana, Maribor
        "HR": [(15.982, 45.815), (16.440, 43.508)],  # Zagreb, Split
        "GR": [(23.727, 37.984), (22.944, 40.640), (25.144, 35.339)],  # Athens, Thessaloniki, Heraklion
    }
    for iso, coords in points.items():
        for lon, lat in coords:
            assert country_at(lon, lat) == iso, f"Expected {iso} at ({lon}, {lat}), got {country_at(lon, lat)}"


def test_metadata_table_has_24_countries_and_lht_for_gb_ie() -> None:
    meta = build_metadata()
    assert len(meta) == 2048
    assert meta[16] == 24
    pos = 16 + 3 + 24
    entries: dict[int, tuple[bytes, bytes, bytes]] = {}
    for _ in range(24):
        code = meta[pos]
        iso3 = meta[pos + 1 : pos + 4]
        mid = meta[pos + 4 : pos + 19]
        lang = meta[pos + 19 : pos + 22]
        entries[code] = (iso3, mid, lang)
        pos += 22
    assert set(entries) == {c.code for c in COUNTRIES.values()}
    lht_mid = bytes.fromhex("00010101ffffffffffffffff000001")
    rht_mid = bytes.fromhex("01000101ffffffffffffffff000001")
    for iso, c in COUNTRIES.items():
        iso3, mid, lang = entries[c.code]
        exp_iso3, exp_lang, exp_lht = COUNTRY_METADATA[iso]
        assert iso3 == exp_iso3
        assert lang == exp_lang
        assert mid == (lht_mid if exp_lht else rht_mid)


def test_eu_shield_codes() -> None:
    # Existing DE shields unchanged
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
    # New European motorway & trunk shields (French D-roads must NOT get blue motorway shields)
    assert shield_code("M25") == 2133
    assert shield_code("D920") is None
    assert shield_code("S8") == 2132
    assert shield_code("AP-7") == 2133
    assert shield_code("N7") == 2112
    assert shield_code("SS16") == 2114
    assert shield_code("DK 94") == 2114
    assert shield_code("E 42") == 2113


def test_build_and_verify_iso_compressed_and_sd(tmp_path: Path) -> None:
    ds = _sample_dataset(lon=-0.128, lat=51.507, city="London", street="Oxford Street")
    assert map_countries(ds, ds.bbox) == ("GB",)
    alldata, extra, stats = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, dataset=ds)
    assert b"CT_GB.SML" in extra["SDS/SML/SMLFILE.CSV"]
    assert b"United Kingdom" in extra["IDX/ZONESEL.IDX"]
    spw = build_spw_cfg([COUNTRIES["GB"].code])
    assert struct.unpack_from(">BHBHH", spw, 0) == (1, 2, 4, 15, 0x3FFF)

    # 1. Uncompressed ISO
    iso_plain = build_iso(alldata, tmp_path / "london_plain.iso", extra_files=extra, backend="pure", min_sectors=0)
    rep_plain = verify_disc(iso_plain)
    assert rep_plain.ok, rep_plain.format_text()
    assert rep_plain.container == "iso"
    assert rep_plain.summary["compressed"] is False
    assert rep_plain.summary["metadata_countries"] == 24
    assert 10 in rep_plain.summary["parcels_by_level"]

    # 2. 05.CMP EXPBPE Compressed ISO
    c_alldata, c_extra, _cstats = compress_disc_files(alldata, extra)
    iso_cmp = build_iso(c_alldata, tmp_path / "london_cmp.iso", extra_files=c_extra, backend="pure", min_sectors=0)
    rep_cmp = verify_disc(iso_cmp)
    assert rep_cmp.ok, rep_cmp.format_text()
    assert rep_cmp.summary["compressed"] is True
    assert rep_cmp.summary["metadata_countries"] == 24
    assert any(c.name == "sds_spelling" and c.status == "ok" for c in rep_cmp.checks)

    # 3. SD card .img (MBR + FAT16 + 0x96)
    sd_stats = build_sd_image(iso_plain, tmp_path / "london.img", fat_mb=16)
    rep_sd = verify_disc(sd_stats.image_path)
    assert rep_sd.ok, rep_sd.format_text()
    assert rep_sd.container == "sd"
    assert rep_sd.summary["sd_part1_mb"] > 0 and rep_sd.summary["sd_part2_mb"] > 0


def test_verify_detects_corruption(tmp_path: Path) -> None:
    # Missing file
    rep_missing = verify_disc(tmp_path / "nope.iso")
    assert not rep_missing.ok

    # Bad MBR in .img
    bad_img = tmp_path / "bad.img"
    bad_img.write_bytes(b"\x00" * 4096)
    rep_bad_img = verify_disc(bad_img)
    assert not rep_bad_img.ok
    assert any(c.name == "container_layout" and c.status == "fail" for c in rep_bad_img.checks)

    # Corrupt ALLDATA.KWI DATAVOL magic inside a real ISO
    ds = _sample_dataset()
    alldata, extra, _ = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, dataset=ds)
    broken_alldata = bytearray(alldata)
    broken_alldata[0x00C:0x020] = b"BROKEN_FORMAT_STRING"
    bad_iso = build_iso(bytes(broken_alldata), tmp_path / "bad_hdr.iso", extra_files=extra, backend="pure", min_sectors=0)
    rep_bad_hdr = verify_disc(bad_iso)
    assert not rep_bad_hdr.ok
    assert any(c.name == "alldata_header" and c.status == "fail" for c in rep_bad_hdr.checks)

    # Truncated ALLDATA.KWI (must return fail report cleanly, never raise struct.error)
    trunc_iso = build_iso(alldata[:4096], tmp_path / "trunc.iso", extra_files=extra, backend="pure", min_sectors=0)
    rep_trunc = verify_disc(trunc_iso)
    assert not rep_trunc.ok

    # Truncated SD .img where Partition 2 extends past EOF
    good_iso = build_iso(alldata, tmp_path / "good.iso", extra_files=extra, backend="pure", min_sectors=0)
    sd_full_stats = build_sd_image(good_iso, tmp_path / "full.img", fat_mb=16)
    trunc_sd = tmp_path / "trunc_sd.img"
    p2_end_bytes = (sd_full_stats.part2_start_lba + sd_full_stats.part2_sectors) * 512
    trunc_sd.write_bytes(sd_full_stats.image_path.read_bytes()[: p2_end_bytes - 4096])
    rep_trunc_sd = verify_disc(trunc_sd)
    assert not rep_trunc_sd.ok
    assert any(c.name == "container_layout" and c.status == "fail" for c in rep_trunc_sd.checks)

    # Corrupt 05.CMP compressed block (must fail cleanly, never raise ValueError)
    c_alldata, c_extra, _ = compress_disc_files(alldata, extra)
    bad_cmp_alldata = b"\x00" * len(c_alldata)
    bad_cmp_iso = build_iso(bad_cmp_alldata, tmp_path / "bad_cmp.iso", extra_files=c_extra, backend="pure", min_sectors=0)
    rep_bad_cmp = verify_disc(bad_cmp_iso)
    assert not rep_bad_cmp.ok


def test_cli_verify_and_gui_api_verify(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    ds = _sample_dataset()
    alldata, extra, _ = build_kiwi_disc_files(tile_dataset(ds), bbox=ds.bbox, dataset=ds)
    iso = build_iso(alldata, tmp_path / "roma.iso", extra_files=extra, backend="pure", min_sectors=0)

    # CLI verify text & --json
    assert cli.main(["verify", str(iso)]) == 0
    out_txt = capsys.readouterr().out
    assert "[verify] PASS:" in out_txt

    assert cli.main(["verify", str(iso), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["failures"] == 0
    assert payload["summary"]["metadata_countries"] == 24

    # CLI verify on missing file returns 1
    assert cli.main(["verify", str(tmp_path / "missing.iso")]) == 1
    capsys.readouterr()

    # GUI POST /api/verify
    server, _state = create_server("127.0.0.1", 0, project_root=tmp_path, workers=1)
    url = f"http://127.0.0.1:{server.server_port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"{url}/api/verify",
            data=json.dumps({"path": str(iso)}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        assert res["ok"] is True
        assert res["container"] == "iso"

        bad_req = urllib.request.Request(
            f"{url}/api/verify",
            data=json.dumps({"path": str(tmp_path / "not_iso.txt")}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(bad_req, timeout=10)
        assert exc.value.code == 400
    finally:
        server.shutdown()
        server.server_close()
