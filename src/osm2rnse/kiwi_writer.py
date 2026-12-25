"""Uncompressed KIWI ALLDATA.KWI binary writer."""

from __future__ import annotations

import math
import struct
from collections import Counter
from dataclasses import dataclass, replace

from osm2rnse.kiwi_geo import (
    ALL_LEVEL_SPECS,
    LEVEL_BY_ID,
    ClippedBgLine,
    ClippedPlace,
    ClippedPolygon,
    ClippedRoad,
    ClippedRoadLabel,
    ClippedShield,
    ParcelData,
    clip_polyline,
    douglas_peucker,
    quantize_polyline,
)
from osm2rnse.region_writer import (
    Level,
    RegionBuildStats,
    RegionPartition,
    RoutableLink,
    assign_upper_classes,
    build_hierarchy,
    build_region_kwi,
    order_links,
    partition_l0_parcels,
)
from osm2rnse.countries import COUNTRIES, country_at, map_countries
from osm2rnse.index_writer import (
    AddressIndexStats,
    build_address_index_files,
    build_indexdat_kwi,
    build_zonesel_idx,
)
from osm2rnse.osm_reader import OsmDataset
from osm2rnse.poi_writer import PoiIndexStats, build_poi_index_files, build_poi_indexdat_kwi
from osm2rnse.verpara_writer import build_pct2mng_kwi, build_verpara_kwi, shield_code

SECTOR_SIZE = 2048
LOG_SIZE = 32
MAX_PARCEL_BYTES = 115_000  # Safe margin below 124 KB ref parcels & 16-bit frame word limit (131,070 B)
MAX_MULTILINK_DELTAS = 900  # Safe margin below 10-bit nip limit (1023)
MAX_MINGR_COORDS = 1800  # Safe margin below 11-bit ncoord limit (2047)

# Verified EU DVD2 LMR draw-order priority tables (+0x28..+0xa9)
_LMR_DRAW_ORDER_TAIL = struct.pack(
    ">H16H32H16H",
    0x3FEF,
    15, 14, 13, 12, 11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1, 0,
    31, 30, 29, 28, 8, 26, 25, 24, 23, 22, 21, 20, 19, 18, 17, 16,
    15, 14, 13, 12, 11, 10, 9, 27, 7, 6, 5, 4, 3, 2, 1, 0,
    8, 7, 6, 2, 5, 15, 14, 13, 12, 11, 10, 4, 3, 9, 1, 0,
)

_LATIN1_TRANS = str.maketrans(
    {
        "–": "-",
        "—": "-",
        "’": "'",
        "‘": "'",
        "„": '"',
        "“": '"',
        "”": '"',
        "…": "...",
        "č": "c", "Č": "C",
        "ć": "c", "Ć": "C",
        "š": "s", "Š": "S",
        "ś": "s", "Ś": "S",
        "ž": "z", "Ž": "Z",
        "ź": "z", "Ź": "Z",
        "ż": "z", "Ż": "Z",
        "ł": "l", "Ł": "L",
        "ń": "n", "Ń": "N",
        "ň": "n", "Ň": "N",
        "ą": "a", "Ą": "A",
        "ę": "e", "Ę": "E",
        "ě": "e", "Ě": "E",
        "ř": "r", "Ř": "R",
        "ů": "u", "Ů": "U",
        "ď": "d", "Ď": "D",
        "ť": "t", "Ť": "T",
    }
)


@dataclass
class BuildStats:
    total_parcels: int = 0
    parcels_by_level: dict[int, int] | None = None
    trimmed_parcels: int = 0
    max_parcel_bytes: int = 0
    alldata_bytes: int = 0
    routable_links: int = 0
    region_stats: RegionBuildStats | None = None
    address_stats: AddressIndexStats | None = None
    poi_stats: PoiIndexStats | None = None


def detect_country_code(lon: float, lat: float, country: str = "auto") -> int:
    """Return the firmware country code for a WGS84 position, or of a fixed country."""
    return COUNTRIES[map_countries(None, (lon, lat, lon, lat), country)[0]].code


def _parcel_country_code(pdata: ParcelData, countries: tuple[str, ...]) -> int:
    """Return the code of the country most roads of a parcel are in, out of the countries of the disc."""
    if len(countries) == 1:
        return COUNTRIES[countries[0]].code
    spec = LEVEL_BY_ID[pdata.level]
    count = Counter(
        country_at(pdata.ll_lon + x / 4096 * spec.dlon, pdata.ll_lat + y / 4096 * spec.dlat)
        for x, y in (r.points[0] for r in pdata.roads)
    )
    return COUNTRIES[max(countries, key=lambda iso: count[iso])].code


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
    if byte_offset % LOG_SIZE != 0:
        raise ValueError(f"Offset {byte_offset} is not {LOG_SIZE}-byte aligned")
    sec = byte_offset // SECTOR_SIZE
    ls = (byte_offset % SECTOR_SIZE) // LOG_SIZE
    return (sec << 8) | ls


def encode_latin1(text: str, max_len: int = 48) -> bytes:
    cleaned = text.strip().translate(_LATIN1_TRANS)
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned.encode("latin-1", "replace")


def chunk_deltas(dx: int, dy: int, step_max: int = 120) -> list[tuple[int, int]]:
    """Split a (dx, dy) vector into signed 8-bit delta steps summing exactly to (dx, dy)."""
    steps = max(1, math.ceil(max(abs(dx), abs(dy)) / step_max))
    pts: list[tuple[int, int]] = []
    px, py = 0, 0
    for s in range(1, steps + 1):
        nx = round(dx * s / steps)
        ny = round(dy * s / steps)
        pts.append((nx - px, ny - py))
        px, py = nx, ny
    return pts


def build_datavol(
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
) -> bytes:
    """Build Sector 0 (2048 B) datavol_t passing dvc_chksysmid/dvc_chkafmtver/lblread."""
    buf = bytearray(SECTOR_SIZE)
    buf[0x000:0x008] = encode_pid(52.435, 10.7775)
    buf[0x008:0x00C] = struct.pack(">BBH", 0x00, 0x00, 0x0722)
    spec_ssi = b"AFEU:2.45,AGEU:2.45\x00"
    buf[0x00C : 0x00C + len(spec_ssi)] = spec_ssi

    vendor_mid = encode_pid(34.9034375, 137.0714583) + struct.pack(">BBH", 0x07, 0x00, 0x0166)
    buf[0x040:0x04C] = vendor_mid
    buf[0x04C:0x055] = b"aisin-aw\x00"
    buf[0x080:0x08C] = vendor_mid
    buf[0x08C:0x095] = b"aisin-aw\x00"

    buf[0x0A0 : 0x0A0 + 27] = b"FORMAT VERSION KIWI01-22-00"
    buf[0x0E0 : 0x0E0 + 24] = b"DATA VERSION 26/12/24/01"
    raw_title = encode_latin1(title, max_len=120) or b"OSM2RNSE"
    buf[0x120 : 0x120 + len(raw_title)] = raw_title
    buf[0x1A8 : 0x1A8 + 10] = b"V 00.01.00"

    if bbox:
        ll_lat = max(-85.0, min(85.0, bbox[1]))
        ll_lon = max(-180.0, min(180.0, bbox[0]))
        ur_lat = max(-85.0, min(85.0, bbox[3]))
        ur_lon = max(-180.0, min(180.0, bbox[2]))
    else:
        ll_lat, ll_lon, ur_lat, ur_lon = 26.666667, -31.625, 72.0, 34.375

    buf[0x1C8:0x1D0] = encode_pid(ll_lat, ll_lon)
    buf[0x1D0:0x1D8] = encode_pid(ur_lat, ur_lon)
    struct.pack_into(">HHH", buf, 0x1D8, LOG_SIZE, SECTOR_SIZE, 0)
    return bytes(buf)


def build_metadata() -> bytes:
    """Build mhr[29] metadata table (ISO-8859-1, DEU/GER) passing dvc_chkmetadata."""
    buf = bytearray()
    buf.extend(bytes.fromhex("021c0101168448008013000000000116"))
    buf.extend(struct.pack(">BBB", 1, 1, 8))
    buf.extend(b"enggerfrespaitadutdanpor")
    buf.extend(bytes.fromhex("0164657501000101ffffffffffffffff000001676572"))
    while len(buf) < SECTOR_SIZE:
        buf.append(0)
    return bytes(buf)


def _partition_multilink_chunks(
    vertices: list[tuple[int, int]],
) -> list[tuple[list[tuple[int, int]], list[tuple[int, int]]]]:
    """Split polyline into chunks staying under MAX_MULTILINK_DELTAS per chunk."""
    chunks: list[tuple[list[tuple[int, int]], list[tuple[int, int]]]] = []
    cur_pts = [vertices[0]]
    cur_deltas: list[tuple[int, int]] = []
    prev_pt = vertices[0]

    for nxt in vertices[1:]:
        seg_deltas = chunk_deltas(nxt[0] - prev_pt[0], nxt[1] - prev_pt[1])
        if cur_deltas and len(cur_deltas) + len(seg_deltas) > MAX_MULTILINK_DELTAS:
            chunks.append((cur_pts, cur_deltas))
            cur_pts = [prev_pt, nxt]
            cur_deltas = list(seg_deltas)
        else:
            cur_pts.append(nxt)
            cur_deltas.extend(seg_deltas)
        prev_pt = nxt

    if cur_deltas:
        chunks.append((cur_pts, cur_deltas))
    return chunks


def _encode_multilink_shape(
    start_pt: tuple[int, int],
    end_pt: tuple[int, int],
    deltas: list[tuple[int, int]],
    oneway: int,
) -> bytearray:
    if len(deltas) > 1023:
        deltas = deltas[:1023]
    flags_hi = {1: 0x2000, -1: 0x4000}.get(oneway, 0)  # both nodes carry the direction
    shape = bytearray()
    nattr0 = flags_hi | (len(deltas) & 0x3FF)
    shape.extend(struct.pack(">HHH", nattr0, start_pt[0] & 0x1FFF, start_pt[1] & 0x1FFF))
    for dx, dy in deltas:
        shape.extend(struct.pack(">bb", dx, dy))
    shape.extend(struct.pack(">HHH", flags_hi, end_pt[0] & 0x1FFF, end_pt[1] & 0x1FFF))
    if len(shape) % 2:
        shape.append(0)
    return shape


def build_multilink(
    vertices: list[tuple[int, int]],
    rtype: int,
    oneway: int = 0,
    tunnel: bool = False,
    bridge: bool = False,
    link_id: int = 0,
    span: int = 0,
    nodes: tuple[tuple[int, int], ...] = (),
    link_type: int = 1,
) -> list[bytes]:
    """Encode a polyline as one or more non-routable 22-byte KIWI MultiLink records.

    link_id and span name the routing links the road stands for; the firmware highlights the parts
    between two nodes that are on the route.
    """
    if len(vertices) < 2:
        return []

    out: list[bytes] = []
    # 0x40 = stands for a single link. With it on a longer span the firmware overruns its buffers and crashes.
    lattr = ((rtype & 0xF) << 12) | ((0x0880 if span else 0x08C0) if link_id else 0)
    if nodes:
        marks = (0, *(n for n, _ in nodes), len(vertices) - 1)
        shape = bytearray()
        starts = []
        for a, b in zip(marks, marks[1:]):
            deltas = [d for p, q in zip(vertices[a:b], vertices[a + 1 : b + 1]) for d in chunk_deltas(q[0] - p[0], q[1] - p[1])]
            starts.append(max(len(shape) - 6, 0))
            shape[-6:] = _encode_multilink_shape(vertices[a], vertices[b], deltas, oneway)
        shapes = [([*starts, len(shape) - 6], shape)]
    else:
        plain = [_encode_multilink_shape(p[0], p[-1], deltas, oneway) for p, deltas in _partition_multilink_chunks(vertices)]
        shapes = [([0, len(shape) - 6], shape) for shape in plain]
    for starts, shape in shapes:
        hlen_bytes = 22
        conn = bytearray()
        addl: list[int] = []
        if link_id:
            # Announced by the low bits of lattr; without these the firmware reads on into the next record and crashes.
            # Offsets are in words from the start of the record, build_road_frame_with_links makes them absolute.
            addl_w = (hlen_bytes + len(shape)) // 2 + 4 * len(starts)
            for i, start in enumerate(starts):
                first, last = i == 0, i == len(starts) - 1
                key, info = (0x41FFFFFF, 0x4020) if first else (0x81FFFFFF, 0x0020) if last else (0x01FFFFFF, 0x8020)
                conn += struct.pack(">IHH", key, info | link_type, addl_w + len(addl))
                addl.append((hlen_bytes + start) // 2)
                if not last:
                    addl.append(0x0240 if first else nodes[i - 1][1])
        extra = bytes(conn) + struct.pack(f">{len(addl)}H", *addl)
        total_bytes = hlen_bytes + len(shape) + len(extra)
        hdr = ((total_bytes // 2) << 16) | (hlen_bytes // 2)
        ml_hdr = struct.pack(">IHHHHHHIH", hdr, len(starts), len(shape) // 2, len(addl), 0, 0, lattr, link_id, span)
        out.append(bytes(ml_hdr + shape + extra))
    return out


def build_routable_multilink(
    vertices: list[tuple[int, int]],
    rtype: int,
    oneway: int = 0,
    start_link_id: int = 0x00010001,
    link_type: int = 1,
) -> tuple[list[tuple[int, list[tuple[int, int]], bytearray]], int]:
    """Encode a polyline as one or more 28-byte routable KIWI MultiLink records."""
    if len(vertices) < 2:
        return [], start_link_id

    lattr = ((rtype & 0xF) << 12) | (0x08D0 if rtype <= 4 else 0x08C0)
    # Low 25 bits: link ID of the next road section, all ones = none (any other value makes "Kreuzung" loop forever)
    conn_info = struct.pack(">IHHIHH", 0x41FFFFFF, 0x4020 | link_type, 0, 0x81FFFFFF, 0x0020 | link_type, 0)
    addl = struct.pack(">HHH", 0, 0x0240, 0)
    trailer = bytes.fromhex("0c408000000500010001000001000000")

    out: list[tuple[int, list[tuple[int, int]], bytearray]] = []
    next_lid = start_link_id
    for chunk_pts, deltas in _partition_multilink_chunks(vertices):
        shape = _encode_multilink_shape(chunk_pts[0], chunk_pts[-1], deltas, oneway)
        lid = next_lid
        next_lid += 1
        hlen_bytes = 28
        ad_bytes = 6
        conn_bytes = 16
        trailer_bytes = 16
        total_bytes = hlen_bytes + len(shape) + conn_bytes + ad_bytes + trailer_bytes
        hdr = (((total_bytes // 2) & 0x0FFF) << 16) | 0x0900 | (hlen_bytes // 2)
        ml_hdr = struct.pack(
            ">IHHHHHHIHHHH",
            hdr,
            2,
            len(shape) // 2,
            ad_bytes // 2,
            0,
            0,
            lattr,
            lid,
            0,
            1,
            2,
            5,
        )
        out.append((lid, chunk_pts, bytearray(ml_hdr + shape + conn_info + addl + trailer)))
    return out, next_lid


def build_road_frame_with_links(
    roads: list[ClippedRoad],
    lvl_planning: int = 0x0800,
    routable: bool = False,
    start_link_id: int = 0x00010001,
    gx: int = 0,
    gy: int = 0,
) -> tuple[bytes, list[RoutableLink], int]:
    """Build BASIC[0] Road Data Frame, optionally with routable MultiLinks and ADDL[6]."""
    ndc = 16
    nad = 7
    hlen = 8 + ndc * 4 + nad * 4  # 100 bytes = 0x32 words

    dc_polylines: dict[int, list[bytearray]] = {}
    parcel_lids: list[int] = []
    routable_links: list[RoutableLink] = []
    next_lid = start_link_id
    gx_off = gx * 4096
    gy_off = gy * 4096

    for r in roads:
        if routable:
            rmls, free_lid = build_routable_multilink(
                r.points,
                rtype=r.rtype,
                oneway=r.oneway,
                start_link_id=next_lid if r.link_id is None else r.link_id,
                link_type=r.link_type,
            )
            if r.link_id is None:
                next_lid = free_lid
            if rmls:
                bucket = dc_polylines.setdefault(r.dc, [])
                for lid, pts, ml in rmls:
                    if len(bucket) < 4095:
                        bucket.append(ml)
                        parcel_lids.append(lid)
                        gpts = [(gx_off + px, gy_off + py) for px, py in pts]
                        if gpts[0] != gpts[-1]:
                            routable_links.append(
                                RoutableLink(
                                    link_id=lid,
                                    points=gpts,
                                    rtype=r.rtype,
                                    oneway=r.oneway,
                                    name=r.name,
                                    link_type=r.link_type,
                                    speed=r.speed,
                                    route_class=r.route_class,
                                )
                            )
        else:
            mls = build_multilink(
                r.points,
                rtype=r.rtype,
                oneway=r.oneway,
                tunnel=r.tunnel,
                bridge=r.bridge,
                link_id=r.link_id or 0,
                span=r.span,
                nodes=r.nodes,
                link_type=r.link_type,
            )
            if mls:
                bucket = dc_polylines.setdefault(r.dc, [])
                for ml in mls:
                    if len(bucket) < 4095:
                        bucket.append(bytearray(ml))

    dc_mgmt = bytearray()
    addl_mgmt = bytearray(b"\xff\xff\x00\x00" * nad)
    body = bytearray()

    for dc in range(ndc):
        mls = dc_polylines.get(dc)
        if not mls:
            dc_mgmt.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            dc_off = hlen + len(body)
            if dc_off // 2 > 0xFFFF:
                return b"\x00" * (MAX_PARCEL_BYTES * 3), [], start_link_id
            dc_mgmt.extend(struct.pack(">HH", (dc_off // 2) & 0xFFFF, len(mls) & 0x0FFF))
            body.extend(struct.pack(">H", 0xF000))
            for ml in mls:
                if routable:
                    ml_off = hlen + len(body)
                    ml_w = ml_off // 2
                    sh_sz = struct.unpack_from(">H", ml, 6)[0] * 2
                    sh0_w = ml_w + 14
                    sh1_w = ml_w + 14 + (sh_sz - 6) // 2
                    conn_off = 28 + sh_sz
                    ad_off = conn_off + 16
                    addl0_w = ml_w + ad_off // 2
                    addl1_w = addl0_w + 2
                    struct.pack_into(">H", ml, conn_off + 6, addl0_w & 0xFFFF)
                    struct.pack_into(">H", ml, conn_off + 14, addl1_w & 0xFFFF)
                    struct.pack_into(">H", ml, ad_off, sh0_w & 0xFFFF)
                    struct.pack_into(">H", ml, ad_off + 4, sh1_w & 0xFFFF)
                else:
                    n_nodes, shape_w, addl_w = struct.unpack_from(">HHH", ml, 4)
                    ml_w = (hlen + len(body)) // 2
                    for i in range(n_nodes if addl_w else 0):
                        conn_off = 22 + 2 * shape_w + 8 * i + 6
                        ref = struct.unpack_from(">H", ml, conn_off)[0]
                        for off in (conn_off, 2 * ref):
                            struct.pack_into(">H", ml, off, (struct.unpack_from(">H", ml, off)[0] + ml_w) & 0xFFFF)
                body.extend(ml)

    if routable and parcel_lids and lvl_planning == 0x0800:
        parcel_lids.sort()
        ranges: list[tuple[int, int]] = []
        s_lid = parcel_lids[0]
        prev = s_lid
        for lid in parcel_lids[1:]:
            if lid == prev + 1:
                prev = lid
            else:
                ranges.append((s_lid, prev - s_lid))
                s_lid = prev = lid
        ranges.append((s_lid, prev - s_lid))

        n_ent = len(ranges)
        tbl_words = n_ent * 3
        a6_off = hlen + len(body)
        if a6_off // 2 <= 0xFFFF:
            a6 = bytearray()
            a6.extend(struct.pack(">IIII", 0, 0, 0, 0xAF542305))
            a6.extend(struct.pack(">HHHHHHHHHH", 6, 6, 1, 4, 10, tbl_words, 0x0401, 0, n_ent, 3))
            for base_lid, span in ranges:
                a6.extend(struct.pack(">IH", base_lid, span & 0xFFFF))
            body.extend(a6)
            struct.pack_into(">HH", addl_mgmt, 6 * 4, a6_off // 2, len(a6) // 2)

    road_hdr = struct.pack(">HHBBH", hlen // 2, 0xFFFF, ndc, nad, lvl_planning)
    frame = road_hdr + dc_mgmt + addl_mgmt + body
    if len(frame) % 2:
        frame.append(0)
    return bytes(frame), routable_links, next_lid


def build_road_frame(roads: list[ClippedRoad], lvl_planning: int = 0x0800) -> bytes:
    """Build BASIC[0] Road Data Frame with 16 Display Classes & 7 empty Additional slots."""
    frame, _, _ = build_road_frame_with_links(roads, lvl_planning=lvl_planning, routable=False)
    return frame


def _encode_mingr_geometry(
    points: list[tuple[int, int]],
    code: int,
    ds_mask: int,
    closed: bool,
) -> bytes | None:
    """Encode a polygon or polyline as a mingr_t record, adapting mconst so ncoord <= 1800."""
    for exp in (0, 1, 2, 3, 4):
        mconst = 1 << exp
        qpts = [((x // mconst) * mconst, (y // mconst) * mconst) for x, y in points]
        if closed and qpts[0] != qpts[-1]:
            qpts.append(qpts[0])
        deltas: list[tuple[int, int]] = []
        for (x0, y0), (x1, y1) in zip(qpts, qpts[1:]):
            ddx = (x1 - x0) // mconst
            ddy = (y1 - y0) // mconst
            if ddx == 0 and ddy == 0:
                continue
            deltas.extend(chunk_deltas(ddx, ddy, step_max=120))
        if not deltas:
            continue
        if len(deltas) <= MAX_MINGR_COORDS:
            sx, sy = qpts[0]
            rec_bytes = 12 + len(deltas) * 2
            hdr = (rec_bytes // 2) & 0x0FFF
            flag = ((ds_mask & 0x1F) << 11) | (len(deltas) & 0x7FF)
            gr = bytearray(struct.pack(">HHHHHH", hdr, flag, code, exp & 0x7, sx & 0x1FFF, sy & 0x1FFF))
            for dx, dy in deltas:
                gr.extend(struct.pack(">bb", dx, dy))
            return bytes(gr)
    return None


def _build_country_polygon_rec(country_code: int) -> bytes:
    """Build 22-byte mingr_t record for country polygon 0x0131 covering [0..4096]x[0..4096]."""
    return struct.pack(
        ">HHHHHHbbbbbbbbH",
        11,
        4,
        0x0131,
        0x0807,
        4096,
        0,
        0, 32,
        -32, 0,
        0, -32,
        32, 0,
        (country_code * 1000) & 0xFFFF,
    )


def build_background_frame(
    polygons: list[ClippedPolygon],
    bg_lines: list[ClippedBgLine],
    country_codes: tuple[int, ...] | None = None,
) -> bytes:
    """Build BASIC[1] Background Data Frame (32 slots), optionally with Slot 16 country polygon."""
    n_slots = 32
    hlen = 2 + n_slots * 4  # 130 bytes = 0x41 words

    # slot_idx -> (sclass, list[bytes])
    slots: dict[int, tuple[int, list[bytes]]] = {}
    for poly in polygons:
        rec = _encode_mingr_geometry(poly.points, poly.code, ds_mask=0x1E, closed=True)
        if rec:
            sc, lst = slots.setdefault(poly.slot, (2, []))
            if len(lst) < 4095:
                lst.append(rec)

    for bl in bg_lines:
        rec = _encode_mingr_geometry(bl.points, bl.code, ds_mask=0x1E, closed=False)
        if rec:
            sc, lst = slots.setdefault(bl.slot, (1, []))
            if len(lst) < 4095:
                lst.append(rec)

    if country_codes:
        slots[16] = (2, [_build_country_polygon_rec(cc) for cc in country_codes])

    slot_table = bytearray()
    body = bytearray()
    for sidx in range(n_slots):
        item = slots.get(sidx)
        if not item or not item[1]:
            slot_table.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            sclass, recs = item
            slot_off = hlen + len(body)
            unit = bytearray()
            unit.extend(struct.pack(">H", 1))  # n_types = 1
            unit.extend(struct.pack(">HH", 0x0003, ((sclass & 0x3) << 14) | (len(recs) & 0x0FFF)))
            for r in recs:
                unit.extend(r)
            slot_table.extend(struct.pack(">HH", slot_off // 2, len(unit) // 2))
            body.extend(unit)

    return struct.pack(">H", hlen // 2) + bytes(slot_table) + bytes(body)


def build_name_st1(text: str, x: int, y: int, ds: int = 0x1E, attr2: int = 0x01FE) -> bytes:
    """Barycentric road shield record (list[4], ISO-8859-1, e.g. '2113\\tB41')."""
    raw = encode_latin1(text, max_len=16)
    if not raw:
        return b""
    padded = raw + (b"\x00" if len(raw) % 2 else b"")
    slen_words = len(padded) // 2
    rec_bytes = 14 + len(padded)
    na = rec_bytes // 2
    attr1 = ((ds & 0x1F) << 11) | (1 << 8) | 0x20
    return (
        struct.pack(">HHHHHHH", na, attr1, attr2, 0x0000, x & 0x1FFF, y & 0x1FFF, slen_words)
        + padded
    )


def build_name_st5(text: str, x: int, y: int, angle_deg: float = 0.0, ds: int = 0x1E, attr2: int = 0x0216) -> bytes:
    """Linear-C road name record (list[3], ISO-8859-1).

    ``angle_deg`` is mathematical orientation in degrees CCW from East
    (0=E, 45=NE, 90=N, 135=NW). RNS-E st=5 stores compass bearing clockwise
    from North folded into [0, 180): ``round(90 - angle_deg) % 180``.
    """
    raw = encode_latin1(text, max_len=40)
    if not raw:
        return b""
    padded = raw + (b"\x00" if len(raw) % 2 else b"")
    slen_words = len(padded) // 2
    rec_bytes = 16 + len(padded)
    na = rec_bytes // 2
    attr1 = ((ds & 0x1F) << 11) | (5 << 8) | 0x20
    ang_deg_val = int(round((90.0 - angle_deg) % 180.0)) % 180
    ang = 0x1600 | ang_deg_val
    return (
        struct.pack(">HHHHHH", na, attr1, attr2, 0x0000, x & 0x1FFF, y & 0x1FFF)
        + struct.pack(">HH", ang, slen_words)
        + padded
    )


def build_name_st6(text: str, x: int, y: int, ds: int = 0x1E, attr2: int = 0x0104) -> bytes:
    """Symbol+String place/label record (list[5], ISO-8859-1)."""
    raw = encode_latin1(text, max_len=40)
    if not raw:
        return b""
    padded = raw + (b"\x00" if len(raw) % 2 else b"")
    slen_words = len(padded) // 2
    rec_bytes = 16 + len(padded)
    na = rec_bytes // 2
    attr1 = ((ds & 0x1F) << 11) | (6 << 8) | 0x20
    return (
        struct.pack(">HHHHHH", na, attr1, attr2, 0x0000, x & 0x1FFF, y & 0x1FFF)
        + struct.pack(">HH", 0x8000, slen_words)
        + padded
    )


def build_name_frame(
    places: list[ClippedPlace],
    road_labels: list[ClippedRoadLabel],
    shields: list[ClippedShield] | None = None,
) -> bytes:
    """Build BASIC[2] Name Data Frame (16 lists)."""
    lists: dict[int, list[bytes]] = {}
    if road_labels:
        l3 = []
        for rl in road_labels:
            rec = build_name_st5(rl.name.upper(), rl.x, rl.y, angle_deg=rl.angle_deg, ds=0x1E, attr2=0x0216)
            if rec:
                l3.append(rec)
        if l3:
            lists[3] = l3
    if shields:
        l4 = []
        for sh in shields:
            code = shield_code(sh.ref)
            if code is None:
                continue
            clean_ref = sh.ref.split(";")[0].split("/")[0].strip().replace(" ", "").upper()
            rec = build_name_st1(f"{code}\t{clean_ref}", sh.x, sh.y, ds=0x1E, attr2=0x01FE)
            if rec:
                l4.append(rec)
        if l4:
            lists[4] = l4
    if places:
        l5 = []
        for pl in places:
            attr2 = 0x0104 if pl.place in ("city", "town") else 0x0106
            rec = build_name_st6(pl.name.upper(), pl.x, pl.y, ds=0x1E, attr2=attr2)
            if rec:
                l5.append(rec)
        if l5:
            lists[5] = l5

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


def _assemble_parcel_binary(
    pdata: ParcelData,
    road_bytes: bytes,
    bkgd_bytes: bytes,
    name_bytes: bytes,
    region_key: int = 0x08000000,
) -> bytes:
    spec = LEVEL_BY_ID[pdata.level]
    hdr_size = 124
    llcode = ((pdata.py & 0xFF) << 8) | (pdata.px & 0xFF)
    dipid = 0xE000  # 1x1 non-integrated parcel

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
        + encode_pid(pdata.ll_lat, pdata.ll_lon)
        + struct.pack(
            ">HHIHHHHHIHH",
            llcode,
            dipid,
            spec.pmcode,
            0x00FA,
            spec.rlx,
            spec.rly,
            0x0000,
            0x0000,
            0xFFFFFFFF,
            0x0000,
            1,
        )
        + struct.pack(">I", region_key)
        + mfde
        + neighbors
    )
    parcel = bytearray(fixed + road_bytes + bkgd_bytes + name_bytes)
    while len(parcel) % LOG_SIZE:
        parcel.append(0)
    return bytes(parcel)


def _poly_bbox_area(pts: list[tuple[int, int]]) -> int:
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return (max(xs) - min(xs)) * (max(ys) - min(ys))


def _thinned(road: ClippedRoad, eps: float) -> ClippedRoad:
    """Simplify a road, keeping its nodes."""
    marks = (0, *(n for n, _ in road.nodes), len(road.points) - 1)
    pts = [road.points[0]]
    ends: list[int] = []
    for a, b in zip(marks, marks[1:]):
        slim = douglas_peucker([(float(x), float(y)) for x, y in road.points[a : b + 1]], eps)
        pts.extend((int(round(x)), int(round(y))) for x, y in slim[1:])
        ends.append(len(pts) - 1)
    return replace(road, points=pts, nodes=tuple((e, idx) for e, (_, idx) in zip(ends, road.nodes)))


def build_parcel_bytes_with_links(
    pdata: ParcelData,
    *,
    routable: bool = False,
    start_link_id: int = 0x00010001,
    country_codes: tuple[int, ...] | None = None,
    region_key: int = 0x08000000,
) -> tuple[bytes, bool, list[RoutableLink], int]:
    """Serialize a ParcelData with density/size guard, returning links only from the final pass."""
    roads = pdata.roads
    polygons = pdata.polygons
    bg_lines = pdata.bg_lines
    places = pdata.places
    road_labels = pdata.road_labels
    shields = pdata.shields

    def assemble(r_lst, p_lst, bl_lst, pl_lst, rl_lst, sh_lst) -> tuple[bytes, list[RoutableLink], int]:
        road_frame, links, next_lid = build_road_frame_with_links(
            r_lst,
            lvl_planning=max(pdata.level, 2) << 10,
            routable=routable,
            start_link_id=start_link_id,
            gx=pdata.gx,
            gy=pdata.gy,
        )
        bkgd_frame = build_background_frame(p_lst, bl_lst, country_codes=country_codes)
        name_frame = build_name_frame(pl_lst, rl_lst, sh_lst)
        if max(len(road_frame), len(bkgd_frame), len(name_frame)) // 2 > 0xFFFF:
            return b"\x00" * (MAX_PARCEL_BYTES + 1), [], start_link_id
        raw_p = _assemble_parcel_binary(
            pdata,
            road_frame,
            bkgd_frame,
            name_frame,
            region_key=region_key,
        )
        return raw_p, links, next_lid

    raw, links, next_lid = assemble(roads, polygons, bg_lines, places, road_labels, shields)
    if len(raw) <= MAX_PARCEL_BYTES:
        return raw, False, links, next_lid

    # Density guard stages (never consume link IDs from discarded passes):
    rl_cur = road_labels[:20]
    raw, links, next_lid = assemble(roads, polygons, bg_lines, places, rl_cur, shields)
    if len(raw) <= MAX_PARCEL_BYTES:
        return raw, True, links, next_lid

    r_cur = [r for r in roads if r.dc > 4]
    raw, links, next_lid = assemble(r_cur, polygons, bg_lines, places, rl_cur, shields)
    if len(raw) <= MAX_PARCEL_BYTES:
        return raw, True, links, next_lid

    r_cur = [_thinned(r, 6.0) for r in r_cur]
    r_cur = [r for r in r_cur if len(r.points) >= 2]
    p_cur = sorted(polygons, key=lambda p: _poly_bbox_area(p.points), reverse=True)[:120]
    raw, links, next_lid = assemble(r_cur, p_cur, bg_lines, places, [], [])
    if len(raw) <= MAX_PARCEL_BYTES:
        return raw, True, links, next_lid

    r_cur = [r for r in r_cur if r.dc >= 8]
    raw, links, next_lid = assemble(r_cur, p_cur[:60], bg_lines, places, [], [])
    if len(raw) <= MAX_PARCEL_BYTES:
        return raw, True, links, next_lid

    # 5. Arterial roads only if still over 16-bit frame size or MAX_PARCEL_BYTES
    r_cur = [r for r in r_cur if r.dc >= 9]
    raw, links, next_lid = assemble(r_cur, p_cur[:20], [], places, [], [])
    return raw, True, links, next_lid


def build_parcel_bytes(pdata: ParcelData) -> tuple[bytes, bool]:
    """Serialize a ParcelData with density/size guard (< MAX_PARCEL_BYTES)."""
    raw, trimmed, _, _ = build_parcel_bytes_with_links(pdata)
    return raw, trimmed


def build_pdmdh(active_bmt_slots: dict[int, dict[int, tuple[int, int]]]) -> bytes:
    """Build full 7-level EU PDMDH (levels 12,10,8,6,4,2,0) with active BMT tables."""
    hdr_sz = 30
    lmr_sz = 170
    bsmr_sz = 10
    nlmr = len(ALL_LEVEL_SPECS)
    nbsmr = sum(s.bsmr_count for s in ALL_LEVEL_SPECS)

    lmr_bytes = bytearray()
    bsmr_cur_off = hdr_sz + nlmr * lmr_sz
    bsmr_specs: list[tuple[int, int, int]] = []  # (level, local_bset_idx, nblocks)

    for spec in ALL_LEVEL_SPECS:
        lmr = bytearray(lmr_sz)
        dims = (
            spec.nblocksets[1] - 1,
            spec.nblocksets[0] - 1,
            spec.nblocks[1] - 1,
            spec.nblocks[0] - 1,
            spec.nparcels[1] - 1,
            spec.nparcels[0] - 1,
            1, 1, 3, 3, 7, 7,
        )
        struct.pack_into(
            ">HH5I12BHH",
            lmr,
            0,
            spec.lmr_hdr,
            spec.lmr_nums,
            *spec.disp_scales,
            *dims,
            bsmr_cur_off // 2,
            spec.nrsize_words,
        )
        lmr[40 : 40 + len(_LMR_DRAW_ORDER_TAIL)] = _LMR_DRAW_ORDER_TAIL
        lmr_bytes.extend(lmr)
        bsmr_cur_off += spec.bsmr_count * bsmr_sz
        for local_idx in range(spec.bsmr_count):
            bsmr_specs.append((spec.level, local_idx, spec.blocks_per_bset))

    assert len(bsmr_specs) == nbsmr

    bsmr_bytes = bytearray()
    bmt_bytes = bytearray()
    bmt_base = hdr_sz + nlmr * lmr_sz + nbsmr * bsmr_sz

    for bsmr_idx, (lvl, local_idx, num_blks) in enumerate(bsmr_specs):
        bhdr = ((lvl & 0x3F) << 10) | (local_idx & 0x3FF)
        blk_entries = active_bmt_slots.get(bsmr_idx)
        if blk_entries:
            rel_off = bmt_base + len(bmt_bytes)
            bsz = num_blks * 6
            bsmr_bytes.extend(struct.pack(">HII", bhdr, rel_off // 2, bsz // 2))
            for b_idx in range(num_blks):
                entry = blk_entries.get(b_idx)
                if entry:
                    pm_sec, pm_sz32 = entry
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
    out = bytearray(pdmdh_hdr + lmr_bytes + bsmr_bytes + bmt_bytes)
    while len(out) % SECTOR_SIZE:
        out.append(0)
    return bytes(out)


def build_parman(parcel_entries: dict[int, tuple[int, int]], n_parcels: int = 4096) -> tuple[bytes, int]:
    """Build parman_t table padded to 2048 B sector boundary."""
    raw_sz = 4 + n_parcels * 6
    buf = bytearray(align_up(raw_sz, SECTOR_SIZE))
    struct.pack_into(">HH", buf, 0, 0x0000, 0xFFFF)
    for j in range(n_parcels):
        dsa, sz32 = parcel_entries.get(j, (0xFFFFFFFF, 0))
        struct.pack_into(">IH", buf, 4 + j * 6, dsa, sz32)
    return bytes(buf), (raw_sz + LOG_SIZE - 1) // LOG_SIZE


def _overall_parcel_bbox(
    tiled_parcels: dict[int, dict[tuple[int, int], ParcelData]],
    fallback: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float]:
    if fallback is not None:
        return fallback
    min_lon, min_lat, max_lon, max_lat = 180.0, 90.0, -180.0, -90.0
    found = False
    for lvl, pmap in tiled_parcels.items():
        spec = LEVEL_BY_ID[lvl]
        for pdata in pmap.values():
            found = True
            min_lon = min(min_lon, pdata.ll_lon)
            min_lat = min(min_lat, pdata.ll_lat)
            max_lon = max(max_lon, pdata.ll_lon + spec.dlon)
            max_lat = max(max_lat, pdata.ll_lat + spec.dlat)
    return (min_lon, min_lat, max_lon, max_lat) if found else (0.0, 0.0, 0.0, 0.0)


def _region_for_parcel(
    pdata: ParcelData,
    parcel_to_region: dict[tuple[int, int], int],
    partitions: list[RegionPartition],
) -> int:
    if pdata.level == 0:
        return parcel_to_region.get((pdata.gx, pdata.gy), 0)
    if not partitions:
        return 0
    spec = LEVEL_BY_ID[pdata.level]
    clon = pdata.ll_lon + 0.5 * spec.dlon
    clat = pdata.ll_lat + 0.5 * spec.dlat
    for part in partitions:
        b = part.bbox
        if b[0] <= clon <= b[2] and b[1] <= clat <= b[3]:
            return part.region_idx
    return min(
        partitions,
        key=lambda pt: (clon - 0.5 * (pt.bbox[0] + pt.bbox[2])) ** 2
        + (clat - 0.5 * (pt.bbox[1] + pt.bbox[3])) ** 2,
    ).region_idx


def _number_links(
    l0_parcels: dict[tuple[int, int], ParcelData],
    parcel_to_region: dict[tuple[int, int], int],
    country_codes: dict[tuple[int, int], tuple[int, ...]],
) -> dict[tuple[int, int], ParcelData]:
    """Return the Level-0 parcels with one road per link, link IDs fixed in long-range order.

    The first pass finds the links that survive the density guard. Its IDs have gaps, so the ID
    table in the parcel (ADDL[6]) has its largest possible size and the final pass always fits.
    """
    by_region: dict[int, list[RoutableLink]] = {}
    in_parcel: dict[tuple[int, int], list[tuple[ClippedRoad, RoutableLink]]] = {}
    next_lid = 1
    for key, pdata in sorted(l0_parcels.items()):
        roads: list[ClippedRoad] = []
        for road in pdata.roads:
            for pts, _deltas in _partition_multilink_chunks(road.points):
                roads.append(replace(road, points=pts, link_id=next_lid))
                next_lid += 2
        _raw, _trimmed, links, _next = build_parcel_bytes_with_links(
            replace(pdata, roads=roads), routable=True, country_codes=country_codes.get(key)
        )
        road_of = {r.link_id: r for r in roads}
        in_parcel[key] = [(road_of[lnk.link_id], lnk) for lnk in links]
        by_region.setdefault(parcel_to_region[key], []).extend(links)

    assign_upper_classes(by_region)
    order = order_links(by_region)
    out: dict[tuple[int, int], ParcelData] = {}
    for key, pdata in l0_parcels.items():
        roads = []
        for road, lnk in in_parcel[key]:
            lid, back = order[lnk.link_id]
            pts = [(x - pdata.gx * 4096, y - pdata.gy * 4096) for x, y in lnk.points]
            roads.append(
                replace(
                    road,
                    points=pts[::-1] if back else pts,
                    oneway=-road.oneway if back else road.oneway,
                    route_class=lnk.route_class,
                    link_id=lid,
                )
            )
        out[key] = replace(pdata, roads=roads)
    return out


def _linked_map_roads(
    level: int,
    levels: list[Level],
    l0_roads: dict[int, ClippedRoad],
) -> dict[tuple[int, int], tuple[int, list[ClippedRoad]]]:
    """Return {parcel: (region, roads)} of a map level above 0, roads carrying the link IDs of the routing level.

    Without them the firmware cannot find a route on the map and draws a straight line to the destination.
    """
    depth = level // 2 - 1
    todo = [
        (lnk, r, True)
        for r, lnks in (levels[depth].links.items() if depth < len(levels) else ())
        for lnk in lnks
        if depth or lnk.route_class or l0_roads[lnk.link_id].top_level >= level
    ]
    if depth:  # roads that are shown here, but only routed on the levels below
        todo += [
            (lnk, r, False)
            for r, lnks in levels[0].links.items()
            for lnk in lnks
            if lnk.route_class < depth and l0_roads[lnk.link_id].top_level >= level
        ]
    scale = 2**level  # a parcel is that many Level-0 parcels wide
    size = 4096 * scale
    out: dict[tuple[int, int], list[tuple[int, bool, ClippedRoad]]] = {}
    for lnk, region, linked in sorted(todo, key=lambda t: (t[2], t[1], t[0].link_id)):
        style = l0_roads[lnk.link_id]
        xs, ys = [p[0] for p in lnk.points], [p[1] for p in lnk.points]
        for gy in range(min(ys) // size, max(ys) // size + 1):
            for gx in range(min(xs) // size, max(xs) // size + 1):
                local = [((x - gx * size) / scale, (y - gy * size) / scale) for x, y in lnk.points]
                for chain in clip_polyline(local):
                    pts = quantize_polyline(chain, 3.0 if level == 2 else 6.0, min_total_len=0.0, preserve_endpoints=True)
                    pts = pts or [(round(chain[0][0]), round(chain[0][1]))]  # shorter than one unit here
                    roads = out.setdefault((gx, gy), [])
                    last_region, last_linked, last = roads[-1] if roads else (-1, False, None)
                    if (
                        last is not None
                        and (last_region, last_linked) == (region, linked)
                        and (last.link_id or 0) + last.span + 1 == lnk.link_id
                        and last.points[-1] == pts[0]
                        and (last.dc, last.rtype, last.oneway) == (style.dc, lnk.rtype, lnk.oneway)
                        and len(last.points) + len(pts) < 400
                    ):
                        if len(pts) > 1:
                            last.nodes += ((len(last.points) - 1, last.span + 1),)
                            last.points += pts[1:]
                        last.span += 1 + lnk.span
                    elif len(pts) > 1:
                        road = replace(
                            style, points=pts, rtype=lnk.rtype, oneway=lnk.oneway, link_id=lnk.link_id, span=lnk.span
                        )
                        roads.append((region, linked, road))
    result: dict[tuple[int, int], tuple[int, list[ClippedRoad]]] = {}
    for key, roads in out.items():
        count = Counter(r for r, linked, _road in roads if linked)
        main = count.most_common(1)[0][0] if count else 0
        # shortcut: a parcel names one region, so roads of a second region in it stay without IDs
        result[key] = main, [
            road if linked and r == main else replace(road, link_id=0, span=0, nodes=()) for r, linked, road in roads
        ]
    return result


def _assemble_alldata_internal(
    tiled_parcels: dict[int, dict[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    countries: tuple[str, ...] = ("DE",),
    pois: bool = True,
) -> tuple[bytes, BuildStats, dict[int, list[RoutableLink]], list[RegionPartition]]:
    stats = BuildStats(parcels_by_level={})
    l0_parcels = tiled_parcels.get(0, {})
    if routing and l0_parcels:
        partitions, parcel_to_region = partition_l0_parcels(l0_parcels)
    else:
        partitions = [RegionPartition(region_idx=0, parcel_keys=sorted(l0_parcels.keys()), bbox=_overall_parcel_bbox(tiled_parcels, bbox))]
        parcel_to_region = {k: 0 for k in l0_parcels}

    block_groups: dict[tuple[int, int], list[tuple[int, int, int]]] = {}
    all_parcel_blobs: list[tuple[int, int, int, bytes]] = []
    links_by_region: dict[int, list[RoutableLink]] = {p.region_idx: [] for p in partitions}
    l0_roads: dict[int, ClippedRoad] = {}
    hierarchy: list[Level] = []
    if routing and l0_parcels:
        l0_countries = {k: (_parcel_country_code(p, countries),) for k, p in l0_parcels.items()}
        tiled_parcels = {**tiled_parcels, 0: _number_links(l0_parcels, parcel_to_region, l0_countries)}
        l0_roads = {r.link_id: r for p in tiled_parcels[0].values() for r in p.roads if r.link_id is not None}

    for level, pmap in sorted(tiled_parcels.items()):
        stats.parcels_by_level[level] = len(pmap)
        stats.total_parcels += len(pmap)
        is_routable_level = routing and level == 0
        linked: dict[tuple[int, int], tuple[int, list[ClippedRoad]]] = {}
        if routing and level and links_by_region:
            hierarchy = hierarchy or build_hierarchy(links_by_region, 1.0, 1.0)
            linked = _linked_map_roads(level, hierarchy, l0_roads)
        for (gx, gy), pdata in sorted(pmap.items()):
            cc_tuple = (_parcel_country_code(pdata, countries),) if routing else None
            r_idx = _region_for_parcel(pdata, parcel_to_region, partitions)
            if (gx, gy) in linked:
                r_idx, roads = linked[gx, gy]
                pdata = replace(pdata, roads=roads)
            reg_key = max(level, 2) << 26 | (r_idx & 0xFFFF)

            pbytes, trimmed, parcel_links, _next = build_parcel_bytes_with_links(
                pdata,
                routable=is_routable_level,
                country_codes=cc_tuple,
                region_key=reg_key,
            )
            if is_routable_level and parcel_links:
                links_by_region.setdefault(r_idx, []).extend(parcel_links)
                stats.routable_links += len(parcel_links)
            if trimmed:
                stats.trimmed_parcels += 1
            if len(pbytes) > stats.max_parcel_bytes:
                stats.max_parcel_bytes = len(pbytes)
            all_parcel_blobs.append((pdata.bsmr_idx, pdata.blk_idx, pdata.par_idx, pbytes))

    active_bmt_dummy: dict[int, dict[int, tuple[int, int]]] = {}
    for bsmr_idx, blk_idx, _par_idx, _pbytes in all_parcel_blobs:
        active_bmt_dummy.setdefault(bsmr_idx, {})[blk_idx] = (0, 0)

    pdmdh_sec_start = 3
    dummy_pdmdh = build_pdmdh(active_bmt_dummy)
    pdmdh_secs = len(dummy_pdmdh) // SECTOR_SIZE

    cur_byte_off = (pdmdh_sec_start + pdmdh_secs) * SECTOR_SIZE
    parcel_stream = bytearray()
    for bsmr_idx, blk_idx, par_idx, pbytes in all_parcel_blobs:
        dsa = encode_dsa(cur_byte_off)
        sz32 = len(pbytes) // LOG_SIZE
        block_groups.setdefault((bsmr_idx, blk_idx), []).append((par_idx, dsa, sz32))
        parcel_stream.extend(pbytes)
        cur_byte_off += len(pbytes)

    rem = cur_byte_off % SECTOR_SIZE
    if rem:
        pad = SECTOR_SIZE - rem
        parcel_stream.extend(b"\x00" * pad)
        cur_byte_off += pad

    cur_sec = cur_byte_off // SECTOR_SIZE
    parman_stream = bytearray()
    active_bmt_slots: dict[int, dict[int, tuple[int, int]]] = {}

    for (bsmr_idx, blk_idx), items in sorted(block_groups.items()):
        par_entries = {par_idx: (dsa, sz32) for par_idx, dsa, sz32 in items}
        pm_bytes, pm_sz32 = build_parman(par_entries, n_parcels=4096)
        active_bmt_slots.setdefault(bsmr_idx, {})[blk_idx] = (cur_sec, pm_sz32)
        parman_stream.extend(pm_bytes)
        cur_sec += len(pm_bytes) // SECTOR_SIZE

    pdmdh_bytes = build_pdmdh(active_bmt_slots)
    assert len(pdmdh_bytes) == pdmdh_secs * SECTOR_SIZE

    meta_bytes = build_metadata()
    mhr = bytearray(SECTOR_SIZE)
    for i in range(34):
        struct.pack_into(">IH12s", mhr, i * 18, 0xFFFFFFFF, 0, b"\x00" * 12)
    struct.pack_into(">IH12s", mhr, 0 * 18, pdmdh_sec_start << 8, len(pdmdh_bytes) // LOG_SIZE, b"\x00" * 12)
    if routing:
        struct.pack_into(">IH12s", mhr, 1 * 18, 0, 5, b"REGION.KWI\x00\x00")
        struct.pack_into(">IH12s", mhr, 2 * 18, 0, 4, b"INDEXDAT.KWI")
    struct.pack_into(">IH12s", mhr, 29 * 18, 2 << 8, 34, b"\x00" * 12)
    if pois:
        struct.pack_into(">IH12s", mhr, 30 * 18, 0, 1, b"PCT2MNG.KWI\x00")

    out = bytearray()
    out.extend(build_datavol(title=title, bbox=bbox))
    out.extend(mhr)
    out.extend(meta_bytes)
    out.extend(pdmdh_bytes)
    out.extend(parcel_stream)
    out.extend(parman_stream)

    stats.alldata_bytes = len(out)
    return bytes(out), stats, links_by_region, partitions


def write_alldata(
    tiled_parcels: dict[int, dict[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    country: str = "auto",
    pois: bool = True,
) -> tuple[bytes, BuildStats]:
    """Assemble complete uncompressed ALLDATA.KWI binary."""
    alldata, stats, _links_by_region, _partitions = _assemble_alldata_internal(
        tiled_parcels,
        title=title,
        bbox=bbox,
        routing=routing,
        countries=map_countries(None, _overall_parcel_bbox(tiled_parcels, bbox), country),
        pois=pois,
    )
    return alldata, stats


def build_kiwi_disc_files(
    tiled_parcels: dict[int, dict[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    country: str = "auto",
    dataset: OsmDataset | None = None,
    pois: bool = True,
) -> tuple[bytes, dict[str, bytes], BuildStats]:
    """Build ALLDATA.KWI plus routing/index/VERPARA sidecar files (REGION.KWI, INDEXDAT.KWI, IDX/*.IDX, VERPARA.KWI)."""
    overall_bbox = _overall_parcel_bbox(tiled_parcels, bbox)
    countries = map_countries(dataset, overall_bbox, country)
    alldata, stats, links_by_region, partitions = _assemble_alldata_internal(
        tiled_parcels,
        title=title,
        bbox=overall_bbox,
        routing=routing,
        countries=countries,
        pois=pois,
    )
    extra_files: dict[str, bytes] = {}
    if pois:
        extra_files["VERPARA.KWI"] = build_verpara_kwi()
        extra_files["PCT2MNG.KWI"] = build_pct2mng_kwi()

    if routing:
        region_bytes, reg_stats = build_region_kwi(links_by_region, partitions, overall_bbox)
        stats.region_stats = reg_stats
        extra_files["REGION.KWI"] = region_bytes
        extra_files["IDX/ZONESEL.IDX"] = build_zonesel_idx([COUNTRIES[iso] for iso in countries])
        include_poi_idx = bool(pois and dataset is not None)
        if dataset is not None:
            region_links = [lnk for lst in links_by_region.values() for lnk in lst]
            addr_files, addr_stats = build_address_index_files(dataset, countries, links=region_links)
            extra_files.update(addr_files)
            stats.address_stats = addr_stats
            itsdt_paths = tuple(f.replace("/", "\\") for f in addr_files if f.startswith("IDX/ITSDT"))
            if pois:
                poi_files, poi_stats = build_poi_index_files(
                    dataset, links=region_links, countries=countries, poig=len(itsdt_paths) + 1
                )
                extra_files.update(poi_files)
                stats.poi_stats = poi_stats
        extra_files["INDEXDAT.KWI"] = (
            build_poi_indexdat_kwi(
                overall_bbox,
                poidt_paths=("IDX\\POIDT001.IDX",) if include_poi_idx else (),
                itsdt_paths=itsdt_paths,
            )
            if dataset is not None
            else build_indexdat_kwi(overall_bbox)
        )
    return alldata, extra_files, stats
