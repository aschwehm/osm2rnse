"""Unit tests for clean-room RNS-E SDS (/SDS/SML/) speech spelling list generation."""

from __future__ import annotations

import struct
from pathlib import Path

import pytest

from osm2rnse.countries import COUNTRIES
from osm2rnse.gui import _INDEX_HTML
from osm2rnse.iso_builder import build_iso, compress_disc_files
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import OsmDataset, PlaceFeature, RoadFeature
from osm2rnse.sds_writer import (
    MAX_CSV_CITY_BYTES,
    MAX_SML_NAME_BYTES,
    build_sds_files,
    format_sml_file,
    format_smlfile_csv,
    sanitize_sml_name,
)


def _synthetic_dataset(
    places: list[PlaceFeature] | None = None,
    roads: list[RoadFeature] | None = None,
) -> OsmDataset:
    if places is None:
        places = [
            PlaceFeature(name="Bad Kreuznach", place="town", lon=7.867, lat=49.841),
            PlaceFeature(name="Bingen am Rhein", place="town", lon=7.895, lat=49.967),
            PlaceFeature(name="Ürzig", place="village", lon=7.001, lat=49.985),
            PlaceFeature(name="Äpfingen", place="village", lon=9.840, lat=48.150),
        ]
    if roads is None:
        roads = [
            RoadFeature(
                name="Mannheimer Straße",
                ref="",
                highway="primary",
                coords=[(7.865, 49.840), (7.869, 49.842)],
            ),
            RoadFeature(
                name="Römerstraße",
                ref="",
                highway="residential",
                coords=[(7.866, 49.841), (7.868, 49.8415)],
            ),
            RoadFeature(
                name="Bahnhofplatz",
                ref="",
                highway="secondary",
                coords=[(7.867, 49.8405), (7.870, 49.8412)],
            ),
        ]
    lons = [p.lon for p in places] + [c[0] for r in roads for c in r.coords]
    lats = [p.lat for p in places] + [c[1] for r in roads for c in r.coords]
    bbox = (min(lons) - 0.02, min(lats) - 0.02, max(lons) + 0.02, max(lats) + 0.02)
    return OsmDataset(
        roads=roads,
        bg_lines=[],
        polygons=[],
        places=places,
        pois=[],
        addresses=[],
        bbox=bbox,
    )


def _read_iso_tree(iso_path: Path) -> dict[str, bytes]:
    """Minimal pure-Python ISO-9660 reader to verify nested /SDS/SML/ directories."""
    data = iso_path.read_bytes()
    pvd = data[16 * 2048 : 17 * 2048]
    assert pvd[0:6] == b"\x01CD001"
    root_rec = pvd[156:190]
    root_lba = struct.unpack_from("<I", root_rec, 2)[0]
    root_sz = struct.unpack_from("<I", root_rec, 10)[0]

    out: dict[str, bytes] = {}

    def walk(lba: int, size: int, prefix: str) -> None:
        buf = data[lba * 2048 : lba * 2048 + size]
        pos = 0
        while pos < len(buf):
            rec_len = buf[pos]
            if rec_len == 0:
                pos = ((pos // 2048) + 1) * 2048
                continue
            elba = struct.unpack_from("<I", buf, pos + 2)[0]
            esz = struct.unpack_from("<I", buf, pos + 10)[0]
            flags = buf[pos + 25]
            id_len = buf[pos + 32]
            ident = buf[pos + 33 : pos + 33 + id_len]
            pos += rec_len
            if ident in (b"\x00", b"\x01"):
                continue
            name = ident.decode("ascii").split(";")[0]
            full = f"{prefix}/{name}" if prefix else name
            if flags & 0x02:
                walk(elba, esz, full)
            else:
                out[full] = data[elba * 2048 : elba * 2048 + esz]

    walk(root_lba, root_sz, "")
    return out


def test_sanitize_sml_name() -> None:
    assert sanitize_sml_name("Mannheimer Straße") == b"MANNHEIMER STRASSE"
    assert sanitize_sml_name("Köln; Nord\r\n") == "KÖLN NORD".encode("latin-1")
    assert sanitize_sml_name("   \x00\t  ") == b""
    long_name = "A" * 100
    assert len(sanitize_sml_name(long_name)) == MAX_SML_NAME_BYTES


def test_format_sml_file_header_sorting_and_indices() -> None:
    raw, count = format_sml_file(
        ["Zürich", "Aarau", "Ägetswil", "Aarau", "Mannheimer Straße", ""],
        column2="CITY",
    )
    assert count == 4
    lines = raw.splitlines(keepends=True)
    # 7 CRLF header lines
    assert lines[:7] == [
        b"#SML V1.0 ISO-8859-1 de;\r\n",
        b"#specifiles the colum with their contents\r\n",
        b"#Column1 Ortho\r\n",
        b"#Column2 CITY\r\n",
        b"#Column3 1\r\n",
        b"#Sort Ortho\r\n",
        b"#Separator 0x3b\r\n",
    ]
    # Data lines end with LF, sorted in raw ISO-8859-1 byte order (Ä = 0xC4 > Z = 0x5A)
    data_lines = lines[7:]
    assert data_lines == [
        b"AARAU;0;0\n",
        b"MANNHEIMER STRASSE;1;0\n",
        "ZÜRICH;2;0\n".encode("latin-1"),
        "ÄGETSWIL;3;0\n".encode("latin-1"),
    ]


def test_format_smlfile_csv_and_validation() -> None:
    csv_bytes = format_smlfile_csv(
        [
            ("CT_D.SML", 1, "D", b"0"),
            ("CT_CH.SML", 1, "CH", b"0"),
            ("ST_KOL01.SML", 2, "D", "KÖLN".encode("latin-1")),
        ]
    )
    assert csv_bytes == (
        b"CT_D.SML,1,D,0\r\n"
        b"CT_CH.SML,1,CH,0\r\n"
        + "ST_KOL01.SML,2,D,KÖLN\r\n".encode("latin-1")
    )
    assert not csv_bytes.endswith(b"\r\n\r\n")

    with pytest.raises(ValueError):
        format_smlfile_csv([])
    with pytest.raises(ValueError):
        format_smlfile_csv([("ST_BAD01.SML", 2, "D", b"NEUDORF, MAINZ")])


def test_build_sds_files_all_supported_countries() -> None:
    coords_by_iso = {
        "DE": (7.867, 49.841, "Bad Kreuznach"),
        "AT": (16.373, 48.208, "Wien"),
        "CH": (8.541, 47.377, "Zürich"),
        "LI": (9.521, 47.141, "Vaduz"),
        "FR": (7.752, 48.573, "Strasbourg"),
        "NL": (4.904, 52.367, "Amsterdam"),
        "BE": (4.352, 50.850, "Bruxelles"),
        "LU": (6.131, 49.611, "Luxembourg"),
    }
    places = [
        PlaceFeature(name=city, place="city", lon=lon, lat=lat)
        for lon, lat, city in coords_by_iso.values()
    ]
    ds = _synthetic_dataset(places=places, roads=[])
    iso_tuple = tuple(COUNTRIES.keys())
    files, stats = build_sds_files(ds, iso_tuple)

    assert "SDS/SML/SMLFILE.CSV" in files
    assert stats.countries == len(COUNTRIES)
    assert stats.cities >= len(COUNTRIES)
    csv_lines = files["SDS/SML/SMLFILE.CSV"].decode("latin-1").splitlines()
    for iso, country in COUNTRIES.items():
        ct_path = f"SDS/SML/CT_{country.plate}.SML"
        assert ct_path in files
        assert f"CT_{country.plate}.SML,1,{country.plate},0" in csv_lines
        # Strictly ISO-9660 8.3 uppercase filename
        fname = ct_path.split("/")[-1]
        stem, ext = fname.split(".")
        assert len(stem) <= 8 and len(ext) == 3 and fname == fname.upper()


def test_build_sds_files_prebuilt_street_sml_and_8_3_collision() -> None:
    places = [
        PlaceFeature(name="Berlin", place="city", lon=13.405, lat=52.520),
        PlaceFeature(name="Bergheim", place="town", lon=6.640, lat=50.955),
    ]
    roads = [
        RoadFeature(
            name=f"Berlin Straße {i}",
            ref="",
            highway="residential",
            coords=[(13.405, 52.520), (13.406, 52.521)],
        )
        for i in range(1, 12)
    ] + [
        RoadFeature(
            name=f"Bergheim Weg {i}",
            ref="",
            highway="residential",
            coords=[(6.640, 50.955), (6.641, 50.956)],
        )
        for i in range(1, 12)
    ]
    ds = _synthetic_dataset(places=places, roads=roads)
    files, stats = build_sds_files(ds, ("DE",), min_prebuilt_streets=5)

    assert stats.street_files == 2
    assert stats.streets == 22
    assert "SDS/SML/ST_BER01.SML" in files
    assert "SDS/SML/ST_BER02.SML" in files
    csv_text = files["SDS/SML/SMLFILE.CSV"].decode("latin-1")
    assert "ST_BER01.SML,2,D,BERGHEIM\r\n" in csv_text
    assert "ST_BER02.SML,2,D,BERLIN\r\n" in csv_text
    assert b"#Column2 STREET\r\n" in files["SDS/SML/ST_BER01.SML"]


def test_kiwi_disc_files_sds_uncompressed_and_pure_iso_nested_tree(tmp_path: Path) -> None:
    ds = _synthetic_dataset()
    tiled = tile_dataset(ds, split_junctions=True)
    alldata, extra_files, stats = build_kiwi_disc_files(
        tiled,
        title="SDS_TEST",
        bbox=ds.bbox,
        routing=True,
        country="DE",
        dataset=ds,
        pois=True,
        enable_tmc=False,
        enable_sds=True,
    )
    assert stats.sds_stats is not None
    assert stats.sds_stats.countries == 1
    assert "SDS/SML/SMLFILE.CSV" in extra_files
    assert "SDS/SML/CT_D.SML" in extra_files

    # Zero proprietary OEM files or acoustic models
    for path, content in extra_files.items():
        up = path.upper()
        assert not up.endswith((".GDD", ".WBD", ".ARD", ".BRD", ".SPM", ".OTD"))
        assert b"AISIN" not in content

    # 05.CMP compression MUST keep /SDS/SML/* uncompressed
    comp_ad, comp_extra, _cstats = compress_disc_files(alldata, extra_files)
    assert comp_extra["SDS/SML/SMLFILE.CSV"] == extra_files["SDS/SML/SMLFILE.CSV"]
    assert comp_extra["SDS/SML/CT_D.SML"] == extra_files["SDS/SML/CT_D.SML"]
    assert b"SMLFILE" not in comp_extra["05.CMP"]

    # Pure-Python ISO-9660 writer emits readable nested /SDS/SML/* tree
    iso_path = build_iso(
        comp_ad,
        tmp_path / "sds_pure.iso",
        extra_files=comp_extra,
        backend="pure",
        min_sectors=0,
    )
    tree = _read_iso_tree(iso_path)
    assert tree["SDS/SML/SMLFILE.CSV"] == extra_files["SDS/SML/SMLFILE.CSV"]
    assert tree["SDS/SML/CT_D.SML"] == extra_files["SDS/SML/CT_D.SML"]


def test_kiwi_disc_files_sds_disabled() -> None:
    ds = _synthetic_dataset()
    tiled = tile_dataset(ds, split_junctions=True)
    _alldata, extra_files, stats = build_kiwi_disc_files(
        tiled,
        title="NO_SDS",
        bbox=ds.bbox,
        routing=True,
        country="DE",
        dataset=ds,
        pois=False,
        enable_tmc=False,
        enable_sds=False,
    )
    assert stats.sds_stats is None
    assert not any(k.startswith("SDS/") for k in extra_files)


def test_cli_no_sds_flag_and_gui_toggle() -> None:
    # Verify CLI accepts --no-sds without error on --help / parser inspection
    from osm2rnse import cli
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with pytest.raises(SystemExit) as exc, redirect_stdout(buf):
        cli.main(["--help"])
    assert exc.value.code == 0
    assert "--no-sds" in buf.getvalue()

    # Verify GUI HTML includes the SDS toggle and EN/DE i18n keys
    assert 'id="opt-sds"' in _INDEX_HTML
    assert "tog_sds" in _INDEX_HTML
    assert "tip_sds" in _INDEX_HTML
    assert MAX_CSV_CITY_BYTES == 63


def test_duplicate_normalized_city_names_merge_streets_without_duplicate_csv_rows() -> None:
    ds = OsmDataset()
    pre = {
        "DE": (
            [b"MAINZ", b"MAINZ;"],
            {
                b"MAINZ": [b"STRASSE A", b"STRASSE B"],
                b"MAINZ;": [b"STRASSE C", b"STRASSE D"],
            },
        )
    }
    files, stats = build_sds_files(ds, ("DE",), min_prebuilt_streets=3, precollected=pre)
    assert stats.street_files == 1
    assert stats.streets == 4
    csv_lines = files["SDS/SML/SMLFILE.CSV"].decode("latin-1").splitlines()
    assert sum(1 for ln in csv_lines if ",2,D,MAINZ" in ln) == 1
    st_text = files["SDS/SML/ST_MAI01.SML"].decode("latin-1")
    for s in ("STRASSE A", "STRASSE B", "STRASSE C", "STRASSE D"):
        assert f"{s};" in st_text
