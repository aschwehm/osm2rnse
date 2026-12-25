"""KIWI spatial tiling, coordinate conversion, clipping, simplification, and density guards."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from osm2rnse.osm_reader import (
    BackgroundLineFeature,
    OsmDataset,
    PlaceFeature,
    PolygonFeature,
    RoadFeature,
    split_roads_at_junctions,
)
from osm2rnse.verpara_writer import shield_code

# KIWI European/Global bounding frame (verified against EU DVD2 PDMDH)
KIWI_LAT_MIN = 0.0
KIWI_LAT_MAX = 85.33333333333333  # 256 / 3 deg
KIWI_LON_MIN = -31.625
KIWI_LON_MAX = 96.375
KIWI_LON_SPAN = KIWI_LON_MAX - KIWI_LON_MIN  # 128.0 deg
KIWI_LAT_SPAN = KIWI_LAT_MAX - KIWI_LAT_MIN  # 85.333333... deg

PARCEL_COORD_MAX = 4096.0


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
}

# KIWI link types (Slot 2 +8 bits 4..6, Slot 2 +16 bits 11..13, MultiLink conn_info bits 0..3)
LINK_ROUNDABOUT = 0
LINK_SINGLE = 1  # single carriageway
LINK_DUAL = 2  # one carriageway of a divided road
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


@dataclass(slots=True)
class ClippedRoadLabel:
    x: int
    y: int
    angle_deg: float
    name: str


@dataclass(slots=True)
class ClippedShield:
    x: int
    y: int
    ref: str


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
    return hw.removesuffix("_link") in _ROADS_ABOVE_L2[level]


def _allowed_bgline(kind: str, level: int) -> bool:
    if level == 0:
        return kind in BGLINE_STYLE
    if level == 2:
        return kind in ("railway", "river", "canal")
    return kind in ("railway", "river")


def _allowed_place(place: str, level: int) -> bool:
    if level == 0:
        return True
    if level == 2:
        return place in ("city", "town", "village", "suburb")
    if level == 4:
        return place in ("city", "town", "village")
    return place in ("city", "town")


# Every level of the routing hierarchy needs map parcels: the firmware looks them up for a route's links
MAP_LEVELS = (0, 2, 4, 6, 8)


def tile_dataset(
    dataset: OsmDataset,
    levels: tuple[int, ...] = MAP_LEVELS,
    split_junctions: bool = True,
) -> dict[int, dict[tuple[int, int], ParcelData]]:
    """Tile WGS84 OSM features into KIWI parcels across requested zoom levels."""
    tiled: dict[int, dict[tuple[int, int], ParcelData]] = {}
    routable_roads = split_roads_at_junctions(dataset.roads) if split_junctions else dataset.roads

    for level in levels:
        spec = LEVEL_BY_ID[level]
        parcels: dict[tuple[int, int], ParcelData] = {}
        eps = 1.5 if level == 0 else (3.0 if level == 2 else 6.0)
        poly_min_span = 4.0 if level == 0 else (10.0 if level == 2 else 18.0)

        def get_parcel(gx: int, gy: int) -> ParcelData:
            key = (gx, gy)
            p = parcels.get(key)
            if p is None:
                bsmr_idx, blk_idx, par_idx, px, py, ll_lon, ll_lat = locate_parcel(gx, gy, spec)
                p = ParcelData(
                    level=level,
                    gx=gx,
                    gy=gy,
                    ll_lon=ll_lon,
                    ll_lat=ll_lat,
                    bsmr_idx=bsmr_idx,
                    blk_idx=blk_idx,
                    par_idx=par_idx,
                    px=px,
                    py=py,
                )
                parcels[key] = p
            return p

        def parcel_range(coords: list[tuple[float, float]]) -> tuple[int, int, int, int]:
            lons = [c[0] for c in coords]
            lats = [c[1] for c in coords]
            gx0, gy0 = grid_index_for_lonlat(min(lons), min(lats), spec)
            gx1, gy1 = grid_index_for_lonlat(max(lons), max(lats), spec)
            return gx0, gy0, gx1, gy1

        # 1a) Road labels & shields from unsplit ways so Issue #6 angles & lengths are preserved
        label_candidates: list[tuple[int, float, int, int, str, int, int, float]] = []
        shield_candidates: dict[tuple[int, int], list[tuple[int, float, str, int, int]]] = {}
        for road in dataset.roads:
            if not _allowed_road(road.highway, level):
                continue
            dc, _rtype = HIGHWAY_STYLE[road.highway]
            lbl_text = road.name if level == 0 else (road.ref or road.name)
            if not lbl_text and road.ref:
                lbl_text = road.ref
            min_dc = 7 if level == 0 else (9 if level == 2 else 10)
            want_shield = bool(dc >= 9 and shield_code(road.ref) is not None)
            want_label = bool(lbl_text and dc >= min_dc and not want_shield)
            if not want_label and not want_shield:
                continue
            gx0, gy0, gx1, gy1 = parcel_range(road.coords)
            for gy in range(gy0, gy1 + 1):
                ll_lat = KIWI_LAT_MIN + gy * spec.dlat
                center_lat = ll_lat + 0.5 * spec.dlat
                aspect = (spec.dlon / spec.dlat) * math.cos(math.radians(center_lat))
                for gx in range(gx0, gx1 + 1):
                    ll_lon = KIWI_LON_MIN + gx * spec.dlon
                    local_pts = [wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec) for lon, lat in road.coords]
                    for chain in clip_polyline(local_pts):
                        q = quantize_polyline(chain, eps, min_total_len=4.0)
                        if len(q) < 2:
                            continue
                        if want_label and lbl_text:
                            mx, my, ang, total_len = _polyline_midpoint_and_angle(q, aspect=aspect)
                            min_len = (140.0 if dc >= 8 else 200.0) if level == 0 else 220.0
                            if total_len >= min_len and 220 <= mx <= 3876 and 220 <= my <= 3876:
                                label_candidates.append(
                                    (dc, total_len, gx, gy, lbl_text, mx, my, ang)
                                )
                        if want_shield and road.ref:
                            mx, my, _ang, total_len = _polyline_midpoint_and_angle(q, aspect=aspect)
                            if total_len >= 180.0 and 240 <= mx <= 3856 and 240 <= my <= 3856:
                                clean_ref = road.ref.split(";")[0].split("/")[0].strip().replace(" ", "").upper()
                                if 2 <= len(clean_ref) <= 8:
                                    shield_candidates.setdefault((gx, gy), []).append(
                                        (dc, total_len, clean_ref, mx, my)
                                    )

        # 1b) Road geometry (junction-split at L0 for connected routing graph)
        road_src = routable_roads if level == 0 else dataset.roads
        road_min_len = 1.0 if level == 0 else 4.0
        for road in road_src:
            if not _allowed_road(road.highway, level):
                continue
            dc = HIGHWAY_STYLE[road.highway][0]
            rtype, link_type, speed = road_type(road)
            gx0, gy0, gx1, gy1 = parcel_range(road.coords)
            for gy in range(gy0, gy1 + 1):
                for gx in range(gx0, gx1 + 1):
                    ll_lon = KIWI_LON_MIN + gx * spec.dlon
                    ll_lat = KIWI_LAT_MIN + gy * spec.dlat
                    local_pts = [wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec) for lon, lat in road.coords]
                    for chain in clip_polyline(local_pts):
                        q = quantize_polyline(
                            chain,
                            eps,
                            min_total_len=road_min_len,
                            preserve_endpoints=(level == 0),
                        )
                        if len(q) >= 2:
                            pdata = get_parcel(gx, gy)
                            pdata.roads.append(
                                ClippedRoad(
                                    points=q,
                                    dc=dc,
                                    rtype=rtype,
                                    oneway=road.oneway,
                                    tunnel=road.tunnel,
                                    bridge=road.bridge,
                                    name=road.name,
                                    ref=road.ref,
                                    link_type=link_type,
                                    speed=speed,
                                    route_class=ROUTE_CLASS.get(road.highway, 0),
                                    top_level=max(lv for lv in levels if _allowed_road(road.highway, lv)),
                                )
                            )

        # 2) Background lines (railway, rivers)
        for bl in dataset.bg_lines:
            if not _allowed_bgline(bl.kind, level):
                continue
            slot, code = BGLINE_STYLE[bl.kind]
            gx0, gy0, gx1, gy1 = parcel_range(bl.coords)
            for gy in range(gy0, gy1 + 1):
                for gx in range(gx0, gx1 + 1):
                    ll_lon = KIWI_LON_MIN + gx * spec.dlon
                    ll_lat = KIWI_LAT_MIN + gy * spec.dlat
                    local_pts = [wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec) for lon, lat in bl.coords]
                    for chain in clip_polyline(local_pts):
                        q = quantize_polyline(chain, eps)
                        if len(q) >= 2:
                            get_parcel(gx, gy).bg_lines.append(ClippedBgLine(points=q, slot=slot, code=code))

        # 3) Background polygons
        for poly in dataset.polygons:
            style = POLYGON_STYLE.get(poly.kind)
            if style is None:
                continue
            slot, code = style
            if level >= 4 and poly.kind == "park":
                continue
            for ring in poly.rings:
                gx0, gy0, gx1, gy1 = parcel_range(ring)
                for gy in range(gy0, gy1 + 1):
                    for gx in range(gx0, gx1 + 1):
                        ll_lon = KIWI_LON_MIN + gx * spec.dlon
                        ll_lat = KIWI_LAT_MIN + gy * spec.dlat
                        local_ring = [wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec) for lon, lat in ring]
                        clipped = clip_polygon(local_ring)
                        q = _quantize_ccw_polygon(clipped, eps, min_span=poly_min_span)
                        if q:
                            get_parcel(gx, gy).polygons.append(ClippedPolygon(points=q, slot=slot, code=code))

        # 4) Place labels
        for pl in dataset.places:
            if not _allowed_place(pl.place, level):
                continue
            gx, gy = grid_index_for_lonlat(pl.lon, pl.lat, spec)
            ll_lon = KIWI_LON_MIN + gx * spec.dlon
            ll_lat = KIWI_LAT_MIN + gy * spec.dlat
            lx, ly = wgs84_to_parcel_local(pl.lon, pl.lat, ll_lon, ll_lat, spec)
            ix = max(0, min(4095, int(round(lx))))
            iy = max(0, min(4095, int(round(ly))))
            get_parcel(gx, gy).places.append(ClippedPlace(x=ix, y=iy, name=pl.name, place=pl.place))

        # 5) Spatially spaced road labels & shields across parcel boundaries (oriented capsule clearance)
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

        for (gx, gy), pdata in parcels.items():
            for pl in pdata.places:
                _add_occupied_span(gx * 4096.0 + pl.x, gy * 4096.0 + pl.y, min(len(pl.name), 20) * char_half_u * 1.4, 0.0)

        placed_by_name: dict[str, list[tuple[float, float]]] = {}
        label_candidates.sort(key=lambda c: (c[0], c[1]), reverse=True)
        for _dc, _tlen, gx, gy, name, mx, my, ang in label_candidates:
            pdata = parcels[(gx, gy)]
            if len(pdata.road_labels) >= max_labels:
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
            pdata.road_labels.append(ClippedRoadLabel(x=mx, y=my, angle_deg=ang, name=name))

        shield_dist2 = 900 * 900
        for key, scands in shield_candidates.items():
            pdata = parcels[key]
            occupied_s: list[tuple[int, int]] = [(pl.x, pl.y) for pl in pdata.places]
            seen_refs: set[str] = set()
            scands.sort(key=lambda c: (c[0], c[1]), reverse=True)
            for _dc, _tlen, ref, mx, my in scands:
                if ref in seen_refs:
                    continue
                if any((mx - ox) ** 2 + (my - oy) ** 2 < shield_dist2 for ox, oy in occupied_s):
                    continue
                seen_refs.add(ref)
                occupied_s.append((mx, my))
                pdata.shields.append(ClippedShield(x=mx, y=my, ref=ref))
                if len(pdata.shields) >= 4:
                    break

        tiled[level] = parcels

    return tiled
