"""Links the clipping can handle, one top region, overview maps, house number ranges, disk signature, street names."""

from __future__ import annotations

import collections
import math
import random
import struct
from pathlib import Path

import pytest

from osm2rnse import kiwi_writer, region_writer
from osm2rnse.index_writer import _number_ranges, build_sadsr_idx
from osm2rnse.kiwi_geo import SHIELD_SPACING, ClippedRoad, new_parcel, tile_dataset
from osm2rnse.kiwi_writer import MAX_PARCEL_BYTES, _quarter_of, build_parcel_bytes_with_links, write_alldata
from osm2rnse.osm_reader import AddressPoint, OsmDataset, PlaceFeature, RoadFeature
from osm2rnse.region_writer import (
    RoutableLink,
    _build_frames_7_9,
    _node_positions,
    _strong_components,
    _to_cell_units,
    assign_upper_classes,
    build_hierarchy,
    order_links,
)
from osm2rnse.sd_builder import build_sd_image
from test_search_qa import _by_tag, _global, _ranges, _rows, _street

ORIGIN = 2547 * 4096 + 700, 2392 * 4096 + 900


def _incident(links: list[RoutableLink]) -> dict:
    at_node = collections.defaultdict(list)
    for lnk in links:
        for pt in (lnk.points[0], lnk.points[-1]):
            at_node[pt].append((lnk, 0))
    return at_node


@pytest.mark.parametrize("level", [2, 4, 6, 8])
def test_link_ends_never_share_a_place_a_row_or_a_column(level: int) -> None:
    """The firmware's clipping loops forever on such links, and long routes are "not found"."""
    step = 40 * 4 ** ((level - 2) // 2)  # neighbours are closer than one or two units of the level
    at = [[(ORIGIN[0] + i * step, ORIGIN[1] + j * step) for j in range(9)] for i in range(9)]
    pairs = [(at[i][j], at[i + 1][j]) for i in range(8) for j in range(9)]
    pairs += [(at[i][j], at[i][j + 1]) for i in range(9) for j in range(8)]
    links = [RoutableLink(i, list(p), rtype=1, oneway=0) for i, p in enumerate(pairs, 1)]
    before = [(_to_cell_units(a, level), _to_cell_units(b, level)) for a, b in pairs]
    assert any(a[0] == b[0] or a[1] == b[1] for a, b in before)

    pos = _node_positions(_incident(links), level)
    border = 4096 // 4 ** ((level - 2) // 2)
    for a, b in pairs:
        assert pos[a][0] != pos[b][0] and pos[a][1] != pos[b][1]
    for pt, new in pos.items():
        for value, old in zip(new, _to_cell_units(pt, level)):
            assert value // border == old // border and value % border and abs(value - old) <= 8
    shuffled = random.Random(1).sample(links, len(links))
    assert _node_positions(_incident(shuffled), level) == pos

    nid = {pt: i for i, pt in enumerate(sorted(pos))}
    slot7, _slot9, _cells = _build_frames_7_9(links, nid, level, pos)
    first = 2 * struct.unpack_from(">H", slot7, 14)[0]
    written = [struct.unpack_from(">I", slot7, first + 4 * i)[0] & 0xFFFFFF for i in range(len(nid))]
    assert written == [(pos[pt][0] & 4095) << 12 | pos[pt][1] & 4095 for pt in nid]


def _country(n: int = 12) -> dict[int, list[RoutableLink]]:
    """A grid of trunk roads with a motorway around it and one through the middle, in four regions."""
    at = lambda i, j: (ORIGIN[0] + i * 9000 + j * 700, ORIGIN[1] + j * 9000 + i * 500)  # noqa: E731
    regions: dict[int, list[RoutableLink]] = collections.defaultdict(list)
    ids = iter(range(0x10001, 0x20000))
    for i in range(n):
        for j in range(n):
            for di, dj, line in ((1, 0, j), (0, 1, i)):
                if i + di < n and j + dj < n:
                    rtype = 0 if line in (0, n // 2, n - 1) else 2
                    link = RoutableLink(next(ids), [at(i, j), at(i + di, j + dj)], rtype, 0, speed=130 - 30 * rtype, route_class=3)
                    regions[2 * (i >= n // 2) + (j >= n // 2)].append(link)
    return dict(regions)


def test_top_level_is_one_connected_region(monkeypatch: pytest.MonkeyPatch) -> None:
    """With two top regions a route may not use the motorway of the region in between."""
    monkeypatch.setattr(region_writer, "MAX_REGION_LINKS", 150)
    monkeypatch.setattr(region_writer, "WHOLE_LEVEL_LINKS", 150)
    regions = _country()
    links = [lnk for lnks in regions.values() for lnk in lnks]
    assert len(links) > 150
    assign_upper_classes(regions)

    top = [lnk for lnk in links if lnk.route_class == 3]
    assert {lnk.link_id for lnk in links if lnk.rtype == 0} <= {lnk.link_id for lnk in top}
    assert any(lnk.rtype == 2 for lnk in top), "the room that is left must be used"
    assert len(set(_strong_components(top).values())) == 1

    order = order_links(regions)
    for lnk in links:
        lnk.link_id, backwards = order[lnk.link_id]
        if backwards:
            lnk.points = lnk.points[::-1]
    levels = build_hierarchy({r: sorted(x, key=lambda lnk: lnk.link_id) for r, x in regions.items()}, 1.0, 1.0)
    assert [lev.level for lev in levels] == [2, 4, 6, 8]
    assert len(levels[3].links) == 1 and len(levels[3].links[0]) <= 150
    for lower, upper in zip(levels[1:], levels[2:]):
        assert set(lower.parent) == set(lower.links) and set(lower.parent.values()) == set(upper.links)
        for region, children in upper.children.items():  # both levels meet in every region
            nodes = {pt for x in upper.links[region] for pt in (x.points[0], x.points[-1])}
            for child in children:
                assert nodes & set(lower.nids[child])


def _entries(alldata: bytes, level: int, gx: int, gy: int) -> tuple[bytes, int, int]:
    """Return (parcel management table, address, size) of a parcel."""
    pdata = new_parcel(level, gx, gy)
    table = 0
    while (table := alldata.find(b"\x00\x00\xff\xff", table + 1)) >= 0:
        if table % 2048 == 0:
            address, size = struct.unpack_from(">IH", alldata, table + 4 + 6 * pdata.par_idx)
            if address != 0xFFFFFFFF:
                return alldata[table:], address, size
    raise AssertionError("parcel not found")


def _dense_overview(n: int) -> tuple[int, int, dict]:
    pdata = new_parcel(6, 19, 37)
    rng = random.Random(6)
    for _ in range(n):
        x, y = rng.randrange(30, 3900), rng.randrange(30, 3900)
        pts = [(x + 9 * k, y + (k * k * 7) % 23) for k in range(12)]
        pdata.roads.append(ClippedRoad(points=pts, dc=10, rtype=2, oneway=False, tunnel=False, bridge=False))
    return pdata.gx, pdata.gy, {6: {(pdata.gx, pdata.gy): pdata}}


def test_overview_parcel_that_is_too_large_becomes_four_quarters() -> None:
    gx, gy, small = _dense_overview(50)
    _table, _address, size = _entries(write_alldata(small, routing=False)[0], 6, gx, gy)
    assert size  # one whole parcel

    gx, gy, parcels = _dense_overview(5000)
    (pdata,) = parcels[6].values()
    assert build_parcel_bytes_with_links(pdata)[1]  # as one parcel it would lose roads
    alldata, stats = write_alldata(parcels, routing=False)
    assert stats.trimmed_parcels == 0
    table, offset, size = _entries(alldata, 6, gx, gy)
    assert size == 0 and table[2 * offset : 2 * offset + 4] == b"\x01\x00\xff\xff"
    ids = []
    for address, size in struct.iter_unpack(">IH", table[2 * offset + 4 : 2 * offset + 28]):
        at = (address >> 8) * 2048 + (address & 63) * 32
        assert 0 < size * 32 <= MAX_PARCEL_BYTES
        ids.append(struct.unpack_from(">H", alldata, at + 12)[0])
    assert ids == [0x6100, 0x6101, 0x6110, 0x6111]  # south-west, south-east, north-west, north-east


def test_quarters_hold_all_roads_in_the_coordinates_of_the_parcel() -> None:
    pdata = new_parcel(6, 19, 37)
    pdata.roads.append(ClippedRoad(points=[(100, 100), (4000, 3900)], dc=10, rtype=2, oneway=False, tunnel=False, bridge=False))
    parts = {(c, r): _quarter_of(pdata, c, r).roads for r in (0, 1) for c in (0, 1)}
    assert parts[0, 0][0].points[0] == (100, 100) and parts[1, 1][0].points[-1] == (4000, 3900)
    for (c, r), roads in parts.items():
        assert all(2048 * c <= x <= 2048 * c + 2048 and 2048 * r <= y <= 2048 * r + 2048 for road in roads for x, y in road.points)


@pytest.mark.parametrize(("level", "road_class", "ref"), [(6, "primary", "B 41"), (8, "motorway", "A 61")])
def test_overview_maps_show_road_numbers(level: int, road_class: str, ref: str) -> None:
    """Every OSM way is short on these maps; road numbers must not depend on the length of a single one."""
    xs = [6.5 + 0.05 * i for i in range(60)]
    roads = [RoadFeature([(a, 49.0 + (a - 6.5) / 3), (b, 49.0 + (b - 6.5) / 3)], road_class, ref=ref) for a, b in zip(xs, xs[1:])]
    parcels = tile_dataset(OsmDataset(roads=roads, bbox=(6.4, 48.9, 9.6, 50.2)))[level]
    shields = [(gx * 4096 + s.x, gy * 4096 + s.y, s) for gx, gy in parcels for s in parcels[gx, gy].shields]
    assert shields and {s.ref for _x, _y, s in shields} == {ref.replace(" ", "")}
    assert any(s.ds & 0x04 for _x, _y, s in shields), "visible from afar"
    near = [(x, y) for x, y, s in shields if s.ds & 0x10]
    assert all(math.dist(a, b) >= 4 * SHIELD_SPACING for a in near for b in near if a != b)


def test_overview_map_shows_large_towns_from_afar() -> None:
    towns = [
        PlaceFeature(7.867, 49.6, place="town", name="Bad Kreuznach", population=51_000),
        PlaceFeature(7.3, 49.5, place="town", name="Klein", population=9_000),
        PlaceFeature(7.894, 49.7245, place="town", name="Bingen", population=26_000),  # 14 km north, as in reality
    ]
    parcels = tile_dataset(OsmDataset(places=towns, bbox=(6.9, 49.4, 8.3, 50.2)))[6]
    ds = {p.name: p.ds for key in parcels for p in parcels[key].places}
    assert ds["Bad Kreuznach"] & 0x08 and not ds["Klein"] & 0x0C
    assert ds["Bingen"] & 0x10


def test_number_ranges_hold_one_parity_and_never_overlap() -> None:
    link_of = {1: 7, 3: 7, 5: 8, 7: 7, 2: 7, 4: 9, 10: 9, 11: 7}
    assert _number_ranges(link_of) == [(1, 3, 7), (2, 2, 7), (4, 10, 9), (5, 5, 8), (7, 11, 7)]
    assert _number_ranges({1: 7, 9: 8, 20: 9}) == [(1, 5, 7), (7, 9, 8), (20, 20, 9)]  # 3, 5 and 7 are not on the map


def test_house_number_in_two_streets_of_one_name_leads_to_the_one_of_the_town() -> None:
    """The unit takes the first range that contains the number, and it offers only numbers of the parity of a range."""
    lines = [[(7.860, 49.840), (7.864, 49.840)], [(7.864, 49.840), (7.868, 49.840)], [(7.835, 49.840), (7.838, 49.840)]]
    town = [(7.861, "1"), (7.862, "2"), (7.863, "9"), (7.8650, "4"), (7.8655, "5"), (7.866, "7")]
    village = [(7.836, "1"), (7.8365, "5"), (7.837, "6")]
    dataset = OsmDataset(
        roads=[RoadFeature(coords=p, highway="residential", name="Industriestraße") for p in lines],
        places=[PlaceFeature(7.850, 49.840, place="town", name="Stadt"), PlaceFeature(7.834, 49.841, place="village", name="Dorf")],
        addresses=[AddressPoint(x, 49.8401, "Industriestraße", n, "55543") for x, n in town]
        + [AddressPoint(x, 49.8401, "Industriestraße", n, "55593") for x, n in village],
        bbox=(7.82, 49.83, 7.88, 49.85),
    )
    links = [RoutableLink(0x10001 + i, [_global(*q) for q in p], 6, 0, name="Industriestraße") for i, p in enumerate(lines)]
    d, *_ = build_sadsr_idx(dataset, links=links)
    ((_s, first, count),) = _rows(d, _by_tag(d, b"SRMX")[0], 0, _street)[b"INDUSTRIESTRASSE"]
    by_city: list[list[tuple]] = []
    for rec in _ranges(d, first, count):
        if rec[0]:  # the first one of a city
            by_city.append([])
        by_city[-1].append(rec)
    recs = max(by_city, key=len)
    of_town = {(lo, hi): lid for *_x, lid, lo, hi in recs}
    assert all(lo % 2 == hi % 2 for lo, hi in of_town)

    def target(number: int) -> int:
        (found,) = [lid for (lo, hi), lid in of_town.items() if lo <= number <= hi and lo % 2 == number % 2]
        return found

    assert [target(n) for n in (1, 2, 9, 4, 5, 7)] == [0x10001, 0x10001, 0x10001, 0x10002, 0x10002, 0x10002]
    assert target(6) == 0x10003  # only the village has it


def test_disk_signature(tmp_path: Path) -> None:
    signatures = []
    for i, content in enumerate((b"one", b"two", b"one")):
        iso, image = tmp_path / f"{i}.iso", tmp_path / f"{i}.img"
        iso.write_bytes(content * 20000)
        build_sd_image(iso, image, fat_mb=16)
        mbr = image.read_bytes()[:512]
        assert mbr[510:] == b"\x55\xaa" and mbr[0x1BC:0x1BE] == b"\0\0"
        signatures.append(mbr[0x1B8:0x1BC])
    assert signatures[0] == signatures[2] != signatures[1]
    assert b"\0\0\0\0" not in signatures


@pytest.mark.parametrize(("n_roads", "least"), [(900, 200), (1300, 60)])  # the second one is full of roads alone
def test_dense_city_keeps_as_many_street_names_as_fit(n_roads: int, least: int) -> None:
    pdata = new_parcel(0, 2547, 2392)
    for i in range(n_roads):
        x, y = 40 + (i % 50) * 80, 40 + (i // 50) * 150
        main = i % 100 == 0
        pts = [(x, y), (x + 20, y + 30), (x + 35 + i % 40, y + 90)]
        name = f"{'Hauptallee' if main else 'Schönbornstraße'} Nummer {i} an der alten Stadtmauer beim Schlosspark"
        pdata.roads.append(ClippedRoad(pts, 9 if main else 7, 3 if main else 6, False, False, False, name=name))
    names, n_main = kiwi_writer._names_by_importance(pdata.roads)
    assert n_main == len(range(0, n_roads, 100)) and all(n.startswith("HAUPTALLEE") for n in names[:n_main])
    raw, trimmed, _links, _next = build_parcel_bytes_with_links(pdata, routable=True)
    assert trimmed and len(raw) <= MAX_PARCEL_BYTES
    small = sum(f"1=SCHÖNBORNSTRASSE NUMMER {i} ".encode("latin-1") in raw for i in range(n_roads))
    assert least < small < n_roads - n_main
    assert sum(b"1=HAUPTALLEE NUMMER %d " % i in raw for i in range(0, n_roads, 100)) == n_main
