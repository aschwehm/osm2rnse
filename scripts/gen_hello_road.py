#!/usr/bin/env python3
"""Generate a 100% synthetic, uncompressed KIWI 'Hello Road' DVD-ISO for RNS-E 193.

Creates a minimal plain ISO-9660 DVD (via xorriso --norock -iso-level 1, padded >450,000
sectors with PAD.BIN) containing ONLY ALLDATA.KWI + PAD.BIN, centered at Bad Kreuznach
(49.8414 N, 7.8672 E) across both Level 0 (200m) and Level 2 (400m) parcels with:
  - Synthetic MultiLink roads (red diamond + yellow cross) in BASIC[0]
  - Synthetic water & urban background polygons in BASIC[1]
  - Synthetic 'HELLO ROAD' & 'OSM2RNSE' labels (ISO-8859-1) in BASIC[2]
"""

from __future__ import annotations

import argparse
import math
import shutil
import struct
import subprocess
from pathlib import Path

SECTOR_SIZE = 2048
LOG_SIZE = 32
DEFAULT_LAT = 49.8414
DEFAULT_LON = 7.8672
MIN_DVD_SECTORS = 452_000  # > 450,000 required by atapi.rs is_dvd()


def align_up(value: int, align: int = SECTOR_SIZE) -> int:
    return ((value + align - 1) // align) * align


def encode_geonum(deg: float) -> bytes:
    """Encode degrees as 24-bit big-endian KIWI geonum (1/8 arcsecond, bit 23 sign)."""
    neg = deg < 0
    units = int(round(abs(deg) * 3600.0 * 8.0))
    if neg:
        units |= 1 << 23
    return units.to_bytes(3, "big")


def encode_pid(lat: float, lon: float) -> bytes:
    return encode_geonum(lat) + b"\x00" + encode_geonum(lon) + b"\x00"


def encode_dsa(byte_offset: int) -> int:
    assert byte_offset % LOG_SIZE == 0
    sec = byte_offset // SECTOR_SIZE
    ls = (byte_offset % SECTOR_SIZE) // LOG_SIZE
    return (sec << 8) | ls


def build_datavol() -> bytes:
    """Build Sector 0 (2048 B) datavol_t passing dvc_chksysmid/dvc_chkafmtver/lblread."""
    buf = bytearray(SECTOR_SIZE)
    # 0x000: spec_mid (12 B) + spec_ssi[52]
    buf[0x000:0x008] = encode_pid(52.435, 10.7775)
    buf[0x008:0x00c] = struct.pack(">BBH", 0x00, 0x00, 0x0722)
    spec_ssi = b"AFEU:2.45,AGEU:2.45\x00"
    buf[0x00c : 0x00c + len(spec_ssi)] = spec_ssi

    # 0x040: data_mid (12 B) + data_ssi[52]
    # 0x080: system_mid (12 B) + system_ssi[20]
    vendor_mid = encode_pid(34.9034375, 137.0714583) + struct.pack(">BBH", 0x07, 0x00, 0x0166)
    buf[0x040:0x04c] = vendor_mid
    buf[0x04c:0x055] = b"aisin-aw\x00"
    buf[0x080:0x08c] = vendor_mid
    buf[0x08c:0x095] = b"aisin-aw\x00"

    buf[0x0a0 : 0x0a0 + 27] = b"FORMAT VERSION KIWI01-22-00"
    buf[0x0e0 : 0x0e0 + 24] = b"DATA VERSION 26/12/24/01"
    buf[0x120 : 0x120 + 19] = b"OSM2RNSE HELLO ROAD"
    buf[0x1a8 : 0x1a8 + 10] = b"V 00.01.00"

    # Global EU frame bounding box (ll, ur)
    buf[0x1c8:0x1d0] = encode_pid(26.666667, -31.625)
    buf[0x1d0:0x1d8] = encode_pid(72.0, 34.375)
    struct.pack_into(">HHH", buf, 0x1d8, LOG_SIZE, SECTOR_SIZE, 0)
    return bytes(buf)


def build_metadata() -> bytes:
    """Build minimal mhr[29] metadata table (ISO-8859-1, DEU/GER) passing dvc_chkmetadata."""
    # Matches KIWI 1.22 Metadata Record: coord=0x02, charset=0x1c (ISO-8859-1),
    # UI languages (eng,ger,fre,spa,ita,dut,dan,por), country table (1 entry: deu).
    buf = bytearray()
    buf.extend(bytes.fromhex("021c0101168448008013000000000116"))
    n_countries = 1
    n_langs = 8
    buf.extend(struct.pack(">BBB", n_countries, 1, n_langs))
    buf.extend(b"enggerfrespaitadutdanpor")
    # Country entry #1: deu -> ISO-8859-1, language ger
    buf.extend(bytes.fromhex("0164657501000101ffffffffffffffff000001676572"))
    # Pad to sector boundary
    while len(buf) < SECTOR_SIZE:
        buf.append(0)
    return bytes(buf)


def chunk_deltas(dx: int, dy: int, step_max: int = 120) -> list[tuple[int, int]]:
    """Split a (dx, dy) vector into signed 8-bit delta steps."""
    steps = max(1, math.ceil(max(abs(dx), abs(dy)) / step_max))
    pts: list[tuple[int, int]] = []
    px, py = 0, 0
    for s in range(1, steps + 1):
        nx = round(dx * s / steps)
        ny = round(dy * s / steps)
        pts.append((nx - px, ny - py))
        px, py = nx, ny
    return pts


def build_multilink(
    vertices: list[tuple[int, int]],
    rtype: int,
    oneway: int = 0,
) -> bytes:
    """Build a minimal KIWI MultiLink record (22-byte header + Shape Data)."""
    assert len(vertices) >= 2
    deltas: list[tuple[int, int]] = []
    for (x0, y0), (x1, y1) in zip(vertices, vertices[1:]):
        deltas.extend(chunk_deltas(x1 - x0, y1 - y0))

    # Build Shape Data as nnodes=2 (start node with nip=len(deltas) intermediate pts, end node with nip=0)
    # OR nnodes=1 if supported. Using nnodes=2 matches reference minimum MultiLinks cleanly.
    shape = bytearray()
    sx0, sy0 = vertices[0]
    sx1, sy1 = vertices[-1]
    nattr0 = (oneway << 15) | (len(deltas) & 0x3FF)
    shape.extend(struct.pack(">HHH", nattr0, sx0 & 0x1FFF, sy0 & 0x1FFF))
    for dx, dy in deltas:
        shape.extend(struct.pack(">bb", dx, dy))
    # End node (nnodes >= 2)
    shape.extend(struct.pack(">HHH", 0, sx1 & 0x1FFF, sy1 & 0x1FFF))
    if len(shape) % 2:
        shape.append(0)

    hlen_bytes = 22
    total_bytes = hlen_bytes + len(shape)
    if total_bytes % 2:
        shape.append(0)
        total_bytes += 1

    hdr = ((total_bytes // 2) << 16) | (hlen_bytes // 2)
    nodehdr = 2  # nnodes=2
    shapehdr = len(shape) // 2
    addlhdr = 0
    althdr = 0
    passhdr = 0
    lattr = (rtype & 0xF) << 12
    ml_hdr = struct.pack(
        ">IHHHHHHIH",
        hdr,
        nodehdr,
        shapehdr,
        addlhdr,
        althdr,
        passhdr,
        lattr,
        0,  # composite/route link ID
        0,
    )
    assert len(ml_hdr) == hlen_bytes
    return ml_hdr + shape


def build_road_frame(dc_polylines: dict[int, list[bytes]], lvl_planning: int = 0x0800) -> bytes:
    """Build BASIC[0] Road Data Frame with 16 Display Classes & 7 empty Additional slots."""
    ndc = 16
    nad = 7
    hlen = 8 + ndc * 4 + nad * 4  # 100 bytes = 0x32 words
    assert hlen == 100

    dc_mgmt = bytearray()
    addl_mgmt = bytearray(b"\xff\xff\x00\x00" * nad)
    body = bytearray()

    for dc in range(ndc):
        mls = dc_polylines.get(dc)
        if not mls:
            dc_mgmt.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            dc_off = hlen + len(body)
            assert dc_off % 2 == 0
            dc_mgmt.extend(struct.pack(">HH", dc_off // 2, len(mls) & 0x0FFF))
            body.extend(struct.pack(">H", 0xF000))  # visible at all 4 active display scales
            for ml in mls:
                body.extend(ml)

    road_hdr = struct.pack(">HHBBH", hlen // 2, 0xFFFF, ndc, nad, lvl_planning)
    frame = road_hdr + dc_mgmt + addl_mgmt + body
    if len(frame) % 2:
        frame = frame + b"\x00"
    return bytes(frame)


def build_background(rects: list[tuple[int, int, int, int, int, int, int]]) -> bytes:
    """Build BASIC[1] Background Data Frame for axis-aligned rectangles.

    rects item: (slot_idx, code, ds_mask, x0, y0, w, h) with mconst=8 so up to 1016 units fits in int8.
    """
    n_slots = 32
    hlen = 2 + n_slots * 4  # 130 bytes = 0x41 words
    slots_by_idx: dict[int, list[bytes]] = {}
    for slot_idx, code, ds_mask, x0, y0, w, h in rects:
        dx = max(-127, min(127, round(w / 8)))
        dy = max(-127, min(127, round(h / 8)))
        deltas = [(dx, 0), (0, dy), (-dx, 0), (0, -dy)]
        rec_bytes = 12 + len(deltas) * 2  # 20 bytes = 10 words
        # hdr: bits 0..11 = size in words; flag: bits 11..15 = ds, bits 0..10 = ncoord
        # addl: bits 0..2 = 3 => mconst = 8
        gr = bytearray()
        gr.extend(
            struct.pack(
                ">HHHHHH",
                rec_bytes // 2,
                ((ds_mask & 0x1F) << 11) | (len(deltas) & 0x7FF),
                code,
                0x0003,  # mconst = 1 << 3 = 8
                x0 & 0x1FFF,
                y0 & 0x1FFF,
            )
        )
        for ddx, ddy in deltas:
            gr.extend(struct.pack(">bb", ddx, ddy))
        slots_by_idx.setdefault(slot_idx, []).append(bytes(gr))

    slot_table = bytearray()
    body = bytearray()
    for sidx in range(n_slots):
        recs = slots_by_idx.get(sidx)
        if not recs:
            slot_table.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            slot_off = hlen + len(body)
            # 1 Background Type Unit (sclass=2 polygon) -> count = len(recs)
            unit = bytearray()
            unit.extend(struct.pack(">H", 1))  # n_types = 1
            unit.extend(struct.pack(">HH", 0x0003, (2 << 14) | (len(recs) & 0x0FFF)))
            for gr in recs:
                unit.extend(gr)
            slot_table.extend(struct.pack(">HH", slot_off // 2, len(unit) // 2))
            body.extend(unit)

    return struct.pack(">H", hlen // 2) + bytes(slot_table) + bytes(body)


def build_name_st5(text: str, x: int, y: int, ds: int = 0x1E, attr2: int = 0x0216) -> bytes:
    """Linear-C road name record (list[3], ISO-8859-1)."""
    raw = text.encode("latin-1")
    padded = raw + (b"\x00" if len(raw) % 2 else b"")
    slen_words = len(padded) // 2
    rec_bytes = 16 + len(padded)
    na = rec_bytes // 2
    attr1 = ((ds & 0x1F) << 11) | (5 << 8) | 0x20
    ang = 0x165A  # horizontal (90 - 90 = 0 deg)
    return struct.pack(">HHHHHH", na, attr1, attr2, 0x0000, x & 0x1FFF, y & 0x1FFF) + struct.pack(">HH", ang, slen_words) + padded


def build_name_st6(text: str, x: int, y: int, ds: int = 0x1E, attr2: int = 0x0104) -> bytes:
    """Symbol+String place/label record (list[5], ISO-8859-1)."""
    raw = text.encode("latin-1")
    padded = raw + (b"\x00" if len(raw) % 2 else b"")
    slen_words = len(padded) // 2
    rec_bytes = 16 + len(padded)
    na = rec_bytes // 2
    attr1 = ((ds & 0x1F) << 11) | (6 << 8) | 0x20
    return struct.pack(">HHHHHH", na, attr1, attr2, 0x0000, x & 0x1FFF, y & 0x1FFF) + struct.pack(">HH", 0x8000, slen_words) + padded


def build_name_frame(lists: dict[int, list[bytes]]) -> bytes:
    """Build BASIC[2] Name Data Frame (16 lists)."""
    n_lists = 16
    hlen = 2 + n_lists * 4  # 66 bytes = 0x21 words
    tbl = bytearray()
    body = bytearray()
    for i in range(n_lists):
        recs = lists.get(i)
        if not recs:
            tbl.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            off = hlen + len(body)
            tbl.extend(struct.pack(">HH", off // 2, len(recs)))
            for r in recs:
                body.extend(r)
    return struct.pack(">H", hlen // 2) + bytes(tbl) + bytes(body)


def build_parcel(
    ll_lat: float,
    ll_lon: float,
    px: int,
    py: int,
    road_bytes: bytes,
    bkgd_bytes: bytes,
    name_bytes: bytes,
    is_l0: bool,
) -> bytes:
    """Assemble mapframe_t (124 B) + BASIC[0..2]."""
    hdr_size = 124
    llcode = ((py & 0xFF) << 8) | (px & 0xFF)
    dipid = 0xE000  # 1x1 non-integrated parcel
    pmcode = 0x03800600 if is_l0 else 0x03800300
    rlx, rly = (0x0036, 0x0038) if is_l0 else (0x00DA, 0x00E3)

    off0 = hdr_size
    off1 = off0 + len(road_bytes)
    off2 = off1 + len(bkgd_bytes)
    mfde = (
        struct.pack(">IH", off0 // 2, len(road_bytes) // 2)
        + struct.pack(">IH", off1 // 2, len(bkgd_bytes) // 2)
        + struct.pack(">IH", off2 // 2, len(name_bytes) // 2)
        + struct.pack(">IH", 0xFFFFFFFF, 0) * 3
    )
    neighbors = struct.pack(">IH", 0xFFFFFFFF, 0) * 8

    fixed = (
        struct.pack(">H", hdr_size // 2)
        + encode_pid(ll_lat, ll_lon)
        + struct.pack(
            ">HHIHHHHHIHH",
            llcode,
            dipid,
            pmcode,
            0x00FA,
            rlx,
            rly,
            0x0000,
            0x0000,
            0xFFFFFFFF,
            0x0000,
            1,
        )
        + struct.pack(">I", 0x08000027)
        + mfde
        + neighbors
    )
    assert len(fixed) == hdr_size, f"Expected 124 B, got {len(fixed)}"
    parcel = fixed + road_bytes + bkgd_bytes + name_bytes
    while len(parcel) % LOG_SIZE:
        parcel += b"\x00"
    return parcel


def build_synthetic_parcel_contents(cx: int, cy: int, ll_lat: float, ll_lon: float, px: int, py: int, is_l0: bool) -> bytes:
    """Create unmistakably synthetic diamond/cross roads + water/urban rects + HELLO ROAD/OSM2RNSE."""
    # Geometry centered on (cx, cy), clamped well within [64..4032]
    r_diam = 380 if is_l0 else 320
    r_cross = 500 if is_l0 else 340

    # Ensure everything fits comfortably inside 0..4095 even near L2 edge (3840, 396)
    def clamp(x: int, y: int) -> tuple[int, int]:
        return max(40, min(4055, x)), max(40, min(4055, y))

    # 1) Roads: Red closed diamond (DC[9], rtype=3) + Yellow cross (DC[8], rtype=4)
    d_n = clamp(cx, cy + r_diam)
    d_e = clamp(cx + r_diam, cy)
    d_s = clamp(cx, cy - r_diam)
    d_w = clamp(cx - r_diam, cy)
    ml_diamond = build_multilink([d_n, d_e, d_s, d_w, d_n], rtype=3)

    h_w = clamp(cx - r_cross, cy)
    h_e = clamp(cx + r_cross, cy)
    v_s = clamp(cx, cy - r_cross)
    v_n = clamp(cx, cy + r_cross)
    ml_horiz = build_multilink([h_w, h_e], rtype=4)
    ml_vert = build_multilink([v_s, v_n], rtype=4)

    # Thick motorway diagonal (DC[10] rtype=1)
    diag0 = clamp(cx - r_diam, cy - r_diam)
    diag1 = clamp(cx + r_diam, cy + r_diam)
    ml_diag = build_multilink([diag0, diag1], rtype=1)

    road = build_road_frame(
        {
            8: [ml_horiz, ml_vert],
            9: [ml_diamond],
            10: [ml_diag],
        }
    )

    # 2) Background: Urban district square (slot 0, code=0x0140) + Blue water rectangle (slot 1, code=0x0123)
    ux0, uy0 = clamp(cx - 300, cy - 160)
    wx0, wy0 = clamp(cx - 240, cy + 40)
    bkgd = build_background(
        [
            (0, 0x0140, 0x1E, ux0, uy0, 600, 560),
            (1, 0x0123, 0x1E, wx0, wy0, 480, 220),
        ]
    )

    # 3) Labels (spaced cleanly so none overlap at 400m or 200m):
    #    - Top bold label: 'OSM2RNSE'
    #    - Center-north street label: 'HELLO ROAD'
    #    - West/bottom secondary street label: 'TEST LAKE'
    off_top = 440 if is_l0 else 360
    off_mid = 160 if is_l0 else 150
    off_low = -160 if is_l0 else -150
    name = build_name_frame(
        {
            3: [
                build_name_st5("HELLO ROAD", *clamp(cx, cy + off_mid), ds=0x1E, attr2=0x0216),
                build_name_st5("HELLO ROAD", *clamp(cx, cy + off_mid), ds=0x10, attr2=0x0216),
            ],
            5: [
                build_name_st6("OSM2RNSE", *clamp(cx, cy + off_top), ds=0x1E, attr2=0x0104),
                build_name_st6("KIWI LAB", *clamp(cx, cy + off_low), ds=0x1E, attr2=0x0106),
            ],
        }
    )
    return build_parcel(ll_lat, ll_lon, px, py, road, bkgd, name, is_l0=is_l0)


def build_pdmdh_template(active_bmt_slots: list[tuple[int, int, int, int]]) -> bytearray:
    """Build full 7-level EU PDMDH (levels 12,10,8,6,4,2,0) with specified active BMT entries.

    active_bmt_slots: list of (bsmr_idx, num_blocks, target_blk_idx, parman_sector, parman_sz32)
    Wait: takes list of (bsmr_idx, num_blocks, [(blk_idx, parman_sec, parman_sz32), ...]).
    """
    hdr_sz = 30
    lmr_sz = 170
    bsmr_sz = 10
    nlmr = 7
    nbsmr = 532

    # Level specs: (lvl, hdr, nums, disp[5], dims(6x2B), nrsz, bsmr_count)
    levels = [
        (12, 0x3002, 0x3300, (0x17D7840, 0x1C9C380, 0x2710000, 0x2FAF080, 0x3938700), (0, 0, 0, 0, 0, 0, 1, 1, 3, 3, 7, 7), 0, 1),
        (10, 0x2822, 0x3300, (0x7A1200, 0x9C4000, 0xB71B00, 0xE4E1C0, 0x1388000), (0, 0, 0, 0, 3, 3, 1, 1, 3, 3, 7, 7), 0, 1),
        (8, 0x2022, 0x3300, (0x271000, 0x2DC6C0, 0x3D0900, 0x4E2000, 0x5B8D80), (0, 0, 0, 0, 15, 15, 1, 1, 3, 3, 7, 7), 4, 1),
        (6, 0x1822, 0x3300, (0xC3500, 0xF4240, 0x1E8480, 0xFFFFFFFF, 0xFFFFFFFF), (0, 0, 0, 0, 63, 63, 1, 1, 3, 3, 7, 7), 4, 1),
        (4, 0x1022, 0x3300, (0x3D090, 0x4E200, 0x6DDD0, 0x9C400, 0xFFFFFFFF), (3, 3, 0, 0, 63, 63, 1, 1, 3, 3, 7, 7), 4, 16),
        (2, 0x0822, 0x3300, (0x9C40, 0x124F8, 0x1D4C0, 0x27100, 0xFFFFFFFF), (15, 15, 0, 0, 63, 63, 1, 1, 3, 3, 7, 7), 4, 256),
        (0, 0x0020, 0x3320, (0x1388, 0x1D4C, 0x2710, 0x7530, 0xFFFFFFFF), (15, 15, 3, 3, 63, 63, 1, 1, 3, 3, 7, 7), 4, 256),
    ]

    lmr_bytes = bytearray()
    bsmr_cur_off = hdr_sz + nlmr * lmr_sz  # 1220 = 0x4c4
    # Full LMR +40..+169 draw-order tables:
    #   +0x28: bitmask 0x3fef (2 B)
    #   +0x2a: 16 road DC priority order [15..0] (32 B)
    #   +0x4a: 32 background slot priority order (64 B)
    #   +0x8a: 16 name list priority order (32 B)
    dc_tail = struct.pack(
        ">H16H32H16H",
        0x3FEF,
        15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0,
        31, 30, 29, 28, 8, 26, 25, 24, 23, 22, 21, 20, 19, 18, 17, 16,
        15, 14, 13, 12, 11, 10, 9, 27, 7, 6, 5, 4, 3, 2, 1, 0,
        8, 7, 6, 2, 5, 15, 14, 13, 12, 11, 10, 4, 3, 9, 1, 0,
    )

    bsmr_level_headers: list[int] = []
    for lvl, hdr, nums, disp, dims, nrsz, count in levels:
        lmr = bytearray(lmr_sz)
        struct.pack_into(">HH5I12BHH", lmr, 0, hdr, nums, *disp, *dims, bsmr_cur_off // 2, nrsz)
        lmr[40 : 40 + len(dc_tail)] = dc_tail
        lmr_bytes.extend(lmr)
        bsmr_cur_off += count * bsmr_sz
        for local_idx in range(count):
            bsmr_level_headers.append(((lvl & 0x3F) << 10) | (local_idx & 0x3FF))

    assert len(bsmr_level_headers) == nbsmr

    bsmr_bytes = bytearray()
    bmt_bytes = bytearray()
    bmt_base = hdr_sz + nlmr * lmr_sz + nbsmr * bsmr_sz

    active_map = {bsmr_idx: (num_blks, blk_entries) for bsmr_idx, num_blks, blk_entries in active_bmt_slots}
    for idx in range(nbsmr):
        bhdr = bsmr_level_headers[idx]
        if idx in active_map:
            num_blks, blk_entries = active_map[idx]
            rel_off = bmt_base + len(bmt_bytes)
            bsz = num_blks * 6
            bsmr_bytes.extend(struct.pack(">HII", bhdr, rel_off // 2, bsz // 2))
            for b_idx in range(num_blks):
                if b_idx in blk_entries:
                    pm_sec, pm_sz32 = blk_entries[b_idx]
                    bmt_bytes.extend(struct.pack(">IH", pm_sec << 8, pm_sz32))
                else:
                    bmt_bytes.extend(struct.pack(">IH", 0xFFFFFFFF, 0))
        else:
            bsmr_bytes.extend(struct.pack(">HII", bhdr, 0xFFFFFFFF, 0))

    total_sz = bmt_base + len(bmt_bytes)
    pdmdh_hdr = (
        struct.pack(">HHHH", total_sz // 2, 0, 0, 0)
        + encode_geonum(85.33333333333333)
        + encode_geonum(0.0)
        + encode_geonum(-31.625)
        + encode_geonum(96.375)
        + struct.pack(">HHHHH", lmr_sz // 2, bsmr_sz // 2, 3, nlmr, nbsmr)
    )
    assert len(pdmdh_hdr) == hdr_sz
    out = bytearray(pdmdh_hdr + lmr_bytes + bsmr_bytes + bmt_bytes)
    while len(out) % SECTOR_SIZE:
        out.append(0)
    return out


def make_parman(parcel_entries: dict[int, tuple[int, int]]) -> tuple[bytes, int]:
    """Build 1x4096 parman_t table padded to 2048 B sector boundary."""
    raw_sz = 4 + 4096 * 6
    buf = bytearray(align_up(raw_sz, SECTOR_SIZE))
    struct.pack_into(">HH", buf, 0, 0x0000, 0xFFFF)
    for j in range(4096):
        dsa, sz32 = parcel_entries.get(j, (0xFFFFFFFF, 0))
        struct.pack_into(">IH", buf, 4 + j * 6, dsa, sz32)
    return bytes(buf), (raw_sz + LOG_SIZE - 1) // LOG_SIZE


def locate_grid(lat: float, lon: float, is_l0: bool) -> tuple[int, int, int, int, int, float, float, int, int]:
    """Return (bsmr_idx, blk_idx, par_idx, px, py, ll_lat, ll_lon, cx, cy) for GPS."""
    l_lat, u_lat = 0.0, 85.33333333333333
    l_lon, r_lon = -31.625, 96.375
    nbs_x, nbs_y = 16, 16
    nb_x, nb_y = (4, 4) if is_l0 else (1, 1)
    np_x, np_y = 64, 64
    base_bsmr = 276 if is_l0 else 20

    dlon = (r_lon - l_lon) / (nbs_x * nb_x * np_x)
    dlat = (u_lat - l_lat) / (nbs_y * nb_y * np_y)
    gx = int((lon - l_lon) / dlon)
    gy = int((lat - l_lat) / dlat)

    bset_x, rem_x = divmod(gx, nb_x * np_x)
    bset_y, rem_y = divmod(gy, nb_y * np_y)
    blk_x, px = divmod(rem_x, np_x)
    blk_y, py = divmod(rem_y, np_y)

    bset = bset_y * nbs_x + bset_x
    blk = blk_y * nb_x + blk_x
    par = py * np_x + px
    ll_lon = l_lon + gx * dlon
    ll_lat = l_lat + gy * dlat
    cx = int(round(((lon - ll_lon) / dlon) * 4096))
    cy = int(round(((lat - ll_lat) / dlat) * 4096))
    return base_bsmr + bset, blk, par, px, py, ll_lat, ll_lon, cx, cy


def build_alldata(lat: float, lon: float) -> bytes:
    """Assemble complete synthetic uncompressed ALLDATA.KWI."""
    bsmr0, blk0, par0, px0, py0, ll_lat0, ll_lon0, cx0, cy0 = locate_grid(lat, lon, is_l0=True)
    bsmr2, blk2, par2, px2, py2, ll_lat2, ll_lon2, cx2, cy2 = locate_grid(lat, lon, is_l0=False)
    print(f"L0: bsmr={bsmr0} blk={blk0} par={par0} ({px0},{py0}) ll=({ll_lat0:.6f},{ll_lon0:.6f}) target=({cx0},{cy0})")
    print(f"L2: bsmr={bsmr2} blk={blk2} par={par2} ({px2},{py2}) ll=({ll_lat2:.6f},{ll_lon2:.6f}) target=({cx2},{cy2})")

    l0_parcel = build_synthetic_parcel_contents(cx0, cy0, ll_lat0, ll_lon0, px0, py0, is_l0=True)
    l2_parcel = build_synthetic_parcel_contents(cx2, cy2, ll_lat2, ll_lon2, px2, py2, is_l0=False)

    # First pass to compute exact PDMDH size so sectors line up cleanly
    dummy_pdmdh = build_pdmdh_template([(bsmr2, 1, {blk2: (0, 0)}), (bsmr0, 16, {blk0: (0, 0)})])
    pdmdh_sec_start = 3
    pdmdh_secs = len(dummy_pdmdh) // SECTOR_SIZE

    cur_sec = pdmdh_sec_start + pdmdh_secs
    l0_sec = cur_sec
    l0_padded = align_up(len(l0_parcel), SECTOR_SIZE)
    cur_sec += l0_padded // SECTOR_SIZE

    l2_sec = cur_sec
    l2_padded = align_up(len(l2_parcel), SECTOR_SIZE)
    cur_sec += l2_padded // SECTOR_SIZE

    pm0_bytes, pm0_sz32 = make_parman({par0: (l0_sec << 8, len(l0_parcel) // LOG_SIZE)})
    pm0_sec = cur_sec
    cur_sec += len(pm0_bytes) // SECTOR_SIZE

    pm2_bytes, pm2_sz32 = make_parman({par2: (l2_sec << 8, len(l2_parcel) // LOG_SIZE)})
    pm2_sec = cur_sec
    cur_sec += len(pm2_bytes) // SECTOR_SIZE

    pdmdh_bytes = build_pdmdh_template(
        [
            (bsmr2, 1, {blk2: (pm2_sec, pm2_sz32)}),
            (bsmr0, 16, {blk0: (pm0_sec, pm0_sz32)}),
        ]
    )
    assert len(pdmdh_bytes) == pdmdh_secs * SECTOR_SIZE

    meta_bytes = build_metadata()
    mhr = bytearray(SECTOR_SIZE)
    for i in range(34):
        struct.pack_into(">IH12s", mhr, i * 18, 0xFFFFFFFF, 0, b"\x00" * 12)
    struct.pack_into(">IH12s", mhr, 0 * 18, pdmdh_sec_start << 8, (len(pdmdh_bytes) // LOG_SIZE), b"\x00" * 12)
    struct.pack_into(">IH12s", mhr, 29 * 18, 2 << 8, 34, b"\x00" * 12)  # 1088 B @ sector 2

    out = bytearray()
    out.extend(build_datavol())               # sector 0
    out.extend(mhr)                           # sector 1
    out.extend(meta_bytes)                    # sector 2
    out.extend(pdmdh_bytes)                   # sectors 3..3+pdmdh_secs-1
    out.extend(l0_parcel.ljust(l0_padded, b"\x00"))
    out.extend(l2_parcel.ljust(l2_padded, b"\x00"))
    out.extend(pm0_bytes)
    out.extend(pm2_bytes)
    assert len(out) == cur_sec * SECTOR_SIZE
    return bytes(out)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate synthetic Hello Road DVD ISO for RNS-E 193")
    parser.add_argument("--lat", type=float, default=DEFAULT_LAT)
    parser.add_argument("--lon", type=float, default=DEFAULT_LON)
    parser.add_argument("--out-iso", default="osm2rnse-project/out/hello_road.iso")
    parser.add_argument("--work-dir", default="osm2rnse-project/out/hello_road_src")
    args = parser.parse_args()

    work = Path(args.work_dir)
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True, exist_ok=True)

    alldata = build_alldata(args.lat, args.lon)
    (work / "ALLDATA.KWI").write_bytes(alldata)
    with open(work / "PAD.BIN", "wb") as f:
        f.truncate(MIN_DVD_SECTORS * SECTOR_SIZE)

    out_iso = Path(args.out_iso)
    out_iso.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "xorriso",
        "-as",
        "mkisofs",
        "--norock",
        "-iso-level",
        "1",
        "-V",
        "86271_V574D1",
        "-o",
        str(out_iso),
        str(work),
    ]
    subprocess.run(cmd, check=True)
    print(f"Generated {out_iso} (ALLDATA.KWI={len(alldata)} B)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
