"""Regression tests for the bugs found in the v0.0.4a audit: detours, car access, junction guidance, dense parcels."""

from __future__ import annotations

import itertools
import struct

import pytest
from test_osm2rnse import _town_grid
from test_scale import _parcel, _roads

from osm2rnse.index_writer import make_link_resolver
from osm2rnse.kiwi_geo import (
    KIWI_LAT_MIN,
    KIWI_LON_MIN,
    LEVEL_BY_ID,
    LINK_JUNCTION,
    ROUTE_CLASS,
    ClippedRoad,
    _initial_place_ds,
    quantize_polyline,
    tile_dataset,
)
from osm2rnse.kiwi_writer import (
    BORDER_JUNCTION,
    _border_refs,
    _by_importance,
    _continuations,
    _region_above,
    build_parcel_bytes_with_links,
    build_road_frame_with_links,
)
from osm2rnse.osm_reader import (
    RoadFeature,
    cut_at_barriers,
    is_car_barrier,
    junction_links,
    road_use,
    shared_vertices,
    split_points,
    split_road,
)
from osm2rnse.region_writer import RoutableLink, _hops, _nearest_upper, assign_upper_classes, find_islands, main_network

M = 1 / 111_320  # degrees of latitude per metre


def _link(lid: int, a: tuple[int, int], b: tuple[int, int], cls: int = 0, oneway: int = 0, **kw) -> RoutableLink:
    return RoutableLink(lid, [a, b], rtype=kw.pop("rtype", 6), oneway=oneway, route_class=cls, **kw)


def _records(roads: list[ClippedRoad]) -> dict[tuple[int, int], bytes]:
    """Return the routable MultiLinks of a road frame: {(display class, position): record}."""
    frame = build_road_frame_with_links(roads, routable=True)[0]
    out = {}
    for dc in range(frame[4]):
        first, count = struct.unpack_from(">HH", frame, 8 + 4 * dc)
        at = 2 * first + 2
        for pos in range(count & 0xFFF if first != 0xFFFF else 0):
            size = 2 * (struct.unpack_from(">H", frame, at)[0] & 0xFFF)
            out[dc, pos] = frame[at : at + size]
            at += size
    return out


def _onward(record: bytes) -> tuple[int, int]:
    """Return the continuation fields for a car that reaches the first and the last node."""
    word = struct.unpack_from(">H", record, len(record) - 16)[0]
    return word >> 6 & 63, word & 63


def _road(a: tuple[int, int], b: tuple[int, int], **kw) -> ClippedRoad:
    return ClippedRoad([a, b], kw.pop("dc", 9), kw.pop("rtype", 4), kw.pop("oneway", 0), False, False, **kw)


# --- 3 km became 19 km -------------------------------------------------------------------------------------------


def test_district_roads_are_part_of_the_upper_network() -> None:
    # Level 4 without them left only federal roads between two villages in different regions
    assert ROUTE_CLASS["tertiary"] >= 1 and ROUTE_CLASS["tertiary_link"] >= 1


def test_every_node_reaches_the_next_level_inside_its_region() -> None:
    # A village off the main road, in both directions, one of its streets is one-way
    main = [_link(i, (1000 * i, 0), (1000 * i + 1000, 0), cls=1) for i in range(4)]
    side = [
        _link(10, (1000, 0), (1000, 500)),
        _link(11, (1000, 500), (1500, 500), oneway=1),
        _link(12, (1500, 500), (2000, 0), oneway=1),
    ]
    regions = {0: [*main[:2], *side], 1: main[2:]}
    assign_upper_classes(regions)
    for links in regions.values():
        upper = {pt for lnk in links if lnk.route_class >= 1 for pt in (lnk.points[0], lnk.points[-1])}
        for moves in _hops(links):
            reached = _nearest_upper(moves, upper)[0]
            assert all(pt in reached for lnk in links for pt in (lnk.points[0], lnk.points[-1]))


def test_upper_map_parcels_name_a_region_of_their_own_level() -> None:
    class _Level:
        def __init__(self, parent: dict[int, int]) -> None:
            self.parent = parent

    hierarchy = [_Level({7: 2}), _Level({2: 1}), _Level({1: 0})]
    assert [_region_above(7, level, hierarchy) for level in (0, 2, 4, 6)] == [7, 7, 2, 1]  # type: ignore[arg-type]


# --- which roads a car may use -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("highway", "tags", "use"),
    [
        ("residential", {}, True),
        ("residential", {"access": "private"}, False),
        ("residential", {"access": "no", "motor_vehicle": "yes"}, True),  # the more specific tag wins
        ("residential", {"motor_vehicle": "agricultural;forestry"}, False),
        ("residential", {"motor_vehicle": "destination"}, True),
        ("pedestrian", {}, False),
        ("pedestrian", {"motor_vehicle": "yes"}, True),
        ("service", {}, True),
        ("service", {"service": "driveway"}, None),
        ("service", {"service": "parking_aisle"}, None),
        ("service", {"access": "private"}, None),
    ],
)
def test_car_access(highway: str, tags: dict[str, str], use: bool | None) -> None:
    assert road_use(tags, highway) is use


def test_barriers_close_a_road_but_not_a_junction() -> None:
    assert is_car_barrier({"barrier": "bollard"}) and is_car_barrier({"barrier": "gate", "access": "private"})
    assert not is_car_barrier({"barrier": "gate"}) and not is_car_barrier({"barrier": "bollard", "motor_vehicle": "yes"})
    road = RoadFeature([(8.0, 50.0), (8.001, 50.0), (8.002, 50.0)], "residential")
    first, second = cut_at_barriers([road], [(8.001, 50.0)])
    assert first.coords[-1] != second.coords[0] and not shared_vertices([first, second])
    branch = RoadFeature([(8.001, 50.0), (8.001, 50.001)], "residential")
    assert cut_at_barriers([road, branch], [(8.001, 50.0)]) == [road, branch]


def test_destinations_avoid_islands_and_dead_one_way_streets() -> None:
    town = [_link(i, (100 * i, 0), (100 * i + 100, 0)) for i in range(150)]
    island = [_link(900, (50, 60), (150, 60))]
    trap = _link(901, (15000, 0), (15000, 90), oneway=1)  # leads in, never out
    assert find_islands([*town, *island]) == {900}
    assert {lnk.link_id for lnk in main_network([*town, *island, trap])} == {lnk.link_id for lnk in town}


def test_address_snaps_by_metres_and_not_to_the_unnamed_service_road() -> None:
    gx, gy = 2550, 2394
    x, y = gx * 4096, gy * 4096
    street = _link(1, (x + 100, y + 1000), (x + 900, y + 1000), name="Hauptstraße")
    service = _link(2, (x + 100, y + 1040), (x + 900, y + 1040), rtype=7)
    far = _link(3, (x + 4096 + 10, y + 1050), (x + 4096 + 900, y + 1050), name="Nebenan")
    spec = LEVEL_BY_ID[0]
    lon = KIWI_LON_MIN + (gx + 500 / 4096) * spec.dlon
    lat = KIWI_LAT_MIN + (gy + 1030 / 4096) * spec.dlat
    assert make_link_resolver([street, service, far])(lat, lon)[0] == 1
    assert make_link_resolver([far])(lat, lon)[0] == 3  # empty parcel: look next door instead of giving link 0


# --- "straight on" at every junction -----------------------------------------------------------------------------


def test_trailer_is_announced_in_the_record_header() -> None:
    # Without 0x3000 the firmware never reads the continuation and announces every junction
    for record in _records([_road((0, 0), (500, 0), name="L236"), _road((500, 0), (500, 400), dc=7, rtype=6)]).values():
        assert struct.unpack_from(">H", record)[0] & 0xF000 == 0x3000


def test_road_that_goes_straight_on_names_its_continuation() -> None:
    main = [_road((0, 1000), (1000, 1000), name="L236"), _road((1000, 1000), (2000, 1020), name="L236")]
    side = _road((1000, 1000), (1000, 1800), dc=7, rtype=6, name="K49")
    records = _records([*main, side])
    ends = sorted([(9, 0, 1), (9, 1, 0), (7, 0, 0)])  # ring of the junction
    for me, partner in (((9, 0, 1), (9, 1, 0)), ((9, 1, 0), (9, 0, 1))):
        steps = (ends.index(partner) - ends.index(me)) % 3
        assert _onward(records[me[:2]])[me[2]] == 0x20 | partner[2] << 4 | steps
    assert _onward(records[7, 0]) == (0, 0)  # the side road ends here: turning is a manoeuvre


def test_no_continuation_into_a_one_way_street_or_around_a_corner() -> None:
    a = _road((0, 1000), (1000, 1000), name="L236")
    side = _road((1000, 1000), (1000, 1800), dc=7, rtype=6)
    against = _road((1000, 1000), (2000, 1000), name="L236", oneway=-1)
    records = _records([a, against, side])
    assert _onward(records[9, 0])[1] == 0  # closed ahead
    assert _onward(records[9, 1])[0] & 0x20  # but the one-way street does lead on
    corner = _road((1000, 1000), (1000, 0), name="L236")
    assert _onward(_records([a, corner, side])[9, 0])[1] == 0


def test_only_the_side_road_joining_a_main_road_is_a_manoeuvre() -> None:
    main = [_road((0, 1000), (1000, 1000), name="L236"), _road((1000, 1000), (2000, 1000), name="L236")]
    ramp = _road((0, 800), (1000, 1000), dc=7, rtype=6, name="K49")  # nearly straight into the L236
    assert _onward(_records([*main, ramp])[7, 0])[1] == 0


def test_continuation_across_a_parcel_border_only_without_a_junction_there() -> None:
    end = (9, 0, 1)
    road = _road((3000, 1000), (4096, 1000))
    for others, expected in (([(9, 0, 0)], 0x21), ([(9, 0, 1)], 0x31), ([(7, 0, 0), (9, 0, 0)], None)):
        refs = _border_refs({(4096, 1000): {(0, 0): [end], (1, 0): others}})[0, 0]
        assert bool(refs[end] & BORDER_JUNCTION) is (len(others) > 1)
        assert _continuations({(4096, 1000): [end]}, {end: (180.0, road)}, refs).get(end) == expected


def _triangle() -> list[RoadFeature]:
    """Junction with a traffic island as at L236 / K49 near Hargesheim."""
    east = M / 0.644

    def pt(x: float, y: float) -> tuple[float, float]:
        return 7.8184 + x * east, 49.8838 + y * M

    return [
        RoadFeature([pt(-4, -206), pt(-25, -37), pt(-30, 21), pt(-35, 156)], "secondary", ref="L 236"),
        RoadFeature([pt(-30, 21), pt(-5, 16), pt(29, 18)], "tertiary", ref="K 49", oneway=1),
        RoadFeature([pt(29, 18), pt(-30, 21)], "tertiary", ref="K 49", oneway=1),
        RoadFeature([pt(-25, -37), pt(-5, 16)], "tertiary_link", oneway=1),
        RoadFeature([pt(29, 18), pt(742, -619)], "tertiary", ref="K 49"),
    ]


def _inside(roads: list[RoadFeature]) -> list[RoadFeature]:
    shared = shared_vertices(roads)
    cuts = [split_points(r, shared) for r in roads]
    marks = junction_links(roads, cuts)
    return [p for n, r in enumerate(roads) for p in split_road(r, cuts[n], marks.get(n, ())) if p.in_junction]


def test_pieces_around_a_traffic_island_are_one_junction() -> None:
    inside = _inside(_triangle())
    assert len(inside) == 5 and all(len(p.coords) == 2 for p in inside)
    types = {r.link_type for r in itertools.chain.from_iterable(p.roads for p in _tiled(_triangle()).values())}
    assert LINK_JUNCTION in types


def _tiled(roads: list[RoadFeature]):
    ds = _town_grid()
    ds.roads = roads
    return tile_dataset(ds, levels=(0,))[0]


def test_a_small_block_of_houses_is_not_a_junction() -> None:
    pts = [(8.0, 50.0), (8.0 + 50 * M / 0.643, 50.0), (8.0 + 50 * M / 0.643, 50.0 + 50 * M), (8.0, 50.0 + 50 * M)]
    block = [RoadFeature([a, b], "residential") for a, b in zip(pts, pts[1:] + pts[:1])]
    stubs = [RoadFeature([p, (p[0] + dx, p[1])], "residential") for p, dx in zip(pts, (-0.01, 0.01, 0.01, -0.01))]
    assert _inside([*block, *stubs]) == []


# --- dense parcels, geometry, labels -----------------------------------------------------------------------------


def test_hairpin_keeps_its_true_end() -> None:
    # The end lies on the second to last point: the road used to stop one point early, cut off from its junction
    pts = [(0.0, 0.0), (100.0, 0.0), (101.0, 0.6), (0.0, 0.0)]
    assert quantize_polyline(pts, 0.0, preserve_endpoints=True)[-1] == (0, 0)


def test_thinning_gives_up_dead_ends_before_through_roads() -> None:
    def road(a: tuple[int, int], b: tuple[int, int], **kw) -> ClippedRoad:
        return ClippedRoad([a, b], 7, 6, 0, False, False, **kw)

    through = [road((0, 500), (900, 500)), road((900, 500), (4096, 500))]
    dead_end = [road((900, 500), (900, 2000)), road((900, 2000), (900, 3900))]
    closed = road((100, 100), (3000, 3000), routable=False)
    order = _by_importance([*dead_end, closed, *through])
    assert set(order[:2]) == {3, 4} and order[2:] == [0, 1, 2]  # then from the tip inwards, closed roads first


def test_dense_parcel_drops_small_names_before_roads() -> None:
    roads = _roads(1100)
    for i, r in enumerate(roads):
        r.dc, r.rtype = 7, 6
        r.name = f"Ausgesprochen lange Beispielstraße Nummer {i}"
    _raw, trimmed, links, _next = build_parcel_bytes_with_links(_parcel(roads=roads), routable=True)
    assert trimmed and len(links) == len(roads)


def test_villages_are_offered_to_all_close_scales() -> None:
    assert _initial_place_ds("village", 0, 2) == 0x1C
