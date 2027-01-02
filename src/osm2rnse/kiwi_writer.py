"""Uncompressed KIWI ALLDATA.KWI binary writer."""

from __future__ import annotations

import bisect
import hashlib
import itertools
import math
import pickle
import struct
import sys
from array import array
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from osm2rnse.kiwi_geo import (
    LINK_JUNCTION,
    LINK_RAMP,
    LINK_ROUNDABOUT,
    ALL_LEVEL_SPECS,
    LEVEL_BY_ID,
    ClippedBgLine,
    ClippedPlace,
    ClippedPolygon,
    ClippedRoad,
    ClippedRoadLabel,
    ClippedShield,
    ParcelData,
    ParcelMap,
    _quantize_ccw_polygon,
    clip_polygon,
    clip_polyline,
    douglas_peucker,
    locate_parcel,
    new_parcel,
    quantize_polyline,
    unpack_parcel,
)
from osm2rnse.parallel import PointArray, WorkerPool
from osm2rnse.region_writer import (
    Level,
    RegionBuildStats,
    RegionPartition,
    RoutableLink,
    assign_upper_classes,
    build_hierarchy,
    build_region_kwi,
    find_islands,
    l0_metric_scales,
    main_network,
    order_links,
    partition_l0_parcels,
)
from osm2rnse.countries import COUNTRIES, COUNTRY_METADATA, country_at, map_countries
from osm2rnse.sds_writer import SdsStats, build_sds_files
from osm2rnse.highway_writer import (
    HWY_MHR_INDEX,
    HWY_WINDOW_BYTES,
    EncodedMultiLinkInfo,
    HighwayBuildStats,
    HighwayEntry,
    build_mhr18_database,
    build_parcel_frame4,
    build_rg_frame,
    extract_parcel_signposts,
    match_highway_facilities_to_parcel,
)
from osm2rnse.index_writer import (
    AddressIndexStats,
    build_address_index_files,
    build_indexdat_kwi,
    build_zonesel_idx,
)
from osm2rnse.osm_reader import HighwayFacility, OsmDataset
from osm2rnse.poi_writer import PoiIndexStats, build_poi_index_files, build_poi_indexdat_kwi
from osm2rnse.tmc_writer import (
    MHR_INDEX,
    TMC_FRAME3_LEVELS,
    WINDOW_BYTES,
    TmcBuildStats,
    TmcStretch,
    build_parcel_frame3,
    build_tmc_database_with_tables,
    read_location_list,
    trace_tmc_stretches,
)
from osm2rnse.verpara_writer import MID_BYTES, build_pct2mng_kwi, build_verpara_kwi, shield_code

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


class ParcelTooLarge(ValueError):
    """A data frame does not fit its 16-bit word offsets, or the parcel exceeds MAX_PARCEL_BYTES."""


def _u16_words(n_bytes: int) -> int:
    """Return a byte count in words for a 16-bit offset or size field."""
    if n_bytes // 2 > 0xFFFF:
        raise ParcelTooLarge(f"{n_bytes:,} bytes exceed a 16-bit word field")
    return n_bytes // 2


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
    tmc_stats: TmcBuildStats | None = None
    highway_stats: HighwayBuildStats | None = None  # None: built without highway mode
    sds_stats: SdsStats | None = None  # None: built without SDS spelling lists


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


def content_version(parts: Iterable[bytes]) -> str:
    """Return a data version that changes with the map data, in the form of the reference disc (``NN/NN/NN/NN``).

    The unit stores a destination as parcel, display class and position of its road, together with the data
    version of the disc. While that version stays the same it uses the stored position without looking at the
    road, so after a map update with the same version the route ends at whatever road is there now. With
    another version it searches the road at the stored coordinates again.
    """
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    digits = f"{int.from_bytes(digest.digest()[:8], 'big') % 10**8:08d}"
    return "/".join(digits[i : i + 2] for i in range(0, 8, 2))


def build_datavol(
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    data_version: str = "00/00/00/00",
) -> bytes:
    """Build Sector 0 (2048 B) datavol_t passing dvc_chksysmid/dvc_chkafmtver/lblread.

    ``data_version`` (``NN/NN/NN/NN``) must differ between discs with different maps, see content_version().
    """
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
    buf[0x0E0 : 0x0E0 + 24] = b"DATA VERSION " + data_version.encode("ascii")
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


# By firmware country code: (ISO 3166 alpha-3, ISO 639-2 language, left_hand_traffic).
_COUNTRY_LANGUAGES: dict[int, tuple[bytes, bytes, bool]] = {
    COUNTRIES[iso].code: COUNTRY_METADATA[iso]
    for iso in sorted(COUNTRIES, key=lambda k: COUNTRIES[k].code)
}
_META_RHT_MID = bytes.fromhex("01000101ffffffffffffffff000001")
_META_LHT_MID = bytes.fromhex("00010101ffffffffffffffff000001")


def build_metadata() -> bytes:
    """Build mhr[29] metadata table (ISO-8859-1, countries with their language and driving side) passing dvc_chkmetadata.

    The firmware looks up the country code of a parcel here. Without a match it reads no street names and never
    completes the maneuver list ("Berechne...").
    """
    buf = bytearray()
    buf.extend(bytes.fromhex("021c0101168448008013000000000116"))
    buf.extend(struct.pack(">BBB", len(_COUNTRY_LANGUAGES), 1, 8))
    buf.extend(b"enggerfrespaitadutdanpor")
    for code, (country, language, left_hand) in _COUNTRY_LANGUAGES.items():
        buf.append(code)
        buf.extend(country + (_META_LHT_MID if left_hand else _META_RHT_MID) + language)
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
    name_ref: int | None = None,
    limits: tuple[int, int] = (0, 0),
) -> tuple[list[tuple[int, list[tuple[int, int]], bytearray]], int]:
    """Encode a polyline as one or more routable KIWI MultiLink records with a 28-byte header, or 30 with a name.

    ``name_ref`` is the word offset of the road name in the name frame, see _add_road_names().
    ``limits`` are the speed signs along and against the vertices, 0 = none.
    """
    if len(vertices) < 2:
        return [], start_link_id

    # Bit 0x0400 marks main motorway/trunk/primary MultiLinks that carry Highway Mode (frame[4]) / RG signpost data
    lattr = ((rtype & 0xF) << 12) | (
        0x0CD0 if (rtype <= 2 and link_type != LINK_RAMP) else (0x08D0 if rtype <= 4 else 0x08C0)
    )
    # Low 25 bits: next road at this junction, all ones = none; filled in by build_road_frame_with_links
    named = 0x0800 if name_ref is not None else 0
    conn_info = struct.pack(">IHHIHH", 0x41FFFFFF, 0x4020 | named | link_type, 0, 0x81FFFFFF, 0x0020 | link_type, 0)
    # Word offsets of both nodes' shape and of the name record are filled in by build_road_frame_with_links
    addl = struct.pack(">HHHH", 0, 0x0240, 0, 0) if named else struct.pack(">HHH", 0, 0x0240, 0)
    # One municipality (none here) and one road name for both sides of the road
    name_record = struct.pack(">HHHH", 4, 0xE000, 0xFFFF, name_ref) if name_ref is not None else b""
    name_words = struct.pack(">H", len(name_record) // 2) if named else b""
    # The first word names the roads that continue this one, filled in by build_road_frame_with_links
    # Then one speed entry for one link: number of values per direction, values, and an empty list of conditions
    values = [v for v in limits if v]
    speeds = struct.pack(f">HHBB{len(values)}HHH", 1, 1, *map(bool, limits), *values, 0x0100, 0)
    trailer = struct.pack(">HHH", 0, 0x8000, len(speeds) // 2) + speeds

    out: list[tuple[int, list[tuple[int, int]], bytearray]] = []
    next_lid = start_link_id
    for chunk_pts, deltas in _partition_multilink_chunks(vertices):
        shape = _encode_multilink_shape(chunk_pts[0], chunk_pts[-1], deltas, oneway)
        lid = next_lid
        next_lid += 1
        hlen_bytes = 28 + len(name_words)
        total_bytes = hlen_bytes + len(shape) + len(conn_info) + len(addl) + len(name_record) + len(trailer)
        # 0x3000: without these two bits the firmware ignores the trailer
        hdr = ((0x3000 | total_bytes // 2) << 16) | (0x8900 if named else 0x0900) | (hlen_bytes // 2)
        ml_hdr = struct.pack(">IHHHHHHIH", hdr, 2, len(shape) // 2, len(addl) // 2, 0, 0, lattr, lid, 0)
        ml_hdr += name_words + struct.pack(">HHH", 1, 2, len(speeds) // 2)
        out.append((lid, chunk_pts, bytearray(ml_hdr + shape + conn_info + addl + name_record + trailer)))
    return out, next_lid


# Positions of a road end: (display class, position in the list of the class, node 0 = start / 1 = end)
RoadEnd = tuple[int, int, int]


def _conn_ref(end: RoadEnd) -> int:
    """Encode a road end as the 25-bit reference of a conn_info entry."""
    dc, pos, node = end
    return dc << 21 | pos << 9 | node


def _junction_refs(ends_at: Mapping[tuple[int, int], list[RoadEnd]], cross: Mapping[RoadEnd, int]) -> dict[RoadEnd, int]:
    """Return the conn_info reference of every road end that has one.

    The ends at a junction refer to each other in a ring. The firmware follows it to match the car to the next
    road and to get from a residential street to the routing graph. ``cross`` holds the references into
    neighbouring parcels, each of which replaces the step that would close the ring inside this parcel.
    """
    refs: dict[RoadEnd, int] = {}
    for ends in ends_at.values():
        ends = sorted(ends)
        if len(ends) > 1:
            refs.update((end, _conn_ref(nxt)) for end, nxt in zip(ends, ends[1:] + ends[:1]))
        if ends[-1] in cross:
            refs[ends[-1]] = cross[ends[-1]] & ~BORDER_JUNCTION
    return refs


def _same_street(a: ClippedRoad, b: ClippedRoad) -> bool:
    if LINK_ROUNDABOUT in (a.link_type, b.link_type):
        return a.link_type == b.link_type
    if a.name or a.ref or b.name or b.ref:
        return bool(a.name and a.name == b.name or a.ref and a.ref == b.ref)
    return a.rtype == b.rtype


def _heading(pts: Sequence[tuple[int, int]]) -> float:
    """Return the direction in degrees in which a road leaves its first point, without looking at tiny steps."""
    x0, y0 = pts[0]
    x, y = next((p for p in pts[1:] if math.hypot(p[0] - x0, p[1] - y0) >= 24), pts[-1])
    return math.degrees(math.atan2(y - y0, x - x0))


BORDER_JUNCTION = 0x10000000  # mark in the result of _border_refs(), not written: more than two roads meet there
# Largest bend at which a road still counts as going straight on
MAX_BEND_SAME_STREET = 60.0
MAX_BEND_OTHER_STREET = 30.0


def _continuations(
    ends_at: Mapping[tuple[int, int], list[RoadEnd]],
    heads: Mapping[RoadEnd, tuple[float, ClippedRoad]],
    cross: Mapping[RoadEnd, int],
) -> dict[RoadEnd, int]:
    """Return for a car that reaches a road end which road continues its own, as 6 bits; none if there is no such road.

    A route along this road needs no announcement; without it the firmware says "straight on" at every junction.
    Bits: 0x20 valid, 0x10 that road is entered at its last node, 0..3 steps along the ring of the junction.
    """

    def may_arrive(end: RoadEnd) -> bool:
        return heads[end][1].oneway != (-1 if end[2] else 1)

    def may_leave(end: RoadEnd) -> bool:
        return heads[end][1].oneway != (1 if end[2] else -1)

    out: dict[RoadEnd, int] = {}
    for ends in ends_at.values():
        ends = sorted(ends)
        last_cross = cross.get(ends[-1])
        if len(ends) == 1:
            if last_cross is not None and not last_cross & BORDER_JUNCTION:
                out[ends[0]] = 0x21 | (0x10 if last_cross & 0x1FF else 0)
            continue
        options: list[tuple[bool, float, RoadEnd, RoadEnd]] = []
        for a in ends:
            ways_on = [b for b in ends if b != a and may_leave(b)] if may_arrive(a) else []
            for b in ways_on:
                bend = abs((heads[a][0] - heads[b][0]) % 360 - 180)
                same = _same_street(heads[a][1], heads[b][1])
                # Merging from a ramp or junction piece: nothing to choose or announce. A border hides other ways on.
                merges = (
                    len(ways_on) == 1
                    and last_cross is None
                    and heads[a][1].link_type in (LINK_RAMP, LINK_JUNCTION)
                    and heads[b][1].link_type != LINK_ROUNDABOUT
                )
                if len(ends) == 2 or bend <= (MAX_BEND_SAME_STREET if same or merges else MAX_BEND_OTHER_STREET):
                    options.append((not (same or merges), bend, a, b))
        taken: set[RoadEnd] = set()
        for other, _bend, a, b in sorted(options):
            # The main road goes on there: joining it from a side street is a turn, sliding into it from a ramp is not
            if a in out or (other and b in taken and heads[a][1].link_type not in (LINK_JUNCTION, LINK_RAMP)):
                continue
            taken.add(b)
            steps = ends.index(b) - ends.index(a)
            if steps < 0:
                if last_cross is not None:  # the ring runs through the next parcel
                    continue
                steps += len(ends)
            if steps < 16:
                out[a] = 0x20 | (0x10 if b[2] else 0) | steps
    return out


def build_road_frame_with_links(
    roads: list[ClippedRoad],
    lvl_planning: int = 0x0800,
    routable: bool = False,
    start_link_id: int = 0x00010001,
    gx: int = 0,
    gy: int = 0,
    cross: Mapping[RoadEnd, int] | None = None,
    name_refs: Mapping[str, int] | None = None,
    encoded_mls_out: list[EncodedMultiLinkInfo] | None = None,
) -> tuple[bytes, list[RoutableLink], int]:
    """Build BASIC[0] Road Data Frame, optionally with routable MultiLinks and ADDL[6].

    ``cross`` are the references of road ends to roads in neighbouring parcels, see _border_refs().
    ``name_refs`` are the places of the road names in the name frame, see _add_road_names().
    """
    ndc = 16
    nad = 7
    hlen = 8 + ndc * 4 + nad * 4  # 100 bytes = 0x32 words

    dc_polylines: dict[int, list[bytearray]] = {}
    parcel_lids: list[int] = []
    routable_links: list[RoutableLink] = []
    ends_at: dict[tuple[int, int], list[RoadEnd]] = {}
    heads: dict[RoadEnd, tuple[float, ClippedRoad]] = {}
    next_lid = start_link_id
    gx_off = gx * 4096
    gy_off = gy * 4096

    for r in roads:
        if routable and r.routable:
            rtype, link_type = r.sign[1:] if r.sign else (r.rtype, r.link_type)
            rmls, free_lid = build_routable_multilink(
                r.points,
                rtype=rtype,
                oneway=r.oneway,
                start_link_id=next_lid if r.link_id is None else r.link_id,
                link_type=link_type,
                name_ref=(name_refs or {}).get(_road_name(r)),
                limits=r.limits,
            )
            if r.link_id is None:
                next_lid = free_lid
            if rmls:
                bucket = dc_polylines.setdefault(r.dc, [])
                for lid, pts, ml in rmls:
                    if len(bucket) < 4095:
                        ml_idx = len(bucket)
                        ends_at.setdefault(tuple(pts[0]), []).append((r.dc, ml_idx, 0))
                        ends_at.setdefault(tuple(pts[-1]), []).append((r.dc, ml_idx, 1))
                        heads[r.dc, ml_idx, 0] = _heading(pts), r
                        heads[r.dc, ml_idx, 1] = _heading(pts[::-1]), r
                        bucket.append(ml)
                        if encoded_mls_out is not None:
                            encoded_mls_out.append(
                                EncodedMultiLinkInfo(dc=r.dc, ml_idx=ml_idx, road=replace(r, points=pts, nodes=()))
                            )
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

    refs = _junction_refs(ends_at, cross or {})
    onward = _continuations(ends_at, heads, cross or {})
    dc_mgmt = bytearray()
    addl_mgmt = bytearray(b"\xff\xff\x00\x00" * nad)
    body = bytearray()

    for dc in range(ndc):
        mls = dc_polylines.get(dc)
        if not mls:
            dc_mgmt.extend(struct.pack(">HH", 0xFFFF, 0))
        else:
            dc_off = hlen + len(body)
            dc_mgmt.extend(struct.pack(">HH", _u16_words(dc_off), len(mls) & 0x0FFF))
            body.extend(struct.pack(">H", 0xF000))
            for pos, ml in enumerate(mls):
                if ml[2]:  # routable, see build_routable_multilink
                    ml_off = hlen + len(body)
                    ml_w = ml_off // 2
                    sh_sz = struct.unpack_from(">H", ml, 6)[0] * 2
                    hdr_w = ml[3]
                    ad_words = struct.unpack_from(">H", ml, 8)[0]  # 4 with a name, else 3
                    sh0_w = ml_w + hdr_w
                    sh1_w = sh0_w + (sh_sz - 6) // 2
                    conn_off = 2 * hdr_w + sh_sz
                    ad_off = conn_off + 16
                    addl0_w = ml_w + ad_off // 2
                    addl1_w = addl0_w + ad_words - 1
                    for node, flag in enumerate((0x40000000, 0x80000000)):
                        struct.pack_into(">I", ml, conn_off + 8 * node, flag | refs.get((dc, pos, node), 0x1FFFFFF))
                    struct.pack_into(">H", ml, conn_off + 6, addl0_w & 0xFFFF)
                    struct.pack_into(">H", ml, conn_off + 14, addl1_w & 0xFFFF)
                    struct.pack_into(">H", ml, ad_off, sh0_w & 0xFFFF)
                    if ad_words == 4:
                        struct.pack_into(">H", ml, ad_off + 4, (addl0_w + ad_words) & 0xFFFF)
                    struct.pack_into(">H", ml, ad_off + 2 * ad_words - 2, sh1_w & 0xFFFF)
                    first, last = (onward.get((dc, pos, node), 0) for node in (0, 1))
                    speed_words = struct.unpack_from(">H", ml, 2 * hdr_w - 2)[0]
                    struct.pack_into(">H", ml, len(ml) - 2 * speed_words - 6, first << 6 | last)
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
        a6 = bytearray()
        a6.extend(struct.pack(">IIII", 0, 0, 0, 0xAF542305))
        a6.extend(struct.pack(">HHHHHHHHHH", 6, 6, 1, 4, 10, tbl_words, 0x0401, 0, n_ent, 3))
        for base_lid, span in ranges:
            a6.extend(struct.pack(">IH", base_lid, span))
        body.extend(a6)
        struct.pack_into(">HH", addl_mgmt, 6 * 4, _u16_words(a6_off), _u16_words(len(a6)))

    _u16_words(hlen + len(body))  # the MultiLinks above point into the frame with 16-bit word offsets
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
            slot_table.extend(struct.pack(">HH", _u16_words(slot_off), _u16_words(len(unit))))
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
            rec = build_name_st5(rl.name.upper(), rl.x, rl.y, angle_deg=rl.angle_deg, ds=rl.ds, attr2=0x0216)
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
            rec = build_name_st1(f"{code}\t{clean_ref}", sh.x, sh.y, ds=sh.ds, attr2=0x01FE)
            if rec:
                l4.append(rec)
        if l4:
            lists[4] = l4
    if places:
        l5 = []
        for pl in places:
            attr2 = 0x0104 if pl.place in ("city", "town") else 0x0106
            rec = build_name_st6(pl.name.upper(), pl.x, pl.y, ds=pl.ds, attr2=attr2)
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
            tbl.extend(struct.pack(">HH", _u16_words(off), len(recs)))
            for r in recs:
                body.extend(r)
    return struct.pack(">H", hlen // 2) + bytes(tbl) + bytes(body)


def _road_name(road: ClippedRoad) -> str:
    """Return the name of a road for the maneuver list, or its number, written as on the reference disc."""
    text = road.name or (road.sign and road.sign[0]) or (road.ref or "").split(";")[0].replace(" ", "")
    return text.strip().upper()


def _add_road_names(name_frame: bytes, names: Iterable[str]) -> tuple[bytes, dict[str, int]]:
    """Append road names for the MultiLinks to list 6 of a name frame; also return their word offsets.

    These records are never drawn on the map: their display scale mask is 0.
    """
    records = bytearray()
    refs: dict[str, int] = {}
    for name in sorted(set(names)):
        raw = encode_latin1(name, max_len=60)
        if not raw:
            continue
        raw = b"1=" + raw
        raw += b"\x00" * (len(raw) % 2)
        refs[name] = _u16_words(len(name_frame) + len(records))
        records += struct.pack(">HHHHHHH", 7 + len(raw) // 2, 0x0420, 0x0201, 0x0201, 0xFFFF, 0, len(raw) // 2) + raw
    if not refs:
        return name_frame, refs
    frame = bytearray(name_frame) + records
    struct.pack_into(">HH", frame, 2 + 6 * 4, _u16_words(len(name_frame)), len(refs))
    return bytes(frame), refs


# Heading change in degrees (clockwise) of the 13 turn categories and 9 roundabout exits the firmware knows.
_TURN_ANGLES = (0, 22, 45, 90, 135, 135, -180, -135, -135, -90, -45, -22, 180)
_EXIT_ANGLES = (0, 45, 90, 135, 180, 225, 270, 315, 180)
_NUM_SYMBOLS = len(_TURN_ANGLES) + len(_EXIT_ANGLES)
_SYMBOL_SIZE = 62
# Symbol lists of EXPCTVGA.KWI: (list type, entries, first symbol). A symbol number is also its picture number.
# 0x150 = turns, 0x152/0x153 = roundabouts (right/left-hand traffic). The firmware looks up the lists of the
# other two display sizes as well and gives up when one is missing; their numbers have no picture.
_SYMBOL_LISTS = (
    (0x148, 13, 0x100),
    (0x14A, 9, 0x110),
    (0x14B, 9, 0x110),
    (0x150, 13, 1),
    (0x152, 9, 14),
    (0x153, 9, 14),
    (0x158, 13, 0x120),
    (0x15A, 9, 0x130),
    (0x15B, 9, 0x130),
)


def _symbol_mask(angle: int, roundabout: bool) -> list[list[int]]:
    """Draw a turn arrow as opacity rows (0 = transparent, 31 = opaque)."""
    dx, dy = math.sin(math.radians(angle)), -math.cos(math.radians(angle))
    if roundabout:
        lines = [((31, 58), (31, 41)), ((31 + 11 * dx, 30 + 11 * dy), (31 + 19 * dx, 30 + 19 * dy))]
    elif abs(angle) == 180:
        side = 11 if angle > 0 else -11
        lines = [((31 - side, 58), (31 - side, 18)), ((31 - side, 18), (31 + side, 18)), ((31 + side, 18), (31 + side, 38))]
    else:
        x, y = 31 - 12 * dx, 28 - 11 * dy
        lines = [((x, 58), (x, y)), ((x, y), (x + 24 * dx, y + 24 * dy))]
    tip = lines[-1][1]

    def cover(px: int, py: int) -> int:
        inside = [4.0 - math.dist((px, py), _closest_on_line((px, py), *line)) for line in lines]
        if roundabout:
            inside.append(3.0 - abs(math.dist((px, py), (31, 30)) - 11))
        along = (px - tip[0]) * dx + (py - tip[1]) * dy
        across = abs((px - tip[0]) * dy - (py - tip[1]) * dx)
        inside.append(min(along, (11 - across - along) * 0.7))
        return round(31 * min(max(max(inside) + 0.5, 0.0), 1.0))

    return [[cover(px, py) for px in range(_SYMBOL_SIZE)] for py in range(_SYMBOL_SIZE)]


def _closest_on_line(p: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float]:
    ux, uy = b[0] - a[0], b[1] - a[1]
    t = min(max(((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) / (ux * ux + uy * uy), 0.0), 1.0)
    return a[0] + t * ux, a[1] + t * uy


def build_pctvga_kwi() -> bytes:
    """Draw the arrows of the maneuver boxes (PCTVGA.KWI): one white picture and an opacity mask per symbol."""

    def picture(rows: list[list[int]]) -> bytes:
        runs = [(value, len(list(run))) for row in rows for value, run in itertools.groupby(row)]
        half = _SYMBOL_SIZE // 2
        return struct.pack(">7H", 6, 0, 1, _SYMBOL_SIZE, _SYMBOL_SIZE, half, half) + b"".join(
            bytes((value, count - 1)) for value, count in runs
        )

    masks = [_symbol_mask(a, False) for a in _TURN_ANGLES] + [_symbol_mask(a, True) for a in _EXIT_ANGLES]
    blobs = [picture([[0] * _SYMBOL_SIZE] * _SYMBOL_SIZE)] + [picture(m) for m in masks]
    offsets = list(itertools.accumulate((len(b) // 2 for b in blobs), initial=1 + 3 * 2 * _NUM_SYMBOLS))
    directory = struct.pack(">H", 2 * _NUM_SYMBOLS)
    for blob in [0] * _NUM_SYMBOLS + list(range(1, _NUM_SYMBOLS + 1)):
        directory += struct.pack(">IH", offsets[blob], len(blobs[blob]) // 2)
    pictures = directory + b"".join(blobs)

    ramp = [(255 - i * 255 // 31) * 0x010101 for i in range(32)] + [0] * 224
    palettes = struct.pack(">3H", 1, 3, 0x203) + struct.pack(">3H256I", 0xFFFF, 0xFFFF, 0x100, *ramp)
    palette_map = struct.pack(">3H", 1, 0, 0)
    map_at, palettes_at = 19, 19 + len(palette_map) // 2
    pictures_at = palettes_at + len(palettes) // 2
    head = struct.pack(">5H", map_at, 2, 1, 0, 1)
    head += struct.pack(">IHIH", map_at, len(palette_map) // 2, palettes_at, len(palettes) // 2)
    head += struct.pack(">II4H", pictures_at, len(pictures) // 2, 0xFFFF, 0xFFFF, 0, 0)
    return head + palette_map + palettes + pictures


def build_expctvga_kwi() -> bytes:
    """Build the table that turns a maneuver into its symbol (EXPCTVGA.KWI).

    The firmware (0x01d095b4) drops every turn it cannot look up here: the route then has a destination
    but no turn boxes and no turn announcements.
    """
    list_words = 3 * len(_SYMBOL_LISTS)
    table = struct.pack(">HIHIH", 7, 7, list_words, 7 + list_words, 3)
    table += b"".join(struct.pack(">3H", *row) for row in _SYMBOL_LISTS)
    table += struct.pack(">3H", 0x10A8, _NUM_SYMBOLS, 7 + list_words + 3)  # symbol -> its mask picture
    table += b"".join(struct.pack(">2H", i, i + _NUM_SYMBOLS) for i in range(1, _NUM_SYMBOLS + 1))
    head_words = 21
    head = MID_BYTES + struct.pack(
        ">3HIH2HIHIHH", 0, 0x500, head_words, head_words, len(table) // 2, 0, 0, head_words, 0, head_words, 0, 0
    )
    return head + table


def _add_maneuver_files(pct2mng: bytes) -> bytes:
    """Put the records of EXPCTVGA.KWI (type 11, 2) and PCTVGA.KWI (11, 0) in front of those of PCT2MNG.KWI."""
    size, record_words, count = struct.unpack_from(">3H", pct2mng)
    out = struct.pack(">3H", size, record_words, count + 2)
    out += struct.pack(">IHIH12s", 11, 2, 0, 2, b"EXPCTVGA.KWI") + struct.pack(">IHIH12s", 11, 0, 0, 2, b"PCTVGA.KWI")
    return (out + pct2mng[2 * size :].rstrip(b"\x00")).ljust(96, b"\x00")


def _assemble_parcel_binary(
    pdata: ParcelData,
    road_bytes: bytes,
    bkgd_bytes: bytes,
    name_bytes: bytes,
    region_keys: tuple[int, ...],
    country_code: int | None = None,
    frame3_bytes: bytes = b"",
    frame4_bytes: bytes = b"",
) -> bytes:
    spec = LEVEL_BY_ID[pdata.level]
    hdr_size = 120 + 4 * len(region_keys)
    pmcode = spec.pmcode if country_code is None else country_code << 24 | spec.pmcode & 0xFFFFFF
    llcode = ((pdata.py & 0xFF) << 8) | (pdata.px & 0xFF)
    dipid = 0xE000  # whole parcel
    if pdata.quarter is not None:
        dipid = 0x6100 | pdata.quarter[1] << 4 | pdata.quarter[0]

    off0 = hdr_size
    off1 = off0 + len(road_bytes)
    off2 = off1 + len(bkgd_bytes)
    off3 = off2 + len(name_bytes)
    off4 = off3 + len(frame3_bytes)
    f0_entry = (
        struct.pack(">IH", off0 // 2, _u16_words(len(road_bytes)))
        if road_bytes
        else struct.pack(">IH", 0xFFFFFFFF, 0)
    )
    f3_entry = (
        struct.pack(">IH", off3 // 2, _u16_words(len(frame3_bytes)))
        if frame3_bytes
        else struct.pack(">IH", 0xFFFFFFFF, 0)
    )
    f4_entry = (
        struct.pack(">IH", off4 // 2, _u16_words(len(frame4_bytes)))
        if frame4_bytes
        else struct.pack(">IH", 0xFFFFFFFF, 0)
    )
    mfde = (
        f0_entry
        + struct.pack(">IH", off1 // 2, _u16_words(len(bkgd_bytes)))
        + struct.pack(">IH", off2 // 2, _u16_words(len(name_bytes)))
        + f3_entry
        + f4_entry
        + struct.pack(">IH", 0xFFFFFFFF, 0)
    )
    neighbors = struct.pack(">IH", 0xFFFFFFFF, 0) * 8

    fixed = (
        struct.pack(">H", hdr_size // 2)
        + encode_pid(pdata.ll_lat, pdata.ll_lon)
        + struct.pack(
            ">HHIHHHHHIHH",
            llcode,
            dipid,
            pmcode,
            0x00FA,
            spec.rlx,
            spec.rly,
            0x0000,
            0x0000,
            0xFFFFFFFF,
            0x0000,
            len(region_keys),
        )
        + struct.pack(f">{len(region_keys)}I", *region_keys)
        + mfde
        + neighbors
    )
    parcel = bytearray(fixed + road_bytes + bkgd_bytes + name_bytes + frame3_bytes + frame4_bytes)
    while len(parcel) % LOG_SIZE:
        parcel.append(0)
    return bytes(parcel)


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


# Density guard
DIVIDED_LEVEL = 4  # from this map level on, parcels that are too large are written as four quarters
ROAD_TOLERANCE = 6.0  # parcel units, about 3 m on Level 0
MIN_BACKGROUND_BYTES = 10_000  # drop roads rather than leave less than this for areas, rivers and railways
MIN_BACKGROUND_BESIDE_NAMES = 2_000  # but only this much is kept free of road names
MAX_PLACE_NAMES = 600  # in a parcel that is too large
_PLACE_ORDER = ("city", "town", "village", "suburb", "hamlet")


def _extent(points: Sequence[tuple[int, int]]) -> int:
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return max(xs) - min(xs) + max(ys) - min(ys)


def _by_importance(roads: list[ClippedRoad]) -> list[int]:
    """Return the positions of the roads, the ones to give up last first.

    What remains should still be connected: roads closed to cars go first, then by class the dead ends from
    their tips inwards, then whole streets, the shortest first.
    """
    dead_end = [0] * len(roads)  # round in which a road became a dead end
    for dc in sorted({r.dc for r in roads if r.routable}):
        at: dict[tuple[int, int], set[int]] = {}
        for i, r in enumerate(roads):
            if r.routable and r.dc >= dc and not dead_end[i]:
                for pt in (tuple(r.points[0]), tuple(r.points[-1])):
                    at.setdefault(pt, set()).add(i)

        def is_tip(pt: tuple[int, int]) -> bool:
            return len(at[pt]) == 1 and not {0, 4096} & set(pt)  # roads go on beyond the parcel border

        tips = {i for pt, here in at.items() if is_tip(pt) for i in here if roads[i].dc == dc}
        turn = 0
        while tips:
            turn += 1
            ends = {tuple(pt) for i in tips for pt in (roads[i].points[0], roads[i].points[-1])}
            for i in tips:
                dead_end[i] = turn
            for pt in ends:
                at[pt] -= tips
            tips = {i for pt in ends if is_tip(pt) for i in at[pt] if roads[i].dc == dc}
    street: Counter[str] = Counter()
    for r in roads:
        if r.name:
            street[r.name] += _extent(r.points)

    def rank(i: int) -> tuple:
        r = roads[i]
        if dead_end[i]:
            return r.routable, r.dc, False, dead_end[i], bool(r.name), _extent(r.points)
        return r.routable, r.dc, True, not r.name, street[r.name] if r.name else _extent(r.points)

    return sorted(range(len(roads)), key=rank, reverse=True)


def _names_by_importance(roads: list[ClippedRoad]) -> tuple[list[str], int]:
    """Return the road names, the ones to give up last first, and how many of them belong to main roads."""
    rank: dict[str, tuple[int, int]] = {}
    for r in roads:
        if name := _road_name(r):
            dc, extent = rank.get(name, (0, 0))
            rank[name] = max(dc, r.dc), extent + _extent(r.points)
    ranked = sorted(rank, key=lambda name: (*rank[name], name), reverse=True)
    return ranked, sum(rank[name][0] >= 8 for name in ranked)


def _largest_shapes(
    polygons: list[ClippedPolygon], bg_lines: list[ClippedBgLine], room: int
) -> tuple[list[ClippedPolygon], list[ClippedBgLine]]:
    """Return the most extended areas and lines that fit in ``room`` bytes, in their original order."""
    sized: list[tuple[int, int, int]] = []  # (-extent, position, bytes)
    shapes = [*polygons, *bg_lines]
    for i, shape in enumerate(shapes):
        rec = _encode_mingr_geometry(shape.points, shape.code, ds_mask=0x1E, closed=i < len(polygons))
        if rec:
            sized.append((-_extent(shape.points), i, len(rec)))
    keep: set[int] = set()
    for _rank, i, size in sorted(sized):
        if size > room:
            break
        room -= size
        keep.add(i)
    n = len(polygons)
    return [p for i, p in enumerate(polygons) if i in keep], [b for i, b in enumerate(bg_lines, n) if i in keep]


def _assemble_parcel(
    pdata: ParcelData,
    routable: bool,
    start_link_id: int,
    country_codes: tuple[int, ...] | None,
    region_keys: tuple[int, ...],
    cross: Mapping[RoadEnd, int] | None = None,
    encoded_mls_out: list[EncodedMultiLinkInfo] | None = None,
    frame3_bytes: bytes = b"",
    frame4_bytes: bytes = b"",
) -> tuple[bytes, list[RoutableLink], int]:
    """Serialize a parcel as it is; raise ParcelTooLarge if it does not fit."""
    name_frame = build_name_frame(pdata.places, pdata.road_labels, pdata.shields)
    names = {_road_name(r) for r in pdata.roads} if routable else set()
    if pdata.road_names is not None:
        names &= pdata.road_names
    name_frame, name_refs = _add_road_names(name_frame, names)
    if pdata.level >= 10 and not pdata.roads and not routable:
        road_frame, links, next_lid = b"", [], start_link_id
    else:
        road_frame, links, next_lid = build_road_frame_with_links(
            pdata.roads,
            lvl_planning=max(pdata.level, 2) << 10,
            routable=routable,
            start_link_id=start_link_id,
            gx=pdata.gx,
            gy=pdata.gy,
            cross=cross,
            name_refs=name_refs,
            encoded_mls_out=encoded_mls_out,
        )
    bkgd_frame = build_background_frame(pdata.polygons, pdata.bg_lines, country_codes=country_codes)
    raw = _assemble_parcel_binary(
        pdata,
        road_frame,
        bkgd_frame,
        name_frame,
        region_keys,
        country_codes[0] if country_codes else None,
        frame3_bytes=frame3_bytes,
        frame4_bytes=frame4_bytes,
    )
    if len(raw) > MAX_PARCEL_BYTES:
        raise ParcelTooLarge(f"{len(raw):,} bytes exceed {MAX_PARCEL_BYTES:,}")
    return raw, links, next_lid


def _fit_parcel(
    pdata: ParcelData, routable: bool, start_link_id: int, country_codes: tuple[int, ...] | None, region_keys: tuple[int, ...]
) -> tuple[ParcelData, bytes, list[RoutableLink], int]:
    """Serialize a parcel, thinned out as little as needed; also return what is left of it.

    Small areas go first, then road shape, then as many names of small roads as needed, then the least important roads.
    Link IDs of discarded attempts are never used.
    """
    build = (routable, start_link_id, country_codes, region_keys)
    try:
        return pdata, *_assemble_parcel(pdata, *build)
    except ParcelTooLarge:
        pass
    places = sorted(pdata.places, key=lambda p: _PLACE_ORDER.index(p.place) if p.place in _PLACE_ORDER else 9)
    bare = replace(pdata, places=places[:MAX_PLACE_NAMES], road_labels=pdata.road_labels[:20], polygons=[], bg_lines=[])

    def room_with(roads: list[ClippedRoad], names: frozenset[str] | None = None) -> int:
        """Return the bytes that are left for the background, less than 0 if the roads do not fit."""
        try:
            size = len(_assemble_parcel(replace(bare, roads=roads, road_names=names or bare.road_names), *build)[0])
        except ParcelTooLarge:
            return -1
        return MAX_PARCEL_BYTES - size - 2 * LOG_SIZE  # slot headers and padding

    roads = pdata.roads
    if room_with(roads) < MIN_BACKGROUND_BYTES:
        roads = [r for r in (_thinned(r, ROAD_TOLERANCE) for r in roads) if len(r.points) >= 2]
    main_roads = [r for r in roads if r.dc >= 7 and r.routable]
    names, n_main = _names_by_importance(main_roads)

    def names_beside(roads: list[ClippedRoad], room: int) -> frozenset[str]:
        """Return the names of main roads, and as many others as leave that much room beside these roads."""
        more = range(n_main + 1, len(names) + 1)
        n_more = bisect.bisect_left(more, True, key=lambda n: room_with(roads, frozenset(names[:n])) < room)
        return frozenset(names[: n_main + n_more])

    short_of_names = routable and room_with(main_roads) < MIN_BACKGROUND_BYTES
    if short_of_names:
        bare = replace(bare, road_names=names_beside(main_roads, MIN_BACKGROUND_BYTES))
    if room_with(roads) < MIN_BACKGROUND_BYTES:
        if pdata.level >= DIVIDED_LEVEL:  # most pieces are too short to be seen; those a route may use count double
            ranked = sorted(range(len(roads)), key=lambda i: -_extent(roads[i].points) * (2 if roads[i].link_id else 1))
        else:
            ranked = _by_importance(roads)

        def fits(n: int) -> bool:
            return room_with([roads[i] for i in sorted(ranked[:n])]) >= MIN_BACKGROUND_BYTES

        n_kept = bisect.bisect_left(range(1, len(roads) + 1), True, key=lambda n: not fits(n))
        roads = [roads[i] for i in sorted(ranked[:n_kept])]
    if short_of_names:  # the names for the turn boxes matter more than small areas
        bare = replace(bare, road_names=names_beside(roads, MIN_BACKGROUND_BESIDE_NAMES))
    polygons, bg_lines = _largest_shapes(pdata.polygons, pdata.bg_lines, room_with(roads))
    fitted = replace(bare, roads=roads, polygons=polygons, bg_lines=bg_lines)
    return fitted, *_assemble_parcel(fitted, *build)


def build_parcel_bytes_with_links(
    pdata: ParcelData,
    *,
    routable: bool = False,
    start_link_id: int = 0x00010001,
    country_codes: tuple[int, ...] | None = None,
    region_key: int = 0x08000000,
) -> tuple[bytes, bool, list[RoutableLink], int]:
    """Serialize a ParcelData with density/size guard, returning links only from the final pass."""
    fitted, raw, links, next_lid = _fit_parcel(pdata, routable, start_link_id, country_codes, (region_key,))
    return raw, fitted is not pdata, links, next_lid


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


def build_parman(
    parcel_entries: dict[int, tuple[int, int]],
    n_parcels: int = 4096,
    quarters: Mapping[int, Sequence[tuple[int, int]]] | None = None,
    rg_entries: Mapping[int, tuple[int, int]] | None = None,
) -> tuple[bytes, int]:
    """Build parman_t table padded to 2048 B sector boundary.

    A parcel in quarters has the size 0 and, instead of an address, the word offset of a table with
    its south-west, south-east, north-west and north-east quarter. When ``rg_entries`` is non-empty,
    a second 4096-entry Route Guidance frame table is appended at ``rt_off_w = 0x3002``.
    """
    raw_sz = 4 + n_parcels * 6
    parcel_entries = dict(parcel_entries)
    rg_sz = n_parcels * 6 if rg_entries else 0
    rt_off_w = raw_sz // 2 if rg_entries else 0xFFFF
    tables = bytearray()
    for j, entries in sorted((quarters or {}).items()):
        parcel_entries[j] = (raw_sz + rg_sz + len(tables)) // 2, 0
        tables += struct.pack(">HH", 0x0100, 0xFFFF) + b"".join(struct.pack(">IH", *entry) for entry in entries)
    total_raw = raw_sz + rg_sz + len(tables)
    buf = bytearray(align_up(total_raw, SECTOR_SIZE))
    struct.pack_into(">HH", buf, 0, 0x0000, rt_off_w)
    for j in range(n_parcels):
        dsa, sz32 = parcel_entries.get(j, (0xFFFFFFFF, 0))
        struct.pack_into(">IH", buf, 4 + j * 6, dsa, sz32)
    if rg_entries:
        for j in range(n_parcels):
            rdsa, rsz32 = rg_entries.get(j, (0xFFFFFFFF, 0))
            struct.pack_into(">IH", buf, raw_sz + j * 6, rdsa, rsz32)
    if tables:
        buf[raw_sz + rg_sz : total_raw] = tables
    return bytes(buf), (total_raw + LOG_SIZE - 1) // LOG_SIZE


def _with_rg_addr(pbytes: bytes, rg_dsa: int, rg_sz32: int) -> bytes:
    """Patch rg_addr (+28) and rg_size (+32) in an L0 parcel header."""
    buf = bytearray(pbytes)
    struct.pack_into(">IH", buf, 28, rg_dsa, rg_sz32)
    return bytes(buf)


def _patch_frame4_fids(pbytes: bytes, fid_offset: int) -> bytes:
    """Shift local 1-based facility IDs in an L0 parcel's frame[4] by ``fid_offset``."""
    if fid_offset == 0:
        return pbytes
    nreg = struct.unpack_from(">H", pbytes, 34)[0]
    mfde_off = 36 + 4 * nreg
    f4_off_w, f4_sz_w = struct.unpack_from(">IH", pbytes, mfde_off + 4 * 6)
    if f4_off_w == 0xFFFFFFFF or f4_sz_w == 0:
        return pbytes
    buf = bytearray(pbytes)
    base = f4_off_w * 2
    pairs = struct.unpack_from(">H", buf, base + 34)[0]
    for i in range(pairs * 2):
        epos = base + 38 + i * 12
        if buf[epos + 4] != 0x02:
            continue
        fid = struct.unpack_from(">I", buf, epos + 6)[0] + fid_offset
        idx_extra = (struct.unpack_from(">H", buf, epos + 10)[0] + fid_offset) & 0xFFFF
        struct.pack_into(">IH", buf, epos + 6, fid, idx_extra)
    return bytes(buf)


def _with_neighbors(
    pbytes: bytes, key: tuple[int, int, int], placed: Mapping[tuple[int, int, int], tuple[int, int]]
) -> bytes:
    """Fill in the addresses of the 8 neighbouring parcels, clockwise from north, at the end of the parcel header."""
    level, gx, gy = key
    around = ((0, 1), (1, 1), (1, 0), (1, -1), (0, -1), (-1, -1), (-1, 0), (-1, 1))
    table = b"".join(struct.pack(">IH", *placed.get((level, gx + dx, gy + dy), (0xFFFFFFFF, 0))) for dx, dy in around)
    end = 2 * struct.unpack_from(">H", pbytes)[0]
    return pbytes[: end - len(table)] + table + pbytes[end:]


def _overall_parcel_bbox(
    tiled_parcels: Mapping[int, Mapping[tuple[int, int], ParcelData]],
    fallback: tuple[float, float, float, float] | None,
) -> tuple[float, float, float, float]:
    if fallback is not None:
        return fallback
    non_empty = [lvl for lvl, pmap in tiled_parcels.items() if pmap]
    if not non_empty:
        return (0.0, 0.0, 0.0, 0.0)
    finest = min(non_empty)
    spec = LEVEL_BY_ID[finest]
    min_lon, min_lat, max_lon, max_lat = 180.0, 90.0, -180.0, -90.0
    for key in tiled_parcels[finest]:
        pdata = new_parcel(finest, *key)
        min_lon = min(min_lon, pdata.ll_lon)
        min_lat = min(min_lat, pdata.ll_lat)
        max_lon = max(max_lon, pdata.ll_lon + spec.dlon)
        max_lat = max(max_lat, pdata.ll_lat + spec.dlat)
    return (min_lon, min_lat, max_lon, max_lat)


def _region_for_parcel(
    level: int,
    key: tuple[int, int],
    parcel_to_region: dict[tuple[int, int], int],
    partitions: list[RegionPartition],
) -> int:
    if level == 0:
        return parcel_to_region.get(key, 0)
    if not partitions:
        return 0
    spec = LEVEL_BY_ID[level]
    pdata = new_parcel(level, *key)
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


def _packed_parcel(pmap: Mapping[tuple[int, int], ParcelData], key: tuple[int, int], level: int | None = None) -> tuple | ParcelData:
    if key not in pmap and level is not None:
        return new_parcel(level, *key)
    return pmap.packed(key) if isinstance(pmap, ParcelMap) else pmap[key]


def _prepare_l0_parcel(task: tuple[Any, tuple[str, ...]]) -> tuple[int, bool, ParcelData, list[tuple]]:
    """Find the links of a Level-0 parcel that survive the density guard.

    Returns (country code, trimmed, the parcel with one road per link followed by the roads that are only
    drawn, link fields for _number_links).
    The provisional IDs have gaps, so the ID table in the parcel (ADDL[6]) has its largest possible size and
    the final pass always fits.
    """
    packed, countries = task
    pdata = unpack_parcel(packed)
    code = _parcel_country_code(pdata, countries)
    drawn = [road for road in pdata.roads if not road.routable]
    pieces = [
        (road, pts) for road in pdata.roads if road.routable for pts, _deltas in _partition_multilink_chunks(road.points)
    ]
    roads = [replace(road, points=pts, link_id=2 * i + 1) for i, (road, pts) in enumerate(pieces)] + drawn
    whole = replace(pdata, roads=roads)
    fitted, _raw, links, _next = _fit_parcel(whole, True, 1, (code,), (0,))
    trimmed = fitted is not whole
    road_of = {r.link_id: r for r in fitted.roads}
    kept = [road_of[lnk.link_id] for lnk in links]
    drawn = [r for r in fitted.roads if not r.routable]
    fitted = replace(fitted, roads=[replace(r, points=PointArray.of(r.points)) for r in kept + drawn])
    rows = [
        (PointArray.of(x.points).raw, x.rtype, x.oneway, x.name, x.link_type, x.speed, x.route_class, r.dc, r.top_level)
        for x, r in zip(links, kept)
    ]
    return code, trimmed, fitted, rows


@dataclass
class _NumberedParcels:
    """Level-0 parcels that are ready to be encoded with their final link IDs."""

    parcels: dict[tuple[int, int], tuple[int, bool, bytes, bytes, bytes, dict[RoadEnd, int]]] = field(default_factory=dict)
    links: dict[int, list[RoutableLink]] = field(default_factory=dict)  # by region
    style: dict[int, int] = field(default_factory=dict)  # link ID -> display class << 4 | coarsest map level


_AROUND_CORNER = ((-1, -1), (0, -1), (0, 0), (-1, 0))  # parcels at a grid corner, each next to the one before
_BORDER_SIDE = {(0, 1): 0, (1, 0): 1, (0, -1): 2, (-1, 0): 3}  # north, east, south, west


def _border_refs(ends: Mapping[tuple[int, int], Mapping[tuple[int, int], list[RoadEnd]]]) -> dict[tuple[int, int], dict[RoadEnd, int]]:
    """Return {parcel: references of its road ends to roads in the neighbouring parcels}.

    ``ends`` are the road ends on parcel borders: {global point: {parcel: road ends}}.
    """
    out: dict[tuple[int, int], dict[RoadEnd, int]] = {}
    for (x, y), by_parcel in ends.items():
        around = [(x // 4096 + dx, y // 4096 + dy) for dx, dy in _AROUND_CORNER]
        ring = [key for key in around if key in by_parcel]
        sides = [_BORDER_SIDE.get((b[0] - a[0], b[1] - a[1])) for a, b in zip(ring, ring[1:] + ring[:1])]
        if None in sides:  # parcels that only touch at the corner cannot refer to each other
            pairs = [(a, b) for a, b in zip(ring, ring[1:]) if (b[0] - a[0], b[1] - a[1]) in _BORDER_SIDE][:1]
            hops = [hop for a, b in pairs for hop in ((a, b), (b, a))]
        else:
            hops = list(zip(ring, ring[1:] + ring[:1]))
        mark = BORDER_JUNCTION if sum(map(len, by_parcel.values())) > 2 else 0
        for a, b in hops:
            side = _BORDER_SIDE[b[0] - a[0], b[1] - a[1]]
            out.setdefault(a, {})[max(by_parcel[a])] = mark | 0x20000000 | side << 26 | _conn_ref(min(by_parcel[b]))
    return out


def _number_links(
    l0_parcels: Mapping[tuple[int, int], ParcelData],
    parcel_to_region: dict[tuple[int, int], int],
    countries: tuple[str, ...],
    pool: WorkerPool,
) -> _NumberedParcels:
    """Fix the link IDs of all Level-0 roads in long-range order."""
    out = _NumberedParcels()
    found: dict[tuple[int, int], tuple[int, bool, bytes, list[RoutableLink]]] = {}
    style: list[int] = []
    keys = sorted(l0_parcels)
    tasks = ((_packed_parcel(l0_parcels, key), countries) for key in keys)
    for key, (code, trimmed, blob, rows) in zip(keys, pool.map(_prepare_l0_blob, tasks)):
        links = []
        for pts, rtype, oneway, name, link_type, speed, route_class, dc, top_level in rows:
            links.append(
                RoutableLink(
                    link_id=len(style),
                    points=PointArray(pts),
                    rtype=rtype,
                    oneway=oneway,
                    name=sys.intern(name) if name else name,
                    link_type=link_type,
                    speed=speed,
                    route_class=route_class,
                )
            )
            style.append(dc << 4 | top_level)
        found[key] = code, trimmed, blob, links
        out.links.setdefault(parcel_to_region[key], []).extend(links)

    islands = find_islands([lnk for lnks in out.links.values() for lnk in lnks])
    for lnks in out.links.values():
        lnks[:] = [lnk for lnk in lnks if lnk.link_id not in islands]
    assign_upper_classes(out.links)
    order = order_links(out.links)
    border: dict[tuple[int, int], dict[tuple[int, int], list[RoadEnd]]] = {}
    for key, (code, trimmed, blob, links) in found.items():
        ids, backs = array("I"), bytearray()
        n_of_class: Counter[int] = Counter()
        for lnk in links:
            old = lnk.link_id
            dc = style[old] >> 4
            if old in islands:
                ids.append(0)
                backs.append(False)
                n_of_class[dc] += 1
                continue
            lnk.link_id, back = order[old]
            out.style[lnk.link_id] = style[old]
            if back:
                lnk.points = PointArray.of(lnk.points[::-1])
                lnk.oneway = -lnk.oneway
            ids.append(lnk.link_id)
            backs.append(back)
            for node, pt in enumerate((lnk.points[0], lnk.points[-1])):
                if pt[0] % 4096 == 0 or pt[1] % 4096 == 0:
                    border.setdefault(pt, {}).setdefault(key, []).append((dc, n_of_class[dc], node))
            n_of_class[dc] += 1
        out.parcels[key] = code, trimmed, blob, ids.tobytes(), bytes(backs), {}
    for key, refs in _border_refs(border).items():
        out.parcels[key][-1].update(refs)
    return out


def _prepare_l0_blob(task: tuple[Any, tuple[str, ...]]) -> tuple[int, bool, bytes, list[tuple]]:
    code, trimmed, fitted, rows = _prepare_l0_parcel(task)
    return code, trimmed, pickle.dumps(fitted), rows


def _extract_road_frame(pbytes: bytes) -> bytes:
    """Return frame[0] (road frame) bytes from an assembled parcel binary."""
    nreg = struct.unpack_from(">H", pbytes, 34)[0]
    f0_off_w, f0_sz_w = struct.unpack_from(">IH", pbytes, 36 + 4 * nreg)
    if f0_off_w == 0xFFFFFFFF or f0_sz_w == 0:
        return b""
    return pbytes[f0_off_w * 2 : (f0_off_w + f0_sz_w) * 2]


def _encode_l0_parcel(
    task: tuple[Any, ...],
) -> tuple[bytes, list[HighwayEntry], bytes, int, int, int]:
    """Serialize a parcel of _number_links() with its final link IDs, optional frame[3], frame[4], and RG frame."""
    blob, code, region_key, ids, backs, cross = task[:6]
    facs: list[HighwayFacility] = task[6] if len(task) > 6 else []
    voice_map: dict[str, tuple[int, int]] | None = task[7] if len(task) > 7 else None
    tmc_stretches: Sequence[TmcStretch] = task[8] if len(task) > 8 else ()
    pdata: ParcelData = pickle.loads(blob)
    for road, link_id, back in zip(pdata.roads, array("I", ids), backs):
        road.link_id, road.routable = link_id, link_id != 0  # 0: cut off from the network, only drawn
        if back:
            road.points = road.points[::-1]
            road.oneway = -road.oneway
            road.limits = road.limits[::-1]
    encoded_mls: list[EncodedMultiLinkInfo] = []
    if facs or voice_map is not None or any(r.destination or r.destination_ref or r.junction_ref for r in pdata.roads):
        raw = _assemble_parcel(pdata, True, 0, (code,), (region_key,), cross, encoded_mls_out=encoded_mls)[0]
    else:
        raw = _assemble_parcel(pdata, True, 0, (code,), (region_key,), cross)[0]

    f4 = b""
    hwy_entries: list[HighwayEntry] = []
    if facs:
        hwy_entries, hwy_links, _ = match_highway_facilities_to_parcel(pdata, encoded_mls, facs, next_fid=1)
        if hwy_links:
            f4 = build_parcel_frame4(hwy_links)

    f3 = build_parcel_frame3(_extract_road_frame(raw), tmc_stretches) if tmc_stretches else b""
    f3_bytes = 0
    if f3 or f4:
        try:
            raw = _assemble_parcel(
                pdata, True, 0, (code,), (region_key,), cross, frame3_bytes=f3, frame4_bytes=f4
            )[0]
            f3_bytes = len(f3)
        except ParcelTooLarge:
            if f3 and f4:
                try:
                    raw = _assemble_parcel(
                        pdata, True, 0, (code,), (region_key,), cross, frame4_bytes=f4
                    )[0]
                except ParcelTooLarge:
                    hwy_entries = []
            elif f4:
                hwy_entries = []

    sp_stats = HighwayBuildStats()
    signposts = extract_parcel_signposts(pdata, encoded_mls, voice_map=voice_map, facilities=facs, stats=sp_stats)
    rg_bytes = build_rg_frame(pdata, signposts, country_code=code) if signposts else b""
    return raw, hwy_entries, rg_bytes, sp_stats.n_signposts, sp_stats.n_voiced_signposts, f3_bytes


def _quarter_of(pdata: ParcelData, column: int, row: int) -> ParcelData:
    """Cut a quarter out of a parcel."""
    x0, y0 = 2048 * column, 2048 * row
    box = (x0, y0, x0 + 2048, y0 + 2048)

    def pieces(line: Any) -> Iterator[Any]:
        for chain in clip_polyline(line.points, *box):
            points = quantize_polyline(chain, 0.0, min_total_len=0.0, preserve_endpoints=True)
            if points:
                yield replace(line, points=points)

    def inside(items: list[Any]) -> list[Any]:
        return [i for i in items if min(i.x, 4095) // 2048 == column and min(i.y, 4095) // 2048 == row]

    rings = ((p, _quantize_ccw_polygon(clip_polygon(p.points, *box), 0.0)) for p in pdata.polygons)
    return replace(
        pdata,
        quarter=(column, row),
        roads=[r for road in pdata.roads for r in pieces(road)],
        polygons=[replace(p, points=ring) for p, ring in rings if ring],
        bg_lines=[b for line in pdata.bg_lines for b in pieces(line)],
        places=inside(pdata.places),
        road_labels=inside(pdata.road_labels),
        shields=inside(pdata.shields),
    )


def _encode_map_parcel(
    task: tuple[Any, ...],
) -> tuple[bytes, bool, int]:
    """Serialize a parcel, or a quarter of it, without own links (plus optional TMC frame 3).

    ``linked`` are its roads from _linked_map_roads(), if any.
    """
    packed, countries, region_keys, linked, quarter = task[:5]
    tmc_stretches: Sequence[TmcStretch] = task[5] if len(task) > 5 else ()
    pdata = unpack_parcel(packed)
    codes = (_parcel_country_code(pdata, countries),) if countries else None
    if quarter is not None:
        pdata = _quarter_of(pdata if linked is None else replace(pdata, roads=[]), *quarter)
    if linked is not None:
        roads = []
        for has_ids, blob in linked:
            roads += [r if has_ids else replace(r, link_id=0, span=0, nodes=()) for r in pickle.loads(blob)]
        pdata = replace(pdata, roads=roads)
    fitted, raw, _links, _next = _fit_parcel(pdata, False, 1, codes, region_keys)
    f3_bytes = 0
    if tmc_stretches and fitted.level in TMC_FRAME3_LEVELS:
        f3 = build_parcel_frame3(_extract_road_frame(raw), tmc_stretches)
        if f3:
            try:
                raw = _assemble_parcel(fitted, False, 1, codes, region_keys, frame3_bytes=f3)[0]
                f3_bytes = len(f3)
            except ParcelTooLarge:
                pass
    return raw, fitted is not pdata, f3_bytes


def _map_roads_of_region(task: tuple[int, int, list[tuple]]) -> dict[tuple[int, int], bytes]:
    """Cut the links of one region into the parcels of a map level, or their quarters: {parcel: pickled roads}."""
    level, parts, rows = task
    scale = 2**level  # a parcel is that many Level-0 parcels wide
    size = 4096 * scale // parts
    width = 4096 // parts
    out: dict[tuple[int, int], list[ClippedRoad]] = {}
    for link_id, span, raw, rtype, oneway, link_type, dc in rows:
        points = list(PointArray(raw))
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        for gy in range(min(ys) // size, max(ys) // size + 1):
            for gx in range(min(xs) // size, max(xs) // size + 1):
                x0, y0 = gx % parts * width, gy % parts * width  # corner of the quarter in its parcel
                local = [((x - gx * size) / scale + x0, (y - gy * size) / scale + y0) for x, y in points]
                for chain in clip_polyline(local, x0, y0, x0 + width, y0 + width):
                    pts = quantize_polyline(chain, 3.0 if level == 2 else 6.0, min_total_len=0.0, preserve_endpoints=True)
                    pts = pts or [(round(chain[0][0]), round(chain[0][1]))]  # shorter than one unit here
                    roads = out.setdefault((gx, gy), [])
                    last = roads[-1] if roads else None
                    if (
                        last is not None
                        and (last.link_id or 0) + last.span + 1 == link_id
                        and last.points[-1] == pts[0]
                        and (last.dc, last.rtype, last.oneway) == (dc, rtype, oneway)
                        and len(last.points) + len(pts) < 400
                    ):
                        if len(pts) > 1:
                            last.nodes += ((len(last.points) - 1, last.span + 1),)
                            last.points += pts[1:]
                        last.span += 1 + span
                    elif len(pts) > 1:
                        roads.append(
                            ClippedRoad(
                                pts, dc, rtype, oneway, False, False, link_type=link_type, link_id=link_id, span=span
                            )
                        )
    return {key: pickle.dumps(roads) for key, roads in out.items()}


def _linked_map_roads(
    level: int,
    levels: list[Level],
    style: dict[int, int],
    pool: WorkerPool | None = None,
    parts: int = 1,
) -> dict[tuple[int, int], tuple[tuple[int, ...], list[tuple[bool, bytes]]]]:
    """Return {parcel: (regions, [(has link IDs, pickled roads)])} of a map level above 0.

    With ``parts`` = 2 the keys are quarters of parcels: (2 * gx + column, 2 * gy + row).

    The roads carry the link IDs of the routing level. Without them, or without the region of a road in the parcel
    header, the firmware cannot find that part of a route on the map and draws a straight line instead.
    """
    depth = level // 2 - 1

    def rows(lnks: list[RoutableLink]) -> list[tuple]:
        return [
            (x.link_id, x.span, PointArray.of(x.points).raw, x.rtype, x.oneway, x.link_type, style[x.link_id] >> 4)
            for x in sorted(lnks, key=lambda x: x.link_id)
        ]

    def shown(lnk: RoutableLink) -> bool:
        return style[lnk.link_id] & 15 >= level

    groups: list[tuple[bool, int]] = []
    if depth:  # roads that are shown here, but only routed on the levels below
        groups += [(False, r) for r in sorted(levels[0].links)]
    if depth < len(levels):
        groups += [(True, r) for r in sorted(levels[depth].links)]

    def links_of(linked: bool, region: int) -> list[RoutableLink]:
        if not linked:
            return [x for x in levels[0].links[region] if x.route_class < depth and shown(x)]
        return [x for x in levels[depth].links[region] if depth or x.route_class or shown(x)]

    found: dict[tuple[int, int], tuple[set[int], list[tuple[bool, bytes]]]] = {}
    tasks = ((level, parts, rows(links_of(*group))) for group in groups)
    for (linked, region), cut in zip(groups, (pool or WorkerPool(1)).map(_map_roads_of_region, tasks)):
        for key, blob in cut.items():
            regions, roads = found.setdefault(key, (set(), []))
            roads.append((linked, blob))
            if linked:
                regions.add(region)
    return {key: (tuple(sorted(regions)), roads) for key, (regions, roads) in found.items()}


def _region_above(region: int, level: int, hierarchy: list[Level]) -> int:
    """Return the region of a map level's routing level that contains a Level-2 region."""
    depth = max(level, 2) // 2 - 1
    if depth >= len(hierarchy):
        return 0  # the level has a single entry without data
    for below in hierarchy[:depth]:
        region = below.parent[region]
    return region


def _assemble_alldata_internal(
    tiled_parcels: Mapping[int, Mapping[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    countries: tuple[str, ...] = ("DE",),
    pois: bool = True,
    pool: WorkerPool | None = None,
    tmc: bytes = b"",
    highway_facilities: Sequence[HighwayFacility] = (),
    signpost_voice_map: Mapping[str, tuple[int, int]] | None = None,
    tmc_tables: Mapping[tuple[int, int], Sequence[Any]] | None = None,
    tmc_stats: TmcBuildStats | None = None,
) -> tuple[bytes, BuildStats, list[Level], list[RegionPartition]]:
    """Build ALLDATA.KWI; also return the routing graph (Level 2 first) and the regions for REGION.KWI.

    ``tmc`` is the database of build_tmc_database(), in whole sectors.
    """
    pool = pool or WorkerPool(1)
    stats = BuildStats(parcels_by_level={})
    hwy_stats = HighwayBuildStats()
    l0_parcels = tiled_parcels.get(0, {})
    overall = _overall_parcel_bbox(tiled_parcels, bbox)
    if routing and l0_parcels:
        partitions, parcel_to_region = partition_l0_parcels(l0_parcels, pool)
    else:
        partitions = [RegionPartition(region_idx=0, parcel_keys=sorted(l0_parcels), bbox=overall)]
        parcel_to_region = {k: 0 for k in l0_parcels}

    # Spatial bucket for highway facilities by L0 parcel (including 1-cell margin for nearby rest areas)
    facs_by_l0: dict[tuple[int, int], list[HighwayFacility]] = {}
    if highway_facilities and l0_parcels:
        l0_spec = LEVEL_BY_ID[0]
        for fac in highway_facilities:
            gx = int(math.floor((fac.lon - (-31.625)) / l0_spec.dlon))
            gy = int(math.floor((fac.lat - 0.0) / l0_spec.dlat))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    k = (gx + dx, gy + dy)
                    if k in l0_parcels:
                        facs_by_l0.setdefault(k, []).append(fac)

    vmap_dict = dict(signpost_voice_map) if signpost_voice_map else None
    all_hwy_entries: list[HighwayEntry] = []
    rg_blobs: dict[tuple[int, int, int], bytes] = {}

    block_groups: dict[tuple[int, int], list[tuple[tuple[int, int | None], int, int]]] = {}
    all_parcel_blobs: list[tuple[tuple[int, int, int], int, int, tuple[int, int | None], bytes]] = []
    hierarchy: list[Level] = []
    numbered = _NumberedParcels()
    tmc_stretches_all: list[TmcStretch] = []
    tmc_by_l0: dict[tuple[int, int], list[TmcStretch]] = {}
    if routing and l0_parcels:
        numbered = _number_links(l0_parcels, parcel_to_region, countries, pool)
        links_by_region = {p.region_idx: numbered.links.get(p.region_idx, []) for p in partitions}
        stats.routable_links = sum(len(x) for x in links_by_region.values())
        hierarchy = build_hierarchy(links_by_region, *l0_metric_scales(0.5 * (overall[1] + overall[3])))
        if tmc_tables:
            tmc_stretches_all = trace_tmc_stretches(tmc_tables, links_by_region, 0.5 * (overall[1] + overall[3]))
            for st in tmc_stretches_all:
                for pkey in st.l0_parcels:
                    tmc_by_l0.setdefault(pkey, []).append(st)
            if tmc_stats is not None:
                tmc_stats.stretches = len(tmc_stretches_all)

    def _tmc_buckets_for_level(level: int, parts: int) -> dict[tuple[int, int], list[TmcStretch]]:
        if not tmc_stretches_all or level not in TMC_FRAME3_LEVELS:
            return {}
        buckets: dict[tuple[int, int], list[TmcStretch]] = {}
        for st in tmc_stretches_all:
            cells_seen: set[tuple[int, int]] = set()
            for gx0, gy0 in st.l0_parcels:
                cell = ((gx0 * parts) >> level, (gy0 * parts) >> level)
                if cell not in cells_seen:
                    cells_seen.add(cell)
                    buckets.setdefault(cell, []).append(st)
        return buckets

    def encode_map_level(
        pmap: Mapping[tuple[int, int], ParcelData],
        level: int,
        keys: list[tuple[int, int]],
        regions: dict[tuple[int, int], int],
        parts: int,
    ) -> list[tuple[bytes, bool, int]]:
        """Serialize the parcels of a level without own links; with parts = 2 every one as four quarters."""
        has_regions = LEVEL_BY_ID[level].nrsize_words > 0
        linked = _linked_map_roads(level, hierarchy, numbered.style, pool, parts) if (hierarchy and has_regions) else {}
        tmc_buckets = _tmc_buckets_for_level(level, parts)

        def tasks() -> Iterator[tuple]:
            for key in keys:
                for row in range(parts):
                    for column in range(parts):
                        cell = (key[0] * parts + column, key[1] * parts + row)
                        found, roads = linked.get(cell, ((), None))
                        if has_regions:
                            found = found or (_region_above(regions[key], level, hierarchy),)
                            region_keys = tuple(max(level, 2) << 26 | region for region in found)
                        else:
                            region_keys = ()
                        yield (
                            _packed_parcel(pmap, key, level),
                            countries if routing else None,
                            region_keys,
                            roads,
                            None if parts == 1 else (column, row),
                            tmc_buckets.get(cell, ()),
                        )

        return list(pool.map(_encode_map_parcel, tasks()))

    levels_to_encode: dict[int, Mapping[tuple[int, int], ParcelData]] = dict(tiled_parcels)
    if routing and l0_parcels:
        # Firmware resolves route-link parcels at ALLDATA level = REGION level + 2
        # (L2->L4, L4->L6, L6->L8, L8->L10). Ensure every active routing level has a covering map level.
        for depth, hlevel in enumerate(hierarchy):
            if any(hlevel.links.values()):
                req_lvl = 2 * (depth + 1) + 2
                if req_lvl in LEVEL_BY_ID and req_lvl not in levels_to_encode:
                    levels_to_encode[req_lvl] = {}

    for level, pmap in sorted(levels_to_encode.items()):
        if level > 0 and l0_parcels:
            keys = sorted({*pmap, *((gx0 >> level, gy0 >> level) for gx0, gy0 in l0_parcels)})
        else:
            keys = sorted(pmap)
        stats.parcels_by_level[level] = len(keys)
        stats.total_parcels += len(keys)
        regions = {key: _region_for_parcel(level, key, parcel_to_region, partitions) for key in keys}
        level_bits = max(level, 2) << 26
        encoded: Iterator[tuple[bytes, bool, int]]
        if level == 0 and numbered.parcels:

            def l0_tasks() -> Iterator[tuple]:
                for key in keys:
                    code, _trimmed, blob, ids, backs, cross = numbered.parcels[key]
                    yield (
                        blob,
                        code,
                        level_bits | regions[key],
                        ids,
                        backs,
                        cross,
                        facs_by_l0.get(key, []),
                        vmap_dict,
                        tmc_by_l0.get(key, ()),
                    )

            trims = [numbered.parcels[key][1] for key in keys]
            l0_results = list(pool.map(_encode_l0_parcel, l0_tasks()))
            patched_l0: list[tuple[bytes, bool, int]] = []
            for key, (raw_p, local_entries, rg_bytes, n_sp, n_vsp, f3_sz), trimmed in zip(keys, l0_results, trims):
                if local_entries:
                    fid_offset = len(all_hwy_entries)
                    raw_p = _patch_frame4_fids(raw_p, fid_offset)
                    for ent in local_entries:
                        ent.fid += fid_offset
                        all_hwy_entries.append(ent)
                        hwy_stats.n_parcel_links += 1
                        if ent.kind_code == 0x0140:
                            hwy_stats.n_exits += 1
                        elif ent.kind_code == 0x0800:
                            hwy_stats.n_interchanges += 1
                        elif ent.fac_mask:
                            hwy_stats.n_rest_areas += 1
                        else:
                            hwy_stats.n_parking += 1
                if rg_bytes:
                    rg_blobs[(0, key[0], key[1])] = rg_bytes
                    hwy_stats.n_rg_frames += 1
                    hwy_stats.n_signposts += n_sp
                    hwy_stats.n_voiced_signposts += n_vsp
                    hwy_stats.rg_bytes += len(rg_bytes)
                patched_l0.append((raw_p, trimmed, f3_sz))
            encoded = iter(patched_l0)
        else:
            encoded = iter(encode_map_level(pmap, level, keys, regions, 1))
        parts = 1
        results = list(encoded)
        if level >= DIVIDED_LEVEL and any(trimmed for _pbytes, trimmed, _f3 in results):
            # As on the reference disc. All parcels of the level, so that the quarters only have quarters as neighbours
            parts = 2
            results = encode_map_level(pmap, level, keys, regions, parts)
        cells = [(gx * parts + i, gy * parts + j) for gx, gy in keys for j in range(parts) for i in range(parts)]
        for (cx, cy), (pbytes, trimmed, f3_sz) in zip(cells, results):
            stats.trimmed_parcels += trimmed
            stats.max_parcel_bytes = max(stats.max_parcel_bytes, len(pbytes))
            if f3_sz and tmc_stats is not None:
                tmc_stats.frame3_parcels += 1
                tmc_stats.frame3_bytes += f3_sz
            bsmr_idx, blk_idx, par_idx = locate_parcel(cx // parts, cy // parts, LEVEL_BY_ID[level])[:3]
            quarter = None if parts == 1 else 2 * (cy % 2) + cx % 2
            all_parcel_blobs.append(((level, cx, cy), bsmr_idx, blk_idx, (par_idx, quarter), pbytes))
        numbered.parcels.clear()

    active_bmt_dummy: dict[int, dict[int, tuple[int, int]]] = {}
    for _key, bsmr_idx, blk_idx, _par_idx, _pbytes in all_parcel_blobs:
        active_bmt_dummy.setdefault(bsmr_idx, {})[blk_idx] = (0, 0)

    pdmdh_sec_start = 3
    dummy_pdmdh = build_pdmdh(active_bmt_dummy)
    pdmdh_secs = len(dummy_pdmdh) // SECTOR_SIZE

    cur_byte_off = (pdmdh_sec_start + pdmdh_secs) * SECTOR_SIZE
    parcel_stream: list[bytes] = []
    placed: dict[tuple[int, int, int], tuple[int, int]] = {}
    for key3, bsmr_idx, blk_idx, par_idx, pbytes in all_parcel_blobs:
        placed[key3] = dsa, sz32 = encode_dsa(cur_byte_off), len(pbytes) // LOG_SIZE
        block_groups.setdefault((bsmr_idx, blk_idx), []).append((par_idx, dsa, sz32))
        cur_byte_off += len(pbytes)

    # Place L0 Route Guidance (RG) frames right after parcels (32-byte aligned)
    rg_placed_by_key: dict[tuple[int, int, int], tuple[int, int]] = {}
    rg_by_block: dict[tuple[int, int], dict[int, tuple[int, int]]] = {}
    rg_stream: list[bytes] = []
    for key3, bsmr_idx, blk_idx, (par_idx, quarter), _pbytes in all_parcel_blobs:
        if quarter is None and key3 in rg_blobs:
            rgb = rg_blobs[key3]
            rdsa, rsz32 = encode_dsa(cur_byte_off), len(rgb) // LOG_SIZE
            rg_placed_by_key[key3] = (rdsa, rsz32)
            rg_by_block.setdefault((bsmr_idx, blk_idx), {})[par_idx] = (rdsa, rsz32)
            rg_stream.append(rgb)
            cur_byte_off += len(rgb)

    for key3, *_place, pbytes in all_parcel_blobs:
        p = _with_neighbors(pbytes, key3, placed)
        if key3 in rg_placed_by_key:
            p = _with_rg_addr(p, *rg_placed_by_key[key3])
        parcel_stream.append(p)
    parcel_stream.extend(rg_stream)

    rem = cur_byte_off % SECTOR_SIZE
    if rem:
        pad = SECTOR_SIZE - rem
        parcel_stream.append(b"\x00" * pad)
        cur_byte_off += pad

    cur_sec = cur_byte_off // SECTOR_SIZE
    parman_stream = bytearray()
    active_bmt_slots: dict[int, dict[int, tuple[int, int]]] = {}

    bsmr_to_nparcels = {
        spec.bsmr_base + i: spec.parcels_per_block
        for spec in ALL_LEVEL_SPECS
        for i in range(spec.bsmr_count)
    }

    for (bsmr_idx, blk_idx), items in sorted(block_groups.items()):
        par_entries = {par_idx: (dsa, sz32) for (par_idx, quarter), dsa, sz32 in items if quarter is None}
        quarters: dict[int, list[tuple[int, int]]] = {}
        for (par_idx, quarter), dsa, sz32 in items:
            if quarter is not None:
                quarters.setdefault(par_idx, []).append((dsa, sz32))  # in the order of the quarters
        pm_bytes, pm_sz32 = build_parman(
            par_entries,
            n_parcels=bsmr_to_nparcels[bsmr_idx],
            quarters=quarters,
            rg_entries=rg_by_block.get((bsmr_idx, blk_idx)),
        )
        active_bmt_slots.setdefault(bsmr_idx, {})[blk_idx] = (cur_sec, pm_sz32)
        parman_stream.extend(pm_bytes)
        cur_sec += len(pm_bytes) // SECTOR_SIZE

    pdmdh_bytes = build_pdmdh(active_bmt_slots)
    assert len(pdmdh_bytes) == pdmdh_secs * SECTOR_SIZE

    hwy_db = b""
    if all_hwy_entries:
        raw_hwy = build_mhr18_database(all_hwy_entries)
        hwy_stats.mhr18_bytes = len(raw_hwy)
        hwy_db = raw_hwy.ljust(align_up(len(raw_hwy), SECTOR_SIZE), b"\x00")

    meta_bytes = build_metadata()
    mhr = bytearray(SECTOR_SIZE)
    for i in range(34):
        struct.pack_into(">IH12s", mhr, i * 18, 0xFFFFFFFF, 0, b"\x00" * 12)
    struct.pack_into(">IH12s", mhr, 0 * 18, pdmdh_sec_start << 8, len(pdmdh_bytes) // LOG_SIZE, b"\x00" * 12)
    if routing:
        struct.pack_into(">IH12s", mhr, 1 * 18, 0, 5, b"REGION.KWI\x00\x00")
        struct.pack_into(">IH12s", mhr, 2 * 18, 0, 4, b"INDEXDAT.KWI")
    if tmc:  # the record only covers the window that the unit loads at once
        window = encode_dsa(cur_sec * SECTOR_SIZE), WINDOW_BYTES // LOG_SIZE
        struct.pack_into(">IH12s", mhr, MHR_INDEX * 18, *window, b"")
        cur_sec += len(tmc) // SECTOR_SIZE
    if hwy_db:
        hwy_win = encode_dsa(cur_sec * SECTOR_SIZE), HWY_WINDOW_BYTES // LOG_SIZE
        struct.pack_into(">IH12s", mhr, HWY_MHR_INDEX * 18, *hwy_win, b"")
        cur_sec += len(hwy_db) // SECTOR_SIZE
    struct.pack_into(">IH12s", mhr, 29 * 18, 2 << 8, 34, b"\x00" * 12)
    if pois:
        struct.pack_into(">IH12s", mhr, 30 * 18, 0, 1, b"PCT2MNG.KWI\x00")

    del all_parcel_blobs
    body = [mhr, meta_bytes, pdmdh_bytes, *parcel_stream, parman_stream, tmc, hwy_db]
    out = b"".join([build_datavol(title=title, bbox=bbox, data_version=content_version(body)), *body])
    stats.alldata_bytes = len(out)
    if all_hwy_entries or hwy_stats.n_rg_frames:
        stats.highway_stats = hwy_stats
    return out, stats, hierarchy, partitions


def write_alldata(
    tiled_parcels: Mapping[int, Mapping[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    country: str = "auto",
    pois: bool = True,
) -> tuple[bytes, BuildStats]:
    """Assemble complete uncompressed ALLDATA.KWI binary."""
    alldata, stats, _hierarchy, _partitions = _assemble_alldata_internal(
        tiled_parcels,
        title=title,
        bbox=bbox,
        routing=routing,
        countries=map_countries(None, _overall_parcel_bbox(tiled_parcels, bbox), country),
        pois=pois,
    )
    return alldata, stats


def build_spw_cfg(codes: Iterable[int]) -> bytes:
    """Build SPW.CFG: the countries (firmware codes) and road types whose speed limits the RNS-E shows.

    Without an entry for the country it never reads the limits of a road.
    """
    codes = sorted(set(codes))
    all_road_types = 0x3FFF
    return struct.pack(">BHB", len(codes), 2, 4) + b"".join(struct.pack(">HH", c, all_road_types) for c in codes)


def build_kiwi_disc_files(
    tiled_parcels: Mapping[int, Mapping[tuple[int, int], ParcelData]],
    title: str = "OSM2RNSE",
    bbox: tuple[float, float, float, float] | None = None,
    routing: bool = True,
    country: str = "auto",
    dataset: OsmDataset | None = None,
    pois: bool = True,
    pool: WorkerPool | None = None,
    enable_tmc: bool = True,
    tmc_lcl_path: str | Path | None = None,
    address_search: bool = True,
    enable_highway_mode: bool = True,
    enable_sds: bool = True,
    signpost_voice_map: Mapping[str, tuple[int, int]] | None = None,
) -> tuple[bytes, dict[str, bytes], BuildStats]:
    """Build ALLDATA.KWI plus routing/index/VERPARA sidecar files (REGION.KWI, INDEXDAT.KWI, IDX/*.IDX, VERPARA.KWI).

    ``enable_tmc`` adds the texts and places for RDS-TMC messages, from the tags of ``dataset`` and from the location
    code list ``tmc_lcl_path``, see read_location_list().
    ``enable_highway_mode`` emits ``mhr[18]`` and L0 ``frame[4]`` for Highway Mode splitscreen (exits, rest areas,
    parking, minute timers) plus L0 ``RG`` signpost frames (with optional spoken destination pointers from
    ``signpost_voice_map``).
    """
    overall_bbox = _overall_parcel_bbox(tiled_parcels, bbox)
    countries = map_countries(dataset, overall_bbox, country)
    tmc, tmc_stats, tmc_tables = b"", None, {}
    if enable_tmc:
        listed = read_location_list(tmc_lcl_path) if tmc_lcl_path else []
        tmc, tmc_stats, tmc_tables = build_tmc_database_with_tables(dataset, listed)
    hwy_facs = dataset.highway_facilities if (enable_highway_mode and dataset is not None) else ()
    alldata, stats, hierarchy, partitions = _assemble_alldata_internal(
        tiled_parcels,
        title=title,
        bbox=overall_bbox,
        routing=routing,
        countries=countries,
        pois=pois,
        pool=pool,
        tmc=tmc,
        highway_facilities=hwy_facs,
        signpost_voice_map=signpost_voice_map,
        tmc_tables=tmc_tables if tmc else None,
        tmc_stats=tmc_stats,
    )
    stats.tmc_stats = tmc_stats
    extra_files: dict[str, bytes] = {}
    if routing:
        extra_files["SPW.CFG"] = build_spw_cfg([COUNTRIES[iso].code for iso in countries])
    if pois:
        custom_icons = (
            {s.ctgy: s.icon for s in getattr(dataset, "custom_poi_sets", ())}
            if dataset is not None
            else {}
        )
        extra_files["VERPARA.KWI"] = build_verpara_kwi(custom_icons=custom_icons or None)
        extra_files["PCT2MNG.KWI"] = _add_maneuver_files(build_pct2mng_kwi())
        extra_files["EXPCTVGA.KWI"] = build_expctvga_kwi()
        extra_files["PCTVGA.KWI"] = build_pctvga_kwi()

    if routing:
        links_by_region = hierarchy[0].links if hierarchy else {}
        region_bytes, reg_stats = build_region_kwi(links_by_region, partitions, overall_bbox, hierarchy)
        del hierarchy  # its node tables take more memory than the search indexes that follow
        stats.region_stats = reg_stats
        extra_files["REGION.KWI"] = region_bytes
        extra_files["IDX/ZONESEL.IDX"] = build_zonesel_idx([COUNTRIES[iso] for iso in countries])
        include_poi_idx = bool(pois and dataset is not None)
        include_addr_idx = bool(address_search and dataset is not None)
        itsdt_paths: tuple[str, ...] = ()
        if include_addr_idx or include_poi_idx:
            region_links = main_network([lnk for lst in links_by_region.values() for lnk in lst])
            if include_addr_idx:
                sds_collector: dict[str, tuple[list[bytes], dict[bytes, list[bytes]]]] | None = (
                    {} if enable_sds else None
                )
                addr_files, addr_stats = build_address_index_files(
                    dataset, countries, links=region_links, sds_collector=sds_collector
                )
                extra_files.update(addr_files)
                stats.address_stats = addr_stats
                itsdt_paths = tuple(f.replace("/", "\\") for f in addr_files if f.startswith("IDX/ITSDT"))
                if enable_sds:
                    sds_files, sds_stats = build_sds_files(dataset, countries, precollected=sds_collector)
                    extra_files.update(sds_files)
                    stats.sds_stats = sds_stats
            if include_poi_idx:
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
            if (include_addr_idx or include_poi_idx)
            else build_indexdat_kwi(overall_bbox)
        )
    return alldata, extra_files, stats
