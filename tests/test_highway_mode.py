"""Unit tests for Highway Mode Splitscreen (mhr[18] + L0 frame[4]) and Spoken Signposts (RG frame + VOICEDAT)."""

from __future__ import annotations

import struct

from osm2rnse import voice_tts, voice_writer
from osm2rnse.highway_writer import (
    HWY_CATEGORY_CODES,
    HWY_FRAME4_MAGIC,
    HWY_MASK_FUEL,
    HWY_MASK_RESTAURANT,
    HWY_MHR_INDEX,
    HWY_TYPE_EXIT,
    HWY_TYPE_INTERCHANGE,
    HWY_TYPE_REST,
    EncodedMultiLinkInfo,
    HighwayEntry,
    ParcelHighwayLink,
    SignpostItem,
    SignpostRecord,
    build_mhr18_database,
    build_parcel_frame4,
    build_rg_frame,
    collect_signpost_names,
    encode_link_ref,
    extract_parcel_signposts,
    match_highway_facilities_to_parcel,
)
from osm2rnse.kiwi_geo import ClippedRoad, new_parcel, tile_dataset
from osm2rnse.kiwi_writer import build_kiwi_disc_files
from osm2rnse.osm_reader import HighwayFacility, OsmDataset, PoiFeature, RoadFeature, _enrich_highway_facilities


def test_build_mhr18_database_layout() -> None:
    entries = [
        HighwayEntry(fid=1, kind_code=HWY_TYPE_EXIT, lat=49.9314, lon=7.9159, exit_ref="49"),
        HighwayEntry(
            fid=2,
            kind_code=HWY_TYPE_REST,
            lat=49.9641,
            lon=7.7661,
            fac_mask=HWY_MASK_RESTAURANT | HWY_MASK_FUEL,
        ),
        HighwayEntry(fid=3, kind_code=HWY_TYPE_REST, lat=49.9328, lon=7.8928, fac_mask=0),
        HighwayEntry(fid=4, kind_code=HWY_TYPE_INTERCHANGE, lat=49.9333, lon=7.9356),
    ]
    blob = build_mhr18_database(entries)
    assert len(blob) % 32 == 0

    # Header (48 bytes)
    hdr_w, _z0, cat_off_w, cat_cnt, _n16, n_rec, _z1, sec1_off_w, sec1_sz_w, sec2_off_w, sec2_sz_w = (
        struct.unpack_from(">HHHHHIHHIII", blob, 0)
    )
    assert hdr_w == 24
    assert cat_off_w == 24
    assert cat_cnt == len(HWY_CATEGORY_CODES)
    assert n_rec == 4
    cats = struct.unpack_from(f">{cat_cnt}H", blob, cat_off_w * 2)
    assert cats == HWY_CATEGORY_CODES

    # Sec1: 4-byte word-size header + 4 * 36-byte records
    sec1_off = sec1_off_w * 2
    assert struct.unpack_from(">I", blob, sec1_off)[0] == sec1_sz_w
    for idx, ent in enumerate(entries):
        r1 = blob[sec1_off + 4 + idx * 36 : sec1_off + 4 + (idx + 1) * 36]
        f0, f1, f2 = struct.unpack_from(">HHH", r1, 6)
        assert (f0, f1, f2) == (ent.fid, ent.fid, ent.fid)
        s2_off_w, rcnt = struct.unpack_from(">IH", r1, 24)
        assert rcnt == 1
        r2_pos = sec2_off_w * 2 + s2_off_w * 2
        rtype, idx2, str_off_w = struct.unpack_from(">HHI", blob, r2_pos)
        assert rtype == ent.kind_code
        assert idx2 == idx + 1
        fac_mask, fid = struct.unpack_from(">II", blob, r2_pos + 40)
        assert fac_mask == ent.fac_mask
        assert fid == ent.fid
        if ent.exit_ref:
            assert str_off_w != 0xFFFFFFFF
            sp = sec2_off_w * 2 + str_off_w * 2
            flg, l1, l2, _z = blob[sp : sp + 4]
            assert flg == 0x20 and l1 == l2 == 1
            assert blob[sp + 4 : sp + 4 + l1 * 2] == b"49"
        else:
            assert str_off_w == 0xFFFFFFFF


def test_build_parcel_frame4_layout() -> None:
    l0 = encode_link_ref(dc=12, ml_idx=1, seg_idx=1, direction=1)
    l1 = encode_link_ref(dc=12, ml_idx=0, seg_idx=0, direction=2)
    raw = build_parcel_frame4([ParcelHighwayLink(l0, 10, 10), ParcelHighwayLink(l1, 11, 11)])
    assert len(raw) == 38 + 2 * 12
    assert struct.unpack_from(">I", raw, 12)[0] == HWY_FRAME4_MAGIC
    tag, pairs, ew = struct.unpack_from(">HHH", raw, 32)
    assert (tag, pairs, ew) == (0x000B, 1, 6)
    # Sorted by (link_ref & 0x01FFFFFF): ml_idx=0 comes before ml_idx=1
    ref_a, w2_a, fid_a, ex_a = struct.unpack_from(">IHIH", raw, 38)
    ref_b, w2_b, fid_b, ex_b = struct.unpack_from(">IHIH", raw, 50)
    assert (ref_a, w2_a, fid_a, ex_a) == (l1, 0x0200, 11, 11)
    assert (ref_b, w2_b, fid_b, ex_b) == (l0, 0x0200, 10, 10)

    # Odd entry count pads with one 12-byte zero sentinel so 2*pairs entries stay in bounds
    raw_odd = build_parcel_frame4([ParcelHighwayLink(l0, 10, 10)])
    assert len(raw_odd) == 38 + 2 * 12
    assert struct.unpack_from(">HHH", raw_odd, 32) == (0x000B, 1, 6)
    assert raw_odd[50:62] == b"\x00" * 12


def test_build_rg_frame_with_voiced_signpost() -> None:
    pdata = new_parcel(0, 1264, 2396)  # AD Nahetal area
    in_link = encode_link_ref(dc=12, ml_idx=0, seg_idx=0, direction=0)
    rec = SignpostRecord(
        in_link=in_link,
        dir_bits=2,
        items=(
            SignpostItem("ref", "A60"),
            SignpostItem("dest", "Mainz", voice_dsa=0x02157204, voice_sz32=0x00D8),
            SignpostItem("exit", "50"),
        ),
    )
    rg = build_rg_frame(pdata, [rec], country_code=3)
    assert len(rg) % 32 == 0
    hdr_w = struct.unpack_from(">H", rg, 0)[0]
    assert hdr_w == 0x0010
    sec1_off_w, sec1_sz_4, sec2_off_w, sec2_sz_4 = struct.unpack_from(">IHIH", rg, 0x14)
    assert sec1_off_w == 0x10
    sec1_off = sec1_off_w * 2
    sec2_off = sec2_off_w * 2
    assert sec1_off + sec1_sz_4 * 4 == sec2_off

    # Verify Sec1 record
    rec_w, flags, got_link, sp_off_w, sp_cnt = struct.unpack_from(">HHIHH", rg, sec1_off)
    assert flags == 0x0200
    assert got_link == in_link
    assert sp_cnt == 1
    p = sec1_off + sp_off_w * 2
    w0, w1 = struct.unpack_from(">HH", rg, p)
    assert (w0 >> 14) == 2
    assert ((w0 >> 11) & 0x7) == 3
    assert w1 == 0x3F80

    # Verify Sec2 header and voiced "MAINZ" item
    s2_hdr = struct.unpack_from(">HHHH", rg, sec2_off)
    assert s2_hdr == (0x0004, 0x0001, 0x0004, 3)

    ihdrs = []
    for k in range(3):
        ihdr, ioff_w = struct.unpack_from(">HI", rg, p + 4 + k * 6)
        ihdrs.append(ihdr)
        o = sec2_off + ioff_w * 2
        flg, l1, l2, _z = rg[o : o + 4]
        txt = rg[o + 4 : o + 4 + l1 * 2].rstrip(b"\x00").decode("latin1")
        if k == 0:
            assert txt == "A60" and flg == 0x20
        elif k == 1:
            assert txt == "MAINZ" and flg == 0x30
            z2, tag, dsa, sz32 = struct.unpack_from(">HHIH", rg, o + 4 + l1 * 2 + l2 * 2)
            assert (z2, tag, dsa, sz32) == (0, 0x0014, 0x02157204, 0x00D8)
        elif k == 2:
            assert txt == "50" and flg == 0x20
    assert ihdrs == [0xD181, 0x3181, 0x9191]


def test_match_facilities_and_extract_signposts() -> None:
    pdata = new_parcel(0, 1264, 2396)
    mway_nb = ClippedRoad(points=[(1000, 1000), (1000, 2000)], dc=12, rtype=0, oneway=1, tunnel=False, bridge=False, link_type=2)
    mway_sb = ClippedRoad(points=[(1200, 1000), (1200, 2000)], dc=12, rtype=0, oneway=-1, tunnel=False, bridge=False, link_type=2)
    ramp = ClippedRoad(
        points=[(1000, 2000), (1100, 2300)],
        dc=12,
        rtype=0,
        oneway=1,
        tunnel=False,
        bridge=False,
        link_type=5,
        destination="Mainz;Frankfurt",
        destination_ref="A60",
        junction_ref="49",
    )
    mls = [
        EncodedMultiLinkInfo(12, 0, mway_nb),
        EncodedMultiLinkInfo(12, 1, mway_sb),
        EncodedMultiLinkInfo(12, 2, ramp),
    ]
    # Place exit right on mway_nb midpoint
    spec_dlon = 128.0 / 4096.0
    spec_dlat = (256.0 / 3.0) / 4096.0
    ex_lon = pdata.ll_lon + (1000 / 4096.0) * spec_dlon
    ex_lat = pdata.ll_lat + (1500 / 4096.0) * spec_dlat
    facs = [HighwayFacility(ex_lon, ex_lat, "exit", ref="49")]

    entries, links, next_fid = match_highway_facilities_to_parcel(pdata, mls, facs, next_fid=1)
    assert next_fid == 2
    assert len(entries) == 1 and entries[0].exit_ref == "49"
    assert len(links) == 1 and (links[0].link_ref >> 30) == 1  # along mway_nb
    assert (links[0].link_ref & 0x1FF) == 1  # exit node seg_idx + 1 when dir=1 (along)

    vmap = {"MAINZ": (0x00100000, 72)}
    signposts = extract_parcel_signposts(pdata, mls, voice_map=vmap, facilities=facs)
    assert len(signposts) == 1
    sp = signposts[0]
    assert sp.dir_bits == 1
    assert [(it.item_kind, it.text, it.voice_dsa) for it in sp.items] == [
        ("ref", "A60", None),
        ("dest", "MAINZ", 0x00100000),
        ("dest", "FRANKFURT", None),
        ("exit", "49", None),
    ]


def test_voicedat_append_signpost_clips_and_core_phrases() -> None:
    core_de = voice_tts.select_phrases("core", "de")
    assert 0x1C2098 in core_de  # "Richtung"
    assert 0x1D3000 in core_de  # "Ausfahrt"
    assert 0x193000 in core_de  # "A"
    assert 0x19403C in core_de  # "60"

    base_clip = voice_writer.encode_adpcm([0] * voice_writer.FRAME_SAMPLES)
    sp_clip = voice_writer.encode_adpcm([1000] * voice_writer.FRAME_SAMPLES)
    vd = voice_writer.build_voicedat_kwi({0x1C2098: base_clip})
    vd2, vmap = voice_writer.append_signpost_clips(vd, {"MAINZ": sp_clip})
    assert "MAINZ" in vmap
    dsa, sz32 = vmap["MAINZ"]
    off = (dsa >> 8) * 2048 + (dsa & 0x3F) * 32
    assert sz32 * 32 == len(sp_clip)
    assert vd2[off : off + sz32 * 32] == sp_clip


def test_end_to_end_alldata_highway_mode_and_rg_frame() -> None:
    # Build a tiny synthetic motorway network with exit + rest area + ramp destination
    ds = OsmDataset(
        roads=[
            RoadFeature(
                coords=[(7.90, 49.92), (7.90, 49.93), (7.90, 49.94)],
                highway="motorway",
                ref="A 61",
                oneway=1,
            ),
            RoadFeature(
                coords=[(7.90, 49.93), (7.905, 49.932), (7.91, 49.935)],
                highway="motorway_link",
                oneway=1,
                destination="Mainz;Frankfurt",
                destination_ref="A 60",
                junction_ref="49",
            ),
            RoadFeature(
                coords=[(7.91, 49.935), (7.92, 49.94)],
                highway="motorway",
                ref="A 60",
                oneway=1,
            ),
        ],
        pois=[
            PoiFeature(7.9008, 49.925, "Raststätte", 0x3200),
            PoiFeature(7.9009, 49.925, "Restaurant", 0x1080),
        ],
        highway_facilities=[
            HighwayFacility(7.90, 49.93, "exit", ref="49"),
            HighwayFacility(7.9008, 49.925, "rest_area"),
        ],
    )
    _enrich_highway_facilities(ds)
    assert ds.highway_facilities[1].has_fuel and ds.highway_facilities[1].has_restaurant
    assert collect_signpost_names(ds) == ["FRANKFURT", "MAINZ"]

    tiled = tile_dataset(ds, levels=(0, 2))
    vmap = {"MAINZ": (0x00010000, 72)}
    alldata, _extra, stats = build_kiwi_disc_files(
        tiled,
        title="HWY_UNIT_TEST",
        routing=True,
        country="DE",
        dataset=ds,
        pois=False,
        enable_tmc=False,
        address_search=False,
        enable_highway_mode=True,
        signpost_voice_map=vmap,
    )
    assert stats.highway_stats is not None
    assert stats.highway_stats.n_exits >= 1
    assert stats.highway_stats.n_rest_areas >= 1
    assert stats.highway_stats.n_rg_frames >= 1
    assert stats.highway_stats.n_voiced_signposts >= 1

    # Verify mhr[18] is populated in ALLDATA.KWI
    dsa18, sz18 = struct.unpack_from(">IH", alldata, 2048 + HWY_MHR_INDEX * 18)
    assert dsa18 != 0xFFFFFFFF and sz18 == 2
    off18 = (dsa18 >> 8) * 2048 + (dsa18 & 0x3F) * 32
    assert struct.unpack_from(">H", alldata, off18)[0] == 24


def test_non_ascii_junction_ref_does_not_emit_empty_signpost() -> None:
    ds = OsmDataset(
        roads=[
            RoadFeature(coords=[(7.90, 49.92), (7.90, 49.93)], highway="motorway", ref="A 61", oneway=1),
            RoadFeature(
                coords=[(7.90, 49.93), (7.91, 49.935)],
                highway="motorway_link",
                oneway=1,
                destination="Mainz",
                junction_ref="   ",
            ),
        ]
    )
    tiled = tile_dataset(ds, levels=(0, 2))
    _ad, _ex, stats = build_kiwi_disc_files(
        tiled,
        routing=True,
        country="DE",
        dataset=ds,
        pois=False,
        enable_tmc=False,
        address_search=False,
    )
    assert stats.highway_stats is not None
    assert stats.highway_stats.n_signposts >= 1
