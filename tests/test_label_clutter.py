"""Unit tests for OEM-calibrated place-name & street-name zoom filtering and collision control."""

from __future__ import annotations

import struct

from osm2rnse.kiwi_geo import ClippedPlace, ClippedRoadLabel, tile_dataset
from osm2rnse.kiwi_writer import build_name_frame
from osm2rnse.osm_reader import OsmDataset, PlaceFeature, RoadFeature, _parse_population


def _decode_name_ds(name_frame: bytes, list_idx: int) -> list[tuple[str, int]]:
    off_w, cnt = struct.unpack_from(">HH", name_frame, 2 + list_idx * 4)
    if off_w == 0xFFFF or cnt == 0:
        return []
    pos = off_w * 2
    out: list[tuple[str, int]] = []
    for _ in range(cnt):
        na, a1, _a2, _a3, _x, _y = struct.unpack_from(">HHHHHH", name_frame, pos)
        st = (a1 >> 8) & 7
        ds = (a1 >> 11) & 0x1F
        if st in (5, 6):
            slen = struct.unpack_from(">H", name_frame, pos + 14)[0]
            txt = name_frame[pos + 16 : pos + 16 + slen * 2].rstrip(b"\x00").decode("latin1")
        else:
            slen = struct.unpack_from(">H", name_frame, pos + 12)[0]
            txt = name_frame[pos + 14 : pos + 14 + slen * 2].rstrip(b"\x00").decode("latin1")
        out.append((txt, ds))
        pos += na * 2
    return out


def test_parse_population_variants():
    assert _parse_population("52000") == 52000
    assert _parse_population("52.345") == 52345
    assert _parse_population("~12,400") == 12400
    assert _parse_population("1000;2000") == 1000
    assert _parse_population(None) == 0
    assert _parse_population("unknown") == 0


def test_level4_excludes_villages_and_spaces_towns():
    # Pack 40 dense villages + 1 city + 10 nearby towns into the same Level-4 parcel
    places = [PlaceFeature(lon=7.867, lat=49.841, name="Bad Kreuznach", place="city", population=52_000)]
    for i in range(40):
        places.append(
            PlaceFeature(
                lon=7.80 + (i % 8) * 0.015,
                lat=49.82 + (i // 8) * 0.012,
                name=f"Dorf{i}",
                place="village",
                population=800,
            )
        )
    for i in range(10):
        places.append(
            PlaceFeature(
                lon=7.81 + i * 0.004,
                lat=49.842,
                name=f"Kleinstadt{i}",
                place="town",
                population=6_000 + i * 500,
            )
        )
    ds = OsmDataset(places=places, bbox=(7.75, 49.80, 8.05, 49.95))
    tiled = tile_dataset(ds, split_junctions=False)

    # Level 4 must NOT contain villages and must spatially thin overlapping towns
    l4_places = [pl for key in tiled[4] for pl in tiled[4][key].places]
    assert all(pl.place != "village" for pl in l4_places)
    names_l4 = {pl.name: pl.ds for pl in l4_places}
    assert "Bad Kreuznach" in names_l4
    assert names_l4["Bad Kreuznach"] == 0x1E
    assert len(l4_places) < 11  # dense overlapping towns must be thinned

    # Level 2 still keeps villages at close zoom (400m / 0x10), never all 40 at 1.6km (0x02)
    l2_villages = [pl for key in tiled[2] for pl in tiled[2][key].places if pl.place == "village"]
    assert l2_villages
    assert all((pl.ds & 0x02) == 0 for pl in l2_villages)


def test_street_name_ds_restricted_to_close_zoom():
    # Residential road vs secondary road with ref inside Hargesheim
    res_road = RoadFeature(
        coords=[(7.815, 49.869), (7.823, 49.869)],
        highway="residential",
        name="Paul-Klee-Straße",
    )
    sec_road = RoadFeature(
        coords=[(7.812, 49.874), (7.826, 49.874)],
        highway="secondary",
        name="Kreuznacher Straße",
        ref="L 236",
    )
    ds = OsmDataset(roads=[res_road, sec_road], bbox=(7.80, 49.86, 7.84, 49.88))
    tiled = tile_dataset(ds, split_junctions=False)

    l0_labels = [rl for key in tiled[0] for rl in tiled[0][key].road_labels]
    res_lbls = [rl for rl in l0_labels if rl.name == "Paul-Klee-Straße"]
    assert res_lbls
    # Residential street names visible only at 50m/75m (0x18), NOT 100m/300m (0x04/0x02)
    assert all(rl.ds == 0x18 for rl in res_lbls)

    # Level 2 must NOT emit local street names, only road refs like L 236
    l2_labels = [rl for key in tiled[2] for rl in tiled[2][key].road_labels]
    assert all(rl.name != "Paul-Klee-Straße" for rl in l2_labels)
    assert all(rl.name != "Kreuznacher Straße" for rl in l2_labels)

    # build_name_frame must serialize custom ds masks verbatim
    nf = build_name_frame(
        [ClippedPlace(x=1000, y=1000, name="Hargesheim", place="village", ds=0x10)],
        [ClippedRoadLabel(x=1200, y=1200, angle_deg=0.0, name="Paul-Klee-Straße", ds=0x18)],
    )
    assert _decode_name_ds(nf, 5) == [("HARGESHEIM", 0x10)]
    assert _decode_name_ds(nf, 3) == [("PAUL-KLEE-STRASSE", 0x18)]
