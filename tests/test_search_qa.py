"""Search lists (cities, streets, intersections, POIs): accented names, complete lists, targets."""

from __future__ import annotations

import math
import sqlite3
import struct

import pytest
from test_osm2rnse import _pb_bytes, _pb_varint
from test_scale import _deltas, _pbf_blob

from osm2rnse.index_writer import (
    LEFT,
    RIGHT,
    _to_latin1_upper,
    _to_search_key,
    build_address_index_files,
    build_sadsr_idx,
    make_link_resolver,
    name_variants,
    side_of_line,
    to_latin1,
)
from osm2rnse.kiwi_geo import LEVEL_BY_ID, grid_index_for_lonlat, locate_parcel, wgs84_to_parcel_local
from osm2rnse.osm_reader import AddressPoint, OsmDataset, PlaceFeature, PoiFeature, PolygonFeature, RoadFeature, read_osm
from osm2rnse.poi_writer import build_poi_index_files
from osm2rnse.region_writer import RoutableLink

NONE = 0xFFFFFFFF


def _sections(d: bytes) -> list[dict]:
    """All sections of the DFSR blocks chained in one file; offsets in bytes."""
    out, todo, seen = [], [0], set()
    while todo:
        at = todo.pop(0)
        if at in seen:
            continue
        seen.add(at)
        assert d[at : at + 4] == b"DFSR"
        n, stride, _ = struct.unpack_from(">3I", d, at + 4)
        for h in range(at + 16, at + 16 + n * stride * 2, stride * 2):
            _z, _f, _dl, _p1, key_len, p2 = struct.unpack_from(">6I", d, h + 4)
            _rl, _p3, _len, p4, max_rec, total, _poig, _w, ext = struct.unpack_from(">9I", d, h + 56)

            def ptr(p: int, h: int = h) -> int | None:
                return None if p in (0, NONE) else 2 * struct.unpack_from(">I", d, h + 2 * p)[0]

            sec = {"tag": d[h : h + 4], "key": ptr(p2), "recs": ptr(p4), "max": max_rec, "total": total, "key_len": key_len}
            out.append(sec)
            if ptr(ext) is not None:
                todo.append(ptr(ext))
    return out


def _text(d: bytes, at: int) -> tuple[bytes, int]:
    return d[at + 1 : at + 1 + d[at]], at + 1 + d[at]


# record parsers: (FGFZ, key, name, target)
def _street(d: bytes, o: int):
    key, end = _text(d, o + 19)
    name = key if d[o + 2] & 0x80 else _text(d, end)[0]
    stid, _k, first, count = struct.unpack_from(">IBII", d, o + 6)
    return d[o + 2], key, name, (stid, first, count)


def _city(d: bytes, o: int):
    key, end = _text(d, o + 11)
    stfg, pointers = d[end], []
    end += 2
    if stfg & 0x07:
        n = 1 if d[end] == 0x41 else 2
        pointers = list(struct.unpack_from(f">{n}I", d, end + n))
        end += 5 * n
    name = key if d[o + 10] & 0x80 else _text(d, end)[0]
    return d[o + 10], key, name, (d[o + 6 : o + 10], tuple(pointers))


def _cross(d: bytes, o: int):
    key, end = _text(d, o + 4)
    name = key
    if not d[o + 3] & 0x80:
        name, end = _text(d, end)
    return d[o + 3], key, name, struct.unpack_from(">IH", d, end)


def _poi(d: bytes, o: int):
    key, end = _text(d, o + 28)
    name = key if d[o + 7] & 0x80 else _text(d, end)[0]
    return d[o + 7], key, name, struct.unpack_from(">II", d, o + 20)


def _rows(d: bytes, sec: dict, trie_w: int, parse) -> dict[bytes, list]:
    """Rows of one LISTE. Fails if the unit would show an empty line or miss an entry."""

    def node(word: int):
        o = sec["key"] + 2 * word
        first, count, rows = struct.unpack_from(">3I", d, o)
        kids = [struct.unpack_from(">HIH", d, o + 13 + 8 * i) for i in range(d[o + 12])]
        return first, count, rows, kids

    first, count, rows, kids = node(trie_w)
    recs, o = [], sec["recs"] + 2 * first
    for i in range(count):
        recs.append(parse(d, o))
        assert d[o + 1] <= sec["max"]
        assert bool(d[o + 1]) == (i < count - 1)
        o += 2 * d[o + 1]
    keys = [r[1] for r in recs]
    assert keys == sorted(keys)
    entries = {(r[2], r[3]) for r in recs}
    assert {(r[2], r[3]) for r in recs if r[0] & 0x80} == entries, "an entry without a visible record is a blank row"
    assert rows == len(entries)
    at = 0
    for char, word, _size in kids:
        _f, n, kid_rows, _k = node(word)
        part = recs[at : at + n]
        assert {r[1][0] for r in part} == {char}
        assert kid_rows == len({(r[2], r[3]) for r in part})
        at += n
    assert not kids or at == count
    for fgfz, key, name, _t in recs:
        if fgfz & 0x80:
            assert key == name
        else:
            assert key.isascii() and key != name
    out: dict[bytes, list] = {}
    for name, target in entries:
        out.setdefault(name, []).append(target)
    return out


def _global(lon: float, lat: float) -> tuple[int, int]:
    spec = LEVEL_BY_ID[0]
    gx, gy = grid_index_for_lonlat(lon, lat, spec)
    x, y = wgs84_to_parcel_local(lon, lat, *locate_parcel(gx, gy, spec)[5:7], spec)
    return gx * 4096 + round(x), gy * 4096 + round(y)


ROADS = [
    ("Im Flürchen", [(7.820, 49.860), (7.825, 49.860)]),
    ("Mühlweg", [(7.825, 49.860), (7.825, 49.865)]),
    ("Hauptstraße", [(7.820, 49.860), (7.820, 49.865)]),
    ("Rue de l’Église", [(7.820, 49.865), (7.825, 49.865)]),
    ("Hauptstraße", [(7.760, 49.840), (7.765, 49.840)]),
    ("Ölmühle", [(7.765, 49.840), (7.765, 49.845)]),
]


@pytest.fixture(scope="module")
def disc() -> dict[str, bytes]:
    dataset = OsmDataset(
        roads=[RoadFeature(coords=pts, highway="residential", name=name) for name, pts in ROADS],
        bg_lines=[],
        polygons=[],
        places=[
            PlaceFeature(lon=7.822, lat=49.862, place="village", name="Rüdesheim"),
            PlaceFeature(lon=7.762, lat=49.842, place="village", name="Schloßböckelheim"),
            PlaceFeature(lon=7.700, lat=49.800, place="village", name="Mühlbach"),
        ],
        addresses=[
            AddressPoint(lon=7.822, lat=49.8601, street="Im Flürchen", housenumber="7", postcode="55593"),
            AddressPoint(lon=7.8201, lat=49.862, street="Hauptstraße", housenumber="12", postcode="55593"),
            AddressPoint(lon=7.762, lat=49.8401, street="Hauptstraße", housenumber="99", postcode="55596"),
        ],
        pois=[
            PoiFeature(lon=7.8215, lat=49.8605, name="Gasthaus Zur Mühle", ctgy=0x1080, address="Flürchen – 7"),
            PoiFeature(lon=7.8230, lat=49.8610, name="Café “Čapek”", ctgy=0x1080),
        ],
        bbox=(7.69, 49.79, 7.84, 49.88),
    )
    links = [
        RoutableLink(link_id=0x10001 + i, points=[_global(*p) for p in pts], rtype=6, oneway=0, name=name)
        for i, (name, pts) in enumerate(ROADS)
    ]
    files, _ = build_address_index_files(dataset, ("DE",), links=links)
    pois, _ = build_poi_index_files(dataset, links=links, poig=2)
    return files | pois


def _by_tag(d: bytes, tag: bytes) -> list[dict]:
    return [s for s in _sections(d) if s["tag"] == tag]


def _file(disc: dict[str, bytes], kind: str) -> bytes:
    return next(v for k, v in disc.items() if k.startswith(f"IDX/{kind}") and k[-7:-4] != "SRC")


@pytest.mark.parametrize(
    ("name", "shown", "key"),
    [
        ("Im Flürchen", "IM FLÜRCHEN", b"IM FLURCHEN"),
        ("Schloßböckelheim", "SCHLOSSBÖCKELHEIM", b"SCHLOSSBOCKELHEIM"),
        ("GROẞE Straße", "GROSSE STRASSE", b"GROSSE STRASSE"),
        ("Allée çà et là", "ALLÉE ÇÀ ET LÀ", b"ALLEE CA ET LA"),
        ("Mu\u0308hlweg", "MÜHLWEG", b"MUHLWEG"),  # decomposed input
        ("Im Flür\u200bchen", "IM FLÜRCHEN", b"IM FLURCHEN"),  # zero-width space
        ("Łódź–Čapek", "LÓDZ-CAPEK", b"LODZ-CAPEK"),
        ("Ærøvej", "ÆRØVEJ", b"AEROVEJ"),
        ("Œuvre", "OEUVRE", b"OEUVRE"),
        ("L’Haÿ", "L'HAY", b"L'HAY"),
    ],
)
def test_names_keep_latin1_letters_and_never_become_question_marks(name: str, shown: str, key: bytes) -> None:
    assert _to_latin1_upper(name) == shown.encode("latin-1")
    assert _to_search_key(name) == key


def test_accented_name_has_a_plain_and_a_visible_record() -> None:
    assert name_variants(b"HAUPTSTRASSE", b"HAUPTSTRASSE") == [(b"HAUPTSTRASSE", 0x80, b"")]
    disp = "IM FLÜRCHEN".encode("latin-1")
    assert name_variants(b"IM FLURCHEN", disp) == [(b"IM FLURCHEN", 0x00, bytes([11]) + disp), (disp, 0x80 | 5, b"")]
    assert name_variants(b"OLMUHLE", "ÖLMÜHLE".encode("latin-1"))[1][1] == 0x80


def test_street_lists_have_no_blank_rows(disc) -> None:
    d = _file(disc, "SADSR")
    all_streets, per_city = _by_tag(d, b"SRMX")
    want = {n.encode("latin-1") for n in ("IM FLÜRCHEN", "MÜHLWEG", "HAUPTSTRASSE", "RUE DE L'ÉGLISE", "ÖLMÜHLE")}
    assert set(_rows(d, all_streets, 0, _street)) == want
    cities = _rows(d, _by_tag(d, b"SRHA")[0], 0, _city)
    assert set(cities) == {n.encode("latin-1") for n in ("RÜDESHEIM", "SCHLOSSBÖCKELHEIM", "MÜHLBACH")}
    ((_arcd, (trie_w,)),) = cities["RÜDESHEIM".encode("latin-1")]
    assert "IM FLÜRCHEN".encode("latin-1") in _rows(d, per_city, trie_w, _street)


def test_long_lists_split_by_first_letter_have_no_blank_rows() -> None:
    names = [f"{c}{u}rgasse {i}" for c in "BGR" for u in "aäoöuü" for i in range(4)] + ["Äpfelweg", "Überweg", "x" * 60, "ü" * 60]
    roads = [RoadFeature(coords=[(7.86, 49.84), (7.861, 49.84)], highway="residential", name=n) for n in names]
    place = PlaceFeature(lon=7.86, lat=49.84, place="town", name="Teststadt")
    d, _nc, n_streets, *_ = build_sadsr_idx(OsmDataset(roads=roads, places=[place], bbox=(7.85, 49.83, 7.87, 49.85)))
    all_streets, per_city = _by_tag(d, b"SRMX")
    assert n_streets == len(names)
    assert len(_rows(d, all_streets, 0, _street)) == len(_rows(d, per_city, 0, _street)) == len(names)


def test_intersection_lists_have_no_blank_rows(disc) -> None:
    d = _file(disc, "ITSSR")
    streets, cross = _sections(d)
    seen: set[bytes] = set()
    for i in range(streets["total"]):
        trie_w = struct.unpack_from(">I", d, streets["recs"] + 14 * i + 5)[0]
        rows = _rows(d, cross, trie_w, _cross)
        assert all(count == 1 for targets in rows.values() for _row, count in targets)
        seen |= set(rows)
    assert {"IM FLÜRCHEN".encode("latin-1"), "MÜHLWEG".encode("latin-1"), "ÖLMÜHLE".encode("latin-1")} <= seen


def test_poi_lists_have_no_blank_rows(disc) -> None:
    d = _file(disc, "POISR")
    names = {"GASTHAUS ZUR MÜHLE".encode("latin-1"), 'CAFÉ "CAPEK"'.encode("latin-1")}
    for sec in _by_tag(d, b"SRMX"):  # whole map, city, category, city and category
        assert set(_rows(d, sec, 0, _poi)) == names
    data = disc["IDX/POIDT001.IDX"]
    assert b"?" not in data
    assert "Flürchen - 7".encode("latin-1") in data and to_latin1("Café “Čapek”") in data


def test_city_search_also_finds_cities_without_pois(disc) -> None:
    """The city speller reads the list in POISR, so every city of SADSR has to be in it."""
    d, sadsr = _file(disc, "POISR"), _file(disc, "SADSR")
    rows = _rows(d, _by_tag(d, b"SRHA")[0], 0, _city)
    assert set(rows) == set(_rows(sadsr, _by_tag(sadsr, b"SRHA")[0], 0, _city))
    with_poi, without = rows["RÜDESHEIM".encode("latin-1")][0], rows["MÜHLBACH".encode("latin-1")][0]
    assert len(with_poi[1]) == 2 and without[1] == ()


def _ranges(d: bytes, first_w: int, count: int) -> list[tuple]:
    """(primary, ARCD, link, low, high) of consecutive address records."""
    at = d.rindex(b"SRT1") + 32 + 4  # behind the first KBST block's tag
    at = d.index(b"KBST", at) + 4
    end = d.find(b"DFSR", at) if b"DFSR" in d[at:] else len(d)
    o = end - 2 * struct.unpack_from(">I", d, at + 8)[0] + 2 * first_w
    out = []
    for _ in range(count):
        flags, link = d[o + 18], struct.unpack_from(">I", d, o + 14)[0]
        end = o + 19 + (1 + d[o + 19] if flags & 1 else 0)
        out.append((d[o + 2] >> 7, d[o + 4 : o + 8], link, *(struct.unpack_from(">II", d, end) if flags & 4 else ())))
        o += 2 * d[o + 1]
    return out


def test_street_without_city_offers_every_city_that_has_it(disc) -> None:
    d = _file(disc, "SADSR")
    all_streets, per_city = _by_tag(d, b"SRMX")
    ((_stid, first, count),) = _rows(d, all_streets, 0, _street)[b"HAUPTSTRASSE"]
    ranges = _ranges(d, first, count)
    assert [(r[0], r[2:]) for r in ranges] == [(1, (0x10003, 12, 12)), (1, (0x10005, 99, 99))]
    assert len({r[1] for r in ranges}) == 2
    for (arcd, (trie_w,)), (_primary, want, *_rest) in zip(
        [_rows(d, _by_tag(d, b"SRHA")[0], 0, _city)[n.encode("latin-1")][0] for n in ("RÜDESHEIM", "SCHLOSSBÖCKELHEIM")], ranges
    ):
        ((_s, city_first, city_count),) = _rows(d, per_city, trie_w, _street)[b"HAUPTSTRASSE"]
        assert arcd == want and {r[1] for r in _ranges(d, city_first, city_count)} == {arcd}


def test_house_numbers_on_a_street_closed_to_cars_whose_name_exists_elsewhere() -> None:
    near = [("Marktplatz", [(8.100, 49.840), (8.105, 49.840)]), ("Ring", [(7.860, 49.841), (7.865, 49.841)])]
    dataset = OsmDataset(
        roads=[RoadFeature(coords=p, highway="residential", name=n) for n, p in near]
        + [RoadFeature(coords=[(7.860, 49.840), (7.865, 49.840)], highway="pedestrian", name="Marktplatz")],
        places=[
            PlaceFeature(lon=7.862, lat=49.840, place="village", name="Hier"),
            PlaceFeature(lon=8.102, lat=49.840, place="village", name="Dort"),
        ],
        addresses=[AddressPoint(lon=7.862, lat=49.8402, street="Marktplatz", housenumber="5")],
        bbox=(7.85, 49.83, 8.11, 49.85),
    )
    links = [RoutableLink(0x10001 + i, [_global(*q) for q in p], 6, 0, name=n) for i, (n, p) in enumerate(near)]
    d, *_ = build_sadsr_idx(dataset, links=links)
    ((_s, first, count),) = _rows(d, _by_tag(d, b"SRMX")[0], 0, _street)[b"MARKTPLATZ"]
    assert (0x10002, 5, 5) in [r[2:] for r in _ranges(d, first, count)]


def test_house_number_belongs_to_the_link_beside_it_not_to_the_closest_centre() -> None:
    lines = [[(7.860, 49.840), (7.880, 49.840)], [(7.880, 49.840), (7.8802, 49.840)]]
    dataset = OsmDataset(
        roads=[RoadFeature(coords=p, highway="residential", name="Ring") for p in lines],
        places=[PlaceFeature(lon=7.870, lat=49.840, place="village", name="Hier")],
        addresses=[AddressPoint(lon=7.8780, lat=49.8401, street="Ring", housenumber="40")],
        bbox=(7.85, 49.83, 7.89, 49.85),
    )
    links = [RoutableLink(0x10001 + i, [_global(*q) for q in p], 6, 0, name="Ring") for i, p in enumerate(lines)]
    d, *_ = build_sadsr_idx(dataset, links=links)
    ((_s, first, count),) = _rows(d, _by_tag(d, b"SRMX")[0], 0, _street)[b"RING"]
    assert [r[2:] for r in _ranges(d, first, count)] == [(0x10001, 40, 40)]


def test_more_than_255_house_number_ranges_are_kept() -> None:
    lines = [[(7.80 + i * 0.0003, 49.84), (7.8003 + i * 0.0003, 49.84)] for i in range(300)]
    dataset = OsmDataset(
        roads=[RoadFeature(coords=p, highway="residential", name="Lange Straße") for p in lines],
        places=[PlaceFeature(lon=7.845, lat=49.84, place="town", name="Hier")],
        addresses=[AddressPoint(p[0][0] + 0.00015, 49.84005, "Lange Straße", str(i + 1)) for i, p in enumerate(lines)],
        bbox=(7.79, 49.83, 7.90, 49.85),
    )
    links = [RoutableLink(0x10001 + i, [_global(*q) for q in p], 6, 0, name="Lange Straße") for i, p in enumerate(lines)]
    d, *_ = build_sadsr_idx(dataset, links=links)
    ((_s, first, count),) = _rows(d, _by_tag(d, b"SRMX")[0], 0, _street)[b"LANGE STRASSE"]
    assert count == 300 and max(r[4] for r in _ranges(d, first, count)) == 300


def test_places_of_the_same_name_carry_their_town() -> None:
    dataset = OsmDataset(
        places=[
            PlaceFeature(lon=7.80, lat=49.80, place="town", name="Köln"),
            PlaceFeature(lon=8.20, lat=50.20, place="town", name="Neudorf"),
            PlaceFeature(lon=7.82, lat=49.82, place="village", name="Neudorf"),
            PlaceFeature(lon=7.90, lat=49.90, place="village", name="Einzig"),
        ],
        bbox=(7.7, 49.7, 8.3, 50.3),
    )
    d, *_ = build_sadsr_idx(dataset)
    rows = _rows(d, _by_tag(d, b"SRHA")[0], 0, _city)
    assert set(rows) == {"KÖLN".encode("latin-1"), b"NEUDORF", "NEUDORF, KÖLN".encode("latin-1"), b"EINZIG"}


def _listed_city(d: bytes, o: int):
    key, end = _text(d, o + 13)
    name, end = _text(d, end)
    stid, kind, first, count = struct.unpack_from(">IBII", d, end)
    assert kind == 0x51
    return d[o + 2], key, name, (d[o + 9 : o + 13], stid, first, count)


def test_street_in_a_hundred_cities_has_its_own_city_list() -> None:
    places = [PlaceFeature(lon=7.0 + i * 0.05, lat=49.84, place="village", name=f"{'Ä' if i % 2 else 'B'}ort {i:03d}") for i in range(100)]
    lines = [(name, [(p.lon, p.lat), (p.lon + 0.001, p.lat)]) for name in ("Dorfstraße", "Mühlstraße") for p in places]
    lines = [(n, pts) for i, (n, pts) in enumerate(lines) if i != 199]  # Mühlstraße: 99 cities, still inline
    roads = [RoadFeature(coords=p, highway="residential", name=n) for n, p in lines]
    links = [RoutableLink(0x10001 + i, [_global(*q) for q in p], 6, 0, name=n) for i, (n, p) in enumerate(lines)]
    d, *_ = build_sadsr_idx(OsmDataset(roads=roads, places=places, bbox=(6.9, 49.8, 12.1, 49.9)), links=links)
    at = struct.unpack_from(">I", d, d.index(b"\x2f\xc2\x03") + 8)[0] * 2
    assert d[at : at + 4] == b"DFSR" and d[at + 16 : at + 20] == b"SRAL"
    head = at + 16
    key, recs, ext = (2 * struct.unpack_from(">I", d, head + 2 * struct.unpack_from(">I", d, head + p)[0])[0] for p in (24, 68, 88))
    assert d[ext + 16 : ext + 20] == b"SRT1"
    street = d.index(b"\x2f\xc2\x03") - 3
    name, end = _text(d, street + 15)
    assert name == b"DORFSTRASSE" and d[end : end + 2] == b"\x20\x91"
    trie_w, cities = struct.unpack_from(">II", d, end + 2)
    rows = _rows(d, {"key": key, "recs": recs, "max": 255}, trie_w, _listed_city)
    assert cities == len(rows) == 100 and "ÄORT 001".encode("latin-1") in rows
    for ((arcd, _stid, first, count),) in rows.values():
        assert [r[:2] for r in _ranges(d, first, count)] == [(1, arcd)]
    assert d.count(b"\xaf\xc2\x03") == 0 and "MÜHLSTRASSE".encode("latin-1") in d


def test_place_at_a_parcel_edge_gets_the_closer_road_next_door() -> None:
    spec = LEVEL_BY_ID[0]
    gx, gy = grid_index_for_lonlat(7.82, 49.86, spec)
    west, south = locate_parcel(gx, gy, spec)[5:7]
    x, y = _global(west + spec.dlon / 2, south + spec.dlat / 2)
    edge = (gx + 1) * 4096
    same = RoutableLink(1, [(x, y), (x, y + 100)], 6, 0, name="Weit weg")
    next_door = RoutableLink(2, [(edge + 10, y), (edge + 10, y + 100)], 6, 0, name="Gleich nebenan")
    lon = west + spec.dlon * (4096 - 20) / 4096
    assert make_link_resolver([same, next_door])(south + spec.dlat / 2, lon)[0] == 2


def _east(place: PlaceFeature, km: float) -> tuple[float, float]:
    return place.lon + km / 111.32 / math.cos(math.radians(place.lat)), place.lat


def _square(lon: float, lat: float, km: float) -> list[tuple[float, float]]:
    dy = km / 111.32
    dx = dy / math.cos(math.radians(lat))
    return [(lon - dx, lat - dy), (lon + dx, lat - dy), (lon + dx, lat + dy), (lon - dx, lat + dy), (lon - dx, lat - dy)]


def _streets_by_city(dataset: OsmDataset, links=()) -> dict[str, dict[str, tuple[int, int]]]:
    """{city: {street: (first address record, number of records)}} as the unit lists them."""
    d, *_ = build_sadsr_idx(dataset, links=links)
    _all, per_city = _by_tag(d, b"SRMX")
    out = {}
    for city, targets in _rows(d, _by_tag(d, b"SRHA")[0], 0, _city).items():
        for _arcd, (trie_w,) in targets:
            rows = _rows(d, per_city, trie_w, _street)
            out[city.decode("latin-1")] = {n.decode("latin-1"): t[0][1:] for n, t in rows.items()}
    return out


# City, its centre, district, distance of the district from the centre in km
DISTRICTS = [
    ("Mainz", 8.2736, 49.9994, "Finthen", 6.5),
    ("Berlin", 13.3951, 52.5174, "Charlottenburg", 8.0),
    ("Wien", 16.3725, 48.2084, "Favoriten", 6.0),
    ("Zürich", 8.5410, 47.3744, "Oerlikon", 5.0),
    ("Vaduz", 9.5227, 47.1393, "Ebenholz", 4.0),
    ("Paris", 2.3483, 48.8535, "Belleville", 5.0),
    ("Amsterdam", 4.8924, 52.3731, "Osdorp", 8.0),
    ("Bruxelles - Brussel", 4.3517, 50.8466, "Laken - Laeken", 5.0),
    ("Luxembourg", 6.1300, 49.6113, "Kirchberg", 4.0),
    ("Milano", 9.1896, 45.4642, "Baggio", 7.0),
    ("Madrid", -3.7036, 40.4167, "Carabanchel", 7.0),
    ("Warszawa", 21.0067, 52.2319, "Ursynów", 9.0),
    ("Praha", 14.4213, 50.0875, "Smíchov", 5.0),
]


@pytest.mark.parametrize("told_by", ["address", "district in the address", "area", "distance"])
@pytest.mark.parametrize(("city", "lon", "lat", "district", "km"), DISTRICTS, ids=[d[0] for d in DISTRICTS])
def test_street_of_a_district_is_listed_in_the_district_and_in_the_city(city, lon, lat, district, km, told_by) -> None:
    centre = PlaceFeature(lon=lon, lat=lat, place="city", name=city)
    x, y = _east(centre, km)
    street = [(x, y + 0.001), (x + 0.004, y + 0.001)]
    dataset = OsmDataset(
        roads=[RoadFeature(coords=street, highway="residential", name="Lange Straße")],
        # Only the tag can tell about a village that far away
        places=[centre, PlaceFeature(lon=x, lat=y, place="suburb" if told_by == "distance" else "village", name=district)],
        addresses=[AddressPoint(x + 0.002, y + 0.0012, "Lange Straße", "7")],
        bbox=(lon - 1, lat - 1, lon + 1, lat + 1),
    )
    if told_by == "address":
        dataset.addresses[0].city = city
    elif told_by == "district in the address":
        dataset.addresses[0].city = f"{city}-{district}"
    elif told_by == "area":
        dataset.city_areas = [PolygonFeature([_square(lon, lat, km + 3)], "city_area", city)]
    links = [RoutableLink(0x10001, [_global(*p) for p in street], 6, 0, name="Lange Straße")]
    found = _streets_by_city(dataset, links)
    names = [_to_latin1_upper(n).decode("latin-1") for n in (city, district)]
    d, *_ = build_sadsr_idx(dataset, links=links)
    for name in names:
        assert [r[2:] for r in _ranges(d, *found[name]["LANGE STRASSE"])] == [(0x10001, 7, 7)], name


@pytest.mark.parametrize(
    ("place", "km", "says", "area_km", "listed"),
    [
        ("village", 4.0, None, None, False),  # beyond the reach of a town over its villages
        ("village", 3.0, None, None, True),
        ("village", 3.0, "Nebenan", None, False),  # the addresses name the village itself
        ("village", 3.0, None, 2.0, False),  # outside the area of the city
        ("town", 6.0, None, None, False),
        ("suburb", 6.0, "Drittstadt", None, False),  # district of another town
        ("suburb", 6.0, None, 4.0, False),
        ("suburb", 14.0, None, None, False),
        ("suburb", 6.0, "Tippfehler", None, True),  # no such place: the distance decides
    ],
)
def test_independent_neighbour_is_not_merged_into_the_city(place, km, says, area_km, listed) -> None:
    centre = PlaceFeature(lon=8.0, lat=50.0, place="city", name="Großstadt")
    x, y = _east(centre, km)
    dataset = OsmDataset(
        roads=[RoadFeature(coords=[(x, y + 0.001), (x + 0.001, y + 0.001)], highway="residential", name="Dorfweg")],
        places=[
            centre,
            PlaceFeature(lon=x, lat=y, place=place, name="Nebenan"),
            PlaceFeature(lon=x + 0.15, lat=y, place="town", name="Drittstadt"),
        ],
        addresses=[AddressPoint(x, y + 0.0012, "Dorfweg", "1", city=says)] if says else [],
        city_areas=[PolygonFeature([_square(8.0, 50.0, area_km)], "city_area", "Großstadt")] if area_km else [],
        bbox=(7.5, 49.5, 8.5, 50.5),
    )
    found = _streets_by_city(dataset)
    assert "DORFWEG" in found["NEBENAN"]
    assert ("DORFWEG" in found["GROSSSTADT"]) == listed


def test_suburb_without_tags_belongs_to_its_small_town_and_not_to_the_city_further_away() -> None:
    town = PlaceFeature(lon=8.0, lat=50.0, place="town", name="Kleinstadt")
    x, y = _east(town, 1.5)
    dataset = OsmDataset(
        roads=[RoadFeature(coords=[(x, y), (x + 0.001, y)], highway="residential", name="Weg")],
        places=[
            town,
            PlaceFeature(lon=x, lat=y, place="suburb", name="Westend"),
            PlaceFeature(*_east(town, 11.0), place="city", name="Großstadt"),
        ],
        bbox=(7.5, 49.5, 8.5, 50.5),
    )
    found = _streets_by_city(dataset)
    assert "WEG" in found["WESTEND"] and "WEG" in found["KLEINSTADT"] and "WEG" not in found["GROSSSTADT"]


def test_province_named_like_its_capital_is_not_the_city() -> None:
    """Utrecht and Milano are names of a city and of the province around it."""
    centre = PlaceFeature(lon=5.12, lat=52.09, place="city", name="Utrecht")
    x, y = _east(centre, 15.0)
    dataset = OsmDataset(
        roads=[RoadFeature(coords=[(x, y), (x + 0.001, y)], highway="residential", name="Dorpsstraat")],
        places=[centre, PlaceFeature(lon=x, lat=y, place="village", name="Maarn")],
        bbox=(4.5, 51.5, 5.7, 52.7),
    )
    for sizes in ((20.0, 5.0), (5.0, 20.0), (30.0,)):  # with its municipality in any order, and too large on its own
        dataset.city_areas = [PolygonFeature([_square(5.12, 52.09, km)], "city_area", "Utrecht") for km in sizes]
        found = _streets_by_city(dataset)
        assert "DORPSSTRAAT" in found["MAARN"] and "DORPSSTRAAT" not in found["UTRECHT"]


_AREA_TAGS = {"type": "boundary", "boundary": "administrative", "name": "Mainz"}


def test_pbf_reader_keeps_the_city_of_an_address_and_the_areas_of_cities(tmp_path) -> None:
    corners = _square(8.27, 50.0, 8.0)[:4]
    nodes = {i + 1: (p, {}) for i, p in enumerate(corners)}
    nodes[5] = ((8.27, 50.0), {"place": "city", "name": "Mainz"})
    nodes[6] = ((8.18, 49.99), {"place": "village", "name": "Finthen"})
    house = {"addr:street": "Poststraße", "addr:housenumber": "3", "addr:city": "Mainz"}
    nodes[7] = ((8.181, 49.99), house)
    strings = [""]

    def sid(text: str) -> int:
        if text not in strings:
            strings.append(text)
        return strings.index(text)

    def tagged(tags: dict[str, str]) -> bytes:
        return _pb_bytes(2, bytes(map(sid, tags))) + _pb_bytes(3, bytes(map(sid, tags.values())))

    dense = _pb_bytes(1, _deltas(list(nodes)))
    dense += _pb_bytes(8, _deltas([round(p[1] * 1e7) for p, _t in nodes.values()]))
    dense += _pb_bytes(9, _deltas([round(p[0] * 1e7) for p, _t in nodes.values()]))
    dense += _pb_bytes(10, b"".join(bytes(sid(x) for kv in t.items() for x in kv) + b"\0" for _p, t in nodes.values()))
    ways = {10: [1, 2, 3], 11: [3, 4, 1]}  # one ring in two pieces
    way_group = b"".join(_pb_bytes(3, _pb_varint(1, w) + _pb_bytes(8, _deltas(refs))) for w, refs in ways.items())
    way_group += _pb_bytes(3, _pb_varint(1, 12) + tagged(house | {"addr:housenumber": "5"}) + _pb_bytes(8, _deltas([1, 2, 3, 1])))
    relations = [
        _AREA_TAGS | {"admin_level": "6"},
        _AREA_TAGS | {"admin_level": "9"},  # a part of the city
        _AREA_TAGS | {"admin_level": "8", "name": "Finthen"},  # no city or town of that name
        _AREA_TAGS | {"admin_level": "8", "boundary": "postal_code"},
    ]
    outer = sid("outer")
    rel_group = b"".join(
        _pb_bytes(
            4, _pb_varint(1, 20 + i) + tagged(tags) + _pb_bytes(8, bytes([outer] * 2)) + _pb_bytes(9, _deltas([10, 11])) + _pb_bytes(10, b"\1\1")
        )
        for i, tags in enumerate(relations)
    )
    path = tmp_path / "city.osm.pbf"
    path.write_bytes(b"".join(_pbf_blob(g, strings=tuple(strings)) for g in (_pb_bytes(2, dense), way_group, rel_group)))
    ds = read_osm(path)
    assert [(a.housenumber, a.city) for a in ds.addresses] == [("3", "Mainz"), ("5", "Mainz")]
    assert [a.name for a in ds.city_areas] == ["Mainz"] and not ds.polygons
    (ring,) = ds.city_areas[0].rings
    assert {(round(x, 6), round(y, 6)) for x, y in ring} == {(round(x, 6), round(y, 6)) for x, y in corners}


def test_gpkg_reader_keeps_the_city_of_an_address_and_the_areas_of_cities(tmp_path) -> None:
    path = tmp_path / "city.gpkg"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE gpkg_contents (table_name TEXT, data_type TEXT)")
    conn.executemany("INSERT INTO gpkg_contents VALUES (?, 'features')", [("points",), ("multipolygons",)])
    conn.execute("CREATE TABLE points (geom BLOB, name TEXT, place TEXT, other_tags TEXT)")
    conn.execute(
        "CREATE TABLE multipolygons (geom BLOB, name TEXT, landuse TEXT, natural TEXT, leisure TEXT, building TEXT,"
        " boundary TEXT, admin_level TEXT, place TEXT, other_tags TEXT)"
    )
    head = b"GP\x00\x01" + struct.pack("<i", 4326)
    house = '"addr:street"=>"Poststraße","addr:housenumber"=>"3","addr:city"=>"Mainz"'
    conn.execute("INSERT INTO points VALUES (?, NULL, NULL, ?)", (head + struct.pack("<BIdd", 1, 1, 8.18, 49.99), house))
    ring = _square(8.27, 50.0, 8.0)
    shape = head + struct.pack("<BIII", 1, 3, 1, len(ring)) + b"".join(struct.pack("<dd", *p) for p in ring)
    for level in ("8", "9"):
        conn.execute(
            "INSERT INTO multipolygons (geom, name, boundary, admin_level) VALUES (?, 'Mainz', 'administrative', ?)", (shape, level)
        )
    conn.commit()
    conn.close()
    ds = read_osm(path)
    assert [a.city for a in ds.addresses] == ["Mainz"]
    assert [a.name for a in ds.city_areas] == ["Mainz"] and not ds.polygons


NORTH, SOUTH = 49.8402, 49.8398


@pytest.mark.parametrize(
    ("line", "lat", "lon", "side"),
    [
        ([(7.86, 49.84), (7.87, 49.84)], NORTH, 7.865, LEFT),
        ([(7.87, 49.84), (7.86, 49.84)], NORTH, 7.865, RIGHT),
        ([(7.86, 49.84), (7.87, 49.84)], SOUTH, 7.865, RIGHT),
        ([(7.86, 49.84), (7.87, 49.84)], 49.840005, 7.865, 0),  # half a metre
        ([(7.86, 49.84), (7.87, 49.84)], 49.84002, 7.8705, 0),  # straight ahead at the end of a cul-de-sac
        ([(7.86, 49.84), (7.87, 49.84)], NORTH, 7.8701, LEFT),
        # Sharp bend, the house is outside of it and closest to the corner
        ([(7.86, 49.84), (7.87, 49.84), (7.861, 49.841)], 49.8399, 7.8702, RIGHT),
        ([(7.86, 49.84), (7.86, 49.84)], NORTH, 7.86, 0),
        ([], NORTH, 7.86, 0),
    ],
)
def test_side_of_line(line, lat, lon, side) -> None:
    assert side_of_line(lat, lon, line) == side


def _side_flags(points: list[tuple[float, float]], houses: list[tuple[str, float]]) -> dict[int, int]:
    """{lowest number of a range: side bits} for houses (number, latitude) on an east-west street."""
    dataset = OsmDataset(
        roads=[RoadFeature(coords=points, highway="residential", name="Ring")],
        places=[PlaceFeature(lon=7.865, lat=49.84, place="village", name="Hier")],
        addresses=[AddressPoint(lon=7.865, lat=lat, street="Ring", housenumber=n) for n, lat in houses],
        bbox=(7.85, 49.83, 7.88, 49.85),
    )
    d, *_ = build_sadsr_idx(dataset, links=[RoutableLink(0x10001, [_global(*p) for p in points], 6, 0, name="Ring")])
    ((_s, first, count),) = _rows(d, _by_tag(d, b"SRMX")[0], 0, _street)[b"RING"]
    at = d.index(struct.pack(">I", 0x10001)) - 14
    out = {}
    for _ in range(count):
        out[struct.unpack_from(">I", d, at + 19)[0]] = d[at + 2] & 0x7F
        at += 2 * d[at + 1]
    return out


def test_house_number_ranges_name_the_side_of_the_street() -> None:
    street = [(7.860, 49.840), (7.870, 49.840)]
    assert _side_flags(street, [("1", NORTH), ("2", SOUTH)]) == {1: 4, 2: 2}
    assert _side_flags(street, [("1", SOUTH), ("2", NORTH)]) == {1: 1, 2: 8}
    # The map stores the link the other way round
    assert _side_flags(street[::-1], [("1", NORTH), ("2", SOUTH)]) == {1: 1, 2: 8}


def test_range_ends_where_the_side_changes() -> None:
    houses = [("1", NORTH), ("3", NORTH), ("5", SOUTH), ("7", SOUTH), ("8", SOUTH), ("8a", NORTH), ("8b", NORTH)]
    assert _side_flags([(7.860, 49.840), (7.870, 49.840)], houses) == {1: 4, 5: 1, 8: 8}  # most of 8, 8a and 8b
