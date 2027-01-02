"""KIWI spatial tiling, coordinate conversion, clipping, simplification, and density guards."""

from __future__ import annotations

import marshal
import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from osm2rnse.osm_reader import (
    OsmDataset,
    PlaceFeature,
    RoadFeature,
    _cleaned_road,
    _length_m,
    _point_key,
    junction_links,
    shared_vertices,
    split_points,
    split_road,
)
from osm2rnse.parallel import PointArray, WorkerPool
from osm2rnse.verpara_writer import shield_code

# KIWI European/Global bounding frame (verified against EU DVD2 PDMDH)
KIWI_LAT_MIN = 0.0
KIWI_LAT_MAX = 85.33333333333333  # 256 / 3 deg
KIWI_LON_MIN = -31.625
KIWI_LON_MAX = 96.375
KIWI_LON_SPAN = KIWI_LON_MAX - KIWI_LON_MIN  # 128.0 deg
KIWI_LAT_SPAN = KIWI_LAT_MAX - KIWI_LAT_MIN  # 85.333333... deg

PARCEL_COORD_MAX = 4096.0
Sign = tuple[str, int, int]  # text for the maneuver list, and rtype and link type of the road that a ramp leads to
MAX_SIGN_ROADS = 3  # more road numbers do not fit in a maneuver box
MIN_SIGN_UNITS = 8  # about 4 m on Level 0, shortest piece of a ramp that is cut for its text


@dataclass(frozen=True)
class LevelSpec:
    level: int
    lmr_hdr: int
    lmr_nums: int
    disp_scales: tuple[int, int, int, int, int]
    nblocksets: tuple[int, int]  # (lng, lat) counts
    nblocks: tuple[int, int]     # (lng, lat) counts
    nparcels: tuple[int, int]    # (lng, lat) counts
    nrsize_words: int
    bsmr_base: int
    pmcode: int
    rlx: int
    rly: int

    @property
    def bsmr_count(self) -> int:
        return self.nblocksets[0] * self.nblocksets[1]

    @property
    def blocks_per_bset(self) -> int:
        return self.nblocks[0] * self.nblocks[1]

    @property
    def parcels_per_block(self) -> int:
        return self.nparcels[0] * self.nparcels[1]

    @property
    def grid_cols(self) -> int:
        return self.nblocksets[0] * self.nblocks[0] * self.nparcels[0]

    @property
    def grid_rows(self) -> int:
        return self.nblocksets[1] * self.nblocks[1] * self.nparcels[1]

    @property
    def dlon(self) -> float:
        return KIWI_LON_SPAN / self.grid_cols

    @property
    def dlat(self) -> float:
        return KIWI_LAT_SPAN / self.grid_rows


# All 7 LMR level specs matching EU DVD2 PDMDH order (12, 10, 8, 6, 4, 2, 0)
ALL_LEVEL_SPECS: tuple[LevelSpec, ...] = (
    LevelSpec(12, 0x3002, 0x3300, (0x17D7840, 0x1C9C380, 0x2710000, 0x2FAF080, 0x3938700), (1, 1), (1, 1), (1, 1), 0, 0, 0x03800000, 0x3600, 0x3800),
    LevelSpec(10, 0x2822, 0x3300, (0x7A1200, 0x9C4000, 0xB71B00, 0xE4E1C0, 0x1388000), (1, 1), (1, 1), (4, 4), 0, 1, 0x03800000, 0x0D80, 0x0E00),
    LevelSpec(8, 0x2022, 0x3300, (0x271000, 0x2DC6C0, 0x3D0900, 0x4E2000, 0x5B8D80), (1, 1), (1, 1), (16, 16), 4, 2, 0x03800000, 0x0D80, 0x0E00),
    LevelSpec(6, 0x1822, 0x3300, (0x0C3500, 0x0F4240, 0x1E8480, 0xFFFFFFFF, 0xFFFFFFFF), (1, 1), (1, 1), (64, 64), 4, 3, 0x03800000, 0x0D80, 0x0E00),
    LevelSpec(4, 0x1022, 0x3300, (0x03D090, 0x04E200, 0x06DDD0, 0x09C400, 0xFFFFFFFF), (4, 4), (1, 1), (64, 64), 4, 4, 0x03800000, 0x036C, 0x038C),
    LevelSpec(2, 0x0822, 0x3300, (0x009C40, 0x0124F8, 0x01D4C0, 0x027100, 0xFFFFFFFF), (16, 16), (1, 1), (64, 64), 4, 20, 0x03800300, 0x00DA, 0x00E3),
    LevelSpec(0, 0x0020, 0x3320, (0x001388, 0x001D4C, 0x002710, 0x007530, 0xFFFFFFFF), (16, 16), (4, 4), (64, 64), 4, 276, 0x03800600, 0x0036, 0x0038),
)

LEVEL_BY_ID: dict[int, LevelSpec] = {s.level: s for s in ALL_LEVEL_SPECS}

# Road mapping: OSM highway -> (display_class, rtype)
# Verified against RNS-E 193 & EU DVD2:
#   DC[12] rtype=0 -> motorway (red)
#   DC[10] rtype=1 -> trunk (thick red); rtype=2 -> primary (thick red)
#   DC[9]  rtype=3 -> secondary (yellow)
#   DC[8]  rtype=4 -> tertiary (yellow)
#   DC[7]  rtype=6 -> residential / unclassified (white), rtype=7 -> living_street / pedestrian
#   DC[4]  rtype=7 -> service (thin white, Level 0 only)
HIGHWAY_STYLE: dict[str, tuple[int, int]] = {
    "motorway": (12, 0),
    "motorway_link": (12, 0),
    "trunk": (10, 1),
    "trunk_link": (10, 1),
    "primary": (10, 2),
    "primary_link": (10, 2),
    "secondary": (9, 3),
    "secondary_link": (9, 3),
    "tertiary": (8, 4),
    "tertiary_link": (8, 4),
    "unclassified": (7, 6),
    "residential": (7, 6),
    "living_street": (7, 7),
    "pedestrian": (7, 7),
    "road": (7, 6),
    "service": (4, 7),
}

# Assumed limit in km/h where OSM has no maxspeed
DEFAULT_SPEED: dict[str, int] = {
    "motorway": 130,
    "motorway_link": 60,
    "trunk": 100,
    "trunk_link": 60,
    "primary": 70,
    "primary_link": 50,
    "secondary": 70,
    "secondary_link": 50,
    "tertiary": 60,
    "tertiary_link": 50,
    "unclassified": 50,
    "road": 50,
    "residential": 30,
    "service": 20,
    "living_street": 10,
    "pedestrian": 10,
}

# Highest routing level of a road class: 1 = Level 4, 2 = Level 6, 3 = Level 8 (0 = Level 2 only)
ROUTE_CLASS: dict[str, int] = {
    "motorway": 3,
    "motorway_link": 3,
    "trunk": 3,
    "trunk_link": 3,
    "primary": 2,
    "primary_link": 2,
    "secondary": 1,
    "secondary_link": 1,
    "tertiary": 1,
    "tertiary_link": 1,
}

# KIWI link types (Slot 2 +8 bits 4..6, Slot 2 +16 bits 11..13, MultiLink conn_info bits 0..3)
LINK_ROUNDABOUT = 0
LINK_SINGLE = 1  # single carriageway
LINK_DUAL = 2  # one carriageway of a divided road
LINK_JUNCTION = 4  # piece of road inside a junction
LINK_RAMP = 5


def road_type(road: RoadFeature) -> tuple[int, int, int]:
    """Return (rtype, link_type, speed limit in km/h) of a road."""
    _dc, rtype = HIGHWAY_STYLE[road.highway]
    speed = road.maxspeed or DEFAULT_SPEED[road.highway]
    # The firmware always assumes about 92 km/h on rtype 1, so slower trunk roads count as rtype 2
    if rtype == 1 and speed < 90:
        rtype = 2
    if road.roundabout:
        link_type = LINK_ROUNDABOUT
    elif road.in_junction:
        link_type = LINK_JUNCTION
    elif road.highway.endswith("_link"):
        link_type = LINK_RAMP
    elif road.oneway and road.highway in ("motorway", "trunk"):
        link_type = LINK_DUAL
    else:
        link_type = LINK_SINGLE
    return rtype, link_type, speed


# Background polygon mapping: kind -> (slot_idx, kiwi_code)
POLYGON_STYLE: dict[str, tuple[int, int]] = {
    "residential": (0, 0x0140),
    "forest": (0, 0x0141),
    "park": (0, 0x0141),
    "water": (1, 0x0123),
    "riverbank": (1, 0x0123),
    "industrial": (6, 0x0142),
    "commercial": (6, 0x0142),
}

# Background polyline mapping: kind -> (slot_idx, kiwi_code)
BGLINE_STYLE: dict[str, tuple[int, int]] = {
    "river": (3, 0x0123),
    "canal": (3, 0x0123),
    "stream": (3, 0x0123),
    "railway": (7, 0x0242),
}


@dataclass(slots=True)
class ClippedRoad:
    points: list[tuple[int, int]]
    dc: int
    rtype: int
    oneway: int  # 1 along points, -1 against, 0 both
    tunnel: bool
    bridge: bool
    name: str | None = None
    ref: str | None = None
    link_type: int = LINK_SINGLE
    speed: int = 50
    route_class: int = 0
    top_level: int = 0  # coarsest map level that shows the road
    routable: bool = True  # False: drawn without a routing link
    limits: tuple[int, int] = (0, 0)  # speed signs along and against points, see road_limits()
    sign: Sign | None = None  # see ramp_signs()
    destination: str | None = None  # signpost destination city/place names
    destination_ref: str | None = None  # signpost road ref(s), e.g. "A 60"
    junction_ref: str | None = None  # exit number from junction:ref if present
    span: int = 0  # number of further link IDs the road covers
    nodes: tuple[tuple[int, int], ...] = ()  # (point index, link number within the span) where a further link begins
    link_id: int | None = None  # fixed routing link ID (points then are exactly one link)


@dataclass(slots=True)
class ClippedPolygon:
    points: list[tuple[int, int]]  # closed CCW ring: points[0] == points[-1]
    slot: int
    code: int


@dataclass(slots=True)
class ClippedBgLine:
    points: list[tuple[int, int]]
    slot: int
    code: int


@dataclass(slots=True)
class ClippedPlace:
    x: int
    y: int
    name: str
    place: str
    ds: int = 0x1E


@dataclass(slots=True)
class ClippedRoadLabel:
    x: int
    y: int
    angle_deg: float
    name: str
    ds: int = 0x1E


@dataclass(slots=True)
class ClippedShield:
    x: int
    y: int
    ref: str
    ds: int = 0x1E


@dataclass
class ParcelData:
    level: int
    gx: int
    gy: int
    ll_lon: float
    ll_lat: float
    bsmr_idx: int
    blk_idx: int
    par_idx: int
    px: int
    py: int
    roads: list[ClippedRoad] = field(default_factory=list)
    polygons: list[ClippedPolygon] = field(default_factory=list)
    bg_lines: list[ClippedBgLine] = field(default_factory=list)
    places: list[ClippedPlace] = field(default_factory=list)
    road_labels: list[ClippedRoadLabel] = field(default_factory=list)
    shields: list[ClippedShield] = field(default_factory=list)
    road_names: frozenset[str] | None = None  # names that fit for the turn boxes, None = all
    quarter: tuple[int, int] | None = None  # (column, row) of the quarter this is; coordinates stay those of the parcel


def grid_index_for_lonlat(lon: float, lat: float, spec: LevelSpec) -> tuple[int, int]:
    """Return global (gx, gy) parcel indices for WGS84 (lon, lat)."""
    gx = int(math.floor((lon - KIWI_LON_MIN) / spec.dlon))
    gy = int(math.floor((lat - KIWI_LAT_MIN) / spec.dlat))
    gx = max(0, min(spec.grid_cols - 1, gx))
    gy = max(0, min(spec.grid_rows - 1, gy))
    return gx, gy


def locate_parcel(gx: int, gy: int, spec: LevelSpec) -> tuple[int, int, int, int, int, float, float]:
    """Return (bsmr_idx, blk_idx, par_idx, px, py, ll_lon, ll_lat) for global parcel (gx, gy)."""
    bset_w = spec.nblocks[0] * spec.nparcels[0]
    bset_h = spec.nblocks[1] * spec.nparcels[1]
    bset_x, rem_x = divmod(gx, bset_w)
    bset_y, rem_y = divmod(gy, bset_h)
    blk_x, px = divmod(rem_x, spec.nparcels[0])
    blk_y, py = divmod(rem_y, spec.nparcels[1])

    bset = bset_y * spec.nblocksets[0] + bset_x
    blk_idx = blk_y * spec.nblocks[0] + blk_x
    par_idx = py * spec.nparcels[0] + px
    ll_lon = KIWI_LON_MIN + gx * spec.dlon
    ll_lat = KIWI_LAT_MIN + gy * spec.dlat
    return spec.bsmr_base + bset, blk_idx, par_idx, px, py, ll_lon, ll_lat


def wgs84_to_parcel_local(lon: float, lat: float, ll_lon: float, ll_lat: float, spec: LevelSpec) -> tuple[float, float]:
    """Convert WGS84 (lon, lat) to parcel-local [0..4096] float coordinates."""
    x = ((lon - ll_lon) / spec.dlon) * PARCEL_COORD_MAX
    y = ((lat - ll_lat) / spec.dlat) * PARCEL_COORD_MAX
    return x, y


def _clip_segment_liang_barsky(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    xmin: float,
    ymin: float,
    xmax: float,
    ymax: float,
) -> tuple[float, float, float, float] | None:
    dx = x1 - x0
    dy = y1 - y0
    t0 = 0.0
    t1 = 1.0
    for p, q in ((-dx, x0 - xmin), (dx, xmax - x0), (-dy, y0 - ymin), (dy, ymax - y0)):
        if p == 0.0:
            if q < 0.0:
                return None
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return None
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return None
                if r < t1:
                    t1 = r
    return (x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy)


def clip_polyline(
    pts: list[tuple[float, float]],
    xmin: float = 0.0,
    ymin: float = 0.0,
    xmax: float = PARCEL_COORD_MAX,
    ymax: float = PARCEL_COORD_MAX,
) -> list[list[tuple[float, float]]]:
    """Clip a polyline against an axis-aligned rectangle using Liang-Barsky."""
    if len(pts) < 2:
        return []
    chains: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []
    eps = 1e-6

    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        clipped = _clip_segment_liang_barsky(x0, y0, x1, y1, xmin, ymin, xmax, ymax)
        if clipped is None:
            if len(cur) >= 2:
                chains.append(cur)
            cur = []
            continue
        cx0, cy0, cx1, cy1 = clipped
        if not cur:
            cur = [(cx0, cy0), (cx1, cy1)]
        else:
            lx, ly = cur[-1]
            if abs(lx - cx0) <= eps and abs(ly - cy0) <= eps:
                if abs(cx1 - lx) > eps or abs(cy1 - ly) > eps:
                    cur.append((cx1, cy1))
            else:
                if len(cur) >= 2:
                    chains.append(cur)
                cur = [(cx0, cy0), (cx1, cy1)]
    if len(cur) >= 2:
        chains.append(cur)
    return chains


def clip_polygon(
    ring: list[tuple[float, float]],
    xmin: float = 0.0,
    ymin: float = 0.0,
    xmax: float = PARCEL_COORD_MAX,
    ymax: float = PARCEL_COORD_MAX,
) -> list[tuple[float, float]]:
    """Clip a polygon ring against an axis-aligned rectangle using Sutherland-Hodgman."""
    if len(ring) < 3:
        return []
    poly = ring[:-1] if ring[0] == ring[-1] else list(ring)
    if len(poly) < 3:
        return []

    def clip_edge(
        vertices: list[tuple[float, float]],
        inside_fn,
        intersect_fn,
    ) -> list[tuple[float, float]]:
        if not vertices:
            return []
        out: list[tuple[float, float]] = []
        prev = vertices[-1]
        prev_in = inside_fn(prev)
        for curr in vertices:
            curr_in = inside_fn(curr)
            if curr_in:
                if not prev_in:
                    out.append(intersect_fn(prev, curr))
                out.append(curr)
            elif prev_in:
                out.append(intersect_fn(prev, curr))
            prev = curr
            prev_in = curr_in
        return out

    def intersect_x(p1: tuple[float, float], p2: tuple[float, float], x_val: float) -> tuple[float, float]:
        dx = p2[0] - p1[0]
        if abs(dx) < 1e-12:
            return (x_val, p1[1])
        t = (x_val - p1[0]) / dx
        return (x_val, p1[1] + t * (p2[1] - p1[1]))

    def intersect_y(p1: tuple[float, float], p2: tuple[float, float], y_val: float) -> tuple[float, float]:
        dy = p2[1] - p1[1]
        if abs(dy) < 1e-12:
            return (p1[0], y_val)
        t = (y_val - p1[1]) / dy
        return (p1[0] + t * (p2[0] - p1[0]), y_val)

    poly = clip_edge(poly, lambda p: p[0] >= xmin, lambda a, b: intersect_x(a, b, xmin))
    poly = clip_edge(poly, lambda p: p[0] <= xmax, lambda a, b: intersect_x(a, b, xmax))
    poly = clip_edge(poly, lambda p: p[1] >= ymin, lambda a, b: intersect_y(a, b, ymin))
    poly = clip_edge(poly, lambda p: p[1] <= ymax, lambda a, b: intersect_y(a, b, ymax))
    return poly


def _perp_dist(pt: tuple[float, float], a: tuple[float, float], b: tuple[float, float]) -> float:
    dx = b[0] - a[0]
    dy = b[1] - a[1]
    mag2 = dx * dx + dy * dy
    if mag2 <= 1e-12:
        return math.hypot(pt[0] - a[0], pt[1] - a[1])
    t = max(0.0, min(1.0, ((pt[0] - a[0]) * dx + (pt[1] - a[1]) * dy) / mag2))
    proj_x = a[0] + t * dx
    proj_y = a[1] + t * dy
    return math.hypot(pt[0] - proj_x, pt[1] - proj_y)


def douglas_peucker(pts: list[tuple[float, float]], eps: float) -> list[tuple[float, float]]:
    """Iterative Douglas-Peucker polyline simplification."""
    n = len(pts)
    if n <= 2 or eps <= 0.0:
        return pts
    keep = bytearray(n)
    keep[0] = 1
    keep[-1] = 1
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end - start <= 1:
            continue
        a = pts[start]
        b = pts[end]
        max_d = -1.0
        max_idx = -1
        for i in range(start + 1, end):
            d = _perp_dist(pts[i], a, b)
            if d > max_d:
                max_d = d
                max_idx = i
        if max_d > eps and max_idx != -1:
            keep[max_idx] = 1
            stack.append((start, max_idx))
            stack.append((max_idx, end))
    return [pt for pt, k in zip(pts, keep) if k]


def _polyline_length(pts: list[tuple[int, int]]) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def _polyline_midpoint_and_angle(
    pts: list[tuple[int, int]],
    aspect: float = 1.0,
) -> tuple[int, int, float, float]:
    """Return (mid_x, mid_y, angle_deg, total_len) along the longest straight run of pts.

    angle_deg is mathematical orientation in degrees CCW from East in (-90, 90],
    computed in metric-corrected space using ``aspect = (dlon / dlat) * cos(lat)``.
    """
    if len(pts) < 2:
        return pts[0][0], pts[0][1], 0.0, 0.0

    seg_lens = [math.hypot((b[0] - a[0]) * aspect, b[1] - a[1]) for a, b in zip(pts, pts[1:])]
    total_len = sum(seg_lens)
    if total_len <= 1e-6:
        return pts[0][0], pts[0][1], 0.0, 0.0

    # Find the longest nearly-straight sub-chain (turns <= 18 deg, chord deviation <= 12 units)
    best_score = -1.0
    best_span = (0, len(pts) - 1)
    n = len(pts)
    cos_turn_min = math.cos(math.radians(18.0))
    for i in range(n - 1):
        for j in range(i + 1, n):
            if j - i >= 2:
                # Check turn angle at vertex j - 1
                v1x = (pts[j - 1][0] - pts[j - 2][0]) * aspect
                v1y = float(pts[j - 1][1] - pts[j - 2][1])
                v2x = (pts[j][0] - pts[j - 1][0]) * aspect
                v2y = float(pts[j][1] - pts[j - 1][1])
                m1 = math.hypot(v1x, v1y)
                m2 = math.hypot(v2x, v2y)
                if m1 > 1e-6 and m2 > 1e-6:
                    if (v1x * v2x + v1y * v2y) / (m1 * m2) < cos_turn_min:
                        break
            a_m = (pts[i][0] * aspect, float(pts[i][1]))
            b_m = (pts[j][0] * aspect, float(pts[j][1]))
            if j - i >= 2 and any(
                _perp_dist((pts[k][0] * aspect, float(pts[k][1])), a_m, b_m) > 12.0
                for k in range(i + 1, j)
            ):
                break
            run_len = sum(seg_lens[i:j])
            # Arc-length midpoint of this sub-chain to check safe parcel interior margin
            half_r = run_len * 0.5
            acc_r = 0.0
            rx, ry = float(pts[i][0]), float(pts[i][1])
            for idx in range(i, j):
                sl = seg_lens[idx]
                if acc_r + sl >= half_r and sl > 0:
                    t = (half_r - acc_r) / sl
                    rx = pts[idx][0] + t * (pts[idx + 1][0] - pts[idx][0])
                    ry = pts[idx][1] + t * (pts[idx + 1][1] - pts[idx][1])
                    break
                acc_r += sl
            interior_bonus = 1.0 if (220.0 <= rx <= 3876.0 and 220.0 <= ry <= 3876.0) else 0.1
            score = run_len * interior_bonus
            if score > best_score:
                best_score = score
                best_span = (i, j)

    i0, i1 = best_span
    sub_lens = seg_lens[i0:i1]
    sub_total = sum(sub_lens)
    half = sub_total * 0.5
    acc = 0.0
    mx, my = float(pts[i0][0]), float(pts[i0][1])
    for offset, sl in enumerate(sub_lens):
        idx = i0 + offset
        if acc + sl >= half and sl > 0:
            t = (half - acc) / sl
            mx = pts[idx][0] + t * (pts[idx + 1][0] - pts[idx][0])
            my = pts[idx][1] + t * (pts[idx + 1][1] - pts[idx][1])
            break
        acc += sl

    dx_m = (pts[i1][0] - pts[i0][0]) * aspect
    dy_m = float(pts[i1][1] - pts[i0][1])
    if abs(dx_m) <= 1e-6 and abs(dy_m) <= 1e-6:
        return int(round(mx)), int(round(my)), 0.0, total_len
    ang = math.degrees(math.atan2(dy_m, dx_m))
    if ang > 90.0:
        ang -= 180.0
    elif ang <= -90.0:
        ang += 180.0
    return int(round(mx)), int(round(my)), ang, total_len


def quantize_polyline(
    pts: list[tuple[float, float]],
    eps: float,
    min_total_len: float = 4.0,
    preserve_endpoints: bool = False,
) -> list[tuple[int, int]]:
    simp = douglas_peucker(pts, eps)
    out: list[tuple[int, int]] = []
    for x, y in simp:
        ix = max(0, min(4096, int(round(x))))
        iy = max(0, min(4096, int(round(y))))
        if not out:
            out.append((ix, iy))
        else:
            lx, ly = out[-1]
            if (ix - lx) ** 2 + (iy - ly) ** 2 >= 4:  # >= 2 units apart
                out.append((ix, iy))
    if len(simp) >= 2:
        ex = max(0, min(4096, int(round(simp[-1][0]))))
        ey = max(0, min(4096, int(round(simp[-1][1]))))
        if len(out) == 1 and (ex, ey) != out[0]:
            out.append((ex, ey))
        elif preserve_endpoints and len(out) >= 2 and out[-1] != (ex, ey):
            if (ex, ey) != out[-2]:
                out[-1] = (ex, ey)
            else:
                out.append((ex, ey))
    if len(out) < 2 or _polyline_length(out) < min_total_len:
        return []
    return out


def _quantize_ccw_polygon(pts: list[tuple[float, float]], eps: float, min_span: float = 4.0) -> list[tuple[int, int]]:
    if len(pts) < 3:
        return []
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if (max(xs) - min(xs) < min_span) and (max(ys) - min(ys) < min_span):
        return []

    # Simplify closed ring by splitting at farthest point from index 0
    far_idx = max(range(1, len(pts)), key=lambda i: (pts[i][0] - pts[0][0]) ** 2 + (pts[i][1] - pts[0][1]) ** 2)
    h1 = douglas_peucker(pts[: far_idx + 1], eps)
    h2 = douglas_peucker(pts[far_idx:] + [pts[0]], eps)
    ring_f = h1[:-1] + h2[:-1]

    q: list[tuple[int, int]] = []
    for x, y in ring_f:
        ix = max(0, min(4096, int(round(x))))
        iy = max(0, min(4096, int(round(y))))
        if not q or q[-1] != (ix, iy):
            q.append((ix, iy))
    if len(q) > 1 and q[0] == q[-1]:
        q.pop()
    # Remove collinear / backtracking vertices (e.g. boundary spikes from Sutherland-Hodgman)
    changed = True
    while changed and len(q) >= 3:
        changed = False
        nxt_q: list[tuple[int, int]] = []
        n = len(q)
        for i in range(n):
            a = q[(i - 1) % n] if not nxt_q else nxt_q[-1]
            b = q[i]
            c = q[(i + 1) % n]
            cross = (b[0] - a[0]) * (c[1] - b[1]) - (b[1] - a[1]) * (c[0] - b[0])
            if cross == 0:
                changed = True
                continue
            nxt_q.append(b)
        q = nxt_q
    if len(q) < 3:
        return []

    # Signed shoelace area; positive => CCW in (east=+x, north=+y)
    area2 = 0
    n = len(q)
    for i in range(n):
        x0, y0 = q[i]
        x1, y1 = q[(i + 1) % n]
        area2 += x0 * y1 - x1 * y0
    if abs(area2) < 64:
        return []
    if area2 < 0:
        q.reverse()
    q.append(q[0])
    return q


_ROADS_ABOVE_L2 = {
    4: ("motorway", "trunk", "primary", "secondary", "tertiary"),
    6: ("motorway", "trunk", "primary"),
    8: ("motorway", "trunk"),
}


def _allowed_road(hw: str, level: int) -> bool:
    if level == 0:
        return hw in HIGHWAY_STYLE
    if level == 2:
        return hw in HIGHWAY_STYLE and hw not in ("service", "pedestrian")
    return hw.removesuffix("_link") in _ROADS_ABOVE_L2.get(level, ())


def _allowed_bgline(kind: str, level: int) -> bool:
    if level == 0:
        return kind in BGLINE_STYLE
    if level == 2:
        return kind in ("railway", "river", "canal")
    if level >= 10:
        return False
    return kind in ("railway", "river")


def _allowed_place(place: str, level: int) -> bool:
    if level == 0:
        return True
    if level == 2:
        return place in ("city", "town", "village", "suburb")
    if level == 4:
        return place in ("city", "town")
    if level == 6:
        return place in ("city", "town")
    return place == "city"


_PLACE_RANK = {"city": 0, "town": 1, "village": 2, "suburb": 3, "hamlet": 4}
_DS_BITS = (0x10, 0x08, 0x04, 0x02)  # closest -> coarsest display scale within a KIWI level
_DS_FOOTPRINT = (1.0, 1.45, 2.0, 2.7)  # size of a text on the map at these scales, relative to the closest one
SHIELD_SPACING = 300.0  # parcel units between road numbers on the overview maps


def _initial_place_ds(place: str, population: int, level: int) -> int:
    """OEM-calibrated display-scale mask per place class and map level."""
    if level == 0:
        return 0x1E if place in ("city", "town", "village") else 0x1C
    if level == 2:
        if place == "city":
            return 0x1E
        if place == "town":
            return 0x1E if population >= 15_000 else 0x1C
        if place == "village":
            return 0x1C  # places too close to a more important one drop out per scale
        return 0x10  # suburb: 400m only
    if level == 4:
        if place == "city":
            return 0x1E
        if population >= 35_000:
            return 0x1E
        return 0x18 if population >= 15_000 else 0x10
    if level == 6:
        if place == "city":
            return 0x1E if population >= 80_000 else 0x18
        return 0x1E if population >= 35_000 else 0x10
    return 0x1E if population >= 150_000 else 0x18


# Every routing level R (2, 4, 6, 8) requires covering map parcels at ALLDATA level R + 2 (4, 6, 8, 10),
# and L10/L12 also back the coarsest overview zoom scales.
MAP_LEVELS = (0, 2, 4, 6, 8, 10, 12)


@dataclass
class _TileResult:
    """What one group of features adds to the parcels of one level."""

    parts: dict[tuple[int, int], tuple[list[tuple], list[tuple], list[tuple]]] = field(default_factory=dict)
    labels: list[tuple] = field(default_factory=list)
    shields: list[tuple] = field(default_factory=list)

    def part(self, gx: int, gy: int) -> tuple[list[tuple], list[tuple], list[tuple]]:
        return self.parts.setdefault((gx, gy), ([], [], []))


class ParcelMap(Mapping):
    """The parcels of one level by (gx, gy).

    Roads, polygons and lines are kept serialized, a small fraction of their size as objects. Reading a parcel
    builds a new ParcelData.
    """

    def __init__(self, level: int) -> None:
        self.level = level
        self.blobs: dict[tuple[int, int], list[bytes]] = {}
        self.texts: dict[tuple[int, int], tuple[list, list, list]] = {}  # places, road labels, shields

    def add(self, key: tuple[int, int], blob: bytes) -> None:
        self.blobs.setdefault(key, []).append(blob)

    def text(self, key: tuple[int, int]) -> tuple[list, list, list]:
        self.blobs.setdefault(key, [])
        return self.texts.setdefault(key, ([], [], []))

    def packed(self, key: tuple[int, int]) -> tuple:
        """Serialized form of a parcel for unpack_parcel()."""
        return self.level, *key, self.blobs[key], self.texts.get(key)

    def __getitem__(self, key: tuple[int, int]) -> ParcelData:
        return unpack_parcel(self.packed(key))

    def __iter__(self) -> Iterator[tuple[int, int]]:
        return iter(self.blobs)

    def __len__(self) -> int:
        return len(self.blobs)


def new_parcel(level: int, gx: int, gy: int) -> ParcelData:
    bsmr_idx, blk_idx, par_idx, px, py, ll_lon, ll_lat = locate_parcel(gx, gy, LEVEL_BY_ID[level])
    return ParcelData(level, gx, gy, ll_lon, ll_lat, bsmr_idx, blk_idx, par_idx, px, py)


def unpack_parcel(packed: tuple | ParcelData) -> ParcelData:
    if isinstance(packed, ParcelData):
        return packed
    level, gx, gy, blobs, texts = packed
    pdata = new_parcel(level, gx, gy)
    for blob in blobs:
        roads, polygons, bg_lines = marshal.loads(blob)
        pdata.roads.extend(ClippedRoad(PointArray(pts), *rest) for pts, *rest in roads)
        pdata.polygons.extend(ClippedPolygon(PointArray(pts), *rest) for pts, *rest in polygons)
        pdata.bg_lines.extend(ClippedBgLine(PointArray(pts), *rest) for pts, *rest in bg_lines)
    if texts:
        pdata.places, pdata.road_labels, pdata.shields = (list(t) for t in texts)
    return pdata


def _raw(points: list[tuple[int, int]]) -> bytes:
    return PointArray.of(points).raw


def _parcels_of(coords: Sequence[tuple[float, float]], spec: LevelSpec) -> Iterator[tuple[int, int]]:
    """Yield (gx, gy) of every parcel the bounding box of a line touches, row by row."""
    lons = [c[0] for c in coords]
    lats = [c[1] for c in coords]
    gx0, gy0 = grid_index_for_lonlat(min(lons), min(lats), spec)
    gx1, gy1 = grid_index_for_lonlat(max(lons), max(lats), spec)
    return ((gx, gy) for gy in range(gy0, gy1 + 1) for gx in range(gx0, gx1 + 1))


def _local(coords: Sequence[tuple[float, float]], gx: int, gy: int, spec: LevelSpec) -> list[tuple[float, float]]:
    ll_lon = KIWI_LON_MIN + gx * spec.dlon
    ll_lat = KIWI_LAT_MIN + gy * spec.dlat
    return [wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec) for lon, lat in coords]


def _simplify_eps(level: int) -> float:
    return 1.5 if level == 0 else (3.0 if level == 2 else 6.0)


def _tile_road_texts(road: RoadFeature, level: int, out: _TileResult) -> None:
    """Collect label and shield positions from an unsplit way so Issue #6 angles & lengths are preserved."""
    spec = LEVEL_BY_ID[level]
    dc, _rtype = HIGHWAY_STYLE[road.highway]
    if level == 0:
        lbl_text = road.name or road.ref
        is_ref_only = not road.name and bool(road.ref)
    elif level == 2:
        # At Level 2 (400m..1.6km), only emit road numbers (L 236, K 49), not residential/local street names
        lbl_text = road.ref
        is_ref_only = True
    else:
        lbl_text = None
        is_ref_only = False
    min_dc = 7 if level == 0 else (9 if level == 2 else 10)
    want_shield = bool(dc >= 9 and shield_code(road.ref) is not None)
    want_label = bool(lbl_text and dc >= min_dc and not want_shield)
    if not want_label and not want_shield:
        return
    if level == 0:
        if is_ref_only or dc >= 9:
            lbl_ds = 0x1E if is_ref_only else 0x1C
        elif dc == 8:
            lbl_ds = 0x1C  # 50m..100m, hidden at 300m
        else:
            lbl_ds = 0x18  # residential/unclassified: 50m..75m only (OEM-matched)
    else:
        lbl_ds = 0x18  # Level 2 road refs: 400m..750m
    # A parcel of the overview maps is wide, so even the pieces of a long road are short there
    min_shield_len, margin = (180.0, 240) if level < 6 else (12.0, 40)
    coords = list(road.coords)
    for gx, gy in _parcels_of(coords, spec):
        center_lat = KIWI_LAT_MIN + gy * spec.dlat + 0.5 * spec.dlat
        aspect = (spec.dlon / spec.dlat) * math.cos(math.radians(center_lat))
        for chain in clip_polyline(_local(coords, gx, gy, spec)):
            q = quantize_polyline(chain, _simplify_eps(level), min_total_len=4.0)
            if len(q) < 2:
                continue
            mx, my, ang, total_len = _polyline_midpoint_and_angle(q, aspect=aspect)
            if want_label:
                min_len = (140.0 if dc >= 8 else 200.0) if level == 0 else 220.0
                if total_len >= min_len and 220 <= mx <= 3876 and 220 <= my <= 3876:
                    out.labels.append((dc, total_len, gx, gy, lbl_text, mx, my, ang, lbl_ds))
            elif road.ref and total_len >= min_shield_len and margin <= min(mx, my) and max(mx, my) <= 4096 - margin:
                clean_ref = road.ref.split(";")[0].split("/")[0].strip().replace(" ", "").upper()
                if 2 <= len(clean_ref) <= 8:
                    out.shields.append((gx, gy, dc, total_len, clean_ref, mx, my))


def ramp_signs(
    roads: Sequence[RoadFeature], cuts: Sequence[list[int]], exits: Mapping[int, str]
) -> dict[int, dict[int, Sign]]:
    """Return {road: {part: sign}}, one part for every way from a motorway or trunk road to the first fork.

    The firmware labels an exit with the name of the first road behind it that is no ramp, so the exit and the fork
    behind it look the same. A piece of ramp that passes for such a road gives the exit a text of its own: the name
    of the exit, ``exits`` = {point key: name}, or else the numbers of the roads that the branches lead to. If one of
    those has no name, the fork shows its number, so the exit also names the road it leaves: A60/L419, then L419.
    ``cuts`` are the split points per road.
    """
    onward: dict[int, list[tuple[int, int, int]]] = {}  # node -> (next node, road, part) of the ramps
    for n, road in enumerate(roads):
        if road.routable and road.highway.endswith("_link") and not road.roundabout:
            _pts, keys = _cleaned_road(road)
            marks = [0, *cuts[n], len(keys) - 1]
            for part, (a, b) in enumerate(zip(marks, marks[1:])):
                if road.oneway >= 0:
                    onward.setdefault(keys[a], []).append((keys[b], n, part))
                if road.oneway <= 0:
                    onward.setdefault(keys[b], []).append((keys[a], n, part))
    nodes = {*onward, *(step[0] for steps in onward.values() for step in steps)}
    numbers: dict[int, dict[str, tuple[int, int]]] = {}  # node -> roads there that are no ramps: number -> types
    starts: set[int] = set()
    nameless: set[int] = set()  # nodes
    for road in roads:
        if road.routable and not road.highway.endswith("_link"):
            here = nodes.intersection(_cleaned_road(road)[1])
            types = road_type(road)[0], LINK_DUAL if road.oneway else LINK_SINGLE
            for key in here:
                numbers.setdefault(key, {})[(road.ref or "").split(";")[0].replace(" ", "")] = types
            if road.highway in ("motorway", "trunk"):
                starts |= here
            if not road.name:
                nameless |= here

    out: dict[int, dict[int, Sign]] = {}
    for start in starts:
        for step in onward.get(start, ()):
            prev, stretch = start, [step]
            while step[0] not in numbers:
                ways = [w for w in onward.get(step[0], ()) if w[0] != prev]
                if len(ways) != 1 or ways[0] in stretch:
                    break
                prev, step = step[0], ways[0]
                stretch.append(step)
            if step[0] in numbers or len([w for w in onward.get(step[0], ()) if w[0] != prev]) < 2:
                continue  # no fork, so nothing to tell apart
            todo, seen, leads_to = [step[0]], {start}, {}
            while todo:
                node = todo.pop()
                if node not in seen:
                    seen.add(node)
                    leads_to |= numbers.get(node, {})
                    if node not in numbers:
                        todo += (way[0] for way in onward.get(node, ()))
            leads_to = {ref: types for ref, types in leads_to.items() if ref and ref not in numbers[start]}
            left = [ref for ref in numbers[start] if ref][:1] if nameless & (seen - {start}) else []
            text = exits.get(start) or "/".join(left + sorted(leads_to))
            if leads_to and len(leads_to) <= MAX_SIGN_ROADS:
                _node, n, part = max(stretch, key=lambda s: _part_length(roads[s[1]], cuts[s[1]], s[2]))
                out.setdefault(n, {})[part] = (text, *min(leads_to.values()))
    return out


def _part_length(road: RoadFeature, cuts: list[int], part: int) -> float:
    marks = [0, *cuts, None]
    end = marks[part + 1]
    return _length_m(_cleaned_road(road)[0][marks[part] : None if end is None else end + 1])


def _thirds(pts: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
    """Cut a line into three pieces of about the same length, or return it whole if it is too short."""
    steps = [math.dist(a, b) for a, b in zip(pts, pts[1:])]
    third = sum(steps) / 3
    if third < MIN_SIGN_UNITS:
        return [pts]
    pieces = [[pts[0]]]
    todo = third
    for a, b, step in zip(pts, pts[1:], steps):
        done = 0.0
        while len(pieces) < 3 and step - done > todo:
            done += todo
            cut = tuple(round(p + (q - p) * done / step) for p, q in zip(a, b))
            if cut != pieces[-1][-1]:
                pieces[-1].append(cut)
            pieces.append([cut])
            todo = third
        todo -= step - done
        if b != pieces[-1][-1]:
            pieces[-1].append(b)
    return pieces


def _tile_road(
    road: RoadFeature, level: int, levels: tuple[int, ...], out: _TileResult, sign: Sign | None = None
) -> None:
    spec = LEVEL_BY_ID[level]
    dc = HIGHWAY_STYLE[road.highway][0]
    rtype, link_type, speed = road_type(road)
    route_class = ROUTE_CLASS.get(road.highway, 0)
    top_level = max(lv for lv in levels if _allowed_road(road.highway, lv))
    coords = list(road.coords)
    for gx, gy in _parcels_of(coords, spec):
        for chain in clip_polyline(_local(coords, gx, gy, spec)):
            q = quantize_polyline(
                chain,
                _simplify_eps(level),
                min_total_len=1.0 if level == 0 else 4.0,
                preserve_endpoints=(level == 0),
            )
            # Only the middle of the ramp carries the text: its ends decide what kind of maneuver it is
            pieces = _thirds(q) if sign and level == 0 and len(q) >= 2 else [q]
            for i, piece in enumerate(pieces):
                if len(piece) < 2:
                    continue
                # Fields of ClippedRoad up to sign
                out.part(gx, gy)[0].append(
                    (
                        _raw(piece),
                        dc,
                        rtype,
                        road.oneway,
                        road.tunnel,
                        road.bridge,
                        road.name,
                        road.ref,
                        link_type,
                        speed,
                        route_class,
                        top_level,
                        road.routable,
                        road.limits,
                        sign if i == 1 else None,
                        road.destination,
                        road.destination_ref,
                        road.junction_ref,
                    )
                )


def _tile_features(task: tuple[str, Any, tuple[int, ...]]) -> dict[int, tuple[dict, list, list]]:
    """Cut a group of roads, lines or polygons into the parcels of all levels."""
    kind, items, levels = task
    out: dict[int, tuple[dict, list, list]] = {}
    for level in levels:
        spec = LEVEL_BY_ID[level]
        eps = _simplify_eps(level)
        res = _TileResult()
        if kind == "roads":
            for road, cuts, inside, signs in items:
                if not _allowed_road(road.highway, level):
                    continue
                _tile_road_texts(road, level, res)
                # Split at junctions on Level 0 for a connected routing graph
                parts = split_road(road, cuts, inside) if level == 0 and cuts is not None else (road,)
                for i, part in enumerate(parts):
                    _tile_road(part, level, levels, res, signs.get(i))
        elif kind == "bg_lines":
            for bl in items:
                if not _allowed_bgline(bl.kind, level):
                    continue
                slot, code = BGLINE_STYLE[bl.kind]
                coords = list(bl.coords)
                for gx, gy in _parcels_of(coords, spec):
                    for chain in clip_polyline(_local(coords, gx, gy, spec)):
                        q = quantize_polyline(chain, eps)
                        if len(q) >= 2:
                            res.part(gx, gy)[2].append((_raw(q), slot, code))
        else:
            min_span = 4.0 if level == 0 else (10.0 if level == 2 else 18.0)
            for poly in items:
                style = POLYGON_STYLE.get(poly.kind)
                if style is None or (level >= 4 and poly.kind == "park"):
                    continue
                for ring in poly.rings:
                    coords = list(ring)
                    for gx, gy in _parcels_of(coords, spec):
                        q = _quantize_ccw_polygon(clip_polygon(_local(coords, gx, gy, spec)), eps, min_span=min_span)
                        if q:
                            res.part(gx, gy)[1].append((_raw(q), *style))
        out[level] = {key: marshal.dumps(part) for key, part in res.parts.items()}, res.labels, res.shields
    return out


def _by_points(items: Iterable[Any], size: Callable[[Any], int], limit: int = 40_000) -> Iterator[list[Any]]:
    """Split features into consecutive groups of similar work."""
    group: list[Any] = []
    total = 0
    for item in items:
        group.append(item)
        total += size(item) + 10
        if total >= limit:
            yield group
            group, total = [], 0
    if group:
        yield group


def tile_dataset(
    dataset: OsmDataset,
    levels: tuple[int, ...] = MAP_LEVELS,
    split_junctions: bool = True,
    pool: WorkerPool | None = None,
) -> dict[int, ParcelMap]:
    """Tile WGS84 OSM features into KIWI parcels across requested zoom levels."""
    pool = pool or WorkerPool(1)
    cuts: list[list[int] | None] = [None] * len(dataset.roads)
    inside: dict[int, set[int]] = {}
    signs: dict[int, dict[int, Sign]] = {}
    if split_junctions:
        shared = shared_vertices(dataset.roads)
        cuts = [split_points(r, shared) for r in dataset.roads]
        inside = junction_links(dataset.roads, cuts)
        exits = {_point_key(t.lon, t.lat): t.name for t in dataset.tmc if t.kind == "P" and t.name}
        signs = ramp_signs(dataset.roads, cuts, exits)
        del shared

    def tasks() -> Iterator[tuple[str, Any, tuple[int, ...]]]:
        rows = ((r, cuts[n], inside.get(n, ()), signs.get(n, {})) for n, r in enumerate(dataset.roads))
        for roads in _by_points(rows, lambda row: len(row[0].coords)):
            yield "roads", roads, levels
        for lines in _by_points(dataset.bg_lines, lambda b: len(b.coords)):
            yield "bg_lines", lines, levels
        for polygons in _by_points(dataset.polygons, lambda p: sum(len(r) for r in p.rings)):
            yield "polygons", polygons, levels

    tiled = {level: ParcelMap(level) for level in levels}
    labels: dict[int, list[tuple]] = {level: [] for level in levels}
    shields: dict[int, list[tuple]] = {level: [] for level in levels}
    for result in pool.map(_tile_features, tasks()):
        for level, (parts, more_labels, more_shields) in result.items():
            for key, blob in parts.items():
                tiled[level].add(key, blob)
            labels[level] += more_labels
            shields[level] += more_shields
    for level in levels:
        _place_texts(tiled[level], dataset.places, labels.pop(level), shields.pop(level))
    # Guarantee every L0 parcel is covered by an ancestor parcel at each requested upper level
    # so firmware route-parcel lookups (ALLDATA level = REGION level + 2) never miss sparse cells.
    l0_parcels = tiled.get(0)
    if l0_parcels:
        for level in levels:
            if level > 0:
                pmap = tiled[level]
                for gx0, gy0 in l0_parcels:
                    pmap.blobs.setdefault((gx0 >> level, gy0 >> level), [])
    return tiled


def _spread_shields(parcels: ParcelMap, shield_list: list[tuple]) -> None:
    """Add the road numbers of an overview map, on every display scale as many as keep their distance."""
    taken: dict[tuple[int, int, int], list[tuple[int, int]]] = {}  # (scale, column, row) -> positions
    same_road: dict[tuple[int, str], list[tuple[int, int]]] = {}
    spacing = {bit: SHIELD_SPACING * factor for bit, factor in zip(_DS_BITS, _DS_FOOTPRINT)}

    def cell(bit: int, x: int, y: int) -> tuple[int, int, int]:
        return bit, int(x // spacing[bit]), int(y // spacing[bit])

    def is_free(bit: int, x: int, y: int, ref: str) -> bool:
        _bit, cx, cy = cell(bit, x, y)
        near = (p for i in (-1, 0, 1) for j in (-1, 0, 1) for p in taken.get((bit, cx + i, cy + j), ()))
        return all(math.dist(p, (x, y)) >= spacing[bit] for p in near) and all(
            math.dist(p, (x, y)) >= 4 * spacing[bit] for p in same_road.get((bit, ref), ())
        )

    for (gx, gy), (places, _labels, _shields) in parcels.texts.items():
        for pl in places:
            for bit in _DS_BITS:
                if pl.ds & bit:
                    x, y = gx * 4096 + pl.x, gy * 4096 + pl.y
                    taken.setdefault(cell(bit, x, y), []).append((x, y))
    for gx, gy, _dc, _length, ref, mx, my in sorted(shield_list, key=lambda c: (-c[2], -c[3], c)):
        x, y = gx * 4096 + mx, gy * 4096 + my
        ds = 0
        for bit in _DS_BITS:
            if is_free(bit, x, y, ref):
                ds |= bit
                taken.setdefault(cell(bit, x, y), []).append((x, y))
                same_road.setdefault((bit, ref), []).append((x, y))
        if ds:
            parcels.text((gx, gy))[2].append(ClippedShield(x=mx, y=my, ref=ref, ds=ds))


def _place_texts(
    parcels: ParcelMap, all_places: list[PlaceFeature], label_candidates: list[tuple], shield_list: list[tuple]
) -> None:
    """Add place names, then road labels and shields that keep their distance across parcel boundaries."""
    level = parcels.level
    spec = LEVEL_BY_ID[level]

    # Per-scale spatial collision filtering for place names (highest-priority places first)
    base_half_h = 160.0 if level == 0 else (200.0 if level == 2 else (240.0 if level == 4 else 110.0))
    base_char_w = 52.0 if level == 0 else (68.0 if level == 2 else (84.0 if level == 4 else 66.0))
    max_places_per_parcel = 0 if level == 0 else (48 if level == 2 else (20 if level == 4 else 48))
    place_boxes: dict[int, dict[tuple[int, int], list[tuple[float, float, float, float]]]] = {
        bit: {} for bit in _DS_BITS
    }
    pcell = 2048.0

    def _place_collides(bit: int, x0: float, y0: float, x1: float, y1: float) -> bool:
        grid = place_boxes[bit]
        cx0, cx1 = int(math.floor(x0 / pcell)), int(math.floor(x1 / pcell))
        cy0, cy1 = int(math.floor(y0 / pcell)), int(math.floor(y1 / pcell))
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                for bx0, by0, bx1, by1 in grid.get((cx, cy), ()):
                    if x0 < bx1 and x1 > bx0 and y0 < by1 and y1 > by0:
                        return True
        return False

    def _add_place_box(bit: int, x0: float, y0: float, x1: float, y1: float) -> None:
        grid = place_boxes[bit]
        cx0, cx1 = int(math.floor(x0 / pcell)), int(math.floor(x1 / pcell))
        cy0, cy1 = int(math.floor(y0 / pcell)), int(math.floor(y1 / pcell))
        box = (x0, y0, x1, y1)
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                grid.setdefault((cx, cy), []).append(box)

    ranked_places = sorted(
        (pl for pl in all_places if _allowed_place(pl.place, level)),
        key=lambda pl: (_PLACE_RANK.get(pl.place, 9), -pl.population, pl.name),
    )
    for pl in ranked_places:
        gx, gy = grid_index_for_lonlat(pl.lon, pl.lat, spec)
        if max_places_per_parcel and len(parcels.texts.get((gx, gy), ([], [], []))[0]) >= max_places_per_parcel:
            continue
        ll_lon = KIWI_LON_MIN + gx * spec.dlon
        ll_lat = KIWI_LAT_MIN + gy * spec.dlat
        lx, ly = wgs84_to_parcel_local(pl.lon, pl.lat, ll_lon, ll_lat, spec)
        ix = max(0, min(4095, int(round(lx))))
        iy = max(0, min(4095, int(round(ly))))
        gx_u = gx * 4096.0 + ix
        gy_u = gy * 4096.0 + iy
        want_ds = _initial_place_ds(pl.place, pl.population, level)
        half_w0 = max(4, min(len(pl.name), 22)) * base_char_w * 0.5 + 80.0
        kept_ds = 0
        if level == 0:
            kept_ds = want_ds
        else:
            for bit, sf in zip(_DS_BITS, _DS_FOOTPRINT):
                if not (want_ds & bit):
                    continue
                hw = half_w0 * sf
                hh = base_half_h * sf
                if not _place_collides(bit, gx_u - hw, gy_u - hh, gx_u + hw, gy_u + hh):
                    kept_ds |= bit
                    _add_place_box(bit, gx_u - hw, gy_u - hh, gx_u + hw, gy_u + hh)
        if kept_ds:
            parcels.text((gx, gy))[0].append(ClippedPlace(x=ix, y=iy, name=pl.name, place=pl.place, ds=kept_ds))

    # Spatially spaced road labels & shields across parcel boundaries (oriented capsule clearance)
    clearance = 250.0 if level == 0 else (450.0 if level == 2 else 700.0)
    clearance2 = clearance * clearance
    same_name_dist2 = (1800.0 * 1800.0) if level == 0 else ((2400.0 * 2400.0) if level == 2 else (3000.0 * 3000.0))
    char_half_u = 26.0 if level == 0 else (50.0 if level == 2 else 85.0)
    max_labels = 10 if level == 0 else (4 if level == 2 else 3)
    bucket_sz = 1024
    occupied_buckets: dict[tuple[int, int], list[tuple[float, float]]] = {}

    def _add_occupied_span(cx: float, cy: float, half_len: float, angle_deg: float) -> None:
        rad = math.radians(angle_deg)
        ux = math.cos(rad)
        uy = math.sin(rad)
        for s in (-0.85, -0.42, 0.0, 0.42, 0.85):
            px_u = cx + s * half_len * ux
            py_u = cy + s * half_len * uy
            bkey = (int(math.floor(px_u / bucket_sz)), int(math.floor(py_u / bucket_sz)))
            occupied_buckets.setdefault(bkey, []).append((px_u, py_u))

    def _span_collides(cx: float, cy: float, half_len: float, angle_deg: float) -> bool:
        rad = math.radians(angle_deg)
        ux = math.cos(rad)
        uy = math.sin(rad)
        for s in (-0.85, -0.42, 0.0, 0.42, 0.85):
            px_u = cx + s * half_len * ux
            py_u = cy + s * half_len * uy
            bx = int(math.floor(px_u / bucket_sz))
            by = int(math.floor(py_u / bucket_sz))
            for dx_b in (-1, 0, 1):
                for dy_b in (-1, 0, 1):
                    for ox, oy in occupied_buckets.get((bx + dx_b, by + dy_b), ()):
                        if (px_u - ox) ** 2 + (py_u - oy) ** 2 < clearance2:
                            return True
        return False

    for (gx, gy), (places, _labels, _shields) in parcels.texts.items():
        for pl in places:
            _add_occupied_span(gx * 4096.0 + pl.x, gy * 4096.0 + pl.y, min(len(pl.name), 20) * char_half_u * 1.4, 0.0)

    placed_by_name: dict[str, list[tuple[float, float]]] = {}
    label_candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
    for _dc, _tlen, gx, gy, name, mx, my, ang, lbl_ds in label_candidates:
        road_labels = parcels.text((gx, gy))[1]
        if len(road_labels) >= max_labels:
            continue
        gx_u = gx * 4096.0 + mx
        gy_u = gy * 4096.0 + my
        nkey = name.strip().upper()
        prev_pts = placed_by_name.get(nkey, ())
        if any((gx_u - px_o) ** 2 + (gy_u - py_o) ** 2 < same_name_dist2 for px_o, py_o in prev_pts):
            continue
        half_len = min(len(nkey), 28) * char_half_u
        if _span_collides(gx_u, gy_u, half_len, ang):
            continue
        _add_occupied_span(gx_u, gy_u, half_len, ang)
        placed_by_name.setdefault(nkey, []).append((gx_u, gy_u))
        road_labels.append(ClippedRoadLabel(x=mx, y=my, angle_deg=ang, name=name, ds=lbl_ds))

    if level >= 6:
        _spread_shields(parcels, shield_list)
        return
    shield_dist2 = 900 * 900
    shield_candidates: dict[tuple[int, int], list[tuple]] = {}
    for gx, gy, *cand in shield_list:
        shield_candidates.setdefault((gx, gy), []).append(tuple(cand))
    for key, scands in shield_candidates.items():
        places, _labels, shields = parcels.text(key)
        occupied_s: list[tuple[int, int]] = [(pl.x, pl.y) for pl in places]
        seen_refs: set[str] = set()
        scands.sort(key=lambda c: (c[0], c[1]), reverse=True)
        for _dc, _tlen, ref, mx, my in scands:
            if ref in seen_refs:
                continue
            if any((mx - ox) ** 2 + (my - oy) ** 2 < shield_dist2 for ox, oy in occupied_s):
                continue
            seen_refs.add(ref)
            occupied_s.append((mx, my))
            shields.append(ClippedShield(x=mx, y=my, ref=ref))
            if len(shields) >= 4:
                break
