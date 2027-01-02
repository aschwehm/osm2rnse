"""Live guidance on the real unit: junction rings, street names, regions, countries and maneuver symbols."""

from __future__ import annotations

import pickle
import struct

import pytest

from osm2rnse import kiwi_writer as kw
from osm2rnse.countries import COUNTRIES
from osm2rnse.kiwi_geo import (
    LINK_DUAL,
    LINK_RAMP,
    LINK_ROUNDABOUT,
    LINK_SINGLE,
    ClippedRoad,
    ParcelData,
    _thirds,
    tile_dataset,
)
from osm2rnse.osm_reader import OsmDataset, RoadFeature, TmcLocation
from osm2rnse.region_writer import RoutableLink

NONE = 0x1FFFFFF


def _road(points, dc=7, rtype=6, **kw_args) -> ClippedRoad:
    return ClippedRoad(points, dc, rtype, 0, False, False, **kw_args)


def _multilinks(frame: bytes) -> dict[tuple[int, int], bytes]:
    """Return {(display class, position): MultiLink} of a road frame."""
    out = {}
    for dc in range(frame[4]):
        start, count = struct.unpack_from(">HH", frame, 8 + 4 * dc)
        at = 2 * start + 2
        for pos in range(count if start != 0xFFFF else 0):
            size = 2 * (struct.unpack_from(">H", frame, at)[0] & 0xFFF)
            out[dc, pos] = frame[at : at + size]
            at += size
    return out


def _conn(ml: bytes) -> list[tuple[int, int, int]]:
    at = 2 * ml[3] + 2 * struct.unpack_from(">H", ml, 6)[0]
    return [struct.unpack_from(">IHH", ml, at + 8 * node) for node in (0, 1)]


def test_junction_ring_visits_every_road_once_and_closes() -> None:
    at = (2000, 2000)
    roads = [
        _road([(1000, 2000), at]),  # residential street
        _road([at, (3000, 2000)], dc=9, rtype=3),
        _road([at, (2000, 3000)], dc=9, rtype=3),
    ]
    frame, _links, _next = kw.build_road_frame_with_links(roads, routable=True)
    mls = _multilinks(frame)
    end, seen = (7, 0, 1), []
    while end not in seen:
        seen.append(end)
        dc, pos, node = end
        ref = _conn(mls[dc, pos])[node][0] & NONE
        end = (ref >> 21, ref >> 9 & 0xFFF, ref & 0x1FF)
    assert end == seen[0]
    assert sorted(seen) == [(7, 0, 1), (9, 0, 0), (9, 1, 0)]
    assert _conn(mls[7, 0])[0][0] == 0x40000000 | NONE  # dead end


def test_border_references_point_at_each_other() -> None:
    west, east = (9, 3, 1), (7, 5, 0)
    refs = kw._border_refs({(4096, 1000): {(0, 0): [west], (1, 0): [east]}})
    assert refs[0, 0][west] == 0x20000000 | 1 << 26 | kw._conn_ref(east)  # leaves to the east
    assert refs[1, 0][east] == 0x20000000 | 3 << 26 | kw._conn_ref(west)  # leaves to the west


def test_neighbour_table_ends_the_header_for_any_number_of_regions() -> None:
    pdata = ParcelData(0, 5, 5, 7.8, 49.8, bsmr_idx=0, blk_idx=0, par_idx=0, px=5, py=5)
    for regions in ((0x8000063,), (0x8000063, 0x8000064, 0x8000070)):
        parcel = kw._assemble_parcel_binary(pdata, b"RR" * 8, b"BB" * 8, b"NN" * 8, regions, 7)
        header = 2 * struct.unpack_from(">H", parcel)[0]
        assert header == 120 + 4 * len(regions)
        count = struct.unpack_from(">H", parcel, 0x22)[0]
        assert struct.unpack_from(f">{count}I", parcel, 0x24) == regions
        road_at, road_words = struct.unpack_from(">IH", parcel, 0x24 + 4 * count)
        assert (2 * road_at, 2 * road_words) == (header, 16)
        assert parcel[0x0E] == 7  # country of the parcel

        patched = kw._with_neighbors(parcel, (0, 5, 5), {(0, 5, 6): (0x1234, 9), (0, 4, 5): (0x5678, 8)})
        table = [struct.unpack_from(">IH", patched, header - 48 + 6 * i) for i in range(8)]
        assert table[0] == (0x1234, 9) and table[6] == (0x5678, 8)  # north, west
        assert table[1] == (0xFFFFFFFF, 0) and patched[header:] == parcel[header:]


def test_country_table_covers_every_parcel_country() -> None:
    meta = kw.build_metadata()
    records = [meta[43 + 22 * i :][:22] for i in range(meta[16])]
    table = {r[0]: (r[1:4], r[19:22]) for r in records}
    assert table[3] == (b"deu", b"ger") and table[2] == (b"fra", b"fre")
    assert {c.code for c in COUNTRIES.values()} <= table.keys()


def test_multilink_names_its_street() -> None:
    roads = [
        _road([(100, 100), (900, 100)], name="Paul-Klee-Straße"),
        _road([(900, 100), (900, 900)], dc=9, rtype=3, ref="L 236;K 49"),
        _road([(900, 900), (100, 900)]),
    ]
    empty = kw.build_name_frame([], [])
    names, refs = kw._add_road_names(empty, filter(None, map(kw._road_name, roads)))
    assert set(refs) == {"PAUL-KLEE-STRASSE", "L236"}
    frame, _links, _next = kw.build_road_frame_with_links(roads, routable=True, name_refs=refs)
    mls = _multilinks(frame)
    for key, name in (((7, 0), "PAUL-KLEE-STRA"), ((9, 0), "L236")):
        ml = mls[key]
        assert ml[2] & 0x80 and _conn(ml)[0][1] & 0x0800
        addl = 2 * _conn(ml)[0][2]
        record = 2 * struct.unpack_from(">H", frame, addl + 4)[0]
        words, flags, town, street = struct.unpack_from(">4H", frame, record)
        assert (words, flags, town) == (4, 0xE000, 0xFFFF)
        size = 2 * struct.unpack_from(">H", names, 2 * street)[0]
        assert names[2 * street + 14 : 2 * street + size].startswith(b"1=" + name.encode())
    assert not mls[7, 1][2] & 0x80  # nameless road: short header


def test_map_parcel_keeps_the_links_of_all_its_regions() -> None:
    def link(lid: int, y: int) -> RoutableLink:
        return RoutableLink(link_id=lid, points=[(100, y), (9000, y)], rtype=3, oneway=0, route_class=1)

    links = {0x63: [link(0x10001, 500)], 0x64: [link(0x20001, 9000)]}
    level = type("Level", (), {"links": links})()
    found = kw._linked_map_roads(2, [level], {0x10001: 9 << 4 | 8, 0x20001: 9 << 4 | 8})
    regions, blobs = found[0, 0]
    assert regions == (0x63, 0x64)
    assert {r.link_id for has_ids, b in blobs if has_ids for r in pickle.loads(b)} == {0x10001, 0x20001}


def test_every_maneuver_has_a_picture() -> None:
    mng = kw._add_maneuver_files(kw.build_pct2mng_kwi())
    size, words, count = struct.unpack_from(">3H", mng)
    records = [struct.unpack_from(">IHIH12s", mng, 2 * size + 2 * words * i) for i in range(count)]
    assert [(r[0], r[1], r[4].rstrip(b"\0")) for r in records] == [
        (11, 2, b"EXPCTVGA.KWI"), (11, 0, b"PCTVGA.KWI"), (10, 1, b"VERPARA.KWI")
    ]

    table = kw.build_expctvga_kwi()
    at, length = struct.unpack_from(">IH", table, 18)
    assert 2 * (at + length) == len(table)
    table = table[2 * at :]
    lists_at, list_words, more_at, more_words = struct.unpack_from(">IHIH", table, 2)
    lists = {t: (n, first) for t, n, first in struct.iter_unpack(">3H", table[2 * lists_at : 2 * (lists_at + list_words)])}
    assert {0x148, 0x150, 0x158, 0x14A, 0x152, 0x15A, 0x14B, 0x153, 0x15B} == lists.keys()
    kind, n_pairs, pairs_at = struct.unpack_from(">3H", table, 2 * more_at)
    assert (kind, more_words) == (0x10A8, 3)
    masks = dict(struct.iter_unpack(">2H", table[2 * pairs_at : 2 * pairs_at + 4 * n_pairs]))

    pics = kw.build_pctvga_kwi()
    base, pics_at = struct.unpack_from(">H", pics, 8)[0], 2 * struct.unpack_from(">I", pics, 22)[0]

    def pixels(number: int) -> list[int]:
        off, n = struct.unpack_from(">IH", pics, pics_at + 2 + 6 * (number - base))
        pic = pics[pics_at + 2 * off :][: 2 * n]
        width, height = struct.unpack_from(">HH", pic, 6)
        out = [v for value, run in zip(pic[14::2], pic[15::2]) for v in [value] * (run + 1)]
        assert len(out) == width * height
        return out

    for kind in (0x150, 0x152, 0x153):
        n, first = lists[kind]
        for symbol in range(first, first + n):
            assert set(pixels(symbol)) == {0}  # white
            assert max(pixels(masks[symbol])) == 31
    right, left = pixels(masks[4]), pixels(masks[10])  # 90 degrees to either side: where the tips are
    assert (right[62 * 28 + 50], right[62 * 28 + 11]) == (31, 0)
    assert (left[62 * 28 + 50], left[62 * 28 + 11]) == (0, 31)


# --- One maneuver box per decision at a motorway exit, each with its own text --------------------------------------


def _goes_on(roads: list[ClippedRoad]) -> bool:
    """Return True if a car on the first road passes the junction at its end without a maneuver."""
    ends, heads = {}, {}
    for pos, road in enumerate(roads):
        for node, points in enumerate((road.points, road.points[::-1])):
            ends.setdefault(points[0], []).append((road.dc, pos, node))
            heads[road.dc, pos, node] = kw._heading(points), road
    return (roads[0].dc, 0, 1) in kw._continuations(ends, heads, {})


def _one_way(points, link_type, **kw_args) -> ClippedRoad:
    return ClippedRoad(points, 9, 2, 1, False, False, link_type=link_type, **kw_args)


def test_merging_from_a_ramp_is_no_maneuver() -> None:
    at = (1000, 1000)
    ramp = _one_way([(0, 500), at], LINK_RAMP)
    street = [
        _one_way([(0, 1000), at], LINK_DUAL, name="Main Street"),
        _one_way([at, (2000, 1000)], LINK_DUAL, name="Main Street"),
    ]
    assert _goes_on([ramp, *street])
    exit_ahead = _one_way([at, (2000, 400)], LINK_RAMP)
    assert _goes_on([ramp, *street, exit_ahead])  # sliding in, although the main road claims the way on
    side_street = _one_way([(0, 500), at], LINK_SINGLE, name="Side Street")
    assert not _goes_on([side_street, *street])  # ordinary side street into a one-way main road stays a turn
    assert not _goes_on([side_street, *street, exit_ahead])


def test_merging_around_a_corner_or_into_a_roundabout_stays_a_maneuver() -> None:
    at = (1000, 1000)
    street = [_one_way([(1000, 2000), at], LINK_DUAL, name="A"), _one_way([at, (1000, 0)], LINK_DUAL, name="A")]
    assert not _goes_on([_one_way([(0, 1000), at], LINK_RAMP), *street])
    circle = [_one_way([(900, 1050), at], LINK_ROUNDABOUT), _one_way([at, (1050, 900)], LINK_ROUNDABOUT)]
    assert not _goes_on([_one_way([(0, 1300), at], LINK_RAMP), *circle])


def _exit(street: str | None = "Main Street", fork: bool = True) -> OsmDataset:
    """Motorway A 9 with an exit that forks into two ramps to the L 7."""
    roads = [
        RoadFeature([(7.8000, 49.9000), (7.8020, 49.9000), (7.8060, 49.9000)], "motorway", ref="A 9", oneway=1),
        RoadFeature([(7.8020, 49.9000), (7.8030, 49.8996), (7.8036, 49.8994)], "motorway_link", oneway=1),
        RoadFeature([(7.8036, 49.8994), (7.8050, 49.8986)], "motorway_link", oneway=1),
        RoadFeature([(7.8036, 49.8994), (7.8037, 49.8986)], "motorway_link", oneway=1),
        RoadFeature([(7.8020, 49.8986), (7.8037, 49.8986), (7.8050, 49.8986)], "secondary", name=street, ref="L 7"),
    ]
    if not fork:
        del roads[3]
    return OsmDataset(roads=roads, bbox=(7.79, 49.89, 7.81, 49.91))


def _level_0(ds: OsmDataset) -> list[ClippedRoad]:
    tiles = tile_dataset(ds, levels=(0,))[0]
    return [road for key in tiles for road in tiles[key].roads]


@pytest.mark.parametrize(("street", "text"), [("Main Street", "L7"), (None, "A9/L7")])
def test_exit_and_the_fork_behind_it_get_different_texts(street: str | None, text: str) -> None:
    roads = _level_0(_exit(street))
    (label,) = [road for road in roads if road.sign]
    assert kw._road_name(label) == text
    assert text not in {kw._road_name(road) for road in roads if not road.sign}
    # It passes for a piece of the L 7, or the firmware would skip it like any ramp
    (road_7, *_rest) = [road for road in roads if road.ref == "L 7"]
    assert label.sign[1:] == (road_7.rtype, LINK_SINGLE)
    before = [road for road in roads if road.points[-1] == label.points[0]]
    after = [road for road in roads if road.points[0] == label.points[-1]]
    # but the pieces at the exit and at the fork stay ramps: they decide what kind of maneuver it is
    assert [(r.link_type, r.sign) for r in before + after] == [(LINK_RAMP, None)] * 2


def test_label_of_a_ramp_reaches_the_routable_link_only_on_the_map() -> None:
    roads = [road for road in _level_0(_exit()) if road.link_type == LINK_RAMP]
    frame, links, _next = kw.build_road_frame_with_links(roads, routable=True)
    types = sorted(_conn(ml)[0][1] & 0xF for ml in _multilinks(frame).values())
    assert types == [LINK_SINGLE] + [LINK_RAMP] * 4
    assert {link.link_type for link in links} == {LINK_RAMP}  # the routing graph still knows it as a ramp


def test_exit_is_called_by_its_name_if_known() -> None:
    ds = _exit()
    ds.tmc.append(TmcLocation(58, 1, 1, "P", lon=7.8020, lat=49.9000, name="Newtown", type=1, subtype=3))
    assert [kw._road_name(road) for road in _level_0(ds) if road.sign] == ["NEWTOWN"]


def test_exit_without_a_fork_needs_no_label() -> None:
    assert not [road for road in _level_0(_exit(fork=False)) if road.sign]


def test_thirds_keep_the_line() -> None:
    line = [(0, 0), (10, 0), (100, 0), (100, 50)]
    pieces = _thirds(line)
    assert len(pieces) == 3
    assert [a[-1] for a in pieces[:2]] == [b[0] for b in pieces[1:]]
    assert (pieces[0][0], pieces[-1][-1]) == (line[0], line[-1])
    assert set(line) <= {pt for piece in pieces for pt in piece}
    assert _thirds([(0, 0), (12, 0)]) == [[(0, 0), (12, 0)]]
    # Exact-third vertex must never produce a duplicate consecutive point
    eq = _thirds([(0, 0), (30, 0), (60, 0), (90, 0)])
    assert all(a != b for piece in eq for a, b in zip(piece, piece[1:]))


def _parse_alldata_level_parcels(alldata: bytes, level: int) -> tuple[int, list[bytes]]:
    """Return (parman_sz_bytes, list_of_parcel_bytes) for a single-blockset upper level in ALLDATA.KWI."""
    from osm2rnse.kiwi_geo import LEVEL_BY_ID

    spec = LEVEL_BY_ID[level]
    mhr0_dsa, mhr0_sz32 = struct.unpack_from(">IH", alldata, 2048)
    pdmdh_off = (mhr0_dsa >> 8) * 2048
    pdmdh = alldata[pdmdh_off : pdmdh_off + mhr0_sz32 * 32]
    bsmr_off = 30 + 7 * 170 + spec.bsmr_base * 10
    _bhdr, boff_w, bsz_w = struct.unpack_from(">HII", pdmdh, bsmr_off)
    if boff_w == 0xFFFFFFFF or bsz_w == 0:
        return 0, []
    bmt_dsa, bmt_sz32 = struct.unpack_from(">IH", pdmdh, boff_w * 2)
    if bmt_dsa == 0xFFFFFFFF or bmt_sz32 == 0:
        return 0, []
    pm_off = (bmt_dsa >> 8) * 2048 + (bmt_dsa & 0xFF) * 32
    pm_sz = bmt_sz32 * 32
    pm = alldata[pm_off : pm_off + pm_sz]
    out: list[bytes] = []
    for j in range(spec.parcels_per_block):
        pdsa, psz32 = struct.unpack_from(">IH", pm, 4 + j * 6)
        if pdsa == 0xFFFFFFFF:
            continue
        if psz32 == 0:
            qoff = pdsa * 2
            for q in range(4):
                qdsa, qsz32 = struct.unpack_from(">IH", pm, qoff + 4 + q * 6)
                if qdsa != 0xFFFFFFFF and qsz32:
                    poff = (qdsa >> 8) * 2048 + (qdsa & 0xFF) * 32
                    out.append(alldata[poff : poff + qsz32 * 32])
        else:
            poff = (pdsa >> 8) * 2048 + (pdsa & 0xFF) * 32
            out.append(alldata[poff : poff + psz32 * 32])
    return pm_sz, out


def test_upper_level_coverage_and_l10_l12_structure() -> None:
    """Every L0 parcel must have covering L2..L12 parcels; L10/L12 use exact parman sizes, nreg=0, and no road frame."""
    from osm2rnse.kiwi_geo import MAP_LEVELS

    assert 10 in MAP_LEVELS and 12 in MAP_LEVELS
    # Tiny rural dataset: residential road only (no motorways, no cities, no polygons)
    ds = OsmDataset(
        roads=[
            RoadFeature(
                coords=[(7.12, 49.86), (7.14, 49.86), (7.16, 49.85)],
                highway="residential",
                name="Dorfstrasse",
                routable=True,
            )
        ]
    )
    tiled = tile_dataset(ds)
    l0_keys = set(tiled[0])
    assert l0_keys
    for lvl in (2, 4, 6, 8, 10, 12):
        expected = {(gx >> lvl, gy >> lvl) for gx, gy in l0_keys}
        assert expected <= set(tiled[lvl]), f"L{lvl} missing covering parcels {expected - set(tiled[lvl])}"

    # Overall bbox with fallback=None must stay tight to L0, not expand to L12 (128 deg)
    bbox = kw._overall_parcel_bbox(tiled, None)
    assert bbox[2] - bbox[0] < 1.0 and bbox[3] - bbox[1] < 1.0

    alldata, stats = kw.write_alldata(tiled, routing=True)
    assert stats.parcels_by_level[10] >= 1
    assert stats.parcels_by_level[12] == 1

    # Exact parman sizes: L8=256 (1540B -> 1568B), L10=16 (100B -> 128B), L12=1 (10B -> 32B)
    pm8, p8 = _parse_alldata_level_parcels(alldata, 8)
    pm10, p10 = _parse_alldata_level_parcels(alldata, 10)
    pm12, p12 = _parse_alldata_level_parcels(alldata, 12)
    assert pm8 == 1568 and len(p8) >= 1
    assert pm10 == 128 and len(p10) >= 1
    assert pm12 == 32 and len(p12) == 1

    for pbytes in (*p10, *p12):
        nreg = struct.unpack_from(">H", pbytes, 34)[0]
        assert nreg == 0
        f0_off, f0_sz = struct.unpack_from(">IH", pbytes, 36)
        assert f0_off == 0xFFFFFFFF and f0_sz == 0


def test_alldata_auto_emits_l10_for_region_l8_when_caller_omits_it() -> None:
    """Even if a caller tiles only levels=(0, 2, 4), routing=True with REGION L8 must still emit covering L10 parcels."""
    # Motorway spanning >10 km so REGION hierarchy builds L2, L4, L6, and L8
    coords = [(7.10 + i * 0.02, 49.86) for i in range(10)]
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=coords, highway="motorway", ref="A 61", routable=True),
            RoadFeature(coords=[(7.10, 49.85), (7.10, 49.86), (7.10, 49.87)], highway="primary", ref="B 50", routable=True),
            RoadFeature(coords=[(7.28, 49.85), (7.28, 49.86), (7.28, 49.87)], highway="primary", ref="B 50", routable=True),
        ]
    )
    tiled = tile_dataset(ds, levels=(0, 2, 4))
    assert 10 not in tiled
    alldata, stats, hierarchy, _parts = kw._assemble_alldata_internal(tiled, routing=True)
    # Every active REGION level R (2*(d+1)) must have ALLDATA level R + 2 present
    for depth, hlevel in enumerate(hierarchy):
        if any(hlevel.links.values()):
            req_lvl = 2 * (depth + 1) + 2
            assert stats.parcels_by_level.get(req_lvl, 0) >= 1, f"missing ALLDATA L{req_lvl} for REGION L{2*(depth+1)}"
    assert len(hierarchy) >= 4 and any(hierarchy[3].links.values())
    pm10, p10 = _parse_alldata_level_parcels(alldata, 10)
    assert pm10 == 128 and len(p10) >= 1


def test_parman_quartered_l10_l12_and_empty_routing_off() -> None:
    """Quartered L10/L12 parmans align cleanly and empty / routing=False datasets serialize cleanly."""
    q4 = [(0x00010000 + i, 4) for i in range(4)]
    pm10, sz32_10 = kw.build_parman({}, n_parcels=16, quarters={5: q4})
    assert sz32_10 == 4  # 100 + 28 = 128 B
    qoff_w, qsz = struct.unpack_from(">IH", pm10, 4 + 5 * 6)
    assert qoff_w == 50 and qsz == 0  # 100 // 2
    assert struct.unpack_from(">HH", pm10, 100) == (0x0100, 0xFFFF)

    pm12, sz32_12 = kw.build_parman({}, n_parcels=1, quarters={0: q4})
    assert sz32_12 == 2  # 10 + 28 = 38 B -> 64 B
    qoff_w12, qsz12 = struct.unpack_from(">IH", pm12, 4)
    assert qoff_w12 == 5 and qsz12 == 0  # 10 // 2
    assert struct.unpack_from(">HH", pm12, 10) == (0x0100, 0xFFFF)

    # Empty dataset & routing=False smoke tests
    empty_tiled = tile_dataset(OsmDataset())
    assert kw._overall_parcel_bbox(empty_tiled, None) == (0.0, 0.0, 0.0, 0.0)
    raw_empty, stats_empty = kw.write_alldata(empty_tiled, routing=False)
    assert len(raw_empty) > 0 and stats_empty.total_parcels == 0

    ds = OsmDataset(
        roads=[RoadFeature(coords=[(7.12, 49.86), (7.14, 49.86)], highway="residential", name="Weg", routable=True)]
    )
    raw_noroute, stats_noroute = kw.write_alldata(tile_dataset(ds), routing=False)
    assert len(raw_noroute) > 0 and stats_noroute.parcels_by_level[10] >= 1 and stats_noroute.parcels_by_level[12] == 1
