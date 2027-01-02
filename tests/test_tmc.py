"""RDS-TMC: OSM tags and location code lists to the TMC database in ALLDATA.KWI, read back by an own decoder."""

from __future__ import annotations

import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import pytest
from test_osm2rnse import _encode_svarint, _encode_varint, _pb_bytes, _pb_varint

from osm2rnse import tmc_writer
from osm2rnse.compress_bpe import compress_file_expbpe, decompress_bcmp_stream
from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import OsmDataset, PlaceFeature, RoadFeature, TmcLocation, parse_tmc_tags, read_osm
from osm2rnse.parallel import WorkerPool
from osm2rnse.tmc_writer import build_tmc_database, read_location_list, tmc_events

DE = "TMC:cid_58:tabcd_1:"
NONE32 = 0xFFFFFFFF


# ---------------------------------------------------------------------------
# Decoder, written against docs/formats/TMC.md
# ---------------------------------------------------------------------------


@dataclass
class Location:
    kind: int
    type: tuple[int, int]
    area: int
    name: str | None
    second: str | None
    linear: int
    road: str | None
    street: str | None
    negative: int
    positive: int
    exit_ref: str | None
    lat: float | None
    lon: float | None
    road_type: int


@dataclass
class Country:
    ecc: int
    firmware_code: int
    names: list[str]
    locations: dict[int, Location] = field(default_factory=dict)


class Database:
    def __init__(self, data: bytes) -> None:
        self.data = data
        assert len(data) % 2048 == 0 and self.u32(12) & 0xFFF000FF == 0xAF500000
        assert self.u16(16) == 0x0D
        self.frames = [(16 + 2 * self.u32(18 + 8 * i), 2 * self.u32(22 + 8 * i)) for i in range(3)]
        assert self.frames[0][0] == 16 + 2 * 0x0D
        assert all(a + n == b for (a, n), (b, _n) in zip(self.frames, self.frames[1:]))  # no gaps, no overlap
        assert sum(self.frames[2]) <= len(data)
        self.countries = self._countries()

    def u16(self, at: int) -> int:
        return struct.unpack_from(">H", self.data, at)[0]

    def u32(self, at: int) -> int:
        return struct.unpack_from(">I", self.data, at)[0]

    def texts(self, word: int) -> list[str]:
        """Return the text in the 8 languages; metric and imperial variant are the same."""
        base, size = self.frames[2]
        at = base + 2 * word
        words, *offsets = struct.unpack_from(">9H", self.data, at)
        assert 2 * (word + words) <= size
        out = []
        for offset in offsets:
            assert 9 <= offset < words
            length, zero = struct.unpack_from(">HH", self.data, at + 2 * offset)
            assert zero == 0 and offset + 2 + length <= words
            raw = self.data[at + 2 * offset + 4 :][: 2 * length]
            assert raw[-1] == 0
            metric, _, imperial = raw.rstrip(b"\0").decode("latin-1").partition("\\")
            assert metric == imperial
            out.append(metric)
        return out

    def text(self, word: int) -> str | None:
        return None if word == NONE32 else self.texts(word)[1]

    def _countries(self) -> dict[tuple[int, int], Country]:
        base, size = self.frames[0]
        head, at, count, stride = struct.unpack_from(">HIII", self.data, base)
        assert (head, at, stride) == (0x26, 0x13, 0x10)
        parts = [struct.unpack_from(">II", self.data, base + 14 + 8 * i) for i in range(3)]
        assert [p[0] for p in parts] == [0x13 + 16 * count, sum(parts[0]), sum(parts[1])] and 2 * sum(parts[2]) == size
        assert base + 2 * parts[1][0] <= tmc_writer.WINDOW_BYTES  # countries and blocks lie in the window
        out: dict[tuple[int, int], Country] = {}
        for i in range(count):
            row = struct.unpack_from(">BBBBIHHIHHIII", self.data, base + 2 * at + 32 * i)
            cc, ltn, firmware, ecc, blocks, n_blocks, five, records, n, five2, details, detail_words, name = row
            assert (five, five2, detail_words) == (5, 5, 26 * n)
            country = Country(ecc, firmware, self.texts(name))
            seen: list[int] = []
            for b in range(n_blocks):
                first, last, members, start = struct.unpack_from(
                    ">HHHI", self.data, base + 2 * (parts[0][0] + blocks) + 10 * b
                )
                assert start == 5 * 1000 * b and (members == 1000 or b == n_blocks - 1)
                codes = []
                for r in range(members):
                    at_record = base + 2 * (parts[1][0] + records + start) + 10 * r
                    code, kind, subtype, words, offset = struct.unpack_from(">HBBHI", self.data, at_record)
                    assert words & 0xFFF == 26 and offset == 26 * (len(seen) + r)
                    codes.append(code)
                    at_detail = base + 2 * (parts[2][0] + details + offset)
                    country.locations[code] = self._location(words >> 12, (kind, subtype), at_detail)
                assert (codes[0], codes[-1]) == (first, last)
                seen += codes
            assert len(seen) == n and seen == sorted(set(seen))
            out[cc, ltn] = country
        assert list(out) == sorted(out)
        return out

    def _location(self, kind: int, types: tuple[int, int], at: int) -> Location:
        d = struct.unpack_from(">HHHIIHHIIHHIIIIIH", self.data, at)
        assert d[2] == d[6] == 0xCCCC and (d[0] in (0x4000, 0x8000)) == (kind == 4)

        def degrees(value: int) -> float | None:
            sign = -1 if value >> 31 else 1
            return None if value == NONE32 else sign * (value >> 8 & 0x7FFFFF) / 28800

        name, second, road, street, exit_ref = (self.text(d[i]) for i in (3, 4, 7, 8, 11))
        place = degrees(d[14]), degrees(d[15])
        return Location(kind, types, d[1], name, second, d[5], road, street, d[9], d[10], exit_ref, *place, d[16])

    def event_parts(self) -> list[int]:
        base, size = self.frames[1]
        assert self.u16(base) == 0x1A
        parts = [struct.unpack_from(">II", self.data, base + 2 + 8 * i) for i in range(3)]
        assert parts[0][0] == 0x0D and 2 * sum(parts[2]) == size
        return [base + 2 * p[0] for p in parts]

    def events(self) -> dict[int, tuple[int, ...]]:
        base = self.event_parts()[0]
        head = struct.unpack_from(">HIHHIIHIHHIIH", self.data, base)
        assert head[:7] == (0x26, 0x13, 1, 5, 0x18, head[5], 7)
        first, last, zero, count = struct.unpack_from(">HHIH", self.data, base + 2 * 0x13)
        assert (first, last, zero, 7 * count) == (1, 0x7FF, 0, head[5])
        rows = [struct.unpack_from(">HHHIHH", self.data, base + 2 * 0x18 + 14 * i) for i in range(count)]
        assert [r[0] & 0xFFF for r in rows] == sorted({r[0] & 0xFFF for r in rows})
        return {r[0] & 0xFFF: r for r in rows}


def _point(code: int, **more: object) -> TmcLocation:
    fields = {"lon": 7.9, "lat": 49.9, "name": f"Ort {code}", **more}
    return TmcLocation(58, 1, code, "P", **fields)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# OSM tags
# ---------------------------------------------------------------------------


def test_tags_of_a_junction() -> None:
    tags = {
        "highway": "motorway_junction",
        "name": "Musterstadt-Nord",
        "ref": "51",
        DE + "LocationCode": "12345",
        DE + "LCLversion": "9.00",
        DE + "Class": "Point",
        DE + "Direction": "positive",
        DE + "PrevLocationCode": "12344",
        DE + "NextLocationCode": "12346",
    }
    (loc,) = parse_tmc_tags(tags)
    assert (loc.cid, loc.table, loc.code, loc.kind) == (58, 1, 12345, "P")
    assert (loc.name, loc.exit_ref, loc.negative, loc.positive) == ("Musterstadt-Nord", "51", 12344, 12346)
    assert (loc.type, loc.subtype) == (1, 3)


@pytest.mark.parametrize(
    ("tags", "relation", "expected"),
    [
        ({DE + "LocationCode": "7", DE + "Class": "Segment", "name": "A 1 Astadt - Bdorf [positive]", "ref": "A 1"},
         True, [(58, 1, 7, "L", "Astadt", "Bdorf")]),
        ({DE + "LocationCode": "8", DE + "Class": "Segment", "name": "TMC 8 (B 9 Cheim - Dburg)"},
         True, [(58, 1, 8, "L", "Cheim", "Dburg")]),
        ({DE + "LocationCode": "9", DE + "Class": "Road", "name": "Bundesstraße 9", "ref": "B 9"},
         True, [(58, 1, 9, "L", None, None)]),
        ({DE + "LocationCode": "10", "type": "boundary", "name": "Astadt"}, True, [(58, 1, 10, "A", "Astadt", None)]),
        ({"table": "58:1", "lcd": "11", "class": "A3.0", "type": "tmc:area", "name": "Eland"},
         True, [(58, 1, 11, "A", "Eland", None)]),
        ({DE + "LocationCode": "12;13", "name": "Platz"},
         False, [(58, 1, 12, "P", "Platz", None), (58, 1, 13, "P", "Platz", None)]),
        ({"TMC:cid_4:tabcd_1:LocationCode": "14", "TMC:cid_51:tabcd_9:LocationCode": "15"},
         False, [(4, 1, 14, "P", None, None), (51, 9, 15, "P", None, None)]),
        ({DE + "LocationCode": "16", DE + "Class": "Ferry"}, True, []),
        ({DE + "LocationCode": "none"}, False, []),
        ({DE + "LocationCode": "63488"}, False, []),
        ({DE + "Direction": "positive"}, False, []),
        ({"table": "x", "lcd": "3"}, True, []),
        ({"highway": "primary"}, False, []),
    ],
)  # fmt: skip
def test_tag_variants(tags: dict[str, str], relation: bool, expected: list[tuple]) -> None:
    found = parse_tmc_tags(tags, relation)
    assert [(x.cid, x.table, x.code, x.kind, x.name, x.second) for x in found] == expected


def _write_pbf(path: Path) -> None:
    """Junction on both carriageways of a motorway, a segment and a point relation, and a tagged way."""
    nodes = {
        1: (7.90, 49.90, {"highway": "motorway_junction", "name": "Astadt", "ref": "5", DE + "LocationCode": "101"}),
        2: (7.92, 49.90, {"highway": "motorway_junction", DE + "LocationCode": "101", DE + "NextLocationCode": "102"}),
        3: (7.90, 49.95, {}),
        4: (7.92, 49.95, {}),
        5: (9.00, 51.00, {DE + "LocationCode": "999"}),
    }
    ways = {
        10: ([1, 3], {"highway": "motorway", "ref": "A 1", "oneway": "yes"}),
        11: ([4, 2], {"highway": "motorway", "ref": "A 1", "oneway": "yes"}),
        12: ([3, 4], {"building": "yes", DE + "LocationCode": "103", "name": "Rasthof"}),
    }
    relations = {
        20: ([(1, 10), (1, 11)], {"type": "TMC", DE + "Class": "Segment", DE + "LocationCode": "50",
                                  "name": "A 1 Astadt - Bdorf", "ref": "A 1"}),
        21: ([(0, 3)], {"type": "TMC", DE + "Class": "Point", DE + "LocationCode": "102",
                        DE + "PrevLocationCode": "101"}),
        22: ([(1, 777)], {"type": "TMC", DE + "Class": "Point", DE + "LocationCode": "104"}),  # member not in the file
    }  # fmt: skip
    strings = [""]

    def sid(text: str) -> bytes:
        if text not in strings:
            strings.append(text)
        return _encode_varint(strings.index(text))

    def tagged(tags: dict[str, str]) -> bytes:
        return _pb_bytes(2, b"".join(map(sid, tags))) + _pb_bytes(3, b"".join(map(sid, tags.values())))

    def deltas(values: list[int]) -> bytes:
        return b"".join(_encode_svarint(b - a) for a, b in zip([0, *values], values))

    dense = _pb_bytes(1, deltas(list(nodes)))
    dense += _pb_bytes(8, deltas([round(n[1] * 1e7) for n in nodes.values()]))
    dense += _pb_bytes(9, deltas([round(n[0] * 1e7) for n in nodes.values()]))
    dense += _pb_bytes(10, b"".join(b"".join(sid(k) + sid(v) for k, v in n[2].items()) + b"\0" for n in nodes.values()))
    groups = [_pb_bytes(2, dense)]
    groups.append(b"".join(
        _pb_bytes(3, _pb_varint(1, wid) + tagged(tags) + _pb_bytes(8, deltas(refs)))
        for wid, (refs, tags) in ways.items()
    ))  # fmt: skip
    groups.append(b"".join(
        _pb_bytes(4, _pb_varint(1, rid) + tagged(tags) + _pb_bytes(8, b"\0" * len(members))
                  + _pb_bytes(9, deltas([m for _t, m in members])) + _pb_bytes(10, bytes(t for t, _m in members)))
        for rid, (members, tags) in relations.items()
    ))  # fmt: skip
    out = b""
    table = _pb_bytes(1, b"".join(_pb_bytes(1, s.encode()) for s in strings))
    for group in groups:  # one block per element type, as in real files
        block = table + _pb_bytes(2, group)
        blob = _pb_varint(2, len(block)) + _pb_bytes(3, zlib.compress(block))
        header = _pb_bytes(1, b"OSMData") + _pb_varint(3, len(blob))
        out += struct.pack(">I", len(header)) + header + blob
    path.write_bytes(out)


def test_pbf_to_database(tmp_path: Path) -> None:
    pbf = tmp_path / "tmc.osm.pbf"
    _write_pbf(pbf)
    ds = read_osm(pbf, bbox=(7.8, 49.8, 8.0, 50.0))
    assert sorted((x.kind, x.code) for x in ds.tmc) == [("L", 50), ("P", 101), ("P", 101), ("P", 102), ("P", 103)]
    assert len(ds.roads) == 2  # the tagged building adds no road
    assert any(x.code == 999 for x in read_osm(pbf).tmc)

    db, stats = build_tmc_database(ds)
    assert (stats.points, stats.linears, stats.areas, stats.skipped, stats.own_roads) == (3, 1, 0, 0, 0)
    locations = Database(db).countries[0xD, 1].locations
    junction = locations[101]
    assert (junction.name, junction.exit_ref, junction.road, junction.linear) == ("Astadt", "5", "2132\tA1", 50)
    assert (junction.lon, junction.lat) == (pytest.approx(7.91, abs=1e-4), pytest.approx(49.9, abs=1e-4))
    assert (junction.positive, locations[102].negative, locations[102].positive) == (102, 101, 0)
    assert (locations[50].name, locations[50].second, locations[50].road_type) == ("Astadt", "Bdorf", 0x0101)
    assert locations[103].name == "Rasthof"


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------


def test_countries_and_references() -> None:
    extra = [
        _point(7, negative=5, positive=9, linear=20, area=30),  # 5 and 30 are not in the table
        _point(9, ref="K 12", lon=-0.5, lat=-1.25, urban=True),
        TmcLocation(58, 1, 20, "L", ref="B 41"),
        TmcLocation(4, 1, 7, "P", lon=16.4, lat=48.2, name="Österreich-Ring"),
        TmcLocation(51, 9, 7, "A", name="Genève"),
        TmcLocation(99, 1, 7, "A", name="not a country of the unit"),
        TmcLocation(58, 1, 40, "P", name="no place"),
        TmcLocation(58, 1, 41, "P", lon=7.0, lat=50.0),  # nothing to show
    ]
    db, stats = build_tmc_database(None, extra)
    data = Database(db)
    assert {key: (c.ecc, c.firmware_code, c.names[1]) for key, c in data.countries.items()} == {
        (0x4, 9): (0xE1, 7, "Schweiz"),
        (0xA, 1): (0xE0, 8, "Österreich"),
        (0xD, 1): (0xE0, 3, "Deutschland"),
    }
    assert stats.locations_by_table == {"4:1": 1, "51:9": 1, "58:1": 3} and stats.skipped == 3
    german = data.countries[0xD, 1].locations
    assert (german[7].negative, german[7].positive, german[7].linear, german[7].area) == (0, 9, 20, 0)
    assert (german[9].lon, german[9].lat, german[9].road) == (-0.5, -1.25, "K 12")
    assert german[20].road == "2113\tB41" and german[20].lat is None
    assert data.countries[0x4, 9].locations[7].name == "Genève"


def test_more_than_one_block() -> None:
    db, stats = build_tmc_database(None, [_point(code) for code in range(3, 2504)])
    locations = Database(db).countries[0xD, 1].locations
    assert stats.points == len(locations) == 2501
    assert locations[2503].name == "Ort 2503"


def test_road_without_a_code_gets_one_outside_the_radio_range() -> None:
    ds = OsmDataset(
        roads=[
            RoadFeature([(7.9, 49.9), (7.91, 49.9)], "secondary", ref="L 400"),
            RoadFeature([(8.0, 49.9), (8.01, 49.9)], "residential", name="Hauptstraße"),
        ],
        tmc=[_point(11, name=None), _point(12, lon=8.0, name=None), _point(13, lon=8.5, name=None)],
    )
    db, stats = build_tmc_database(ds)
    assert (stats.points, stats.linears, stats.own_roads, stats.skipped) == (2, 0, 2, 1)
    locations = Database(db).countries[0xD, 1].locations
    assert locations[11].linear >= 0xF800 and locations[locations[11].linear].name == "L 400"
    assert locations[locations[12].linear].name == "Hauptstraße" and locations[12].street == "Hauptstraße"
    assert max(locations) < 0xFC00
    assert ds.tmc[0].ref is None  # the dataset stays as it was


def test_segment_takes_the_road_number_of_its_points() -> None:
    segments = [TmcLocation(58, 1, code, "L", name="Süd", second="Nord") for code in (20, 21)]
    points = [_point(1, ref="A 61", linear=20), _point(2, ref="A 61", linear=20)]
    points += [_point(3, ref="A 61", linear=21), _point(4, ref="A 60", linear=21)]
    db, _stats = build_tmc_database(OsmDataset(tmc=segments + points))
    locations = Database(db).countries[0xD, 1].locations
    assert locations[20].road == "2133\tA61"
    assert locations[21].road is None  # points of two roads


def test_events_cover_the_alert_c_list() -> None:
    events = {e.code: e for e in tmc_events()}
    assert len(events) == 1552 and max(events) == 2047
    db, _ = build_tmc_database(None, [_point(1)])
    data = Database(db)
    rows = data.events()
    assert set(rows) == set(events)
    code, flags, two, text, sign, icon = rows[101]
    assert (code >> 12, flags, two, sign, icon) == (1, 0xF141, 2, 3, 0x301)  # one way, dynamic, urgent, class 1
    assert data.texts(text)[:3] == ["Stationary traffic", "Stau", "Stationary traffic"]
    assert data.text(rows[215][3]) == "(Q) Unf(a/ä)ll(e), Stau"
    assert data.text(rows[701][3]) == "Bauarbeiten" and rows[701][5] == 0x200
    assert rows[401][5] == 0xE00 and rows[1701][5] == 0x1000 and rows[2030][5] == 0x1100
    assert rows[107][0] >> 12 & 4 and rows[2030][0] >> 12 & 8  # forecast, silent
    for row in rows.values():
        assert (row[4], row[5]) == (0xFFFF, 0xFFFF) or row[4] == row[5] >> 8
        assert all(t and len(t) < 97 for t in data.texts(row[3]))
        assert row[1] >> 12 in (*range(13), 15)


def test_quantifiers_and_supplements() -> None:
    db, _ = build_tmc_database(None, [_point(1)])
    data = Database(db)
    _, notes, base = data.event_parts()
    head, at, one, width, rows, words, four = struct.unpack_from(">HIHHIHH", data.data, notes)
    count = data.u16(notes + 2 * at + 8)
    assert (head, at, one, width, rows, words, four) == (0x12, 9, 1, 5, 0x0E, 4 * count, 4)
    codes = [data.u16(notes + 2 * 0x0E + 8 * i) for i in range(count)]
    assert codes == sorted(set(codes)) and len(codes) == len(tmc_writer._SUPPLEMENTS)
    head = struct.unpack_from(">HIHHIHH", data.data, base)
    assert head[:5] == (0x12, 9, 13, 4, 0x3D) and head[6] == 3
    tables = []
    for i in range(13):
        ident, offset, words = struct.unpack_from(">HIH", data.data, base + 2 * 9 + 8 * i)
        assert ident == (0x190 + i if i < 6 else 0x1FA + i - 6)
        kind, n = struct.unpack_from(">HH", data.data, base + 2 * offset)
        assert (kind, words) == (i, 2 + 3 * n)
        rows = [struct.unpack_from(">HI", data.data, base + 2 * offset + 4 + 6 * k) for k in range(n)]
        tables.append({value: data.text(text) for value, text in rows})
    assert (tables[0][28], tables[0][29], tables[0][0]) == ("28", "30", "36")
    assert (tables[1][5], tables[1][15], tables[1][0]) == ("10", "150", "1000")
    assert (tables[2][3], tables[3][20], tables[4][0]) == ("unter 30 m", "100 %", "160 km/h")
    assert (tables[5][10], tables[5][11], tables[5][23], tables[5][0]) == (
        "bis 50 Min.", "bis 1 Std.", "bis 18 Std.", "bis 72 Std.",
    )  # fmt: skip
    assert (tables[6][1], tables[7][144], tables[8][200], tables[9][101]) == ("-50 °C", "23:50", "60.0 t", "10.5 m")
    assert (tables[11][1], tables[12][1], tables[12][15]) == ("87.6 MHz", "153 kHz", "279 kHz")
    assert tables[12][16] == "531 kHz"  # medium wave follows long wave


def test_no_locations_no_database() -> None:
    for ds in (None, OsmDataset(), OsmDataset(tmc=[TmcLocation(99, 1, 5, "A", name="unknown country")])):
        db, stats = build_tmc_database(ds)
        assert db == b"" and stats.locations == 0


# ---------------------------------------------------------------------------
# Location code lists
# ---------------------------------------------------------------------------

EXCHANGE = {
    "NAMES.DAT": 'CID;LID;NID;NAME;NCOMMENT\r\n58;1;1;Astadt;\r\n58;1;2;"Bdorf; Süd";\r\n58;1;3;Ring;\r\n',
    "ROADS.DAT": (
        "CID;TABCD;LCD;CLASS;TCD;STCD;ROADNUMBER;RNID;N1ID;N2ID;POL_LCD;PES_LEV\r\n"
        "58;1;500;L;1;1;A61;;1;2;;1\r\n"
    ),
    "SEGMENTS.DAT": "CID;TABCD;LCD;CLASS;TCD;STCD;RNID;N1ID;N2ID;ROA_LCD;SEG_LCD\r\n58;1;501;L;3;0;;1;2;500;\r\n",
    "POINTS.DAT": (
        "CID;TABCD;LCD;CLASS;TCD;STCD;JUNCTIONNUMBER;RNID;N1ID;N2ID;POL_LCD;OTH_LCD;SEG_LCD;ROA_LCD;"
        "XCOORD;YCOORD;URBAN\r\n"
        "58;1;600;P;1;3;51;;1;;700;;501;500;+00794451;+04989323;0\r\n"
        "58;1;601;P;1;11;;3;2;;700;;;500;+00791000;+04993000;1\r\n"
    ),
    "POFFSETS.DAT": "CID;TABCD;LCD;NEG_OFF_LCD;POS_OFF_LCD\r\n58;1;600;;601\r\n58;1;601;600;\r\n",
    "ADMINISTRATIVEAREA.DAT": "CID;TCD;LCD;CLASS;TABCD;STCD;NID;POL_LCD\r\n58;10;700;A;1;0;2;\r\n",
}


@pytest.mark.parametrize("packed", [False, True])
def test_exchange_format(tmp_path: Path, packed: bool) -> None:
    source = tmp_path / ("list.zip" if packed else "list")
    if packed:
        with zipfile.ZipFile(source, "w") as archive:
            for name, text in EXCHANGE.items():
                archive.writestr(f"table/{name.lower()}", text.encode("cp1252"))
    else:
        source.mkdir()
        for name, text in EXCHANGE.items():
            (source / name).write_bytes(text.encode("utf-8"))
    db, stats = build_tmc_database(None, read_location_list(source))
    assert (stats.points, stats.linears, stats.areas, stats.from_list) == (2, 2, 1, 5)
    locations = Database(db).countries[0xD, 1].locations
    point = locations[600]
    assert (point.name, point.exit_ref, point.road, point.type) == ("Astadt", "51", "2133\tA61", (1, 3))
    assert (point.linear, point.area, point.negative, point.positive) == (501, 700, 0, 601)
    assert (point.lon, point.lat) == (pytest.approx(7.94451, abs=1e-4), pytest.approx(49.89323, abs=1e-4))
    assert (locations[601].name, locations[601].street, locations[601].linear) == ("Bdorf; Süd", "Ring", 500)
    assert (locations[501].name, locations[501].second, locations[501].linear) == ("Astadt", "Bdorf; Süd", 500)


def test_single_table_list_wins_over_osm(tmp_path: Path) -> None:
    source = tmp_path / "lcl.csv"
    source.write_bytes(
        "LOCATIONCODE;TYPE;SUBTYPE;ROADNUMBER;ROADNAME;FIRST_NAME;SECOND_NAME;AREA_REFERENCE;LINEAR_REFERENCE;"
        "NEGATIVE_OFFSET;POSITIVE_OFFSET;URBAN;EXIT_NUMBER;X_KOORD;Y_KOORD\n"
        "20;L1;1;B41;;Köln;Bonn;;;;;;;;\n"
        "21;P1;11;;;Köln-Süd;;;20;;22;0;;7,5;50,5\n"
        "22;P1.12;;;;Bonn;;;20;21;;0;;750000;5060000\n"
        ";;;;;;;;;;;;;;\n".encode("cp1252")
    )
    osm = OsmDataset(tmc=[_point(21, name="Old name"), _point(23)])
    db, stats = build_tmc_database(osm, read_location_list(source))
    assert (stats.points, stats.linears, stats.from_list) == (3, 1, 3)
    locations = Database(db).countries[0xD, 1].locations
    point = locations[21]
    assert (point.name, point.road, point.lon) == ("Köln-Süd", "2113\tB41", 7.5)
    assert (locations[22].type, locations[22].negative) == ((1, 12), 21)
    assert locations[22].lat == pytest.approx(50.6, abs=1e-4)
    assert locations[23].name == "Ort 23"  # only OSM knows it


def test_list_errors(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_location_list(tmp_path / "missing.csv")
    (tmp_path / "other.csv").write_text("a;b\n1;2\n")
    with pytest.raises(ValueError, match="No TMC locations"):
        read_location_list(tmp_path / "other.csv")


# ---------------------------------------------------------------------------
# ALLDATA.KWI
# ---------------------------------------------------------------------------


def _record(alldata: bytes, index: int) -> tuple[int, int]:
    return struct.unpack_from(">IH", alldata, 2048 + 18 * index)


def test_alldata_points_to_the_database(tmp_path: Path) -> None:
    ds = OsmDataset(
        roads=[RoadFeature([(7.9, 49.9), (7.91, 49.905)], "motorway", ref="A 61")],
        places=[PlaceFeature(7.9, 49.9, "Astadt", "town")],
        tmc=[_point(600, name=None)],
        bbox=(7.85, 49.85, 7.95, 49.95),
    )
    tiles = tile_dataset(ds)
    alldata, _, stats = build_kiwi_disc_files(tiles, bbox=ds.bbox, dataset=ds)
    dsa, size = _record(alldata, 27)
    assert dsa & 0xFF == 0 and 0 < 32 * size <= 0x7FFF  # the unit computes the length in signed 16 bits
    assert _record(alldata, 26) == (NONE32, 0)
    data = Database(alldata[(dsa >> 8) * 2048 :])
    assert data.countries[0xD, 1].locations[600].road == "2133\tA61"
    assert stats.tmc_stats is not None and stats.tmc_stats.points == 1

    plain, _, no_tmc = build_kiwi_disc_files(tiles, bbox=ds.bbox, dataset=ds, enable_tmc=False)
    assert _record(plain, 27) == (NONE32, 0) and no_tmc.tmc_stats is None
    assert stats.tmc_stats.stretches >= 1
    assert stats.tmc_stats.frame3_parcels >= 1
    assert stats.tmc_stats.frame3_bytes > 0
    assert len(alldata) > len(plain)

    bare = OsmDataset(roads=ds.roads, places=ds.places, bbox=ds.bbox)
    empty, _, none_found = build_kiwi_disc_files(tiles, bbox=ds.bbox, dataset=bare)
    assert empty == plain and none_found.tmc_stats is not None and none_found.tmc_stats.locations == 0

    source = tmp_path / "lcl.csv"
    source.write_text("CID;TABCD;LCD;CLASS;TCD;STCD;NAME;XCOORD;YCOORD\n4;1;5;P;1;3;Wien;1637000;4820000\n")
    listed, _, both = build_kiwi_disc_files(tiles, bbox=ds.bbox, dataset=ds, tmc_lcl_path=source)
    data = Database(listed[(_record(listed, 27)[0] >> 8) * 2048 :])
    assert set(data.countries) == {(0xA, 1), (0xD, 1)} and both.tmc_stats.from_list == 1  # type: ignore[union-attr]


def test_database_survives_compression() -> None:
    db, _ = build_tmc_database(None, [_point(code) for code in range(1, 50)])
    c = compress_file_expbpe("ALLDATA.KWI", db, pool=WorkerPool(1))
    assert c.compressed
    raw = decompress_bcmp_stream(c.data, c.n_blocks, c.last_block_bytes, c.block_sector_offsets, c.block_comp_sizes)
    assert raw[: len(db)] == db


def test_cli_tmc_flags_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from osm2rnse.cli import main

    dummy = tmp_path / "dummy.osm.pbf"
    dummy.write_bytes(b"")
    out = tmp_path / "out.iso"

    with pytest.raises(SystemExit) as exc:
        main([str(dummy), "-o", str(out), "--no-tmc", "--tmc-lcl", str(tmp_path / "lcl.csv")])
    assert exc.value.code == 2
    assert "--tmc-lcl" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main([str(dummy), "-o", str(out), "--tmc-lcl", str(tmp_path / "missing.csv")])
    assert exc.value.code == 1
    assert "invalid --tmc-lcl" in capsys.readouterr().err


def test_gui_tmc_api_validation(tmp_path: Path) -> None:
    import json
    import threading
    import urllib.error
    import urllib.request
    from osm2rnse.gui import _FILE_KINDS, create_server

    assert "tmc" in _FILE_KINDS
    dummy = tmp_path / "tiny.osm.pbf"
    dummy.write_bytes(b"")
    srv, _state = create_server("127.0.0.1", 0, project_root=tmp_path)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/build",
            data=json.dumps({
                "input_path": str(dummy),
                "output_dir": str(tmp_path),
                "tmc": True,
                "tmc_lcl_path": str(tmp_path / "does_not_exist.csv"),
            }).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req)
        assert exc.value.code == 400
        body = json.loads(exc.value.read().decode())
        assert "error" in body
    finally:
        srv.shutdown()
        srv.server_close()


def test_review_fixes_m1_m2_l1_l2(tmp_path: Path) -> None:
    import zipfile

    # M1: routing=True, address_search=False, pois=False, enable_tmc=True keeps TMC without building address indexes
    ds = OsmDataset(
        roads=[RoadFeature([(7.86, 49.84), (7.87, 49.85)], "motorway", name="A61", ref="A61")],
        places=[PlaceFeature(7.865, 49.845, "Bingen", "town")],
        tmc=[_point(101, name="Bingen Mitte", ref="A61")],
        bbox=(7.85, 49.83, 7.88, 49.86),
    )
    tiles = tile_dataset(ds, split_junctions=True)
    alldata, extras, stats = build_kiwi_disc_files(
        tiles, bbox=ds.bbox, routing=True, dataset=ds, pois=False, enable_tmc=True, address_search=False
    )
    assert stats.tmc_stats is not None and stats.tmc_stats.points == 1
    assert stats.address_stats is None
    assert stats.poi_stats is None
    assert not any(k.startswith("IDX/ITSDT") or k.startswith("IDX/AR") for k in extras)

    # M2: reject out-of-range table / lon / lat / non-finite values and wrap corrupt ZIP as ValueError
    bad_csv = tmp_path / "bad.csv"
    bad_csv.write_text(
        "CID;TABCD;LCD;CLASS;TCD;STCD;NAME;XCOORD;YCOORD\n"
        "58;300;1;P;1;3;BadTable;800000;5000000\n"
        "58;-1;2;P;1;3;NegTable;800000;5000000\n"
        "58;1;3;P;1;3;InfCoord;inf;50.0\n"
        "58;1;4;P;1;3;NanCoord;nan;50.0\n"
        "58;1;5;P;1;3;BigLon;999999999;50.0\n"
        "58;1;6;P;1;3;Valid;786000;4984000\n"
    )
    locs = read_location_list(bad_csv)
    assert [loc.code for loc in locs] == [3, 4, 5, 6]
    assert [loc.lon for loc in locs if loc.code in (3, 4, 5)] == [None, None, None]
    assert locs[-1].lon == pytest.approx(7.86) and locs[-1].lat == pytest.approx(49.84)

    bad_zip = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(bad_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("POINTS.DAT", "CID;TABCD;LCD\n58;1;1\n")
    raw = bytearray(bad_zip.read_bytes())
    raw[40] ^= 0xFF  # corrupt deflate stream
    bad_zip.write_bytes(bytes(raw))
    with pytest.raises(ValueError):
        read_location_list(bad_zip)

    # L2: non-Latin digits in road ref must never raise UnicodeEncodeError
    db, tmc_stats = build_tmc_database(None, [_point(77, ref="A١٢٣", name="Test")])
    assert db and tmc_stats.points == 1


def _decode_frame3(f3: bytes) -> dict:
    """Clean-room binary decoder for ALLDATA.KWI parcel Frame 3 (TMC link table)."""
    assert len(f3) >= 16 + 234
    assert f3[:12] == b"\x00" * 12
    magic0, magic1, hw, nc, u0, u1, u2, nsec = struct.unpack_from(">8H", f3, 12)
    assert (magic0, magic1) == (0x0031, 0x0108)
    assert (u0, u1, u2, nsec) == (0x8000, 0x0021, 0x0006, 3)
    sec_sz = 6 + nc * 66
    assert hw * 2 == 18 + 3 * sec_sz
    ll_off, ll_sz = struct.unpack_from(">IH", f3, 28)
    assert 16 + ll_off * 2 + ll_sz * 2 == len(f3)
    assert ll_sz % 6 == 0
    links = [struct.unpack_from(">HHHIH", f3, 16 + ll_off * 2 + i * 12) for i in range(ll_sz // 6)]

    # Section 0 and 2 must be empty; Section 1 carries entries
    s0_o, s0_s = struct.unpack_from(">IH", f3, 34)
    s1_o, s1_s = struct.unpack_from(">IH", f3, 34 + sec_sz)
    s2_o, s2_s = struct.unpack_from(">IH", f3, 34 + 2 * sec_sz)
    assert s0_o == NONE32 and s0_s == 0
    assert s2_o == NONE32 and s2_s == 0
    assert s1_o == hw and s1_o + s1_s == ll_off

    entries: list[dict] = []
    ep = 16 + s1_o * 2
    countries = []
    for ci in range(nc):
        cb = 34 + sec_sz + 6 + ci * 66
        cc, ltn = struct.unpack_from(">BB", f3, cb)
        counts = struct.unpack_from(">32H", f3, cb + 2)
        countries.append((cc, ltn))
        for g in range(8):
            for k in range(4):
                prev_lcd = -1
                for _ in range(counts[g * 4 + k]):
                    if k == 0:
                        ek, ln, nrec, idx, lcd = struct.unpack_from(">HHHHI", f3, ep)
                        dists: tuple[int, ...] = ()
                        ep += 12
                    elif k in (1, 2):
                        ek, ln, nrec, idx, d1, lcd = struct.unpack_from(">HHHHHI", f3, ep)
                        dists = (d1,)
                        ep += 14
                    else:
                        ek, ln, nrec, idx, d1, d2, lcd = struct.unpack_from(">HHHHHHI", f3, ep)
                        dists = (d1, d2)
                        ep += 16
                    assert (ek >> 12) == k
                    assert lcd > prev_lcd
                    prev_lcd = lcd
                    assert idx + nrec <= len(links)
                    entries.append(
                        {
                            "cc": cc,
                            "ltn": ltn,
                            "group": g,
                            "kind": k,
                            "len_10m": ln,
                            "dists": dists,
                            "lcd": lcd,
                            "links": links[idx : idx + nrec],
                        }
                    )
    assert ep == 16 + ll_off * 2
    return {"nc": nc, "countries": countries, "entries": entries, "links": links}


def test_tmc_frame3_dual_carriageway_and_all_levels() -> None:
    """Dual-carriageway motorway traces group 0/1 onto opposing one-way carriageways and emits Frame 3 on L0/L2/L4/L6."""
    from osm2rnse.kiwi_geo import LEVEL_BY_ID

    # Two parallel opposing one-way carriageways spanning multiple L0 parcels (~4 km)
    pos_coords = [(7.85 + i * 0.008, 49.9000) for i in range(9)]  # west -> east (oneway=+1)
    neg_coords = [(7.85 + i * 0.008, 49.8996) for i in range(9)]  # east -> west (oneway=-1)
    ds = OsmDataset(
        roads=[
            RoadFeature(pos_coords, "motorway", ref="A 61", oneway=1, routable=True),
            RoadFeature(neg_coords, "motorway", ref="A 61", oneway=-1, routable=True),
            # Connectors so routing graph is strongly connected
            RoadFeature([pos_coords[0], neg_coords[0]], "primary", ref="B 50", routable=True),
            RoadFeature([pos_coords[-1], neg_coords[-1]], "primary", ref="B 50", routable=True),
        ],
        places=[PlaceFeature(7.88, 49.90, "Bingen", "town")],
        tmc=[
            _point(1001, lon=7.854, lat=49.8998, name="AS Nord", ref="A 61", positive=1002),
            _point(1002, lon=7.882, lat=49.8998, name="AS Mitte", ref="A 61", negative=1001, positive=1003),
            _point(1003, lon=7.910, lat=49.8998, name="AS Sued", ref="A 61", negative=1002),
        ],
        bbox=(7.84, 49.89, 7.92, 49.91),
    )
    tiles = tile_dataset(ds, split_junctions=True)
    alldata, _extras, stats = build_kiwi_disc_files(tiles, bbox=ds.bbox, routing=True, dataset=ds, enable_tmc=True)
    assert stats.tmc_stats is not None
    assert stats.tmc_stats.stretches >= 4
    assert stats.tmc_stats.frame3_parcels >= 2
    assert stats.tmc_stats.frame3_bytes > 0

    # Walk ALLDATA PDMDH/PARMAN across L0, L2, L4, L6 and decode every Frame 3 parcel found
    mhr0_dsa, mhr0_sz32 = struct.unpack_from(">IH", alldata, 2048)
    pdmdh = alldata[(mhr0_dsa >> 8) * 2048 : (mhr0_dsa >> 8) * 2048 + mhr0_sz32 * 32]
    f3_by_level: dict[int, list[dict]] = {0: [], 2: [], 4: [], 6: []}
    for lvl in (0, 2, 4, 6):
        spec = LEVEL_BY_ID[lvl]
        for b_i in range(spec.bsmr_count):
            bsmr_off = 30 + 7 * 170 + (spec.bsmr_base + b_i) * 10
            _bh, boff_w, bsz_w = struct.unpack_from(">HII", pdmdh, bsmr_off)
            if boff_w == NONE32 or bsz_w == 0:
                continue
            for blk_i in range(spec.blocks_per_bset):
                bdsa, bsz32 = struct.unpack_from(">IH", pdmdh, boff_w * 2 + blk_i * 6)
                if bdsa == NONE32 or bsz32 == 0:
                    continue
                pm_off = (bdsa >> 8) * 2048 + (bdsa & 0xFF) * 32
                pm = alldata[pm_off : pm_off + bsz32 * 32]
                for j in range(spec.parcels_per_block):
                    pdsa, psz32 = struct.unpack_from(">IH", pm, 4 + j * 6)
                    if pdsa == NONE32 or psz32 == 0:
                        continue
                    poff = (pdsa >> 8) * 2048 + (pdsa & 0xFF) * 32
                    pb = alldata[poff : poff + psz32 * 32]
                    nreg = struct.unpack_from(">H", pb, 34)[0]
                    f0_o, f0_s = struct.unpack_from(">IH", pb, 36 + 4 * nreg)
                    f3_o, f3_s = struct.unpack_from(">IH", pb, 36 + 4 * nreg + 18)
                    if f3_o != NONE32 and f3_s > 0:
                        dec = _decode_frame3(pb[f3_o * 2 : (f3_o + f3_s) * 2])
                        # Verify every link-list ml_w points to a real MultiLink in frame[0]!
                        f0 = pb[f0_o * 2 : (f0_o + f0_s) * 2]
                        for ml_w, dir_idx, n1, lid, n2 in dec["links"]:
                            assert ml_w * 2 + 22 <= len(f0)
                            ml_lid = struct.unpack_from(">I", f0, ml_w * 2 + 16)[0]
                            assert ml_lid > 0 and lid >= ml_lid
                            assert n2 >= n1
                        f3_by_level[lvl].append(dec)

    # Frame 3 must appear on L0 AND upper overview levels (L2, L4, L6)
    assert len(f3_by_level[0]) >= 1
    assert len(f3_by_level[2]) >= 1
    assert len(f3_by_level[4]) >= 1
    assert len(f3_by_level[6]) >= 1

    # Verify both group 0 (positive) and group 1 (negative) entries exist for LCD 1002 on L0
    l0_entries = [e for d in f3_by_level[0] for e in d["entries"]]
    g0_1002 = [e for e in l0_entries if e["lcd"] == 1002 and e["group"] == 0]
    g1_1002 = [e for e in l0_entries if e["lcd"] == 1002 and e["group"] == 1]
    assert g0_1002 and g1_1002
    # Opposing carriageways must map to disjoint link IDs
    g0_lids = {r[3] for e in g0_1002 for r in e["links"]}
    g1_lids = {r[3] for e in g1_1002 for r in e["links"]}
    assert g0_lids.isdisjoint(g1_lids)
    # Every parcel entry for 1002 group 0 must report the identical total stretch length
    assert len({e["len_10m"] for e in g0_1002}) == 1
    # Multi-parcel stretch must include boundary kinds (1, 2, or 3) with non-zero distances
    if len(g0_1002) >= 2:
        assert any(e["kind"] in (1, 2, 3) and all(d > 0 for d in e["dists"]) for e in g0_1002)


def test_tmc_frame3_multicountry_and_reverse_dir_idx() -> None:
    """Multi-country Frame 3 header (nc=2, hw=0xd8) and reverse dir_idx (0x8000 | end_node) encode cleanly."""
    from osm2rnse.kiwi_geo import ClippedRoad
    from osm2rnse.kiwi_writer import build_road_frame_with_links
    from osm2rnse.tmc_writer import TmcStretch, build_parcel_frame3

    # Map-only L2 MultiLink with 3 segments (nodes=4: lids 100..102, 103..105, 106..107 -> span=7)
    pts = [(100, 100), (500, 100), (900, 100), (1300, 100)]
    road = ClippedRoad(
        pts, dc=12, rtype=0, oneway=0, tunnel=False, bridge=False, link_id=100, span=7, nodes=((1, 3), (2, 6))
    )
    f0, _, _ = build_road_frame_with_links([road], lvl_planning=2 << 10, routable=False)

    # Two countries: CH (cc=0x04, ltn=9) and DE (cc=0x0D, ltn=1), with forward, reverse, and partial stretches
    st_ch = TmcStretch(
        cc=0x04,
        ltn=9,
        group=0,
        lcd=501,
        total_len_10m=120,
        steps=((100, True, 400.0), (103, True, 400.0), (106, True, 400.0)),
        l0_parcels=frozenset(),
    )
    st_de_rev = TmcStretch(
        cc=0x0D,
        ltn=1,
        group=1,
        lcd=900,
        total_len_10m=200,
        steps=((999, False, 500.0), (106, False, 400.0), (103, False, 400.0), (998, False, 700.0)),
        l0_parcels=frozenset(),
    )
    f3 = build_parcel_frame3(f0, [st_de_rev, st_ch])
    dec = _decode_frame3(f3)
    assert dec["nc"] == 2
    assert dec["countries"] == [(0x04, 9), (0x0D, 1)]  # sorted by (cc, ltn)
    e_ch, e_de = dec["entries"]
    assert e_ch["cc"] == 0x04 and e_ch["kind"] == 0 and e_ch["dists"] == ()
    assert len(e_ch["links"]) == 1
    _ml_w, dir_idx, n1, lid, n2 = e_ch["links"][0]
    assert dir_idx == 0x0000 and n1 == 2 and lid == 100 and n2 == 7

    # DE reverse stretch: starts outside (500m=50) and ends outside (700m=70) -> kind=3, covers segs 2 then 1!
    assert e_de["cc"] == 0x0D and e_de["kind"] == 3 and e_de["dists"] == (50, 70)
    assert len(e_de["links"]) == 1
    _ml_w2, dir_idx2, n1_2, lid2, n2_2 = e_de["links"][0]
    # Reverse over segs 1..2 (j0=1, count=2): dir_idx = 0x8000 | (1 + 2) = 0x8003, n1=1, lid=103 (lowest!), n2=107-103=4!
    assert dir_idx2 == 0x8003 and n1_2 == 1 and lid2 == 103 and n2_2 == 4
