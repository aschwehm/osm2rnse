"""Pure-Python OSM reader for both .osm.pbf and GeoPackage (.gpkg) files."""

from __future__ import annotations

import re
import sqlite3
import struct
import zlib
from array import array
from bisect import bisect_left
from dataclasses import dataclass, field, replace
import math
from pathlib import Path
from typing import BinaryIO, Iterator

# Highway classes mapped to RNS-E road hierarchy (car-navigable + major service)
SUPPORTED_HIGHWAYS = frozenset(
    {
        "motorway",
        "motorway_link",
        "trunk",
        "trunk_link",
        "primary",
        "primary_link",
        "secondary",
        "secondary_link",
        "tertiary",
        "tertiary_link",
        "unclassified",
        "residential",
        "living_street",
        "pedestrian",
        "service",
        "road",
    }
)

SUPPORTED_PLACES = frozenset({"city", "town", "village", "suburb", "hamlet"})

WATER_POLYGONS = frozenset({"water", "riverbank", "reservoir", "basin", "pond", "lake"})
URBAN_POLYGONS = frozenset({"residential", "retail"})
INDUSTRIAL_POLYGONS = frozenset({"industrial", "commercial", "quarry", "railway", "port"})
GREEN_POLYGONS = frozenset({"forest", "wood", "park", "grass", "meadow", "recreation_ground", "village_green", "vineyard", "orchard", "cemetery", "allotments"})

BBox = tuple[float, float, float, float]  # (min_lon, min_lat, max_lon, max_lat)


@dataclass(slots=True)
class RoadFeature:
    coords: list[tuple[float, float]]
    highway: str
    name: str | None = None
    ref: str | None = None
    oneway: int = 0  # 1 along coords, -1 against, 0 both
    tunnel: bool = False
    bridge: bool = False
    maxspeed: int | None = None  # km/h
    roundabout: bool = False


@dataclass(slots=True)
class BackgroundLineFeature:
    coords: list[tuple[float, float]]
    kind: str  # "railway", "river", "canal", "stream"
    name: str | None = None


@dataclass(slots=True)
class PolygonFeature:
    rings: list[list[tuple[float, float]]]
    kind: str  # "water", "riverbank", "residential", "industrial", "commercial", "forest", "park"
    name: str | None = None


@dataclass(slots=True)
class PlaceFeature:
    lon: float
    lat: float
    name: str
    place: str


@dataclass(slots=True)
class AddressPoint:
    lon: float
    lat: float
    street: str
    housenumber: str
    postcode: str | None = None


@dataclass(slots=True)
class PoiFeature:
    lon: float
    lat: float
    name: str
    ctgy: int
    address: str | None = None
    phone: str | None = None


@dataclass
class OsmDataset:
    roads: list[RoadFeature] = field(default_factory=list)
    bg_lines: list[BackgroundLineFeature] = field(default_factory=list)
    polygons: list[PolygonFeature] = field(default_factory=list)
    places: list[PlaceFeature] = field(default_factory=list)
    addresses: list[AddressPoint] = field(default_factory=list)
    pois: list[PoiFeature] = field(default_factory=list)
    bbox: BBox | None = None


_POI_AMENITY_CTGY: dict[str, int] = {
    "restaurant": 0x1080,
    "cafe": 0x1080,
    "fast_food": 0x1080,
    "parking": 0x3100,
    "fuel": 0x3200,
    "hospital": 0x7200,
    "pharmacy": 0x7500,
}


# Access values that make a place useless as a public navigation target
_POI_BLOCKED_ACCESS = frozenset(
    {"private", "no", "customers", "employees", "delivery", "permissive_private", "permit", "emergency", "residents", "military"}
)
_PARKING_PUBLIC_ACCESS = frozenset({"yes", "permissive", "public", "designated"})
_LIFECYCLE = ("disused", "abandoned", "construction", "proposed", "demolished", "razed", "removed")
_FAKE_STATIONS = frozenset({"miniature", "model", "narrow_gauge", "disused", "abandoned", "historic", "funicular"})
_NOT_A_HOSPITAL = frozenset(
    {"dentist", "doctor", "nursing_home", "nurse", "veterinary", "alternative", "physiotherapist", "podiatrist", "psychotherapist"}
)
_RE_NONPUBLIC_PARKING = re.compile(
    r"mitarbeiter|personal|privat|bewohner|anwohner|mieter|lehrer|behindert|g(?:ä|ae)ste\b|kunden|"
    r"motorr(?:a|ä)d|fahrr(?:a|ä)d|bicycle|motorcycle|staff|resident|customers|supercharger|schule\b",
    re.IGNORECASE,
)
_RE_NONPUBLIC_FUEL = re.compile(
    r"betriebs|depot|bauhof|\blkw\b|\btrucks?\b|tankpool|werkstankstelle|flugplatz|bootstankstelle", re.IGNORECASE
)
_RE_NOT_HOSPITAL = re.compile(
    r"pflege|senioren|altenheim|altersheim|hospiz|zahn|dental|tier(?:arzt|klinik|praxis)|veterin", re.IGNORECASE
)
_RE_CANTEEN = re.compile(r"\b(?:mensa|kantine|betriebsrestaurant|personalrestaurant)\b", re.IGNORECASE)
_GENERIC_POI_NAMES = frozenset({"parkhaus", "parkplatz", "tiefgarage"})
_POI_TAG_RE = re.compile(
    r"(?:access|motor_vehicle|motorcar|vehicle|healthcare|station|historic|usage|fee|social_facility|railway:preserved)$|fuel:|"
    r"(?:disused|abandoned|construction|proposed|demolished|razed|removed)(?::|$)"
)


def is_included_parking(tags: dict[str, str], name: str | None = None) -> bool:
    """Keep only car parks open to the public.

    Named (real ``name`` tag, not just an operator), multi-storey/underground, or capacity >= 50.
    An unnamed garage is usually a residents' garage, so it needs a sign of public use.
    """
    access = (tags.get("access") or "").strip().lower()
    if access and access not in _PARKING_PUBLIC_ACCESS:
        return False
    if any((tags.get(k) or "").lower() in ("no", "private") for k in ("motorcar", "motor_vehicle", "vehicle")):
        return False
    label = (name or tags.get("name") or "").strip()
    if _RE_NONPUBLIC_PARKING.search(label):
        return False
    cap_raw = (tags.get("capacity") or "").strip()
    cap = int(cap_raw) if cap_raw.isdecimal() else None
    if cap is not None and cap >= 50:
        return True
    pk = (tags.get("parking") or "").strip().lower()
    if pk in ("multi-storey", "underground"):
        return bool(label or access) or (tags.get("fee") or "no").lower() != "no"
    return bool(label) and (cap is None or cap >= 10)


def _is_nonsensical_poi(tags: dict[str, str], main_key: str, ctgy: int, name: str) -> bool:
    """True for places that exist in OSM but are no usable navigation target of their category."""
    if (tags.get("access") or "").strip().lower() in _POI_BLOCKED_ACCESS:
        return True
    if any((tags.get(k) or "no").lower() != "no" or f"{k}:{main_key}" in tags for k in _LIFECYCLE):
        return True
    if ctgy == 0x3200:
        fuels = {k for k, v in tags.items() if k.startswith("fuel:") and v.lower() not in ("no", "")}
        truck_only = bool(fuels) and not fuels - {"fuel:HGV_diesel", "fuel:adblue"}
        return bool(
            tags.get("railway")
            or truck_only
            or any((tags.get(k) or "").lower() in ("no", "private") for k in ("motorcar", "motor_vehicle", "vehicle"))
            or (tags.get("shop") in ("car_repair", "car") and not fuels)
            or any(_RE_NONPUBLIC_FUEL.search(v) for v in (name, tags.get("operator") or ""))
        )
    if ctgy == 0x4200:
        kinds = {(tags.get(k) or "").lower() for k in ("station", "usage")}
        return bool(
            kinds & _FAKE_STATIONS
            or "tourism" in kinds
            or any((tags.get(k) or "no").lower() != "no" for k in ("railway:preserved", "historic"))
            or not tags.get("name")
        )
    if ctgy == 0x7200:
        return tags.get("healthcare") in _NOT_A_HOSPITAL or bool(tags.get("social_facility") or _RE_NOT_HOSPITAL.search(name))
    if ctgy == 0x7500:
        return tags.get("healthcare") == "veterinary" or bool(re.search(r"tierarzt|tierklinik", name, re.IGNORECASE))
    if ctgy == 0x1080:
        return bool(_RE_CANTEEN.search(name))
    return False


def _classify_poi(
    tags: dict[str, str],
    col_name: str | None = None,
    *,
    allow_fastfood_cafe: bool = False,
) -> tuple[int, str, str | None, str | None] | None:
    """Classify OSM tag dict into (ctgy, name, address, phone) or None."""
    if col_name and not tags.get("name"):
        tags = {**tags, "name": col_name}
    amenity = (tags.get("amenity") or "").strip()
    if amenity in ("cafe", "fast_food") and not allow_fastfood_cafe:
        return None
    ctgy = _POI_AMENITY_CTGY.get(amenity)
    main_key = "amenity"
    if ctgy is None:
        if (tags.get("tourism") or "").strip() == "hotel":
            ctgy, main_key = 0x2080, "tourism"
        elif (tags.get("railway") or "").strip() in ("station", "halt"):
            ctgy, main_key = 0x4200, "railway"
        elif (tags.get("shop") or "").strip() == "supermarket":
            ctgy, main_key = 0x7480, "shop"
        else:
            return None

    real_name = (tags.get("name") or "").strip()
    name = real_name or (tags.get("brand") or tags.get("operator") or "").strip()
    if _is_nonsensical_poi(tags, main_key, ctgy, name):
        return None
    if ctgy == 0x3100:
        if not is_included_parking(tags, real_name):
            return None
        name = real_name
        if not name:
            pk = (tags.get("parking") or "").strip().lower()
            name = "Parkhaus" if pk in ("multi-storey", "underground") else "Parkplatz"
    elif not name:
        return None

    street = (tags.get("addr:street") or "").strip()
    hn = (tags.get("addr:housenumber") or "").strip()
    addr = f"{street} {hn}".strip() if (street and hn) else (street or None)
    phone = (tags.get("phone") or tags.get("contact:phone") or "").strip() or None
    return ctgy, name, addr, phone


def _norm_poi_name(name: str) -> str:
    return re.sub(r"[\W_]+", "", name.casefold())


def _same_poi_name(a: str, b: str) -> bool:
    """Equal, or one is the short form of the other ("Mizu" / "Mizu - Japanese Grill")."""
    short, long = sorted((a, b), key=len)
    return a == b or (len(short) >= 4 and long.startswith(short))


def dedupe_pois(pois: list[PoiFeature], radius_m: float = 40.0) -> list[PoiFeature]:
    """Drop repeated POIs of one category within ``radius_m``: same name, or one of them unnamed.

    OSM often maps one place as a node plus its building. The better documented entry survives and
    inherits a missing address or phone number.
    """
    cell = radius_m / 111_320.0
    # Named before generic, then most details first; coordinates keep the result independent of file order
    order = sorted(
        pois,
        key=lambda p: (_norm_poi_name(p.name) in _GENERIC_POI_NAMES, -bool(p.address) - bool(p.phone), p.lat, p.lon, p.name),
    )
    grid: dict[tuple[int, int, int], list[PoiFeature]] = {}
    kept: list[PoiFeature] = []
    for p in order:
        cos = max(0.05, math.cos(math.radians(p.lat)))
        nm = _norm_poi_name(p.name)
        gy, gx = math.floor(p.lat / cell), math.floor(p.lon / cell)
        reach = math.ceil(1.0 / cos)
        near = (
            q
            for cy in range(gy - 1, gy + 2)
            for cx in range(gx - reach, gx + reach + 1)
            for q in grid.get((p.ctgy, cy, cx), ())
            if (nm in _GENERIC_POI_NAMES or _same_poi_name(nm, _norm_poi_name(q.name)))
            and math.hypot(p.lat - q.lat, (p.lon - q.lon) * cos) * 111_320.0 <= radius_m
        )
        twin = next(near, None)
        if twin is not None:
            twin.address = twin.address or p.address
            twin.phone = twin.phone or p.phone
            continue
        grid.setdefault((p.ctgy, gy, gx), []).append(p)
        kept.append(p)
    return kept


def drop_customer_parking(pois: list[PoiFeature], radius_m: float = 150.0) -> list[PoiFeature]:
    """Drop car parks that carry the name of the restaurant, shop or hotel next to them."""
    owners: dict[str, list[PoiFeature]] = {}
    for p in pois:
        if p.ctgy != 0x3100:
            owners.setdefault(_norm_poi_name(p.name), []).append(p)
    return [
        p
        for p in pois
        if p.ctgy != 0x3100
        or all(
            math.hypot(p.lat - q.lat, (p.lon - q.lon) * math.cos(math.radians(p.lat))) * 111_320.0 > radius_m
            for q in owners.get(_norm_poi_name(p.name), ())
        )
    ]


def _bbox_intersects(coords: list[tuple[float, float]], bbox: BBox) -> bool:
    min_lon, min_lat, max_lon, max_lat = bbox
    xs = [p[0] for p in coords]
    ys = [p[1] for p in coords]
    return not (max(xs) < min_lon or min(xs) > max_lon or max(ys) < min_lat or min(ys) > max_lat)


def _classify_polygon(tags: dict[str, str]) -> str | None:
    if tags.get("building"):
        return None
    nat = tags.get("natural", "")
    ww = tags.get("waterway", "")
    lu = tags.get("landuse", "")
    leis = tags.get("leisure", "")
    water = tags.get("water", "")

    if nat == "water" or ww == "riverbank" or water in ("river", "lake", "pond", "canal", "reservoir"):
        return "riverbank" if (ww == "riverbank" or water == "river") else "water"
    if lu in URBAN_POLYGONS:
        return "residential"
    if lu == "commercial":
        return "commercial"
    if lu in INDUSTRIAL_POLYGONS:
        return "industrial"
    if lu in ("forest",) or nat in ("wood",):
        return "forest"
    if leis in ("park", "garden", "nature_reserve", "recreation_ground") or lu in ("park", "recreation_ground", "village_green", "cemetery"):
        return "park"
    return None


def _classify_bg_line(tags: dict[str, str]) -> str | None:
    if tags.get("railway") == "rail":
        return "railway"
    ww = tags.get("waterway")
    if ww in ("river", "canal", "stream"):
        return ww
    return None


def _parse_bool_tag(val: str | None) -> bool:
    return val in ("yes", "true", "1", "-1")


# National default limits (km/h) behind implicit values such as "DE:rural": (rural, motorway)
_IMPLICIT_SPEED = {
    "DE": (100, 130),
    "AT": (100, 130),
    "CH": (80, 120),
    "LI": (80, 120),
    "FR": (80, 130),
    "NL": (80, 100),
    "BE": (70, 120),
    "LU": (90, 130),
}
_SPEED_KEYS = (
    "maxspeed",
    "maxspeed:forward",
    "maxspeed:backward",
    "maxspeed:type",
    "source:maxspeed",
    "zone:maxspeed",
    "zone:traffic",
)
_ROUNDABOUT = frozenset({"roundabout", "circular"})


def parse_maxspeed(value: str | None) -> int | None:
    """Return one OSM maxspeed value in km/h, None if it does not name a limit."""
    v = (value or "").split(";")[0].strip()
    if m := re.fullmatch(r"(\d+(?:\.\d+)?)\s*(km/h|kmh|kph|mph)?", v):
        kmh = float(m[1]) * (1.609344 if m[2] == "mph" else 1.0)
        return int(round(kmh)) or None
    low = v.lower()
    if low == "none":
        return 130
    if low in ("walk", "living_street"):
        return 10
    if m := re.fullmatch(r"([a-z]{2}):(?:zone:?)?(\w+)", low):
        rural, motorway = _IMPLICIT_SPEED.get(m[1].upper(), (90, 130))
        named = {"urban": 50, "rural": rural, "trunk": rural, "motorway": motorway, "living_street": 10, "walk": 10}
        return int(m[2]) or None if m[2].isdigit() else named.get(m[2])
    return None


def road_maxspeed(tags: dict[str, str]) -> int | None:
    """Return the first usable speed limit of a way in km/h."""
    return next((s for k in _SPEED_KEYS if (s := parse_maxspeed(tags.get(k)))), None)


def road_oneway(tags: dict[str, str], highway: str) -> int:
    """Return 1 (along the way), -1 (against it) or 0 (both), with OSM's implied one-ways."""
    v = tags.get("oneway")
    if v in ("-1", "reverse"):
        return -1
    if v in ("yes", "true", "1"):
        return 1
    if v is None and (highway == "motorway" or tags.get("junction") == "roundabout"):
        return 1
    return 0



def _compute_dataset_bbox(ds: OsmDataset) -> BBox:
    min_lon = 180.0
    min_lat = 90.0
    max_lon = -180.0
    max_lat = -90.0
    found = False
    for r in ds.roads:
        for x, y in r.coords:
            found = True
            if x < min_lon:
                min_lon = x
            if x > max_lon:
                max_lon = x
            if y < min_lat:
                min_lat = y
            if y > max_lat:
                max_lat = y
    for p in ds.polygons:
        for ring in p.rings:
            for x, y in ring:
                found = True
                if x < min_lon:
                    min_lon = x
                if x > max_lon:
                    max_lon = x
                if y < min_lat:
                    min_lat = y
                if y > max_lat:
                    max_lat = y
    for pl in ds.places:
        found = True
        min_lon = min(min_lon, pl.lon)
        max_lon = max(max_lon, pl.lon)
        min_lat = min(min_lat, pl.lat)
        max_lat = max(max_lat, pl.lat)
    if not found:
        return (0.0, 0.0, 0.0, 0.0)
    return (min_lon, min_lat, max_lon, max_lat)


# ---------------------------------------------------------------------------
# Pure-Python GeoPackage (.gpkg) reader
# ---------------------------------------------------------------------------

_HSTORE_PAIR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"=>"((?:[^"\\]|\\.)*)"')


def parse_hstore_tags(raw: str | None) -> dict[str, str]:
    """Parse GDAL/osm2pgsql hstore string in GeoPackage other_tags column."""
    if not raw:
        return {}
    out: dict[str, str] = {}
    for m in _HSTORE_PAIR_RE.finditer(raw):
        k = m.group(1).replace('\\"', '"').replace("\\\\", "\\")
        v = m.group(2).replace('\\"', '"').replace("\\\\", "\\")
        out[k] = v
    return out


def decode_wkb(wkb: bytes | memoryview, offset: int = 0) -> tuple[str, object, int]:
    """Decode ISO WKB geometry (Point, LineString, Polygon, Multi*, GeometryCollection)."""
    mv = memoryview(wkb)
    endian_flag = mv[offset]
    endian = "<" if endian_flag == 1 else ">"
    gtype_raw = struct.unpack_from(endian + "I", mv, offset + 1)[0]
    offset += 5

    # Handle EWKB / ISO Z/M/ZM flags
    has_z = bool(gtype_raw & 0x80000000) or (1000 <= (gtype_raw % 10000) < 2000) or (3000 <= (gtype_raw % 10000) < 4000)
    has_m = bool(gtype_raw & 0x40000000) or (2000 <= (gtype_raw % 10000) < 3000) or (3000 <= (gtype_raw % 10000) < 4000)
    if gtype_raw & 0x20000000:  # EWKB SRID present
        offset += 4
    base_type = (gtype_raw & 0xFFFF) % 1000
    dim = 2 + int(has_z) + int(has_m)
    pt_fmt = endian + ("d" * dim)
    pt_size = 8 * dim

    if base_type == 1:  # Point
        vals = struct.unpack_from(pt_fmt, mv, offset)
        return "Point", (vals[0], vals[1]), offset + pt_size

    if base_type == 2:  # LineString
        npts = struct.unpack_from(endian + "I", mv, offset)[0]
        offset += 4
        pts = []
        for _ in range(npts):
            vals = struct.unpack_from(pt_fmt, mv, offset)
            pts.append((vals[0], vals[1]))
            offset += pt_size
        return "LineString", pts, offset

    if base_type == 3:  # Polygon
        nrings = struct.unpack_from(endian + "I", mv, offset)[0]
        offset += 4
        rings = []
        for _ in range(nrings):
            npts = struct.unpack_from(endian + "I", mv, offset)[0]
            offset += 4
            ring = []
            for _ in range(npts):
                vals = struct.unpack_from(pt_fmt, mv, offset)
                ring.append((vals[0], vals[1]))
                offset += pt_size
            rings.append(ring)
        return "Polygon", rings, offset

    if base_type in (4, 5, 6, 7):  # MultiPoint, MultiLineString, MultiPolygon, GeometryCollection
        ngeoms = struct.unpack_from(endian + "I", mv, offset)[0]
        offset += 4
        items = []
        for _ in range(ngeoms):
            sub_type, sub_geom, offset = decode_wkb(mv, offset)
            items.append((sub_type, sub_geom))
        names = {4: "MultiPoint", 5: "MultiLineString", 6: "MultiPolygon", 7: "GeometryCollection"}
        return names[base_type], items, offset

    raise ValueError(f"Unsupported WKB geometry type: {gtype_raw} (base={base_type})")


def decode_gpkg_geom(blob: bytes | None) -> tuple[str, object] | None:
    """Decode GeoPackage binary geometry header + embedded WKB."""
    if not blob or len(blob) < 8:
        return None
    if blob[0:2] != b"GP":
        # Fallback: try raw WKB
        gtype, geom, _ = decode_wkb(blob, 0)
        return gtype, geom
    flags = blob[3]
    if flags & 0x10:  # empty geometry
        return None
    env_ind = (flags >> 1) & 0x07
    env_sizes = {0: 0, 1: 32, 2: 48, 3: 48, 4: 64}
    env_len = env_sizes.get(env_ind)
    if env_len is None:
        raise ValueError(f"Unsupported GeoPackage envelope indicator: {env_ind}")
    wkb_off = 8 + env_len
    if wkb_off >= len(blob):
        return None
    gtype, geom, _ = decode_wkb(blob, wkb_off)
    return gtype, geom


def _extract_linestrings(gtype: str, geom: object) -> list[list[tuple[float, float]]]:
    if gtype == "LineString":
        pts = geom  # type: ignore[assignment]
        return [pts] if len(pts) >= 2 else []
    if gtype == "MultiLineString":
        out = []
        for _, sub in geom:  # type: ignore[union-attr]
            if len(sub) >= 2:
                out.append(sub)
        return out
    if gtype == "GeometryCollection":
        out = []
        for st, sg in geom:  # type: ignore[union-attr]
            out.extend(_extract_linestrings(st, sg))
        return out
    return []


def _extract_outer_rings(gtype: str, geom: object) -> list[list[tuple[float, float]]]:
    if gtype == "Polygon":
        rings = geom  # type: ignore[assignment]
        return [rings[0]] if rings and len(rings[0]) >= 4 else []
    if gtype == "MultiPolygon":
        out = []
        for _, poly_rings in geom:  # type: ignore[union-attr]
            if poly_rings and len(poly_rings[0]) >= 4:
                out.append(poly_rings[0])
        return out
    if gtype == "GeometryCollection":
        out = []
        for st, sg in geom:  # type: ignore[union-attr]
            out.extend(_extract_outer_rings(st, sg))
        return out
    return []


def _ring_centroid(ring: list[tuple[float, float]]) -> tuple[float, float]:
    pts = ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else ring
    n = len(pts)
    return (sum(p[0] for p in pts) / n, sum(p[1] for p in pts) / n)


def read_gpkg(path: Path, bbox: BBox | None = None) -> OsmDataset:
    """Read OSM features from an ogr2ogr/QGIS-style GeoPackage (.gpkg)."""
    ds = OsmDataset()
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        tables = {row[0] for row in cur.execute("SELECT table_name FROM gpkg_contents WHERE data_type='features'").fetchall()}

        if "lines" in tables:
            cols = {c[1] for c in cur.execute('PRAGMA table_info("lines")').fetchall()}
            geom_col = "geom" if "geom" in cols else "geometry"
            select_cols = [geom_col, "name", "highway", "waterway", "railway", "other_tags"]
            sql_cols = ", ".join(c if c in cols else "NULL" for c in select_cols)
            for blob, name, highway, waterway, railway, other_tags in cur.execute(
                f'SELECT {sql_cols} FROM "lines" WHERE highway IS NOT NULL OR waterway IS NOT NULL OR railway IS NOT NULL'
            ):
                decoded = decode_gpkg_geom(blob)
                if not decoded:
                    continue
                lines = _extract_linestrings(*decoded)
                if not lines:
                    continue
                tags = parse_hstore_tags(other_tags)
                if highway in SUPPORTED_HIGHWAYS:
                    ref = tags.get("ref")
                    oneway = road_oneway(tags, highway)
                    tunnel = _parse_bool_tag(tags.get("tunnel"))
                    bridge = _parse_bool_tag(tags.get("bridge"))
                    for pts in lines:
                        if bbox and not _bbox_intersects(pts, bbox):
                            continue
                        ds.roads.append(
                            RoadFeature(
                                coords=pts,
                                highway=highway,
                                name=name,
                                ref=ref,
                                oneway=oneway,
                                tunnel=tunnel,
                                bridge=bridge,
                                maxspeed=road_maxspeed(tags),
                                roundabout=tags.get("junction") in _ROUNDABOUT,
                            )
                        )
                bg_kind = None
                if railway == "rail":
                    bg_kind = "railway"
                elif waterway in ("river", "canal", "stream"):
                    bg_kind = waterway
                if bg_kind:
                    for pts in lines:
                        if bbox and not _bbox_intersects(pts, bbox):
                            continue
                        ds.bg_lines.append(BackgroundLineFeature(coords=pts, kind=bg_kind, name=name))

        if "multipolygons" in tables:
            cols = {c[1] for c in cur.execute('PRAGMA table_info("multipolygons")').fetchall()}
            geom_col = "geom" if "geom" in cols else "geometry"
            select_cols = [geom_col, "name", "landuse", "natural", "leisure", "building", "other_tags"]
            sql_cols = ", ".join(c if c in cols else "NULL" for c in select_cols)
            where = (
                "building IS NULL AND ("
                "natural IN ('water','wood') "
                "OR landuse IN ('residential','retail','industrial','commercial','quarry','railway','port','forest','park','meadow','grass','recreation_ground','village_green','cemetery') "
                "OR leisure IN ('park','garden','nature_reserve','recreation_ground') "
                "OR other_tags LIKE '%riverbank%' OR other_tags LIKE '%\"water\"=>%'"
                ")"
            )
            for blob, name, landuse, natural, leisure, _building, other_tags in cur.execute(
                f'SELECT {sql_cols} FROM "multipolygons" WHERE {where}'
            ):
                tags = parse_hstore_tags(other_tags)
                if landuse:
                    tags["landuse"] = landuse
                if natural:
                    tags["natural"] = natural
                if leisure:
                    tags["leisure"] = leisure
                kind = _classify_polygon(tags)
                if not kind:
                    continue
                decoded = decode_gpkg_geom(blob)
                if not decoded:
                    continue
                rings = _extract_outer_rings(*decoded)
                if not rings:
                    continue
                if bbox:
                    rings = [r for r in rings if _bbox_intersects(r, bbox)]
                if rings:
                    ds.polygons.append(PolygonFeature(rings=rings, kind=kind, name=name))

        if "points" in tables:
            cols = {c[1] for c in cur.execute('PRAGMA table_info("points")').fetchall()}
            geom_col = "geom" if "geom" in cols else "geometry"
            has_other = "other_tags" in cols
            where_parts = ["(place IS NOT NULL AND name IS NOT NULL)"]
            if has_other:
                where_parts.extend(
                    [
                        "other_tags LIKE '%addr:housenumber%'",
                        "other_tags LIKE '%amenity%'",
                        "other_tags LIKE '%tourism%'",
                        "other_tags LIKE '%shop%'",
                        "other_tags LIKE '%railway%'",
                    ]
                )
            sql_cols = ", ".join(c if c in cols else "NULL" for c in (geom_col, "name", "place", "other_tags"))
            for blob, name, place, other_tags in cur.execute(
                f'SELECT {sql_cols} FROM "points" WHERE {" OR ".join(where_parts)}'
            ):
                decoded = decode_gpkg_geom(blob)
                if not decoded or decoded[0] != "Point":
                    continue
                lon, lat = decoded[1]  # type: ignore[misc]
                if bbox and not (bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]):
                    continue
                if place in SUPPORTED_PLACES and name:
                    ds.places.append(PlaceFeature(lon=lon, lat=lat, name=name, place=place))
                if other_tags:
                    tags = parse_hstore_tags(other_tags)
                    hn = tags.get("addr:housenumber")
                    st_name = tags.get("addr:street")
                    if hn and st_name:
                        ds.addresses.append(
                            AddressPoint(lon=lon, lat=lat, street=st_name, housenumber=hn, postcode=tags.get("addr:postcode"))
                        )
                    poi_info = _classify_poi(tags, col_name=name)
                    if poi_info is not None:
                        ctgy, pname, paddr, ptel = poi_info
                        ds.pois.append(PoiFeature(lon=lon, lat=lat, name=pname, ctgy=ctgy, address=paddr, phone=ptel))

        if "multipolygons" in tables:
            mp_cols = {c[1] for c in cur.execute('PRAGMA table_info("multipolygons")').fetchall()}
            mp_geom = "geom" if "geom" in mp_cols else "geometry"
            has_other = "other_tags" in mp_cols
            mp_where = [
                f"{col} IS NOT NULL" for col in ("amenity", "tourism", "shop") if col in mp_cols
            ]
            if has_other:
                mp_where.extend(
                    [
                        "other_tags LIKE '%addr:housenumber%'",
                        "other_tags LIKE '%amenity%'",
                        "other_tags LIKE '%tourism%'",
                        "other_tags LIKE '%shop%'",
                        "other_tags LIKE '%railway%'",
                    ]
                )
            if mp_where:
                mp_select = ", ".join(
                    c if c in mp_cols else "NULL"
                    for c in (mp_geom, "name", "amenity", "tourism", "shop", "other_tags")
                )
                for blob, name, amenity, tourism, shop, other_tags in cur.execute(
                    f'SELECT {mp_select} FROM "multipolygons" WHERE {" OR ".join(mp_where)}'
                ):
                    decoded = decode_gpkg_geom(blob)
                    if not decoded:
                        continue
                    rings = _extract_outer_rings(*decoded)
                    if not rings:
                        continue
                    lon, lat = _ring_centroid(rings[0])
                    if bbox and not (bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]):
                        continue
                    tags = parse_hstore_tags(other_tags)
                    if amenity:
                        tags["amenity"] = amenity
                    if tourism:
                        tags["tourism"] = tourism
                    if shop:
                        tags["shop"] = shop
                    hn = tags.get("addr:housenumber")
                    st_name = tags.get("addr:street")
                    if hn and st_name:
                        ds.addresses.append(
                            AddressPoint(lon=lon, lat=lat, street=st_name, housenumber=hn, postcode=tags.get("addr:postcode"))
                        )
                    poi_info = _classify_poi(tags, col_name=name)
                    if poi_info is not None:
                        ctgy, pname, paddr, ptel = poi_info
                        ds.pois.append(PoiFeature(lon=lon, lat=lat, name=pname, ctgy=ctgy, address=paddr, phone=ptel))
    finally:
        conn.close()

    ds.bbox = bbox if bbox else _compute_dataset_bbox(ds)
    return ds


# ---------------------------------------------------------------------------
# Pure-Python .osm.pbf reader (zero external deps)
# ---------------------------------------------------------------------------

def _read_varint(buf: bytes | memoryview, pos: int) -> tuple[int, int]:
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7


def _zigzag(n: int) -> int:
    return (n >> 1) ^ -(n & 1)


def _iter_pb_fields(buf: bytes | memoryview, start: int = 0, end: int | None = None) -> Iterator[tuple[int, int, int | memoryview]]:
    mv = memoryview(buf)
    pos = start
    limit = len(mv) if end is None else end
    while pos < limit:
        tag, pos = _read_varint(mv, pos)
        fnum = tag >> 3
        wtype = tag & 0x07
        if wtype == 0:
            val, pos = _read_varint(mv, pos)
            yield fnum, wtype, val
        elif wtype == 2:
            ln, pos = _read_varint(mv, pos)
            yield fnum, wtype, mv[pos : pos + ln]
            pos += ln
        elif wtype == 1:
            pos += 8
        elif wtype == 5:
            pos += 4
        else:
            raise ValueError(f"Unsupported protobuf wire type {wtype} at {pos}")


def _unpack_varints(buf: memoryview) -> list[int]:
    out: list[int] = []
    append = out.append
    pos = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        if b < 0x80:
            append(b)
        else:
            result = b & 0x7F
            shift = 7
            while True:
                b = buf[pos]
                pos += 1
                result |= (b & 0x7F) << shift
                if b < 0x80:
                    break
                shift += 7
            append(result)
    return out


def _unpack_svarints(buf: memoryview) -> list[int]:
    out: list[int] = []
    append = out.append
    pos = 0
    n = len(buf)
    while pos < n:
        b = buf[pos]
        pos += 1
        if b < 0x80:
            append((b >> 1) ^ -(b & 1))
        else:
            result = b & 0x7F
            shift = 7
            while True:
                b = buf[pos]
                pos += 1
                result |= (b & 0x7F) << shift
                if b < 0x80:
                    break
                shift += 7
            append((result >> 1) ^ -(result & 1))
    return out


_WAY_FILTER_KEYS = frozenset(
    {"highway", "railway", "waterway", "natural", "water", "landuse", "leisure", "addr:housenumber", "amenity", "tourism", "shop"}
)
_NODE_KV_KEYS = (
    "place",
    "name",
    "addr:housenumber",
    "addr:street",
    "addr:postcode",
    "amenity",
    "tourism",
    "railway",
    "shop",
    "parking",
    "capacity",
    "brand",
    "operator",
    "access",
    "phone",
    "contact:phone",
)


def _read_blob_payload_at(f: BinaryIO, offset: int, datasize: int) -> tuple[str, bytes]:
    f.seek(offset)
    blob_bytes = f.read(datasize)
    raw_data = b""
    zlib_data = b""
    for fnum, wtype, val in _iter_pb_fields(blob_bytes):
        if fnum == 1 and wtype == 2:
            raw_data = bytes(val)  # type: ignore[arg-type]
        elif fnum == 3 and wtype == 2:
            zlib_data = bytes(val)  # type: ignore[arg-type]
    if zlib_data:
        return "zlib", zlib.decompress(zlib_data)
    if raw_data:
        return "raw", raw_data
    raise ValueError("Unsupported PBF Blob compression")


def _iter_pbf_blobs_with_loc(path: Path) -> Iterator[tuple[str, int, int, bytes]]:
    with path.open("rb") as f:
        while True:
            hdr_len_raw = f.read(4)
            if not hdr_len_raw:
                break
            if len(hdr_len_raw) < 4:
                raise ValueError("Truncated PBF BlobHeader length")
            hdr_len = struct.unpack(">I", hdr_len_raw)[0]
            hdr_bytes = f.read(hdr_len)
            blob_type = ""
            datasize = 0
            for fnum, wtype, val in _iter_pb_fields(hdr_bytes):
                if fnum == 1 and wtype == 2:
                    blob_type = bytes(val).decode("utf-8")  # type: ignore[arg-type]
                elif fnum == 3 and wtype == 0:
                    datasize = int(val)  # type: ignore[arg-type]
            blob_offset = f.tell()
            blob_bytes = f.read(datasize)
            raw_data = b""
            zlib_data = b""
            for fnum, wtype, val in _iter_pb_fields(blob_bytes):
                if fnum == 1 and wtype == 2:
                    raw_data = bytes(val)  # type: ignore[arg-type]
                elif fnum == 3 and wtype == 2:
                    zlib_data = bytes(val)  # type: ignore[arg-type]
            if zlib_data:
                payload = zlib.decompress(zlib_data)
            elif raw_data:
                payload = raw_data
            else:
                raise ValueError(f"Unsupported PBF Blob compression in {blob_type}")
            yield blob_type, blob_offset, datasize, payload


def _iter_pbf_blobs(path: Path) -> Iterator[tuple[str, bytes]]:
    for blob_type, _off, _sz, payload in _iter_pbf_blobs_with_loc(path):
        yield blob_type, payload


def _parse_stringtable(buf: memoryview) -> list[str]:
    strs: list[str] = []
    for fnum, wtype, val in _iter_pb_fields(buf):
        if fnum == 1 and wtype == 2:
            strs.append(bytes(val).decode("utf-8", "replace"))  # type: ignore[arg-type]
    return strs


def _parse_header_bbox(payload: bytes) -> BBox | None:
    for fnum, wtype, val in _iter_pb_fields(payload):
        if fnum == 1 and wtype == 2:
            left = right = top = bottom = None
            for bf, bw, bv in _iter_pb_fields(val):  # type: ignore[arg-type]
                if bw == 0:
                    sv = _zigzag(int(bv))  # type: ignore[arg-type]
                    if bf == 1:
                        left = sv * 1e-9
                    elif bf == 2:
                        right = sv * 1e-9
                    elif bf == 3:
                        top = sv * 1e-9
                    elif bf == 4:
                        bottom = sv * 1e-9
            if None not in (left, right, top, bottom):
                return (left, bottom, right, top)  # type: ignore[return-value]
    return None


def _stitch_rings(way_seqs: list[list[int]]) -> list[list[int]]:
    """Stitch closed or open OSM multipolygon outer way node sequences into closed rings."""
    closed: list[list[int]] = []
    open_ways: list[list[int]] = []
    for seq in way_seqs:
        if len(seq) < 2:
            continue
        if seq[0] == seq[-1]:
            if len(seq) >= 4:
                closed.append(seq)
        else:
            open_ways.append(list(seq))

    while open_ways:
        cur = open_ways.pop(0)
        changed = True
        while changed and cur[0] != cur[-1]:
            changed = False
            for idx, w in enumerate(open_ways):
                if cur[-1] == w[0]:
                    cur.extend(w[1:])
                    open_ways.pop(idx)
                    changed = True
                    break
                if cur[-1] == w[-1]:
                    cur.extend(reversed(w[:-1]))
                    open_ways.pop(idx)
                    changed = True
                    break
                if cur[0] == w[-1]:
                    cur = w[:-1] + cur
                    open_ways.pop(idx)
                    changed = True
                    break
                if cur[0] == w[0]:
                    cur = list(reversed(w[1:])) + cur
                    open_ways.pop(idx)
                    changed = True
                    break
        if cur[0] == cur[-1] and len(cur) >= 4:
            closed.append(cur)
    return closed


def _parse_pbf_block_header(payload: bytes) -> tuple[memoryview | None, list[memoryview], int, int, int]:
    st_mv: memoryview | None = None
    groups: list[memoryview] = []
    granularity = 100
    lat_offset = 0
    lon_offset = 0
    for fnum, wtype, val in _iter_pb_fields(payload):
        if fnum == 1 and wtype == 2:
            st_mv = val  # type: ignore[assignment]
        elif fnum == 2 and wtype == 2:
            groups.append(val)  # type: ignore[arg-type]
        elif fnum == 17 and wtype == 0:
            granularity = int(val)  # type: ignore[arg-type]
        elif fnum == 19 and wtype == 0:
            lat_offset = int(val)  # type: ignore[arg-type]
        elif fnum == 20 and wtype == 0:
            lon_offset = int(val)  # type: ignore[arg-type]
    return st_mv, groups, granularity, lat_offset, lon_offset


def _scan_node_payload(
    payload: bytes,
    node_idx: dict[int, int],
    node_lons: array,
    node_lats: array,
    places: list[PlaceFeature] | None,
    bbox: BBox | None,
    store_bbox: BBox | None,
    needed_nodes: set[int] | None,
    addresses: list[AddressPoint] | None = None,
    pois: list[PoiFeature] | None = None,
) -> tuple[int | None, int | None]:
    """Extract needed or bbox-filtered nodes, place POIs, addr:housenumber points, and OSM POIs."""
    st_mv, groups, granularity, lat_offset, lon_offset = _parse_pbf_block_header(payload)
    st: list[str] = []
    sid_to_key: dict[int, str] = {}
    need_kv = False
    if st_mv is not None and (places is not None or addresses is not None or pois is not None):
        st = _parse_stringtable(st_mv)
        st_index = {s: idx for idx, s in enumerate(st)}
        sid_to_key = {
            sid: k for sid, k in enumerate(st) if k in _NODE_KV_KEYS or (pois is not None and _POI_TAG_RE.match(k))
        }
        has_pl_keys = places is not None and "place" in st_index and "name" in st_index
        has_ad_keys = addresses is not None and "addr:housenumber" in st_index and "addr:street" in st_index
        has_poi_keys = pois is not None and any(
            k in st_index for k in ("amenity", "tourism", "railway", "shop")
        )
        need_kv = has_pl_keys or has_ad_keys or has_poi_keys

    scale = 1e-9
    min_nid: int | None = None
    max_nid: int | None = None
    use_store_bbox = store_bbox is not None
    if store_bbox is not None:
        s_min_lon, s_min_lat, s_max_lon, s_max_lat = store_bbox
        raw_min_lon = math.floor((s_min_lon * 1e9 - lon_offset) / granularity) - 1
        raw_max_lon = math.ceil((s_max_lon * 1e9 - lon_offset) / granularity) + 1
        raw_min_lat = math.floor((s_min_lat * 1e9 - lat_offset) / granularity) - 1
        raw_max_lat = math.ceil((s_max_lat * 1e9 - lat_offset) / granularity) + 1
    else:
        raw_min_lon = raw_max_lon = raw_min_lat = raw_max_lat = 0

    for grp in groups:
        for gf, gw, gv in _iter_pb_fields(grp):
            if gf == 1 and gw == 2:  # Node
                nid = 0
                nlat = 0
                nlon = 0
                keys: list[int] = []
                vals: list[int] = []
                for nf, nw, nv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                    if nf == 1 and nw == 0:
                        nid = int(nv)  # type: ignore[arg-type]
                    elif nf == 2 and nw == 2 and need_kv:
                        keys = _unpack_varints(nv)  # type: ignore[arg-type]
                    elif nf == 3 and nw == 2 and need_kv:
                        vals = _unpack_varints(nv)  # type: ignore[arg-type]
                    elif nf == 8 and nw == 0:
                        nlat = _zigzag(int(nv))  # type: ignore[arg-type]
                    elif nf == 9 and nw == 0:
                        nlon = _zigzag(int(nv))  # type: ignore[arg-type]
                if min_nid is None or nid < min_nid:
                    min_nid = nid
                if max_nid is None or nid > max_nid:
                    max_nid = nid
                in_store = use_store_bbox and (
                    raw_min_lon <= nlon <= raw_max_lon and raw_min_lat <= nlat <= raw_max_lat
                )
                in_needed = needed_nodes is not None and nid in needed_nodes
                has_kv = need_kv and bool(keys)
                if not in_store and not in_needed and not has_kv:
                    continue
                lat_d = (lat_offset + granularity * nlat) * scale
                lon_d = (lon_offset + granularity * nlon) * scale
                if (in_store or in_needed) and nid not in node_idx:
                    node_idx[nid] = len(node_lons)
                    node_lons.append(lon_d)
                    node_lats.append(lat_d)
                if has_kv:
                    ntags: dict[str, str] = {}
                    for k_sid, v_sid in zip(keys, vals):
                        k_name = sid_to_key.get(k_sid)
                        if k_name is not None and v_sid < len(st):
                            ntags[k_name] = st[v_sid]
                    in_bb = not bbox or (bbox[0] <= lon_d <= bbox[2] and bbox[1] <= lat_d <= bbox[3])
                    if in_bb:
                        pl_val = ntags.get("place")
                        nm_val = ntags.get("name")
                        if places is not None and pl_val in SUPPORTED_PLACES and nm_val:
                            places.append(PlaceFeature(lon=lon_d, lat=lat_d, name=nm_val, place=pl_val))
                        hn_val = ntags.get("addr:housenumber")
                        st_val = ntags.get("addr:street")
                        if addresses is not None and hn_val and st_val:
                            addresses.append(
                                AddressPoint(
                                    lon=lon_d,
                                    lat=lat_d,
                                    street=st_val,
                                    housenumber=hn_val,
                                    postcode=ntags.get("addr:postcode"),
                                )
                            )
                        if pois is not None:
                            poi_info = _classify_poi(ntags)
                            if poi_info is not None:
                                ctgy, pname, paddr, ptel = poi_info
                                pois.append(
                                    PoiFeature(lon=lon_d, lat=lat_d, name=pname, ctgy=ctgy, address=paddr, phone=ptel)
                                )

            elif gf == 2 and gw == 2:  # DenseNodes
                ids_d: list[int] = []
                lats_d: list[int] = []
                lons_d: list[int] = []
                kvs: list[int] = []
                for df, dw, dv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                    if df == 1 and dw == 2:
                        ids_d = _unpack_svarints(dv)  # type: ignore[arg-type]
                    elif df == 8 and dw == 2:
                        lats_d = _unpack_svarints(dv)  # type: ignore[arg-type]
                    elif df == 9 and dw == 2:
                        lons_d = _unpack_svarints(dv)  # type: ignore[arg-type]
                    elif df == 10 and dw == 2 and need_kv:
                        kvs = _unpack_varints(dv)  # type: ignore[arg-type]

                nid = 0
                nlat = 0
                nlon = 0
                kv_idx = 0
                check_kvs = need_kv and bool(kvs)
                kv_len = len(kvs)
                for di, dlat, dlon in zip(ids_d, lats_d, lons_d):
                    nid += di
                    nlat += dlat
                    nlon += dlon
                    if min_nid is None or nid < min_nid:
                        min_nid = nid
                    if max_nid is None or nid > max_nid:
                        max_nid = nid
                    in_store = use_store_bbox and (
                        raw_min_lon <= nlon <= raw_max_lon and raw_min_lat <= nlat <= raw_max_lat
                    )
                    in_needed = needed_nodes is not None and nid in needed_nodes
                    if in_store or in_needed:
                        lat_d = (lat_offset + granularity * nlat) * scale
                        lon_d = (lon_offset + granularity * nlon) * scale
                        if nid not in node_idx:
                            node_idx[nid] = len(node_lons)
                            node_lons.append(lon_d)
                            node_lats.append(lat_d)
                    if check_kvs and kv_idx < kv_len:
                        dtags: dict[str, str] = {}
                        while kv_idx < kv_len:
                            k_sid = kvs[kv_idx]
                            kv_idx += 1
                            if k_sid == 0 or kv_idx >= kv_len:
                                break
                            v_sid = kvs[kv_idx]
                            kv_idx += 1
                            k_name = sid_to_key.get(k_sid)
                            if k_name is not None and v_sid < len(st):
                                dtags[k_name] = st[v_sid]
                        if dtags:
                            pl_val = dtags.get("place")
                            nm_val = dtags.get("name")
                            has_pl = places is not None and pl_val in SUPPORTED_PLACES and bool(nm_val)
                            hn_val = dtags.get("addr:housenumber")
                            st_val = dtags.get("addr:street")
                            has_ad = addresses is not None and bool(hn_val) and bool(st_val)
                            poi_info = _classify_poi(dtags) if pois is not None else None
                            if has_pl or has_ad or poi_info is not None:
                                lat_d = (lat_offset + granularity * nlat) * scale
                                lon_d = (lon_offset + granularity * nlon) * scale
                                if not bbox or (bbox[0] <= lon_d <= bbox[2] and bbox[1] <= lat_d <= bbox[3]):
                                    if has_pl:
                                        places.append(PlaceFeature(lon=lon_d, lat=lat_d, name=nm_val, place=pl_val))  # type: ignore[arg-type]
                                    if has_ad:
                                        addresses.append(
                                            AddressPoint(
                                                lon=lon_d,
                                                lat=lat_d,
                                                street=st_val,  # type: ignore[arg-type]
                                                housenumber=hn_val,  # type: ignore[arg-type]
                                                postcode=dtags.get("addr:postcode"),
                                            )
                                        )
                                    if poi_info is not None and pois is not None:
                                        ctgy, pname, paddr, ptel = poi_info
                                        pois.append(
                                            PoiFeature(lon=lon_d, lat=lat_d, name=pname, ctgy=ctgy, address=paddr, phone=ptel)
                                        )
    return min_nid, max_nid


def read_pbf(path: Path, bbox: BBox | None = None) -> OsmDataset:
    """Read OSM features from an .osm.pbf file using streaming & early bbox filtering."""
    header_bbox: BBox | None = None

    # Pass 1: Read Relations & OSMHeader bbox (and stream-filter Nodes immediately if bbox is active)
    mp_relations: list[tuple[str, str | None, list[int]]] = []
    needed_rel_ways: set[int] = set()
    node_blob_locs: list[tuple[int, int]] = []
    node_blob_ranges: list[tuple[int, int, int, int]] = []
    way_blob_locs: list[tuple[int, int]] = []

    node_idx: dict[int, int] = {}
    node_lons = array("d")
    node_lats = array("d")
    places: list[PlaceFeature] = []
    addresses: list[AddressPoint] = []
    pois: list[PoiFeature] = []
    store_bbox: BBox | None = None
    if bbox is not None:
        pad = 0.05
        store_bbox = (bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad)

    for btype, boff, bsz, payload in _iter_pbf_blobs_with_loc(path):
        if btype == "OSMHeader":
            header_bbox = _parse_header_bbox(payload)
            continue
        if btype != "OSMData":
            continue
        st_mv, groups, _g, _lao, _loo = _parse_pbf_block_header(payload)
        has_nodes = False
        has_ways = False
        has_rels = False
        for grp in groups:
            for gf, gw, _gv in _iter_pb_fields(grp):
                if (gf == 1 or gf == 2) and gw == 2:
                    has_nodes = True
                elif gf == 3 and gw == 2:
                    has_ways = True
                elif gf == 4 and gw == 2:
                    has_rels = True
        if has_nodes:
            if bbox is not None:
                mn, mx = _scan_node_payload(
                    payload, node_idx, node_lons, node_lats, places, bbox, store_bbox, None, addresses, pois
                )
                if mn is not None and mx is not None:
                    node_blob_ranges.append((boff, bsz, mn, mx))
            else:
                node_blob_locs.append((boff, bsz))
        if has_ways:
            way_blob_locs.append((boff, bsz))
        if not has_rels or st_mv is None:
            continue

        st = _parse_stringtable(st_mv)
        if "type" not in st:
            continue
        type_sid = st.index("type")
        mp_sid = st.index("multipolygon") if "multipolygon" in st else -1
        if mp_sid < 0:
            continue

        for grp in groups:
            for gf, gw, gv in _iter_pb_fields(grp):
                if gf == 4 and gw == 2:  # Relation
                    keys: list[int] = []
                    vals: list[int] = []
                    roles: list[int] = []
                    memids: list[int] = []
                    mtypes: list[int] = []
                    for rf, rw, rv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                        if rf == 2 and rw == 2:
                            keys = _unpack_varints(rv)  # type: ignore[arg-type]
                        elif rf == 3 and rw == 2:
                            vals = _unpack_varints(rv)  # type: ignore[arg-type]
                        elif rf == 8 and rw == 2:
                            roles = _unpack_varints(rv)  # type: ignore[arg-type]
                        elif rf == 9 and rw == 2:
                            memids = _unpack_svarints(rv)  # type: ignore[arg-type]
                        elif rf == 10 and rw == 2:
                            mtypes = _unpack_varints(rv)  # type: ignore[arg-type]
                    is_mp = False
                    for k_sid, v_sid in zip(keys, vals):
                        if k_sid == type_sid and v_sid == mp_sid:
                            is_mp = True
                            break
                    if not is_mp:
                        continue
                    tags = {st[k]: st[v] for k, v in zip(keys, vals) if k < len(st) and v < len(st)}
                    pkind = _classify_polygon(tags)
                    if not pkind:
                        continue
                    outer_ways: list[int] = []
                    mid = 0
                    for r_sid, dm, mt in zip(roles, memids, mtypes):
                        mid += dm
                        if mt == 1:  # WAY
                            role = st[r_sid] if r_sid < len(st) else ""
                            if role in ("outer", ""):
                                outer_ways.append(mid)
                                needed_rel_ways.add(mid)
                    if outer_ways:
                        mp_relations.append((pkind, tags.get("name"), outer_ways))

    raw_roads: list[tuple[list[int], str, str | None, str | None, int, bool, bool, int | None, bool]] = []
    raw_bg_lines: list[tuple[list[int], str, str | None]] = []
    raw_poly_ways: list[tuple[list[int], str, str | None]] = []
    raw_addr_ways: list[tuple[list[int], str, str, str | None]] = []
    raw_poi_ways: list[tuple[list[int], int, str, str | None, str | None]] = []
    way_refs_by_id: dict[int, list[int]] = {}

    with path.open("rb") as f:
        needed_nodes: set[int] = set()
        missing_nodes: set[int] = set()

        # Read Ways (only way_blob_locs)
        for boff, bsz in way_blob_locs:
            _enc, payload = _read_blob_payload_at(f, boff, bsz)
            st_mv, groups, _g, _lao, _loo = _parse_pbf_block_header(payload)
            if st_mv is None:
                continue
            st = _parse_stringtable(st_mv)
            relevant_ksids = {i for i, s in enumerate(st) if s in _WAY_FILTER_KEYS}

            for grp in groups:
                for gf, gw, gv in _iter_pb_fields(grp):
                    if gf == 3 and gw == 2:  # Way
                        wid = 0
                        keys = []
                        vals = []
                        refs_delta: list[int] = []
                        for wf, ww, wv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                            if wf == 1 and ww == 0:
                                wid = int(wv)  # type: ignore[arg-type]
                            elif wf == 2 and ww == 2:
                                keys = _unpack_varints(wv)  # type: ignore[arg-type]
                            elif wf == 3 and ww == 2:
                                vals = _unpack_varints(wv)  # type: ignore[arg-type]
                            elif wf == 8 and ww == 2:
                                refs_delta = _unpack_svarints(wv)  # type: ignore[arg-type]
                        if not refs_delta:
                            continue
                        is_rel_member = wid in needed_rel_ways
                        if not is_rel_member and not any(k in relevant_ksids for k in keys):
                            continue

                        refs: list[int] = []
                        acc = 0
                        for dr in refs_delta:
                            acc += dr
                            refs.append(acc)

                        if bbox is not None and not is_rel_member:
                            if not any(r in node_idx for r in refs):
                                continue

                        tags = {st[k]: st[v] for k, v in zip(keys, vals) if k < len(st) and v < len(st)}

                        hw = tags.get("highway")
                        keep_way = False
                        if hw in SUPPORTED_HIGHWAYS and len(refs) >= 2:
                            raw_roads.append(
                                (
                                    refs,
                                    hw,
                                    tags.get("name"),
                                    tags.get("ref"),
                                    road_oneway(tags, hw),
                                    _parse_bool_tag(tags.get("tunnel")),
                                    _parse_bool_tag(tags.get("bridge")),
                                    road_maxspeed(tags),
                                    tags.get("junction") in _ROUNDABOUT,
                                )
                            )
                            keep_way = True

                        bg_kind = _classify_bg_line(tags)
                        if bg_kind and len(refs) >= 2:
                            raw_bg_lines.append((refs, bg_kind, tags.get("name")))
                            keep_way = True

                        if refs[0] == refs[-1] and len(refs) >= 4:
                            pkind = _classify_polygon(tags)
                            if pkind:
                                raw_poly_ways.append((refs, pkind, tags.get("name")))
                                keep_way = True

                        hn_tag = tags.get("addr:housenumber")
                        st_tag = tags.get("addr:street")
                        if hn_tag and st_tag and len(refs) >= 3:
                            raw_addr_ways.append((refs, st_tag, hn_tag, tags.get("addr:postcode")))
                            keep_way = True

                        if len(refs) >= 3:
                            poi_info = _classify_poi(tags)
                            if poi_info is not None:
                                ctgy, pname, paddr, ptel = poi_info
                                raw_poi_ways.append((refs, ctgy, pname, paddr, ptel))
                                keep_way = True

                        if is_rel_member:
                            way_refs_by_id[wid] = refs
                            if bbox is None:
                                keep_way = True

                        if keep_way:
                            if bbox is None:
                                needed_nodes.update(refs)
                            else:
                                for r in refs:
                                    if r not in node_idx:
                                        missing_nodes.add(r)

        if bbox is not None:
            # Only fetch missing nodes for multipolygons that actually touch bbox
            for _kind, _name, outer_wids in mp_relations:
                touches = False
                for wid in outer_wids:
                    wrefs = way_refs_by_id.get(wid)
                    if wrefs and any(r in node_idx for r in wrefs):
                        touches = True
                        break
                if touches:
                    for wid in outer_wids:
                        wrefs = way_refs_by_id.get(wid)
                        if wrefs:
                            for r in wrefs:
                                if r not in node_idx:
                                    missing_nodes.add(r)

        if bbox is None:
            # Full-file mode: read only needed nodes from node_blob_locs
            for boff, bsz in node_blob_locs:
                _enc, payload = _read_blob_payload_at(f, boff, bsz)
                _scan_node_payload(
                    payload, node_idx, node_lons, node_lats, places, None, None, needed_nodes, addresses, pois
                )
        elif missing_nodes:
            # Fetch only boundary endpoints outside padded_bbox from matching ID-range blobs
            missing_sorted = sorted(missing_nodes)
            n_miss = len(missing_sorted)
            for boff, bsz, mn, mx in node_blob_ranges:
                pos = bisect_left(missing_sorted, mn)
                if pos >= n_miss or missing_sorted[pos] > mx:
                    continue
                _enc, payload = _read_blob_payload_at(f, boff, bsz)
                _scan_node_payload(
                    payload, node_idx, node_lons, node_lats, None, None, None, missing_nodes
                )

    ds = OsmDataset(places=places, addresses=addresses, pois=pois)

    def resolve(refs: list[int]) -> list[tuple[float, float]] | None:
        pts: list[tuple[float, float]] = []
        for r in refs:
            idx = node_idx.get(r)
            if idx is None:
                return None
            pts.append((node_lons[idx], node_lats[idx]))
        return pts

    for refs, hw, name, ref, oneway, tunnel, bridge, maxspeed, roundabout in raw_roads:
        pts = resolve(refs)
        if pts and (not bbox or _bbox_intersects(pts, bbox)):
            ds.roads.append(
                RoadFeature(
                    coords=pts,
                    highway=hw,
                    name=name,
                    ref=ref,
                    oneway=oneway,
                    tunnel=tunnel,
                    bridge=bridge,
                    maxspeed=maxspeed,
                    roundabout=roundabout,
                )
            )

    for refs, kind, name in raw_bg_lines:
        pts = resolve(refs)
        if pts and (not bbox or _bbox_intersects(pts, bbox)):
            ds.bg_lines.append(BackgroundLineFeature(coords=pts, kind=kind, name=name))

    for refs, kind, name in raw_poly_ways:
        pts = resolve(refs)
        if pts and (not bbox or _bbox_intersects(pts, bbox)):
            ds.polygons.append(PolygonFeature(rings=[pts], kind=kind, name=name))

    for refs, st_name, hn, pc in raw_addr_ways:
        pts = resolve(refs)
        if pts:
            lon_c, lat_c = _ring_centroid(pts)
            if not bbox or (bbox[0] <= lon_c <= bbox[2] and bbox[1] <= lat_c <= bbox[3]):
                ds.addresses.append(AddressPoint(lon=lon_c, lat=lat_c, street=st_name, housenumber=hn, postcode=pc))

    for refs, ctgy, pname, paddr, ptel in raw_poi_ways:
        pts = resolve(refs)
        if pts:
            lon_c, lat_c = _ring_centroid(pts)
            if not bbox or (bbox[0] <= lon_c <= bbox[2] and bbox[1] <= lat_c <= bbox[3]):
                ds.pois.append(PoiFeature(lon=lon_c, lat=lat_c, name=pname, ctgy=ctgy, address=paddr, phone=ptel))

    for kind, name, outer_wids in mp_relations:
        wseqs = [way_refs_by_id[wid] for wid in outer_wids if wid in way_refs_by_id]
        if not wseqs:
            continue
        rings_nids = _stitch_rings(wseqs)
        resolved_rings: list[list[tuple[float, float]]] = []
        for r_nids in rings_nids:
            pts = resolve(r_nids)
            if pts and (not bbox or _bbox_intersects(pts, bbox)):
                resolved_rings.append(pts)
        if resolved_rings:
            ds.polygons.append(PolygonFeature(rings=resolved_rings, kind=kind, name=name))

    ds.bbox = bbox if bbox else (header_bbox if header_bbox else _compute_dataset_bbox(ds))
    return ds


def _coord_key(pt: tuple[float, float]) -> tuple[int, int]:
    """Quantize (lon, lat) to 1e-7 deg (~1.1 cm) for exact shared-vertex matching."""
    return (int(round(pt[0] * 1e7)), int(round(pt[1] * 1e7)))


def split_roads_at_junctions(roads: list[RoadFeature]) -> list[RoadFeature]:
    """Split road polylines at every shared intersection vertex (used by >= 2 ways).

    Also splits isolated closed-loop ways at their midpoint so no road segment has
    identical start and end nodes in the routing graph. Preserves all road tags.
    """
    cleaned: list[tuple[RoadFeature, list[tuple[float, float]], list[tuple[int, int]]]] = []
    vertex_counts: dict[tuple[int, int], int] = {}

    for road in roads:
        pts: list[tuple[float, float]] = []
        keys: list[tuple[int, int]] = []
        for pt in road.coords:
            k = _coord_key(pt)
            if not keys or k != keys[-1]:
                pts.append(pt)
                keys.append(k)
        if len(pts) < 2:
            continue
        cleaned.append((road, pts, keys))
        count_keys = keys[:-1] if keys[0] == keys[-1] else keys
        for k in count_keys:
            vertex_counts[k] = vertex_counts.get(k, 0) + 1

    out: list[RoadFeature] = []
    for road, pts, keys in cleaned:
        split_indices = [i for i in range(1, len(keys) - 1) if vertex_counts.get(keys[i], 0) >= 2]
        if not split_indices and keys[0] == keys[-1] and len(keys) >= 4:
            split_indices = [len(keys) // 2]

        if not split_indices:
            out.append(
                replace(road, coords=pts)
            )
            continue

        prev = 0
        for idx in split_indices:
            seg = pts[prev : idx + 1]
            if len(seg) >= 2:
                out.append(
                    replace(road, coords=seg)
                )
            prev = idx
        tail = pts[prev:]
        if len(tail) >= 2:
            out.append(
                replace(road, coords=tail)
            )
    return out


def read_osm(path: str | Path, bbox: BBox | None = None) -> OsmDataset:
    """Auto-detect .osm.pbf or .gpkg and read OSM features."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Input file not found: {p}")
    low = p.name.lower()
    if low.endswith(".pbf"):
        ds = read_pbf(p, bbox=bbox)
    elif low.endswith(".gpkg"):
        ds = read_gpkg(p, bbox=bbox)
    else:
        raise ValueError(f"Unsupported input format (expected .osm.pbf or .gpkg): {p.name}")
    ds.pois = drop_customer_parking(dedupe_pois(ds.pois))
    return ds
