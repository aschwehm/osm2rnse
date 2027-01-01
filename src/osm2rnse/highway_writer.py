"""Clean-room KIWI Highway Mode (mhr[18] + L0 frame[4]) and Route Guidance Signposts (RG frame).

Binary layouts derived from clean-room analysis of RNS-E 193 navigation discs (see
docs/formats/HIGHWAY_AND_SIGNPOSTS.md):

- ``ALLDATA.KWI`` ``mhr[18]``: global highway facility database (exits, rest areas,
  parking, interchanges) with POI category bitmask and exit-number string table.
- ``ALLDATA.KWI`` L0 parcel ``frame[4]`` (``EXT[1]``, magic ``0xAF540100``): maps L0
  motorway MultiLink segments ``(dir, dc, ml_idx, seg_idx)`` to ``mhr[18]`` facility IDs.
  When present along an active motorway route, the RNS-E automatically switches the left
  splitscreen to Highway Mode with stacked exit/rest/parking boxes and minute timers.
- ``ALLDATA.KWI`` Route Guidance (``RG``) frame (referenced by L0 parcel header ``+0x1C``
  and L0 ``parman`` route table at ``rt_off_w = 0x3002``): stores per-link signpost
  destinations, road refs, exit numbers, and optional ``(DSA, size_32B)`` pointers to
  CD-ROM XA ADPCM spoken destination clips appended to ``VOICEDAT.KWI``.
"""

from __future__ import annotations

import math
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from osm2rnse.kiwi_geo import LEVEL_BY_ID, ClippedRoad, ParcelData
from osm2rnse.osm_reader import HighwayFacility, OsmDataset
from osm2rnse.verpara_writer import MID_BYTES

HWY_MHR_INDEX = 18
HWY_WINDOW_BYTES = 64  # mhr[18] sz32 = 2 (covers 48-byte header)
HWY_FRAME_INDEX = 4  # EXT[1] in L0 parcel mfde_t[6]
HWY_FRAME4_MAGIC = 0xAF540100

HWY_TYPE_EXIT = 0x0140  # Exit / Ausfahrt (exit icon + exit number string)
HWY_TYPE_REST = 0x0200  # Parking / Rest area / Service area (P + Restaurant/Fuel icons)
HWY_TYPE_INTERCHANGE = 0x0800  # Motorway interchange / Autobahnkreuz / Autobahndreieck

# Facility category codes listed in mhr[18] header; MSB bit (31 - idx) in r2.fac_mask.
# Matches VERPARA.KWI POI categories: 0x1080 = Restaurant, 0x3200 = Fuel station.
HWY_CATEGORY_CODES: tuple[int, ...] = (0x1080, 0x3200)
HWY_MASK_RESTAURANT = 1 << 31  # bit 0 -> 0x1080
HWY_MASK_FUEL = 1 << 30  # bit 1 -> 0x3200

_LOG_SIZE = 32

_LATIN1_REPLACE = str.maketrans(
    {
        "–": "-",
        "—": "-",
        "’": "'",
        "‘": "'",
        "„": '"',
        "“": '"',
        "”": '"',
        "…": "...",
    }
)


def _to_latin1_upper(text: str) -> bytes:
    cleaned = text.strip().translate(_LATIN1_REPLACE).upper()
    return cleaned.encode("latin1", errors="ignore")


def normalize_signpost_name(text: str) -> str:
    """Normalize a signpost destination city/place name to clean uppercase Latin-1."""
    return _to_latin1_upper(text).decode("latin1").strip()


def _encode_geonum(deg: float) -> bytes:
    sign = 0x800000 if deg < 0 else 0
    val = int(round(abs(deg) * 3600.0 * 8.0)) & 0x7FFFFF
    raw = sign | val
    return bytes(((raw >> 16) & 0xFF, (raw >> 8) & 0xFF, raw & 0xFF))


def _encode_pid(lat: float, lon: float) -> bytes:
    return _encode_geonum(lat) + b"\x00" + _encode_geonum(lon) + b"\x00"


def encode_link_ref(dc: int, ml_idx: int, seg_idx: int, direction: int = 0) -> int:
    """Encode a KIWI L0 MultiLink segment reference.

    ``direction``: 0 = undirected (used in RG frame), 1 = along node order (``0x40000000``),
    2 = against node order (``0x80000000``).
    """
    return ((direction & 0x3) << 30) | ((dc & 0xF) << 21) | ((ml_idx & 0xFFF) << 9) | (seg_idx & 0x1FF)


@dataclass(slots=True)
class HighwayEntry:
    """One facility record in ``ALLDATA.KWI`` ``mhr[18]``."""

    fid: int  # 1-based facility ID
    kind_code: int  # HWY_TYPE_EXIT, HWY_TYPE_REST, HWY_TYPE_INTERCHANGE
    lat: float
    lon: float
    exit_ref: str | None = None
    fac_mask: int = 0
    w16_flag: int = 0


@dataclass(slots=True)
class ParcelHighwayLink:
    """One entry in an L0 parcel's ``frame[4]`` (``0xAF540100``)."""

    link_ref: int  # encode_link_ref(dc, ml_idx, seg_idx, dir)
    fid: int  # 1-based facility ID in mhr[18]
    idx_extra: int  # 1-based r2 index (equals fid when 1 r2 per r1)


@dataclass(slots=True)
class SignpostItem:
    """One display/spoken element of a Route Guidance signpost."""

    item_kind: str  # "dest", "ref", "exit"
    text: str
    voice_dsa: int | None = None
    voice_sz32: int = 0


@dataclass(slots=True)
class SignpostRecord:
    """One incoming-link signpost entry in an L0 parcel's ``RG`` frame."""

    in_link: int  # encode_link_ref(dc, ml_idx, seg_idx, direction=0)
    dir_bits: int  # 1 = along, 2 = against
    items: tuple[SignpostItem, ...]


@dataclass(slots=True)
class EncodedMultiLinkInfo:
    """Metadata for one encoded L0 MultiLink, used to link frame[4] and RG signposts."""

    dc: int
    ml_idx: int
    road: ClippedRoad


@dataclass
class HighwayBuildStats:
    """Summary counters for Highway Mode and Route Guidance signposts."""

    n_exits: int = 0
    n_rest_areas: int = 0
    n_parking: int = 0
    n_interchanges: int = 0
    n_parcel_links: int = 0
    n_rg_frames: int = 0
    n_signposts: int = 0
    n_voiced_signposts: int = 0
    mhr18_bytes: int = 0
    rg_bytes: int = 0


def _encode_hwy_string(text: str) -> bytes:
    """Encode a doubled Latin-1 string record used in mhr[18] sec2 tail and RG sec2."""
    raw = _to_latin1_upper(text)
    if not raw:
        return b""
    if len(raw) % 2:
        raw += b"\x00"
    wlen = len(raw) // 2
    if wlen > 255:
        raw = raw[:510]
        wlen = 255
    return struct.pack(">BBBB", 0x20, wlen, wlen, 0x00) + raw + raw


def build_mhr18_database(entries: Sequence[HighwayEntry]) -> bytes:
    """Build the ``ALLDATA.KWI`` ``mhr[18]`` Highway Mode facility database."""
    if not entries:
        return b""

    ordered = sorted(entries, key=lambda e: e.fid)[:65535]
    n_rec = len(ordered)
    cat_bytes = struct.pack(f">{len(HWY_CATEGORY_CODES)}H", *HWY_CATEGORY_CODES)
    hdr_words = 24  # 48 bytes
    sec1_off_w = hdr_words + len(HWY_CATEGORY_CODES)

    # Build sec2 records (86 bytes = 43 words each) and sec2 tail string pool.
    # Firmware 0x1c6c564 seeks to mhr18_base + sec2_off + r2.str_off_w * 2 (relative to Sec2 start,
    # NOT relative to the tail start!), so str_off_w includes tail_off_w.
    tail_off_w = (8 + n_rec * 86) // 2
    tail = bytearray()
    tail_cache: dict[str, int] = {}
    sec2_recs = bytearray()
    sec1_recs = bytearray()

    s2_cur_w = 4  # 8-byte sec2 header: u32 tail_off_w, u32 tail_sz_w
    for idx0, ent in enumerate(ordered, start=1):
        str_off_w = 0xFFFFFFFF
        if ent.exit_ref:
            key = _to_latin1_upper(ent.exit_ref).decode("latin1")
            if key:
                if key not in tail_cache:
                    tail_cache[key] = tail_off_w + len(tail) // 2
                    tail.extend(_encode_hwy_string(key))
                str_off_w = tail_cache[key]

        fid16 = ent.fid & 0xFFFF
        # r1 (36 bytes): 6B zero, 3x u16 fid, 12B 0xFF, u32 s2_off_w, u16 1, u16 0, u32 0xFFFFFFFF
        sec1_recs.extend(
            struct.pack(
                ">HHH HHH 6H I HH I",
                0, 0, 0,
                fid16, fid16, fid16,
                0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF, 0xFFFF,
                s2_cur_w,
                1,
                0,
                0xFFFFFFFF,
            )
        )

        # r2 (86 bytes = 43 words)
        r2 = bytearray(86)
        struct.pack_into(">HHI", r2, 0, ent.kind_code, idx0 & 0xFFFF, str_off_w)
        r2[8:28] = b"\xFF" * 20
        struct.pack_into(">H", r2, 32, ent.w16_flag)
        struct.pack_into(">II", r2, 40, ent.fac_mask, ent.fid)
        r2[48:56] = b"\xFF" * 8
        struct.pack_into(">HIHI", r2, 56, 0, 0xFFFFFFFF, 0, 0xFFFFFFFF)
        struct.pack_into(">IHH", r2, 68, 0, 0xFFFF, 0)
        r2[76:84] = _encode_pid(ent.lat, ent.lon)
        struct.pack_into(">H", r2, 84, 0x0092)
        sec2_recs.extend(r2)
        s2_cur_w += 43

    sec1_sz_w = (4 + len(sec1_recs)) // 2
    sec1 = struct.pack(">I", sec1_sz_w) + sec1_recs

    tail_off_w = (8 + len(sec2_recs)) // 2
    tail_sz_w = len(tail) // 2
    sec2 = struct.pack(">II", tail_off_w, tail_sz_w) + sec2_recs + tail
    sec2_off_w = sec1_off_w + sec1_sz_w
    sec2_sz_w = len(sec2) // 2

    hdr = struct.pack(
        ">HHHHH I H H I I I II H II",
        hdr_words,
        0,
        hdr_words,
        len(HWY_CATEGORY_CODES),
        min(n_rec, 0xFFFF),
        n_rec,
        0,
        sec1_off_w,
        sec1_sz_w,
        sec2_off_w,
        sec2_sz_w,
        0xFFFFFFFF,
        0,
        0,
        0xFFFFFFFF,
        0,
    )
    assert len(hdr) == 48
    out = bytearray(hdr + cat_bytes + sec1 + sec2)
    while len(out) % _LOG_SIZE:
        out.append(0)
    return bytes(out)


def build_parcel_frame4(links: Sequence[ParcelHighwayLink], mid: bytes = MID_BYTES) -> bytes:
    """Build L0 parcel ``frame[4]`` (``EXT[1]``, magic ``0xAF540100``)."""
    if not links:
        return b""
    ordered = sorted(links, key=lambda x: (x.link_ref & 0x01FFFFFF, x.link_ref >> 30, x.fid))
    # Firmware 0x1c7f93c shifts the u16 count at +34 left by 1 (looping 2 * pairs 12-byte entries).
    # Pad odd counts with a zero 12-byte sentinel (byte +4 == 0 != 2, skipped cleanly).
    pairs = (len(ordered) + 1) // 2
    # 38-byte header: MID (12B), AF540100 (4B), 16B fixed, 000b, pairs, 0006 (6B)
    hdr = (
        mid
        + struct.pack(">I", HWY_FRAME4_MAGIC)
        + bytes.fromhex("000bffff0000ffffffff000000000000")
        + struct.pack(">HHH", 0x000B, pairs, 6)
    )
    assert len(hdr) == 38
    body = b"".join(struct.pack(">IHIH", lnk.link_ref, 0x0200, lnk.fid, lnk.idx_extra & 0xFFFF) for lnk in ordered)
    if len(ordered) % 2:
        body += b"\x00" * 12
    return hdr + body


def build_rg_frame(
    pdata: ParcelData,
    records: Sequence[SignpostRecord],
    country_code: int | None = None,
) -> bytes:
    """Build a Route Guidance (``RG``) frame for one L0 parcel."""
    if not records:
        return b""

    # Build deduplicated Sec2 item pool first so we know each item's word offset in Sec2
    s2_body = bytearray()
    s2_offsets: dict[tuple[str, int | None, int], int] = {}
    s2_count = 0

    def intern_item(it: SignpostItem) -> int:
        nonlocal s2_count
        norm = normalize_signpost_name(it.text)
        key = (norm, it.voice_dsa, it.voice_sz32)
        if key in s2_offsets:
            return s2_offsets[key]
        raw = norm.encode("latin1", errors="ignore")
        if len(raw) % 2:
            raw += b"\x00"
        wlen = min(len(raw) // 2, 255)
        raw = raw[: wlen * 2]
        has_voice = it.voice_dsa is not None and it.voice_sz32 > 0
        flg = 0x30 if has_voice else 0x20
        off_w = 4 + len(s2_body) // 2  # 4-word Sec2 header precedes s2_body
        s2_body.extend(struct.pack(">BBBB", flg, wlen, wlen, 0x00))
        s2_body.extend(raw)
        s2_body.extend(raw)
        if has_voice:
            s2_body.extend(struct.pack(">HHIH", 0x0000, 0x0014, it.voice_dsa, it.voice_sz32 & 0xFFFF))
        s2_offsets[key] = off_w
        s2_count += 1
        return off_w

    # Build Sec1 records (sorted by in_link)
    sec1 = bytearray()
    for rec in sorted(records, key=lambda r: r.in_link):
        items = rec.items[:7]  # 3-bit count field in w0
        if not items:
            continue
        sp_off_w = len(sec1) // 2 + 6  # 6 words: rec_w, flags, in_link(2w), sp_off_w, count(1)
        dir_bit = 0x0080 if rec.dir_bits == 2 else 0x0040
        w0 = ((rec.dir_bits & 0x3) << 14) | ((len(items) & 0x7) << 11)
        sp_payload = bytearray(struct.pack(">HH", w0, 0x3F80))
        for it in items:
            if it.item_kind == "ref":
                ihdr = 0xD101 | dir_bit
            elif it.item_kind == "exit":
                ihdr = 0x9111 | dir_bit
            else:
                ihdr = 0x3101 | dir_bit
            ioff_w = intern_item(it)
            sp_payload.extend(struct.pack(">HI", ihdr, ioff_w))
        rec_w = 6 + len(sp_payload) // 2
        sec1.extend(struct.pack(">HHIHH", rec_w, 0x0200, rec.in_link, sp_off_w, 1))
        sec1.extend(sp_payload)

    if not sec1:
        return b""

    # Pad Sec1 and Sec2 to 4-byte boundaries (RG header sizes are in 4-byte units!)
    if len(sec1) % 4:
        sec1.extend(b"\x00" * (4 - len(sec1) % 4))
    sec2 = bytearray(struct.pack(">HHHH", 0x0004, 0x0001, 0x0004, s2_count) + s2_body)
    if len(sec2) % 4:
        sec2.extend(b"\x00" * (4 - len(sec2) % 4))

    spec = LEVEL_BY_ID[pdata.level]
    pmcode = spec.pmcode if country_code is None else (country_code << 24) | (spec.pmcode & 0xFFFFFF)
    llcode = ((pdata.py & 0xFF) << 8) | (pdata.px & 0xFF)
    sec1_off_w = 0x10  # 32-byte RG header
    sec2_off_w = sec1_off_w + len(sec1) // 2

    hdr = (
        struct.pack(">H", 0x0010)
        + _encode_pid(pdata.ll_lat, pdata.ll_lon)
        + struct.pack(
            ">HHIHIHIH",
            llcode,
            0x8011,
            pmcode,
            0x00FA,
            sec1_off_w,
            len(sec1) // 4,
            sec2_off_w,
            len(sec2) // 4,
        )
    )
    assert len(hdr) == 32
    out = bytearray(hdr + sec1 + sec2)
    while len(out) % _LOG_SIZE:
        out.append(0)
    return bytes(out)


def _dist_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    cos_lat = math.cos(math.radians(0.5 * (lat1 + lat2)))
    dx = (lon2 - lon1) * 111_320.0 * cos_lat
    dy = (lat2 - lat1) * 111_320.0
    return math.hypot(dx, dy)


def _seg_dist_and_pos(
    px: float, py: float, x0: float, y0: float, x1: float, y1: float
) -> float:
    vx, vy = x1 - x0, y1 - y0
    l2 = vx * vx + vy * vy
    if l2 <= 1e-12:
        return math.hypot(px - x0, py - y0)
    t = max(0.0, min(1.0, ((px - x0) * vx + (py - y0) * vy) / l2))
    return math.hypot(px - (x0 + t * vx), py - (y0 + t * vy))


def _parcel_xy(pdata: ParcelData, lon: float, lat: float) -> tuple[float, float]:
    spec = LEVEL_BY_ID[pdata.level]
    return (
        (lon - pdata.ll_lon) / spec.dlon * 4096.0,
        (lat - pdata.ll_lat) / spec.dlat * 4096.0,
    )


def _ml_segment_spans(road: ClippedRoad) -> list[tuple[int, int, int]]:
    """Return ``[(seg_idx, pt_start, pt_end), ...]`` for each link in a MultiLink."""
    marks = [0, *(n for n, _ in road.nodes), len(road.points) - 1]
    return [(i, marks[i], marks[i + 1]) for i in range(len(marks) - 1) if marks[i + 1] > marks[i]]


def match_highway_facilities_to_parcel(
    pdata: ParcelData,
    encoded_mls: Sequence[EncodedMultiLinkInfo],
    facilities: Sequence[HighwayFacility],
    next_fid: int,
    stats: HighwayBuildStats | None = None,
) -> tuple[list[HighwayEntry], list[ParcelHighwayLink], int]:
    """Match OSM highway facilities inside/near ``pdata`` to its L0 DC[12] motorway MultiLinks."""
    if not facilities:
        return [], [], next_fid

    # Only match against main motorway carriageways (DC[12], not ramps)
    mway_mls = [m for m in encoded_mls if m.dc == 12 and m.road.link_type != 5]
    if not mway_mls:
        return [], [], next_fid

    spec = LEVEL_BY_ID[pdata.level]
    cos_lat = math.cos(math.radians(pdata.ll_lat + 0.5 * spec.dlat))
    m_per_x = spec.dlon * 111_320.0 * cos_lat / 4096.0
    m_per_y = spec.dlat * 111_320.0 / 4096.0

    entries: list[HighwayEntry] = []
    links: list[ParcelHighwayLink] = []
    used_link_refs: set[int] = set()

    for fac in facilities:
        fx, fy = _parcel_xy(pdata, fac.lon, fac.lat)
        if not (-256.0 <= fx <= 4352.0 and -256.0 <= fy <= 4352.0):
            continue
        max_m = 60.0 if fac.kind in ("exit", "interchange") else 260.0
        # Find nearest segment per direction (1=along, 2=against)
        best_by_dir: dict[int, tuple[float, int, int, int]] = {}
        for m in mway_mls:
            pts = m.road.points
            if m.road.oneway == -1:
                dirs = (2,)
            elif m.road.oneway == 1:
                dirs = (1,)
            else:
                dirs = (1, 2)
            for seg_idx, s0, s1 in _ml_segment_spans(m.road):
                dmin = 1e9
                for k in range(s0, s1):
                    d = _seg_dist_and_pos(
                        fx * m_per_x,
                        fy * m_per_y,
                        pts[k][0] * m_per_x,
                        pts[k][1] * m_per_y,
                        pts[k + 1][0] * m_per_x,
                        pts[k + 1][1] * m_per_y,
                    )
                    if d < dmin:
                        dmin = d
                if dmin <= max_m:
                    for d_code in dirs:
                        prev = best_by_dir.get(d_code)
                        if prev is None or dmin < prev[0]:
                            best_by_dir[d_code] = (dmin, m.dc, m.ml_idx, seg_idx)

        if not best_by_dir:
            continue

        # For exit nodes sitting directly on one carriageway, only attach to the closest direction
        # unless both carriageways are within 20 m of each other.
        if fac.kind in ("exit", "interchange") and len(best_by_dir) == 2:
            d1, d2 = best_by_dir[1][0], best_by_dir[2][0]
            if abs(d1 - d2) > 12.0:
                keep = 1 if d1 < d2 else 2
                best_by_dir = {keep: best_by_dir[keep]}

        if fac.kind == "exit":
            kind_code = HWY_TYPE_EXIT
            fac_mask = 0
        elif fac.kind == "interchange":
            kind_code = HWY_TYPE_INTERCHANGE
            fac_mask = 0
        else:
            kind_code = HWY_TYPE_REST
            fac_mask = (HWY_MASK_RESTAURANT if fac.has_restaurant else 0) | (HWY_MASK_FUEL if fac.has_fuel else 0)

        for d_code, (_dmin, dc, ml_idx, seg_idx) in sorted(best_by_dir.items()):
            # Firmware 0x1d03824..0x1d03830 adds +1 to the low 9-bit node/segment index
            # when travelling along MultiLink node order (dir=1 / 0x40000000 -> exit node seg_idx + 1),
            # and +0 when travelling against node order (dir=2 / 0x80000000 -> exit node seg_idx).
            node_idx = seg_idx + 1 if d_code == 1 else seg_idx
            lref = encode_link_ref(dc, ml_idx, node_idx, direction=d_code)
            if lref in used_link_refs:
                continue
            used_link_refs.add(lref)
            fid = next_fid
            next_fid += 1
            entries.append(
                HighwayEntry(
                    fid=fid,
                    kind_code=kind_code,
                    lat=fac.lat,
                    lon=fac.lon,
                    exit_ref=fac.ref if kind_code == HWY_TYPE_EXIT else None,
                    fac_mask=fac_mask,
                )
            )
            links.append(ParcelHighwayLink(link_ref=lref, fid=fid, idx_extra=fid))
            if stats is not None:
                stats.n_parcel_links += 1
                if fac.kind == "exit":
                    stats.n_exits += 1
                elif fac.kind == "interchange":
                    stats.n_interchanges += 1
                elif fac.kind == "parking":
                    stats.n_parking += 1
                else:
                    stats.n_rest_areas += 1

    return entries, links, next_fid


def _split_signpost_values(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for part in raw.replace("|", ";").split(";"):
        norm = normalize_signpost_name(part)
        if norm and norm not in out:
            out.append(norm)
    return out


def collect_signpost_names(dataset: OsmDataset) -> list[str]:
    """Return sorted unique uppercase destination city/place names from motorway/trunk/primary links."""
    names: set[str] = set()
    for road in dataset.roads:
        if road.highway not in ("motorway_link", "trunk_link", "primary_link"):
            continue
        for dest in _split_signpost_values(road.destination):
            # Skip bare road numbers (e.g. "A60", "B9") — firmware spells refs via 0x193xxx/0x194xxx
            if len(dest) >= 3 and not (dest[0] in "ABELS" and dest[1:].replace(" ", "").isdigit()):
                names.add(dest)
    return sorted(names)


def extract_parcel_signposts(
    pdata: ParcelData,
    encoded_mls: Sequence[EncodedMultiLinkInfo],
    voice_map: Mapping[str, tuple[int, int]] | None = None,
    facilities: Sequence[HighwayFacility] = (),
    stats: HighwayBuildStats | None = None,
) -> list[SignpostRecord]:
    """Build Route Guidance signpost records for motorway/trunk/primary exit junctions in ``pdata``."""
    # Find all ramps in this parcel that carry destination or destination_ref tags
    ramps = [
        m
        for m in encoded_mls
        if m.road.link_type == 5 and (m.road.destination or m.road.destination_ref)
    ]
    if not ramps:
        return []

    # Index main-road segment endpoints (DC 12 = motorway, DC 10 = trunk/primary)
    # key = (x, y) parcel coordinate -> list of (dc, ml_idx, seg_idx, dir_bits)
    # An incoming link approaching node (x, y) has:
    #   - dir_bits = 1 (along) if its END point is (x, y) and oneway != -1
    #   - dir_bits = 2 (against) if its START point is (x, y) and oneway != 1
    incoming_at: dict[tuple[int, int], list[tuple[int, int, int, int]]] = {}
    for m in encoded_mls:
        if m.dc not in (12, 10) or m.road.link_type == 5:
            continue
        pts = m.road.points
        for seg_idx, s0, s1 in _ml_segment_spans(m.road):
            if m.road.oneway != -1:
                incoming_at.setdefault(pts[s1], []).append((m.dc, m.ml_idx, seg_idx, 1))
            if m.road.oneway != 1:
                incoming_at.setdefault(pts[s0], []).append((m.dc, m.ml_idx, seg_idx, 2))

    # Index exit numbers by parcel coordinates for optional exit-number signpost items
    exit_pts = [
        (*_parcel_xy(pdata, f.lon, f.lat), f.ref)
        for f in facilities
        if f.kind == "exit" and f.ref
    ]

    vmap = voice_map or {}
    records: list[SignpostRecord] = []
    seen_links: set[int] = set()

    for rm in ramps:
        rpts = rm.road.points
        # Ramp starts at rpts[0] if oneway != -1, else rpts[-1]
        start_pt = rpts[-1] if rm.road.oneway == -1 else rpts[0]
        candidates = incoming_at.get(start_pt)
        if not candidates:
            continue

        refs = _split_signpost_values(rm.road.destination_ref)
        dests = _split_signpost_values(rm.road.destination)
        exit_ref = normalize_signpost_name(rm.road.junction_ref or "")
        if not exit_ref and exit_pts:
            best_d = 45.0  # ~25 m in L0 parcel units
            for ex, ey, eref in exit_pts:
                d = math.hypot(ex - start_pt[0], ey - start_pt[1])
                if d < best_d:
                    best_d = d
                    exit_ref = normalize_signpost_name(eref)

        items: list[SignpostItem] = []
        for r in refs[:2]:
            items.append(SignpostItem("ref", r))
        for d_name in dests[:3]:
            v = vmap.get(d_name)
            if v is not None:
                items.append(SignpostItem("dest", d_name, voice_dsa=v[0], voice_sz32=v[1]))
                if stats is not None:
                    stats.n_voiced_signposts += 1
            else:
                items.append(SignpostItem("dest", d_name))
        if exit_ref:
            items.append(SignpostItem("exit", exit_ref))

        if not items:
            continue

        for dc, ml_idx, seg_idx, dir_bits in candidates:
            in_link = encode_link_ref(dc, ml_idx, seg_idx, direction=0)
            if in_link in seen_links:
                continue
            seen_links.add(in_link)
            records.append(SignpostRecord(in_link=in_link, dir_bits=dir_bits, items=tuple(items)))
            if stats is not None:
                stats.n_signposts += 1

    return records
