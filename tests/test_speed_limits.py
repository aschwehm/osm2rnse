"""Speed signs: from OSM maxspeed tags to the MultiLink trailer and SPW.CFG."""

from __future__ import annotations

import itertools
import struct

import pytest
from test_audit_v004 import _onward, _records, _road

from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import (
    _encode_l0_parcel,
    _number_links,
    build_kiwi_disc_files,
    build_routable_multilink,
    build_spw_cfg,
)
from osm2rnse.osm_reader import NO_LIMIT, OsmDataset, RoadFeature, road_limits, road_maxspeed
from osm2rnse.parallel import WorkerPool


def _speeds(record: bytes) -> tuple[list[int], list[int]]:
    """Return the limits (along, against) of a routable MultiLink, checking the structure around them."""
    header = 2 * record[3]
    onward, two, words = struct.unpack_from(">HHH", record, header - 6)
    at = len(record) - 2 * words
    assert (onward, two) == (1, 2) and struct.unpack_from(">HH", record, at - 4) == (0x8000, words)
    assert 2 * (struct.unpack_from(">H", record)[0] & 0xFFF) == len(record)
    entries, links, along, against = struct.unpack_from(">HHBB", record, at)
    assert (entries, links) == (1, 1)
    values = struct.unpack_from(f">{along + against}H", record, at + 6)
    assert record[at + 6 + 2 * len(values) :] == bytes.fromhex("01000000")  # no conditions
    return list(values[:along]), list(values[along:])


@pytest.mark.parametrize(
    ("tags", "oneway", "limits"),
    [
        ({}, 0, (0, 0)),
        ({"maxspeed": "70"}, 0, (70, 70)),
        ({"maxspeed": "70"}, 1, (70, 0)),
        ({"maxspeed": "70"}, -1, (0, 70)),
        ({"maxspeed": "100", "maxspeed:forward": "70"}, 0, (70, 100)),
        ({"maxspeed:backward": "30"}, 0, (0, 30)),
        ({"maxspeed:forward": "50", "maxspeed:backward": "30"}, -1, (0, 30)),
        ({"maxspeed": "none"}, 1, (NO_LIMIT, 0)),
        ({"maxspeed": "none", "maxspeed:backward": "120"}, 0, (NO_LIMIT, 120)),
        ({"maxspeed": "DE:motorway"}, 1, (NO_LIMIT, 0)),
        ({"maxspeed": "AT:motorway"}, 1, (130, 0)),
        ({"maxspeed": "DE:urban"}, 0, (50, 50)),
        ({"source:maxspeed": "DE:rural"}, 0, (100, 100)),
        ({"maxspeed": "signals"}, 0, (0, 0)),
        ({"maxspeed": "30 mph"}, 0, (48, 48)),
        ({"maxspeed": "300"}, 0, (160, 160)),
    ],
)
def test_limits_from_tags(tags: dict[str, str], oneway: int, limits: tuple[int, int]) -> None:
    assert road_limits(tags, oneway) == limits


def test_unlimited_road_keeps_a_travel_speed() -> None:
    assert road_maxspeed({"maxspeed": "none"}) == 130


@pytest.mark.parametrize(
    ("limits", "along", "against"),
    [
        ((0, 0), [], []),
        ((130, 0), [130], []),
        ((0, 50), [], [50]),
        ((100, 70), [100], [70]),
        ((NO_LIMIT, 0), [255], []),
    ],
)
def test_trailer_values(limits: tuple[int, int], along: list[int], against: list[int]) -> None:
    record = build_routable_multilink([(100, 100), (500, 500)], rtype=0, limits=limits)[0][0][2]
    assert _speeds(bytes(record)) == (along, against)


def test_road_without_limit_keeps_the_plain_trailer() -> None:
    record = build_routable_multilink([(100, 100), (500, 500)], rtype=6)[0][0][2]
    assert record.endswith(bytes.fromhex("00008000000500010001000001000000"))


def test_every_piece_of_a_long_road_carries_the_limit() -> None:
    zigzag = [(100 + 2 * i, 100 + 90 * (i % 2)) for i in range(1500)]
    records = build_routable_multilink(zigzag, rtype=3, limits=(80, 60))[0]
    assert len(records) > 1
    assert all(_speeds(bytes(record)) == ([80], [60]) for _lid, _pts, record in records)


@pytest.mark.parametrize("limits", [(70, 0), (100, 70)])
def test_continuation_words_do_not_depend_on_the_trailer_length(limits: tuple[int, int]) -> None:
    a, b, c = (1000, 1000), (2000, 1000), (3000, 1000)
    plain = _records([_road(a, b, name="L236"), _road(b, c, name="L236")])
    assert any(any(_onward(record)) for record in plain.values())
    signed = _records([_road(a, b, name="L236", limits=limits), _road(b, c, name="L236", limits=limits)])
    for key, record in signed.items():
        along, against = _speeds(record)
        assert tuple(sum(v) for v in (along, against)) == limits
        extra = 2 * len(along + against)
        assert _onward(record[: len(record) - extra]) == _onward(plain[key])


def _dataset() -> OsmDataset:
    """Return a street grid drawn in both directions: 70 eastward and northward, 30 the other way."""
    roads = []
    for i, j, n in itertools.product(range(6), range(6), range(2)):
        x, y = 7.80 + 0.004 * i, 49.80 + 0.003 * j
        ends, limits = [(x, y), (x + 0.004 * (1 - n), y + 0.003 * n)], (70, 30)
        if (i + j + n) % 2:
            ends, limits = ends[::-1], limits[::-1]
        roads.append(RoadFeature(ends, "secondary", name=f"S{n}{i}{j}", limits=limits))
    return OsmDataset(roads=roads)


def test_limits_follow_a_road_whose_points_are_reversed(monkeypatch: pytest.MonkeyPatch) -> None:
    tiled = tile_dataset(_dataset(), levels=(0,))[0]
    numbered = _number_links(tiled, {key: 0 for key in tiled}, ("DE",), WorkerPool(1))
    seen = []

    def record_roads(pdata, *_args):  # noqa: ANN001, ANN002, ANN202
        seen.extend(road for road in pdata.roads if road.routable)
        return (b"",)

    monkeypatch.setattr("osm2rnse.kiwi_writer._assemble_parcel", record_roads)
    for code, _trimmed, blob, ids, backs, cross in numbered.parcels.values():
        every_other = bytes(n % 2 for n in range(len(backs)))
        _encode_l0_parcel((blob, code, 0, ids, every_other, cross))
    assert seen
    for road in seen:
        (x0, y0), (x1, y1) = road.points[0], road.points[-1]
        assert road.limits == ((70, 30) if x1 + y1 > x0 + y0 else (30, 70))


def test_spw_cfg_lists_each_country_once() -> None:
    assert build_spw_cfg([8, 3, 3]) == bytes.fromhex("0200020400033fff00083fff")


def test_disc_enables_speed_signs_for_its_countries() -> None:
    ds = _dataset()
    tiled = tile_dataset(ds)
    assert build_kiwi_disc_files(tiled, dataset=ds, country="DE")[1]["SPW.CFG"] == bytes.fromhex("0100020400033fff")
    assert "SPW.CFG" not in build_kiwi_disc_files(tiled, dataset=ds, country="DE", routing=False)[1]
