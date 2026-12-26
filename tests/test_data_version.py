"""The data version tells the unit whether the stored road position of a saved destination is still valid."""

from __future__ import annotations

import re
from dataclasses import replace

import pytest
from test_osm2rnse import _town_grid

from osm2rnse.kiwi_geo import tile_dataset
from osm2rnse.kiwi_writer import build_datavol, content_version, write_alldata

AT = slice(0xE0, 0xE0 + 64)


def _version(dataset) -> bytes:
    return write_alldata(tile_dataset(dataset))[0][AT].rstrip(b"\0")


def test_version_has_the_form_of_the_reference_disc():
    assert re.fullmatch(rb"DATA VERSION \d\d/\d\d/\d\d/\d\d", _version(_town_grid()))


def test_same_map_has_the_same_version():
    assert _version(_town_grid()) == _version(_town_grid())


@pytest.mark.parametrize("change", ["road removed", "road order", "road class"])
def test_changed_map_has_another_version(change):
    old = _town_grid()
    roads = list(old.roads)
    if change == "road removed":
        roads = roads[1:]
    elif change == "road order":
        roads = roads[::-1]
    else:
        roads[0] = replace(roads[0], highway="tertiary")
    assert _version(replace(old, roads=roads)) != _version(old)


def test_version_never_matches_the_constant_of_older_releases():
    # destinations saved with those discs have to be searched again
    assert _version(_town_grid()) != b"DATA VERSION 26/12/24/01"


def test_every_byte_of_the_map_counts():
    base = [b"a" * 4096, b"b" * 4096]
    seen = {content_version(base)}
    for i in (0, 4095):
        part = bytearray(base[1])
        part[i] ^= 1
        seen.add(content_version([base[0], bytes(part)]))
    assert len(seen) == 3
    assert content_version([b"".join(base)]) == content_version(base)


def test_header_stays_one_sector():
    assert len(build_datavol(data_version="12/34/56/78")) == 2048
