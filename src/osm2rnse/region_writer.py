"""Synthetic KIWI REGION.KWI writer: Level-2 regions plus the Level 4/6/8 long-range hierarchy."""

from __future__ import annotations

import bisect
import collections
import heapq
import math
import struct
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from osm2rnse.kiwi_geo import (
    KIWI_LAT_MIN,
    KIWI_LON_MIN,
    LEVEL_BY_ID,
    LINK_RAMP,
    ParcelData,
    ParcelMap,
    douglas_peucker,
    unpack_parcel,
)
from osm2rnse.parallel import PointArray, WorkerPool

SECTOR_SIZE = 2048
LOG_SIZE = 32

# Regions about as large as the largest on the reference disc (6,920 links, 5,958 nodes, 306 KB), because
# outside the regions of start and destination the firmware only uses roads of the upper levels.
MAX_REGION_NODES = 5500
MAX_REGION_CELLS = 200        # Safe margin below 8-bit Slot-7 cell index (256)
MAX_REGION_LINKS = 6000       # 7,281 fit in Slot 2, together with links of neighbouring regions
MAX_REGION_SLOT9_WORDS = 28000  # Safe margin below 0x7FFF Slot-9 shape offset limit
MAX_NODE_DEGREE = 16          # 4-bit (deg - 1) field in Slot 0
UPPER_LEVELS = (4, 6, 8)
WHOLE_LEVEL_LINKS = 6900      # a region without neighbours may be as large as the largest on the reference disc
WHOLE_LEVEL_NODES = 5900
WHOLE_LEVEL_SHARE = 0.97      # of these two, because the count is an estimate
PLANNED_SHARE = 0.9           # of the two limits above, while the classes of the links are not final
TOP_LEVEL_RTYPES = (2, 1, 0)  # slowest road type that starts on the top level, thinned out in this order
CORRIDOR_PLACES = 40          # places all over the map whose connections show the most useful roads
FIRST_LINK_ID = 0x00010001
MIN_ISLAND_LINKS = 100       # smaller pieces of the network without connection to the rest are only drawn
MAX_CONTINUATION_TURN = 60    # degrees; a sharper bend is no straight-on continuation

# Speeds in km/h the firmware assumes per rtype: (built-up, rural); measured from arrival times
FIRMWARE_SPEED = ((108.5, 108.5), (92.0, 92.0), (40.0, 75.0), (35.0, 67.0), (30.0, 57.5), (25.0, 49.0), (20.0, 40.0), (15.0, 30.0))
AVERAGE_OF_LIMIT = 0.75       # typical driving speed as a share of the limit


@dataclass(slots=True)
class RoutableLink:
    link_id: int
    points: Sequence[tuple[int, int]]  # Global Level-0 units: (gx * 4096 + lx, gy * 4096 + ly)
    rtype: int
    oneway: int  # 1 along points, -1 against, 0 both
    name: str | None = None
    link_type: int = 1
    speed: int = 50  # limit in km/h
    route_class: int = 0  # number of levels above Level 2 this link belongs to
    span: int = 0  # number of further lower-level link IDs an upper link covers
    meters: float | None = None  # length and rural share are summed up for upper links
    rural: float | None = None


@dataclass(slots=True)
class RegionPartition:
    region_idx: int
    parcel_keys: list[tuple[int, int]]
    bbox: tuple[float, float, float, float]  # (min_lon, min_lat, max_lon, max_lat)


@dataclass
class RegionBuildStats:
    num_regions: int = 0
    total_nodes: int = 0
    total_boundary_nodes: int = 0
    total_links: int = 0
    total_cells: int = 0
    region_bytes: int = 0
    upper_regions: dict[int, int] = field(default_factory=dict)  # level -> regions
    upper_links: dict[int, int] = field(default_factory=dict)  # level -> links


def _l0_global_to_lonlat(pt: tuple[int, int]) -> tuple[float, float]:
    spec0 = LEVEL_BY_ID[0]
    return (
        KIWI_LON_MIN + (pt[0] / 4096.0) * spec0.dlon,
        KIWI_LAT_MIN + (pt[1] / 4096.0) * spec0.dlat,
    )


def _encode_s24_region(deg: float) -> bytes:
    """Encode degrees as 24-bit sign-magnitude big-endian in 1/28800 degree (1/8 arcsec)."""
    units = int(round(abs(deg) * 28800.0))
    if deg < 0:
        units |= 0x800000
    return units.to_bytes(3, "big")


def l0_metric_scales(center_lat: float) -> tuple[float, float]:
    """Return (mlon, mlat) metres per global Level-0 coordinate unit."""
    spec0 = LEVEL_BY_ID[0]
    mlat = (spec0.dlat / 4096.0) * 111_320.0
    mlon = (spec0.dlon / 4096.0) * 111_320.0 * math.cos(math.radians(center_lat))
    return max(1e-6, mlon), max(1e-6, mlat)


def _estimate_shape_words(pts: list[tuple[int, int]]) -> int:
    if len(pts) <= 2:
        return 0
    return 1 + len(pts) - 1  # 1 header word + (n - 1) 2-byte deltas


def _parcel_load(packed: tuple | ParcelData) -> tuple[int, bytes, list[tuple[int, int]], int]:
    """Return (links, raw end nodes, Slot-7 cells, shape words) that a Level-0 parcel adds to its region."""
    pdata = unpack_parcel(packed)
    gx_off, gy_off = pdata.gx * 4096, pdata.gy * 4096
    nodes: set[tuple[int, int]] = set()
    n_links = shape_words = 0
    for road in pdata.roads:
        if not road.routable or len(road.points) < 2 or tuple(road.points[0]) == tuple(road.points[-1]):
            continue
        n_links += 1
        nodes.update((gx_off + x, gy_off + y) for x, y in (road.points[0], road.points[-1]))
        shape_words += _estimate_shape_words(road.points)
    lonlats = [_l0_global_to_lonlat(pt) for pt in nodes]
    cells = {(int(round(lat * 12 * 4096)) >> 12, int(round(lon * 8 * 4096)) >> 12) for lon, lat in lonlats}
    return n_links, PointArray.of(nodes).raw, sorted(cells), shape_words


def _partition_fits(parcel_keys: list[tuple[int, int]], loads: dict[tuple[int, int], tuple]) -> bool:
    mine = [loads[key] for key in parcel_keys]
    n_links = sum(load[0] for load in mine)
    if n_links > MAX_REGION_LINKS or 8 + n_links + sum(load[3] for load in mine) > MAX_REGION_SLOT9_WORDS:
        return False
    if len({cell for load in mine for cell in load[2]}) > MAX_REGION_CELLS:
        return False
    return len({pt for load in mine for pt in PointArray(load[1])}) <= MAX_REGION_NODES


def _parcel_bbox(parcel_keys: list[tuple[int, int]]) -> tuple[float, float, float, float]:
    spec0 = LEVEL_BY_ID[0]
    min_gx = min(gx for gx, _ in parcel_keys)
    max_gx = max(gx for gx, _ in parcel_keys)
    min_gy = min(gy for _, gy in parcel_keys)
    max_gy = max(gy for _, gy in parcel_keys)
    return (
        KIWI_LON_MIN + min_gx * spec0.dlon,
        KIWI_LAT_MIN + min_gy * spec0.dlat,
        KIWI_LON_MIN + (max_gx + 1) * spec0.dlon,
        KIWI_LAT_MIN + (max_gy + 1) * spec0.dlat,
    )


def partition_l0_parcels(
    l0_parcels: Mapping[tuple[int, int], ParcelData],
    pool: WorkerPool | None = None,
) -> tuple[list[RegionPartition], dict[tuple[int, int], int]]:
    """Spatially partition Level-0 parcels into routing regions within KIWI block limits."""
    if not l0_parcels:
        part = RegionPartition(region_idx=0, parcel_keys=[], bbox=(0.0, 0.0, 0.0, 0.0))
        return [part], {}

    all_keys = sorted(l0_parcels.keys())
    packed = (l0_parcels.packed(k) if isinstance(l0_parcels, ParcelMap) else l0_parcels[k] for k in all_keys)
    loads = dict(zip(all_keys, (pool or WorkerPool(1)).map(_parcel_load, packed)))

    def _split_recursive(keys: list[tuple[int, int]]) -> list[list[tuple[int, int]]]:
        if len(keys) <= 1 or _partition_fits(keys, loads):
            return [keys]
        xs = [k[0] for k in keys]
        ys = [k[1] for k in keys]
        span_x = max(xs) - min(xs)
        span_y = max(ys) - min(ys)
        if span_x >= span_y and span_x > 0:
            ordered = sorted(keys, key=lambda k: (k[0], k[1]))
        elif span_y > 0:
            ordered = sorted(keys, key=lambda k: (k[1], k[0]))
        else:
            return [keys]
        mid = len(ordered) // 2
        if mid == 0 or mid == len(ordered):
            return [keys]
        return _split_recursive(ordered[:mid]) + _split_recursive(ordered[mid:])

    groups = _split_recursive(all_keys)
    partitions: list[RegionPartition] = []
    parcel_to_region: dict[tuple[int, int], int] = {}
    for idx, keys in enumerate(groups):
        partitions.append(RegionPartition(region_idx=idx, parcel_keys=keys, bbox=_parcel_bbox(keys)))
        for k in keys:
            parcel_to_region[k] = idx
    return partitions, parcel_to_region


def region_header() -> bytearray:
    """Build the 160-byte (0xA0) synthetic REGION.KWI header."""
    h = bytearray(0xA0)
    struct.pack_into(">HHIIH", h, 0, 0x41, 0, 5, 5, 4)
    struct.pack_into(">HBBH", h, 0x2C, 3, 5, 0, 8)
    for i, (lv, fl) in enumerate(((-32, 0), (8, 0x96), (6, 0x96), (4, 0x96), (2, 0x96))):
        struct.pack_into(">8H", h, 50 + 16 * i, (lv << 10 & 0xFFFF) | fl, 1, 12, 3, 3, 9, 1, 2)
    return h


Node = tuple[int, int]


def _to_cell_units(pt: Node, level: int) -> tuple[int, int]:
    """Global (x, y) in 1/4096 Slot-7 cells; a Level-2 cell is 1/8 x 1/12 degree, each level is 4x coarser.

    No point may lie exactly on a border of a Level-2 cell: the firmware would not notice that a
    route leaves the map parcel there, and its clipping can then loop until the route is rejected.
    """
    lon, lat = _l0_global_to_lonlat(pt)
    border = 4096 // 4 ** ((level - 2) // 2)
    x, y = round(lon * 8 * border), round(lat * 12 * border)
    return x + (x % border == 0), y + (y % border == 0)


def _simplified(points: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Drop points closer than 1.5 units to the line, keeping both ends."""
    slim = douglas_peucker([(float(x), float(y)) for x, y in points], 1.5)
    return [(int(x), int(y)) for x, y in slim]


def _node_positions(at_node: Mapping[Node, list[tuple[RoutableLink, int]]], level: int) -> dict[Node, tuple[int, int]]:
    """Return the Slot 7 position of every node, so that the two ends of a link differ in both axes.

    The coarse grids of the upper levels put many neighbouring nodes in one place, in one row or in one column.
    The firmware's clipping can loop forever on such a link, and then it rejects the route. Nodes with many
    neighbours choose first; a node stays inside its Level-2 cell.
    """
    border = 4096 // 4 ** ((level - 2) // 2)
    pos = {pt: _to_cell_units(pt, level) for pt in at_node}
    near = {
        pt: {end for lnk, _r in around for end in (lnk.points[0], lnk.points[-1]) if end != pt}
        for pt, around in at_node.items()
    }

    def free(value: int, taken: set[int]) -> int:
        """Return the closest value inside the cell that is not taken."""
        near_first = (v for d in range(1, border) for v in (value - d, value + d))
        return next(v for v in near_first if v not in taken and v // border == value // border and v % border)

    for pt in sorted(near, key=lambda pt: (-len(near[pt]), pt)):
        x, y = pos[pt]
        columns, rows = {pos[o][0] for o in near[pt]}, {pos[o][1] for o in near[pt]}
        if x in columns or y in rows:
            pos[pt] = free(x, columns) if x in columns else x, free(y, rows) if y in rows else y
    return pos


def _build_frames_7_9(
    links: list[RoutableLink],
    nid: dict[Node, int],
    level: int,
    pos: Mapping[Node, tuple[int, int]],
) -> tuple[bytes, bytes, int]:
    """Build Slot 7 (node coordinates, from ``pos``) and Slot 9 (link shapes) for a region block."""
    def _s3(v: int) -> bytes:
        val = abs(v) | (0x800000 if v < 0 else 0)
        return val.to_bytes(3, "big")

    scale = 4 ** ((level - 2) // 2)
    cells: dict[tuple[int, int], int] = {}
    nodes_buf = bytearray()
    for pt in nid:
        x, y = pos[pt]
        c = cells.setdefault((y >> 12, x >> 12), len(cells))
        nodes_buf.extend(struct.pack(">I", (c << 24) | ((x & 4095) << 12) | (y & 4095)))

    if len(cells) > 256:
        raise ValueError(f"Region Slot 7 cell count {len(cells)} exceeds 256")

    ct = b"".join(_s3(cy * 2400 * scale) + _s3(cx * 3600 * scale) for cy, cx in cells)
    f7 = (
        struct.pack(">H", 9)
        + _s3(2400 * scale)
        + _s3(3600 * scale)
        + struct.pack(">5H", 0x0D0C, 9, len(ct) // 2, 9 + len(ct) // 2, len(nodes_buf) // 2)
        + ct
        + bytes(nodes_buf)
    )

    tab: list[int] = []
    shapes = bytearray()
    base = 7 + 1 + len(links)
    for lnk in links:
        a, b = lnk.points[0], lnk.points[-1]
        q = [pos[a], *(_to_cell_units(pt, level) for pt in lnk.points[1:-1]), pos[b]]
        if level > 2:
            q = _simplified(q)
        rec: bytes | None = None
        if len(q) > 2:
            for k in range(8):
                x, y = q[0]
                deltas: list[tuple[int, int]] = []
                for ax, ay in q[1:]:
                    # The firmware's clipping can loop forever on an exactly vertical or horizontal step
                    dx = round((ax - x) / (1 << k)) or (1 if ax >= x else -1)
                    dy = round((ay - y) / (1 << k)) or (1 if ay >= y else -1)
                    deltas.append((dx, dy))
                    x += dx << k
                    y += dy << k
                if all(-128 <= v <= 127 for pair in deltas for v in pair):
                    rec = struct.pack(">H", (k << 12) | len(deltas)) + b"".join(
                        struct.pack(">bb", *pair) for pair in deltas
                    )
                    break
        off = base + len(shapes) // 2
        if rec is None or off > 0x7FFE:
            tab.append(0x7FFF)
        else:
            tab.append(off)
            shapes.extend(rec)

    sec = struct.pack(">H", len(tab)) + struct.pack(f">{len(tab)}H", *tab) + bytes(shapes)
    f9 = bytes(16) + struct.pack(">7H", 7, 7, 0, 7, 0, 7, len(sec) // 2) + sec
    return f7, f9, len(cells)


def _rural_percent(rtype: int, limit_kmh: int) -> float:
    """Share of rural driving that makes the firmware's travel time match the speed limit."""
    slow, fast = FIRMWARE_SPEED[min(rtype, 7)]
    if slow == fast:
        return 100.0
    pace = 1.0 / max(1.0, limit_kmh * AVERAGE_OF_LIMIT)
    return 100.0 * min(1.0, max(0.0, (1 / slow - pace) / (1 / slow - 1 / fast)))


def _measured(lnk: RoutableLink, mlon: float, mlat: float) -> tuple[float, float]:
    """Return (metres, rural percent) of a link."""
    meters = lnk.meters
    if meters is None:
        meters = sum(math.hypot((q[0] - p[0]) * mlon, (q[1] - p[1]) * mlat) for p, q in zip(lnk.points, lnk.points[1:]))
    return meters, _rural_percent(lnk.rtype, lnk.speed) if lnk.rural is None else lnk.rural


def _strong_components(links: list[RoutableLink]) -> dict[Node, int]:
    """Number the strongly connected components of the directed road graph (Kosaraju)."""
    out: dict[Node, list[Node]] = collections.defaultdict(list)
    into: dict[Node, list[Node]] = collections.defaultdict(list)
    for lnk in links:
        a, b = lnk.points[0], lnk.points[-1]
        for u, v, blocked in ((a, b, -1), (b, a, 1)):
            if lnk.oneway != blocked:
                out[u].append(v)
                into[v].append(u)
    order: list[Node] = []
    seen: set[Node] = set()
    for root in {pt for lnk in links for pt in (lnk.points[0], lnk.points[-1])}:
        if root in seen:
            continue
        seen.add(root)
        stack = [(root, iter(out[root]))]
        while stack:
            node, rest = stack[-1]
            nxt = next((v for v in rest if v not in seen), None)
            if nxt is None:
                order.append(node)
                stack.pop()
            else:
                seen.add(nxt)
                stack.append((nxt, iter(out[nxt])))
    comp: dict[Node, int] = {}
    for i, root in enumerate(reversed(order)):
        todo = [root] if root not in comp else []
        while todo:
            node = todo.pop()
            if node not in comp:
                comp[node] = i
                todo.extend(v for v in into[node] if v not in comp)
    return comp


def _weak_components(links: list[RoutableLink]) -> dict[Node, Node]:
    """Return a common node for all nodes that roads connect, one-way or not."""
    parent: dict[Node, Node] = {}

    def root(node: Node) -> Node:
        while (up := parent.setdefault(node, node)) != node:
            parent[node] = parent[up]
            node = up
        return node

    for lnk in links:
        parent[root(lnk.points[0])] = root(lnk.points[-1])
    return {node: root(node) for node in list(parent)}


def find_islands(links: list[RoutableLink]) -> set[int]:
    """Return the IDs of links in small pieces of the network that no road connects to the rest.

    A car there would be matched to a road from which no route starts, and a destination there is out of reach.
    """
    part = _weak_components(links)
    size = collections.Counter(part[lnk.points[0]] for lnk in links)
    limit = min(MIN_ISLAND_LINKS, max(size.values(), default=0))
    return {lnk.link_id for lnk in links if size[part[lnk.points[0]]] < limit}


def main_network(links: list[RoutableLink]) -> list[RoutableLink]:
    """Return the links that can be reached and left again, the ones a destination may refer to."""
    comp = _strong_components(links)
    size = collections.Counter(comp[lnk.points[0]] for lnk in links if comp[lnk.points[0]] == comp[lnk.points[-1]])
    limit = min(MIN_ISLAND_LINKS, max(size.values(), default=0))
    good = {c for c, n in size.items() if n >= limit}
    return [lnk for lnk in links if comp[lnk.points[0]] == comp[lnk.points[-1]] and comp[lnk.points[0]] in good] or links


Hop = tuple[RoutableLink, Node]


def _nearest_upper(moves: dict[Node, list[Hop]], upper: set[Node]) -> tuple[dict[Node, float], dict[Node, Hop]]:
    """Return the driving time to ``upper`` for every node that ``moves`` connects, and the next hop towards it."""
    dist = dict.fromkeys(upper, 0.0)
    toward: dict[Node, Hop] = {}
    heap = [(0.0, pt) for pt in sorted(upper)]
    while heap:
        d, node = heapq.heappop(heap)
        if d > dist[node]:
            continue
        for lnk, far in moves[node]:
            nd = d + sum(math.dist(p, q) for p, q in zip(lnk.points, lnk.points[1:])) / max(1, lnk.speed)
            if nd < dist.get(far, math.inf):
                dist[far] = nd
                toward[far] = (lnk, node)
                heapq.heappush(heap, (nd, far))
    return dist, toward


def _keep_main_network(every: list[RoutableLink], whole: dict[Node, Node], cls: int) -> None:
    """Take links that are cut off from the main network of a class out of that class."""
    upper = [lnk for lnk in every if lnk.route_class >= cls]
    comp = _strong_components(upper)
    size = collections.Counter(comp.values())
    main: dict[Node, int] = {}  # part of the map -> its largest component
    for node, c in comp.items():
        best = main.setdefault(whole[node], c)
        if (size[c], c) > (size[best], best):
            main[whole[node]] = c
    for lnk in upper:
        a, b = lnk.points[0], lnk.points[-1]
        if not comp[a] == comp[b] == main[whole[a]]:
            lnk.route_class = cls - 1


def _hops(links: Iterable[RoutableLink]) -> tuple[dict[Node, list[Hop]], dict[Node, list[Hop]]]:
    """Return the hops {node: [(link, node before it)]} and {node: [(link, node after it)]}."""
    before: dict[Node, list[Hop]] = collections.defaultdict(list)
    after: dict[Node, list[Hop]] = collections.defaultdict(list)
    for lnk in links:
        for a, b, blocked in ((lnk.points[0], lnk.points[-1], -1), (lnk.points[-1], lnk.points[0], 1)):
            if lnk.oneway != blocked:
                after[a].append((lnk, b))
                before[b].append((lnk, a))
    return before, after


def _connect_regions(links_by_region: dict[int, list[RoutableLink]], cls: int) -> None:
    """Raise roads to a class until every node of the class below has a way to it, and back, inside its region."""
    groups = {r: [lnk for lnk in lnks if lnk.route_class >= cls - 1] for r, lnks in sorted(links_by_region.items())}
    every = [lnk for lnks in groups.values() for lnk in lnks]
    upper = {pt for lnk in every if lnk.route_class >= cls for pt in (lnk.points[0], lnk.points[-1])}
    ways = [_nearest_upper(moves, upper) for moves in _hops(every)]  # to the class, from the class
    for lnks in groups.values():
        nodes = {pt for lnk in lnks for pt in (lnk.points[0], lnk.points[-1])}
        cut_off = {pt for pt in nodes if all(pt in dist for dist, _toward in ways)}
        inside = [(moves, set[Node]()) for moves in _hops(lnks)]
        fresh = nodes & upper
        while True:
            for moves, seen in inside:
                todo = list(fresh - seen)
                seen.update(todo)
                while todo:
                    for _lnk, far in moves[todo.pop()]:
                        if far not in seen:
                            seen.add(far)
                            todo.append(far)
            cut_off -= inside[0][1] & inside[1][1]
            if not cut_off:
                break
            best = min(cut_off, key=lambda pt: (sum(dist[pt] for dist, _toward in ways), pt))
            fresh = {best}
            for _dist, toward in ways:
                node = best
                while node in toward:
                    lnk, node = toward[node]
                    lnk.route_class = max(lnk.route_class, cls)
                    fresh.add(node)
            upper |= fresh
            fresh &= nodes


def _attach_motorways(every: list[RoutableLink], lost: list[RoutableLink], cls: int) -> None:
    """Raise the roads that lead from the ends of cut-off motorways to the network of a class, and back."""
    upper = {pt for lnk in every if lnk.route_class >= cls for pt in (lnk.points[0], lnk.points[-1])}
    to_upper, from_upper = (_nearest_upper(m, upper)[1] for m in _hops(x for x in every if x.route_class >= cls - 1))
    before, after = _hops(lost)
    n_links = collections.Counter(pt for lnk in lost for pt in (lnk.points[0], lnk.points[-1]))
    for toward, here, onward in ((to_upper, before, after), (from_upper, after, before)):
        for node in [pt for pt in here if pt not in onward or n_links[pt] == 1]:
            while node in toward:
                lnk, node = toward[node]
                lnk.route_class = max(lnk.route_class, cls)


def _long_distance_uses(links: list[RoutableLink]) -> collections.Counter[int]:
    """Count for every link ID how many of the fastest routes between places all over the map use it."""
    before, _after = _hops(links)
    nodes = sorted(before)
    places = nodes[:: max(1, len(nodes) // CORRIDOR_PLACES)]
    uses: collections.Counter[int] = collections.Counter()
    for goal in places:
        _dist, toward = _nearest_upper(before, {goal})
        for node in places:
            while node in toward:
                lnk, node = toward[node]
                uses[lnk.link_id] += 1
    return uses


def _merged_sizes(links_by_region: dict[int, list[RoutableLink]], cls: int) -> tuple[dict[int, tuple[int, int]], int]:
    """Return the size of the level of a class once its chains are merged.

    The result is ({Level-2 region: (links, nodes)}, nodes of the whole level); regions share some nodes.
    """
    regions_at: dict[Node, set[int]] = collections.defaultdict(set)
    at_node: dict[Node, list[RoutableLink]] = collections.defaultdict(list)
    for r, lnks in links_by_region.items():
        for lnk in lnks:
            for pt in (lnk.points[0], lnk.points[-1]):
                regions_at[pt].add(r)
                if lnk.route_class >= cls:
                    at_node[pt].append(lnk)
    links = collections.Counter({r: sum(x.route_class >= cls for x in lnks) for r, lnks in links_by_region.items()})
    nodes: collections.Counter[int] = collections.Counter()
    n_nodes = 0
    for pt, around in at_node.items():
        regions = regions_at[pt]
        if len(regions) == 1 and len(around) == 2 and _joinable(around[0], around[1], pt):
            links.subtract(regions)
        else:
            nodes.update(regions)
            n_nodes += 1
    return {r: (links[r], nodes[r]) for r in links_by_region}, n_nodes


def _planned_groups(links_by_region: dict[int, list[RoutableLink]], cls: int) -> list[list[int]]:
    """Return the Level-2 regions that will share a region on the level of a class.

    The limits have a reserve, because later changes of classes split some links. build_hierarchy() halves the same
    list, so its regions are these groups or several of them together.
    """
    sizes, _n_nodes = _merged_sizes(links_by_region, cls)

    def fits(part: list[int]) -> bool:
        n_links, n_nodes = (sum(sizes[r][i] for r in part) for i in (0, 1))
        return n_links <= PLANNED_SHARE * MAX_REGION_LINKS and n_nodes <= PLANNED_SHARE * MAX_REGION_NODES

    return _halves(sorted(links_by_region), fits)


def _fits_one_region(links_by_region: dict[int, list[RoutableLink]], cls: int) -> bool:
    sizes, n_nodes = _merged_sizes(links_by_region, cls)
    n_links = sum(links for links, _nodes in sizes.values())
    return n_links <= WHOLE_LEVEL_SHARE * WHOLE_LEVEL_LINKS and n_nodes <= WHOLE_LEVEL_SHARE * WHOLE_LEVEL_NODES


def _assign_top_class(links_by_region: dict[int, list[RoutableLink]], whole: dict[Node, Node]) -> None:
    """Choose the roads of the top level, as many as still fit in one region.

    A long route uses the top level only in the regions of start and destination. With several regions the direct
    motorway may lie in one of the others, and the route takes a long detour.
    """
    every = [lnk for lnks in links_by_region.values() for lnk in lnks]
    cls = len(UPPER_LEVELS)
    groups = {
        part[0]: [lnk for r in part for lnk in links_by_region[r] if lnk.route_class >= cls - 1]
        for part in _planned_groups(links_by_region, cls - 1)
    }
    wanted = [lnk for lnk in every if lnk.route_class >= cls]
    below = [lnk for lnk in every if lnk.route_class >= cls - 1]
    for slowest in TOP_LEVEL_RTYPES:
        for lnk in below:
            lnk.route_class = cls - 1
        chosen = [lnk for lnk in wanted if lnk.rtype <= slowest]
        for lnk in chosen:
            lnk.route_class = cls
        _keep_main_network(every, whole, cls)
        lost = [x for x in chosen if x.route_class < cls and x.rtype == 0 and x.link_type != LINK_RAMP]
        if lost:
            _attach_motorways(every, lost, cls)
            for lnk in chosen:
                lnk.route_class = cls
            _keep_main_network(every, whole, cls)
        _connect_regions(groups, cls)
        if _fits_one_region(links_by_region, cls):
            break
    else:
        return
    # Fill the room that is left with the roads that most long routes would take
    uses = _long_distance_uses(below)
    basis = [lnk.route_class for lnk in below]

    def with_roads_used(least: int) -> bool:
        """Add all roads that serve that many routes; tell if the level still fits in one region."""
        for lnk, before in zip(below, basis):
            lnk.route_class = cls if uses[lnk.link_id] >= least else before
        _keep_main_network(every, whole, cls)
        _connect_regions(groups, cls)
        return _fits_one_region(links_by_region, cls)

    steps = sorted({*uses.values(), max(uses.values(), default=0) + 1})
    with_roads_used(steps[bisect.bisect_left(steps, True, hi=len(steps) - 1, key=with_roads_used)])


def assign_upper_classes(links_by_region: dict[int, list[RoutableLink]]) -> None:
    """Adapt route_class (in place) so that long routes never get stuck.

    The search uses Level 2 inside the region of the start and of the destination only, and the upper
    levels only in the regions above these two. So there must be a way to the next level and back that
    stays in the region and respects one-way roads, and an upper level must not hold roads that are cut
    off from its main network.
    """
    every = [lnk for lnks in links_by_region.values() for lnk in lnks]
    whole = _weak_components(every)
    groups = links_by_region
    for cls in range(1, len(UPPER_LEVELS)):
        _keep_main_network(every, whole, cls)
        _connect_regions(groups, cls)
        if cls == 1:
            # The regions above Level 2 follow later; they are these groups or several of them together
            upper = {r: [lnk for lnk in lnks if lnk.route_class] for r, lnks in links_by_region.items()}
            parts = _halves(
                sorted(upper), lambda part: _upper_partition_fits([lnk for r in part for lnk in upper[r]], UPPER_LEVELS[0])
            )
            groups = {part[0]: [lnk for r in part for lnk in upper[r]] for part in parts}
    _assign_top_class(links_by_region, whole)


def _degree(incident: list[tuple[RoutableLink, int]], route_class: int) -> int:
    return sum(lnk.route_class >= route_class for lnk, _r in incident)


def _joinable(a: RoutableLink, b: RoutableLink, node: Node) -> bool:
    """True if a and b meet in node like two parts of one road (class, type and travel direction agree)."""
    into = a.oneway if a.points[-1] == node else -a.oneway
    out = b.oneway if b.points[0] == node else -b.oneway
    return (a.route_class, a.rtype, a.link_type, into) == (b.route_class, b.rtype, b.link_type, out)


def order_links(links_by_region: dict[int, list[RoutableLink]]) -> dict[int, tuple[int, bool]]:
    """Number links consecutively along the roads of the upper levels.

    An upper link names its lower links by one contiguous ID range that runs from its start to its
    end, so chains get their IDs first and are turned into one direction.
    Returns {old link ID: (new link ID, points must be reversed)}.
    """
    region = {lnk.link_id: r for r, lnks in links_by_region.items() for lnk in lnks}
    every = [lnk for r in sorted(links_by_region) for lnk in links_by_region[r]]
    at_node: dict[Node, list[tuple[RoutableLink, int]]] = collections.defaultdict(list)
    for lnk in every:
        for pt in (lnk.points[0], lnk.points[-1]):
            at_node[pt].append((lnk, region[lnk.link_id]))

    def follow(lnk: RoutableLink, node: Node) -> RoutableLink | None:
        around = [o for o, _r in at_node[node] if o.route_class >= lnk.route_class]
        if len(around) != 2:
            return None
        nxt = around[1] if around[0] is lnk else around[0]
        same_region = region[nxt.link_id] == region[lnk.link_id]
        return nxt if nxt is not lnk and same_region and _joinable(lnk, nxt, node) else None

    out: dict[int, tuple[int, bool]] = {}
    next_id = FIRST_LINK_ID
    for lnk in sorted(every, key=lambda x: x.route_class == 0):
        if lnk.link_id in out:
            continue
        # Walk back to the start of the chain, then number it forwards
        cur, start = lnk, lnk.points[-1] if lnk.oneway < 0 else lnk.points[0]
        while cur.route_class and (prev := follow(cur, start)) is not None and prev is not lnk:
            start = prev.points[0] if prev.points[-1] == start else prev.points[-1]
            cur = prev
        step: RoutableLink | None = cur
        while step is not None and step.link_id not in out:
            back = step.points[0] != start
            out[step.link_id] = (next_id, back)
            next_id += 1
            start = step.points[0] if back else step.points[-1]
            step = follow(step, start) if step.route_class else None
    return out


def _join_chains(
    links: list[RoutableLink],
    at_node: dict[Node, list[tuple[RoutableLink, int]]],
    route_class: int,
    forced: set[Node],
    mlon: float,
    mlat: float,
) -> list[RoutableLink]:
    """Merge the links of one Level-2 region into upper links; every new upper end node goes to forced."""
    out: list[RoutableLink] = []
    chain: list[RoutableLink] = []

    def flush() -> None:
        if not chain:
            return
        first, last = chain[0], chain[-1]
        measured = [_measured(c, mlon, mlat) for c in chain]
        meters = sum(m for m, _p in measured)
        points = list(first.points)
        for c in chain[1:]:
            points.extend(c.points[1:])
        rural = sum(m * p for m, p in measured) / meters if meters else measured[0][1]
        out.append(replace(first, points=points, span=last.link_id - first.link_id, meters=meters, rural=rural))
        forced.update((points[0], points[-1]))
        chain.clear()

    for lnk in sorted((x for x in links if x.route_class >= route_class), key=lambda x: x.link_id):
        if chain:
            node = chain[-1].points[-1]
            if not (
                lnk.link_id == chain[-1].link_id + 1
                and lnk.points[0] == node
                and lnk.points[-1] != chain[0].points[0]  # a node cannot be its own neighbour
                and node not in forced
                and _joinable(chain[-1], lnk, node)
                and _degree(at_node[node], route_class) == 2
            ):
                flush()
        chain.append(lnk)
    flush()
    return out


@dataclass
class Level:
    """Routing graph of one level; regions and links are keyed by the region index within the level."""

    level: int
    links: dict[int, list[RoutableLink]]
    parent: dict[int, int] = field(default_factory=dict)
    children: dict[int, list[int]] = field(default_factory=dict)
    at_node: dict[Node, list[tuple[RoutableLink, int]]] = field(default_factory=lambda: collections.defaultdict(list))
    nids: dict[int, dict[Node, int]] = field(default_factory=dict)
    n_boundary: dict[int, int] = field(default_factory=dict)
    pos: dict[Node, tuple[int, int]] = field(default_factory=dict)  # node -> Slot 7 position

    def index_nodes(self, below: Level | None) -> None:
        """Number the nodes per region, shared ones first; a parent also holds copies of its children's upper nodes."""
        for r, lnks in self.links.items():
            for lnk in lnks:
                for pt in (lnk.points[0], lnk.points[-1]):
                    self.at_node[pt].append((lnk, r))
        for r, lnks in self.links.items():
            pts = {pt for lnk in lnks for pt in (lnk.points[0], lnk.points[-1])}
            if below is not None:
                pts.update(pt for c in self.children[r] for pt in below.nids[c] if pt in self.at_node)
            shared = {pt for pt in pts if any(o != r for _lnk, o in self.at_node[pt])}
            self.nids[r] = {pt: i for i, pt in enumerate(sorted(shared) + sorted(pts - shared))}
            self.n_boundary[r] = len(shared)
        self.pos = _node_positions(self.at_node, self.level)


def _halves(regions: list[int], fits: Callable[[list[int]], bool]) -> list[list[int]]:
    """Cut a list of regions in half until every part fits."""
    if len(regions) <= 1 or fits(regions):
        return [regions]
    mid = len(regions) // 2
    return _halves(regions[:mid], fits) + _halves(regions[mid:], fits)


def _upper_partition_fits(lnks: list[RoutableLink], level: int, whole_level: bool = False) -> bool:
    nodes = {pt for lnk in lnks for pt in (lnk.points[0], lnk.points[-1])}
    max_links, max_nodes = (WHOLE_LEVEL_LINKS, WHOLE_LEVEL_NODES) if whole_level else (MAX_REGION_LINKS, MAX_REGION_NODES)
    if len(lnks) > max_links or len(nodes) > max_nodes:
        return False
    cells = {(x >> 12, y >> 12) for x, y in (_to_cell_units(pt, level) for pt in nodes)}
    words = 8 + len(lnks) + sum(
        _estimate_shape_words(_simplified([_to_cell_units(pt, level) for pt in lnk.points])) for lnk in lnks
    )
    return len(cells) <= MAX_REGION_CELLS and words <= MAX_REGION_SLOT9_WORDS


def build_hierarchy(
    links_by_region: dict[int, list[RoutableLink]],
    mlon: float,
    mlat: float,
) -> list[Level]:
    """Return the Level-2 graph followed by the upper levels that hold at least one link."""
    links_by_region = {
        r: [lnk for lnk in lnks if len(lnk.points) >= 2 and lnk.points[0] != lnk.points[-1]]
        for r, lnks in links_by_region.items()
    }
    base = Level(2, links_by_region)
    base.index_nodes(None)

    # Coarsest level first: a node of one level has to be a node of every level below it
    top = max((lnk.route_class for lnks in links_by_region.values() for lnk in lnks), default=0)
    # A node that several regions share stays one: a neighbour may have its only way up there
    forced: set[Node] = {pt for pt, around in base.at_node.items() if len({r for _lnk, r in around}) > 1}
    merged: dict[int, dict[int, list[RoutableLink]]] = {}
    for cls in range(min(top, len(UPPER_LEVELS)), 0, -1):
        merged[cls] = {
            r: _join_chains(lnks, base.at_node, cls, forced, mlon, mlat) for r, lnks in links_by_region.items()
        }

    levels = [base]
    everywhere = sorted(links_by_region)
    lower = {r: r for r in everywhere}  # Level-2 region -> its region on the level below
    for cls in sorted(merged):
        level = UPPER_LEVELS[cls - 1]

        def fits(part: list[int]) -> bool:
            # A region of the level below stays in one piece
            return len({lower[r] for r in part}) == 1 or _upper_partition_fits(
                [lnk for r in part for lnk in merged[cls][r]], level, len(part) == len(everywhere)
            )

        upper = Level(level, {})
        for idx, part in enumerate(_halves(everywhere, fits)):
            upper.children[idx] = sorted({lower[r] for r in part})
            levels[-1].parent.update((r, idx) for r in upper.children[idx])
            upper.links[idx] = [replace(lnk, route_class=lnk.route_class - cls) for r in part for lnk in merged[cls][r]]
        lower = {r: levels[-1].parent[below] for r, below in lower.items()}
        upper.index_nodes(levels[-1])
        levels.append(upper)
    return levels


def _continuation(edges: list[tuple[int, int, bool, bool]], pos: int) -> int:
    """Position of the link that goes straight on after arriving through edge pos, 15 = none.

    edges: (slot-2 index, compass angle, may arrive here, may leave here).
    """
    _i, angle, arrives, _l = edges[pos]
    if not arrives:
        return 15
    best, best_turn = 15, MAX_CONTINUATION_TURN + 1
    for k, (_i, other, _a, leaves) in enumerate(edges[:15]):
        turn = abs((other - angle) % 360 - 180)
        if k != pos and leaves and turn < best_turn:
            best, best_turn = k, turn
    return best


def _build_region_block(
    levels: list[Level],
    depth: int,
    region_idx: int,
    mlon: float,
    mlat: float,
) -> tuple[bytes, int]:
    """Serialize one region block (Slots 0, 1, 2, 3, 4, 7, 9) padded to 2048 B; also return its cell count."""
    lev = levels[depth]
    nid, nids = lev.nids[region_idx], lev.nids
    n, n_boundary = len(nid), lev.n_boundary[region_idx]
    if n > 0x1FFF:
        raise ValueError(f"Region {region_idx} node count {n} exceeds 13-bit limit 8191")

    # (link, owning region); links of other regions at a shared node get a local Slot-2 record too
    owners: dict[int, tuple[RoutableLink, int]] = {lnk.link_id: (lnk, region_idx) for lnk in lev.links[region_idx]}
    for pt in nid:
        owners.update((lnk.link_id, (lnk, o)) for lnk, o in lev.at_node[pt])
    items = sorted(owners.values(), key=lambda it: it[0].link_id)

    def _ang(u: Node, v: Node) -> int:
        if u == v:
            return 0
        return round(math.degrees(math.atan2((v[0] - u[0]) * mlon, (v[1] - u[1]) * mlat))) % 360

    # node -> (sort key, neighbour, slot-2 index, angle, far region, is link end, oneway)
    adj: dict[int, list[tuple[tuple[int, int], int, int, int, int, bool, int]]] = collections.defaultdict(list)
    starts: list[int] = []
    for i, (lnk, owner) in enumerate(items):
        p, q = lnk.points[0], lnk.points[-1]
        a, b = nid.get(p), nid.get(q)
        starts.append(a if a is not None else b)  # type: ignore[arg-type]
        # Links that go on in the upper levels come first, in the same order on every level
        key = (-lnk.route_class, lnk.link_id)
        if a is not None:
            r = region_idx if b is not None else owner
            adj[a].append((key, nids[r][q], i, _ang(p, lnk.points[1]), r, False, lnk.oneway))
        if b is not None:
            r = region_idx if a is not None else owner
            adj[b].append((key, nids[r][p], i, _ang(q, lnk.points[-2]), r, True, lnk.oneway))
    for lst in adj.values():
        lst.sort()
    sum_deg = sum(min(len(v), MAX_NODE_DEGREE) for v in adj.values())

    f0 = bytearray(struct.pack(">9H", 9, n, sum_deg, 1, n, n_boundary, sum_deg, 0, lev.level - 2))
    f1 = bytearray()
    f3 = bytearray()
    f4 = bytearray()
    for pt, k in nid.items():
        edges = adj[k][:MAX_NODE_DEGREE]
        if not edges:
            raise ValueError(f"Region {region_idx} node {k} has 0 incident links")
        # The same node in the regions above: parent, grandparent, ...
        anc, ups = region_idx, []
        for below, up in zip(levels[depth:], levels[depth + 1 :]):
            anc = below.parent[anc]
            if pt not in up.nids[anc]:
                break
            ups.append((up.nids[anc][pt], min(len(up.at_node[pt]), MAX_NODE_DEGREE)))
        for j, (up_node, up_deg) in enumerate(ups):
            last = 0x0800 if j == len(ups) - 1 else 0
            f3.extend(struct.pack(">3H", ((up_deg - 1) << 12) | last | 0x0400, up_node, len(f4) // 2))
            for w in range(0, up_deg, 4):  # upper link i is link i of this node
                f4.extend(struct.pack(">H", sum((w + i if w + i < up_deg else 15) << (4 * i) for i in range(4))))

        is_b = 1 if k < n_boundary else 0
        f0.extend(
            struct.pack(">IBB", (len(ups) << 27) | (is_b << 25) | ((len(edges) - 1) << 21) | (len(f1) // 2), 0, 0)
        )
        flow = [
            (s2_idx, ang, oneway != (-1 if at_end else 1), oneway != (1 if at_end else -1))
            for _key, _nb, s2_idx, ang, _r, at_end, oneway in edges
        ]
        for pos, (_key, nb, s2_idx, ang, r, at_end, _ow) in enumerate(edges):
            w2 = (0x2000 if at_end else 0) | (_continuation(flow, pos) << 9) | ang
            f1.extend(struct.pack(">3H", nb & 0x1FFF, s2_idx & 0x7FFF, w2))
            if is_b:
                f1.extend(struct.pack(">H", r & 0xFFFF))
        if ups:
            f1.extend(struct.pack(">H", len(f3) // 6 - len(ups)))  # index of the node's first Slot 3 record

    f2 = bytearray(struct.pack(">3H", 3, 0, len(items)))
    for (lnk, _owner), start in zip(items, starts):
        exact, rural = _measured(lnk, mlon, mlat)
        meters = max(1, int(exact))
        exp = 0
        while meters > 0xFFD:
            meters >>= 2
            exp += 1
        direction = {1: 2, -1: 1}.get(lnk.oneway, 3)
        lanes = 4 if lnk.link_type == 2 else 3
        f2.extend(
            struct.pack(
                ">IHHHHHHH",
                lnk.link_id,
                lnk.span,
                (lnk.route_class << 13) | 0x0800,
                (direction << 14) | 0x1800 | (lanes << 7) | (lnk.link_type << 4) | lnk.rtype,
                (exp << 12) | meters,
                start,
                0x4000 | (min(8, max(3, round(lnk.speed * AVERAGE_OF_LIMIT / 10))) << 4),
                (lnk.link_type << 11) | (round(rural) << 4),
            )
        )

    f7, f9, n_cells = _build_frames_7_9([it[0] for it in items], nid, lev.level, lev.pos)
    slots: dict[int, bytes] = {0: bytes(f0), 1: bytes(f1), 2: bytes(f2), 7: f7, 9: f9}
    if f3:
        slots[3] = struct.pack(">2H", len(f3) // 6, 0) + bytes(f3)
        slots[4] = bytes(f4)

    off = 0x37
    tab = bytearray()
    for i in range(15):
        f = slots.get(i)
        if f:
            if len(f) // 2 > 0xFFFF:
                raise ValueError(f"Region {region_idx} Slot {i} exceeds 65535 words")
            tab.extend(struct.pack(">IH", off, len(f) // 2))
            off += len(f) // 2
        else:
            tab.extend(struct.pack(">IH", 0xFFFFFFFF, 0))

    blk = bytearray(struct.pack(">HHI", 0x37, region_idx, 0x03000000) + bytes(tab) + bytes(12))
    for i in sorted(slots):
        blk.extend(slots[i])
    blk.extend(bytes((-len(blk)) % SECTOR_SIZE))
    return bytes(blk), n_cells


def build_region_kwi(
    links_by_region: dict[int, list[RoutableLink]],
    partitions: list[RegionPartition],
    overall_bbox: tuple[float, float, float, float],
    levels: list[Level] | None = None,
) -> tuple[bytes, RegionBuildStats]:
    """Build complete synthetic REGION.KWI: Level-2 regions and, where major roads exist, Levels 4/6/8.

    Upper links need link IDs in the order that order_links() assigns. ``levels`` is the result of
    build_hierarchy() if it is already there.
    """
    if not partitions:
        partitions = [RegionPartition(region_idx=0, parcel_keys=[], bbox=overall_bbox)]

    n_reg = len(partitions)
    mlon, mlat = l0_metric_scales(0.5 * (overall_bbox[1] + overall_bbox[3]))
    levels = levels or build_hierarchy({p.region_idx: links_by_region.get(p.region_idx, []) for p in partitions}, mlon, mlat)

    stats = RegionBuildStats(num_regions=n_reg)
    stats.total_nodes = sum(len(x) for x in levels[0].nids.values())
    stats.total_boundary_nodes = sum(levels[0].n_boundary.values())
    stats.total_links = sum(len(x) for x in levels[0].links.values())
    stats.upper_regions = {lev.level: len(lev.links) for lev in levels[1:]}
    stats.upper_links = {lev.level: sum(len(x) for x in lev.links.values()) for lev in levels[1:]}

    Box = tuple[float, float, float, float]
    boxes: list[dict[int, Box]] = [{p.region_idx: p.bbox for p in partitions}]
    for lev in levels[1:]:
        kids = {r: [boxes[-1][c] for c in lev.children[r]] for r in lev.links}
        boxes.append(
            {
                r: (min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs))
                for r, bs in kids.items()
            }
        )

    def _box(b: Box) -> bytes:
        min_lon, min_lat, max_lon, max_lat = b
        return (
            _encode_s24_region(max_lat)
            + _encode_s24_region(min_lat)
            + _encode_s24_region(min_lon)
            + _encode_s24_region(max_lon)
        )

    # Table order: -32, 8, 6, 4, 2; a level without roads keeps one entry without a block
    counts = {lev.level: len(lev.links) for lev in levels}
    order = (-32, 8, 6, 4, 2)
    total_regions = sum(counts.get(lv, 1) for lv in order)
    table_sz32 = (total_regions * 24 + LOG_SIZE - 1) // LOG_SIZE
    h = region_header()
    struct.pack_into(">I", h, 4, total_regions)
    struct.pack_into(">H", h, 12, table_sz32)
    for i, lv in enumerate(order):
        struct.pack_into(">H", h, 50 + 16 * i + 2, counts.get(lv, 1))

    hdr_len = len(h) + total_regions * 24
    cur_sec = (hdr_len + SECTOR_SIZE - 1) // SECTOR_SIZE
    blocks = bytearray()
    entries: dict[tuple[int, int], tuple[int, int]] = {}
    for depth, lev in enumerate(levels):
        for r in sorted(lev.links):
            if not lev.links[r] and depth:
                entries[lev.level, r] = (0xFFFFFFFF, 0)
                continue
            blk, n_cells = _build_region_block(levels, depth, r, mlon, mlat)
            if not depth:
                stats.total_cells += n_cells
            entries[lev.level, r] = ((cur_sec + len(blocks) // SECTOR_SIZE) << 8, len(blk) // LOG_SIZE)
            blocks.extend(blk)

    h.extend(b"\xff" * 14 + bytes(2) + bytes.fromhex("0001ffffffff0000"))
    for lv in order[1:]:
        depth = lv // 2 - 1
        if depth >= len(levels):
            n_children = counts.get(lv - 2, 1)
            parent = 0xFFFF if lv == 8 else 0
            h.extend(_box(overall_bbox) + struct.pack(">HIIH", parent, n_children, 0xFFFFFFFF, 0))
            continue
        lev = levels[depth]
        for r in sorted(lev.links):
            kids_of = lev.children.get(r, [])
            family = (kids_of[0] << 16) | len(kids_of) if kids_of else 0xFFFF0000
            parent = 0xFFFF if lv == 8 else lev.parent.get(r, 0)
            h.extend(_box(boxes[depth][r]) + struct.pack(">HIIH", parent, family, *entries[lv, r]))
    h.extend(bytes((-len(h)) % SECTOR_SIZE))

    out = bytes(h) + bytes(blocks)
    stats.region_bytes = len(out)
    return out, stats
