"""Pure-Python OSM reader for both .osm.pbf and GeoPackage (.gpkg) files."""

from __future__ import annotations

import marshal
import math
import re
import sqlite3
import struct
import sys
import zlib
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable, Container, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import accumulate
from pathlib import Path
from typing import Any

from osm2rnse.parallel import LonLatArray, WorkerPool, chunked, shared_view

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
    coords: Sequence[tuple[float, float]]
    highway: str
    name: str | None = None
    ref: str | None = None
    oneway: int = 0  # 1 along coords, -1 against, 0 both
    tunnel: bool = False
    bridge: bool = False
    maxspeed: int | None = None  # km/h
    roundabout: bool = False
    routable: bool = True  # False: drawn, but closed to cars
    limits: tuple[int, int] = (0, 0)  # signposted km/h along and against coords, see road_limits()
    in_junction: bool = False  # short piece inside a junction, see junction_links()
    destination: str | None = None  # motorway/trunk signpost destination city/place names
    destination_ref: str | None = None  # signpost road number(s), e.g. "A 60" / "B 9"
    junction_ref: str | None = None  # exit number from junction:ref tag if present


@dataclass(slots=True)
class BackgroundLineFeature:
    coords: Sequence[tuple[float, float]]
    kind: str  # "railway", "river", "canal", "stream"
    name: str | None = None


@dataclass(slots=True)
class PolygonFeature:
    rings: list[Sequence[tuple[float, float]]]
    kind: str  # "water", "riverbank", "residential", "industrial", "commercial", "forest", "park"
    name: str | None = None


@dataclass(slots=True)
class PlaceFeature:
    lon: float
    lat: float
    name: str
    place: str
    population: int = 0


@dataclass(slots=True)
class AddressPoint:
    lon: float
    lat: float
    street: str
    housenumber: str
    postcode: str | None = None
    city: str | None = None  # addr:city


@dataclass(slots=True)
class PoiFeature:
    lon: float
    lat: float
    name: str
    ctgy: int
    address: str | None = None
    phone: str | None = None


@dataclass(slots=True)
class TmcLocation:
    """One RDS-TMC location code (ISO 14819-3), from OSM tags or from a location code list."""

    cid: int  # country ID of the location table, e.g. 58 = Germany
    table: int
    code: int
    kind: str  # "P" point, "L" road or segment, "A" area
    lon: float | None = None
    lat: float | None = None
    name: str | None = None  # point: junction; road: its negative end; area: its name
    second: str | None = None  # road: its positive end
    ref: str | None = None  # road number
    exit_ref: str | None = None
    street: str | None = None  # road name or crossing road
    negative: int = 0  # codes of the neighbours and of the road and area this location belongs to
    positive: int = 0
    linear: int = 0
    area: int = 0
    type: int = 0  # 0 = not known
    subtype: int = 0
    urban: bool = False


@dataclass(slots=True)
class HighwayFacility:
    """One motorway facility for RNS-E Highway Mode splitscreen (exits, rest areas, parking, interchanges)."""

    lon: float
    lat: float
    kind: str  # "exit", "interchange", "services", "rest_area", "parking"
    ref: str | None = None  # exit number, e.g. "39", "48", "13"
    name: str | None = None
    has_restaurant: bool = False
    has_fuel: bool = False
    has_toilets: bool = False


@dataclass
class OsmDataset:
    roads: list[RoadFeature] = field(default_factory=list)
    bg_lines: list[BackgroundLineFeature] = field(default_factory=list)
    polygons: list[PolygonFeature] = field(default_factory=list)
    places: list[PlaceFeature] = field(default_factory=list)
    addresses: list[AddressPoint] = field(default_factory=list)
    pois: list[PoiFeature] = field(default_factory=list)
    barriers: list[tuple[float, float]] = field(default_factory=list)  # points that no car can pass
    tmc: list[TmcLocation] = field(default_factory=list)  # a code may occur more than once
    city_areas: list[PolygonFeature] = field(default_factory=list)  # municipal areas named like a city or town
    highway_facilities: list[HighwayFacility] = field(default_factory=list)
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


def _bbox_intersects(coords: Sequence[tuple[float, float]], bbox: BBox) -> bool:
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


CITY_AREA = "city_area"


def _is_city_area(tags: dict[str, str]) -> bool:
    """Area that may be a whole municipality. City states (Berlin, Wien) only have the level of a state."""
    if not tags.get("name"):
        return False
    return tags.get("place") in ("city", "town") or (
        tags.get("boundary") == "administrative" and tags.get("admin_level") in ("4", "5", "6", "7", "8")
    )


def _thin_ring(ring: Sequence[tuple[float, float]], step: float = 0.0002) -> LonLatArray:
    """Drop points closer than about 20 m to the one before: enough to tell in which town a street lies."""
    out = [ring[0]]
    for lon, lat in ring:
        if abs(lon - out[-1][0]) + abs(lat - out[-1][1]) >= step:
            out.append((lon, lat))
    return LonLatArray(array("i", [round(v * 1e7) for p in out for v in p]).tobytes())


def _classify_bg_line(tags: dict[str, str]) -> str | None:
    if tags.get("railway") == "rail":
        return "railway"
    ww = tags.get("waterway")
    if ww in ("river", "canal", "stream"):
        return ww
    return None


def _parse_population(val: str | None) -> int:
    if not val:
        return 0
    digits = re.sub(r"[^\d]", "", val.split(";")[0])
    if not digits:
        return 0
    try:
        return int(digits)
    except ValueError:
        return 0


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


NO_LIMIT = 255  # road without a speed limit
MAX_SIGN = 160  # highest sign the RNS-E knows


def road_limits(tags: dict[str, str], oneway: int) -> tuple[int, int]:
    """Return the limits to show along and against a way: km/h, NO_LIMIT, or 0 if unknown or not a travel direction."""

    def limit(side: str) -> int:
        for key in (side, *(k for k in _SPEED_KEYS if k not in ("maxspeed:forward", "maxspeed:backward"))):
            value = tags.get(key)
            if speed := parse_maxspeed(value):
                unlimited = (value or "").split(";")[0].strip().lower() in ("none", "de:motorway")
                return NO_LIMIT if unlimited else min(speed, MAX_SIGN)
        return 0

    return limit("maxspeed:forward") if oneway >= 0 else 0, limit("maxspeed:backward") if oneway <= 0 else 0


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



_CAR_ACCESS_KEYS = ("motorcar", "motor_vehicle", "vehicle", "access")  # most specific first
_NO_CAR_ACCESS = _POI_BLOCKED_ACCESS | {"agricultural", "forestry"}
_PRIVATE_SERVICE = frozenset({"driveway", "parking_aisle", "emergency_access", "drive-through", "bus_bay"})
_CAR_BARRIERS = frozenset(
    {
        "block",
        "bollard",
        "bus_trap",
        "chain",
        "cycle_barrier",
        "debris",
        "fence",
        "full-height_turnstile",
        "hampshire_gate",
        "jersey_barrier",
        "kissing_gate",
        "log",
        "motorcycle_barrier",
        "planter",
        "stile",
        "sump_buster",
        "turnstile",
        "wall",
    }
)
_OPEN_BARRIERS = frozenset({"border_control", "cattle_grid", "entrance", "height_restrictor", "kerb", "toll_booth"})


def car_access(tags: dict[str, str]) -> bool | None:
    """Return whether the general public may drive here, None if no tag says so."""
    value = next((v for k in _CAR_ACCESS_KEYS if (v := (tags.get(k) or "").strip().lower())), None)
    return None if value is None else any(v.strip() not in _NO_CAR_ACCESS for v in value.split(";"))


def road_use(tags: dict[str, str], highway: str) -> bool | None:
    """Return True for a road open to cars, False for one that is only drawn, None for one that is left out."""
    access = car_access(tags)
    if highway == "service":
        return None if access is False or tags.get("service") in _PRIVATE_SERVICE else True
    return access is True if highway == "pedestrian" else access is not False


def is_car_barrier(tags: dict[str, str]) -> bool:
    """True for a point such as a bollard or a closed gate that a car cannot pass."""
    kind = tags.get("barrier")
    if not kind or kind in _OPEN_BARRIERS:
        return False
    access = car_access(tags)
    return kind in _CAR_BARRIERS if access is None else not access


MAX_TMC_CODE = 63487  # higher numbers have other uses in ISO 14819-3
_TMC_KEY = re.compile(r"TMC:cid_(\d{1,3}):tabcd_(\d{1,2}):(\w+)$")
_TMC_KINDS = {"point": "P", "segment": "L", "road": "L", "area": "A"}
_TMC_ENDS = re.compile(r"^(?:[A-Z]+ ?\d+\w*:? )?(\S.*?) +[-\u2013] +(\S.*?)(?: +\[\w+\])?$")


def _tmc_code(text: str | None) -> int:
    """Return a location code of a tag value, 0 if it is none; mappers append signs such as '12345+'."""
    found = re.match(r"\s*(\d+)", text or "")
    return int(found[1]) if found and 0 < int(found[1]) <= MAX_TMC_CODE else 0


def parse_tmc_tags(tags: dict[str, str], relation: bool = False) -> list[TmcLocation]:
    """Return the TMC locations an OSM object is tagged with, without their position.

    Knows ``TMC:cid_<c>:tabcd_<t>:LocationCode`` and, on relations, the newer ``table=<c>:<t>`` + ``lcd=*``.
    """
    tables: dict[tuple[int, int], dict[str, str]] = {}
    for key, value in tags.items():
        if key.startswith("TMC:cid_") and (found := _TMC_KEY.match(key)):
            tables.setdefault((int(found[1]), int(found[2])), {})[found[3]] = value
    if relation and "lcd" in tags and (found := re.fullmatch(r"(\d{1,3}):(\d{1,2})", tags.get("table", ""))):
        kind = {"P": "Point", "L": "Road", "A": "Area"}.get(tags.get("class", "")[:1])
        kind = kind or tags.get("type", "").removeprefix("tmc:").capitalize()
        tables.setdefault((int(found[1]), int(found[2])), {"LocationCode": tags["lcd"], "Class": kind})
    out = []
    for (cid, table), tmc in tables.items():
        kind = _TMC_KINDS.get(tmc.get("Class", "").lower())
        if kind is None and "Class" not in tmc:
            boundary = tags.get("type") == "boundary" or "boundary" in tags
            kind = "P" if not relation else "A" if boundary else "L" if tags.get("route") == "road" else "P"
        if kind is None or cid > 63 or not 0 < table < 64:  # ferries and other classes no message refers to
            continue
        for value in tmc.get("LocationCode", "").split(";"):
            if not (code := _tmc_code(value)):
                continue
            loc = TmcLocation(cid, table, code, kind)
            loc.negative, loc.positive = _tmc_code(tmc.get("PrevLocationCode")), _tmc_code(tmc.get("NextLocationCode"))
            name = tags.get("name")
            if kind == "L":
                loc.ref = tags.get("ref")
                unwrapped = re.sub(r"^TMC \d+ \((.*)\)$", r"\1", name or "")
                if ends := _TMC_ENDS.match(unwrapped):
                    loc.name, loc.second = ends[1], ends[2]
            elif kind == "A":
                loc.name = re.sub(r"\s*[\[(][^\])]*\d+[^\])]*[\])]$", "", name) if name else None
            elif tags.get("highway") == "motorway_junction":
                loc.name, loc.exit_ref, loc.type, loc.subtype = name, tags.get("ref"), 1, 3
            elif not relation and not tags.get("highway", "").endswith("way"):
                loc.name = name
            out.append(loc)
    return out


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
                if highway in SUPPORTED_HIGHWAYS and (use := road_use(tags, highway)) is not None:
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
                                routable=use,
                                limits=road_limits(tags, oneway),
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

            # Municipal areas; index_writer keeps those that belong to a city or town
            wanted = (geom_col, "name", "boundary", "admin_level", "place", "other_tags")
            sql_cols = ", ".join(c if c in cols else "NULL" for c in wanted)
            where_parts = [f"{c} IS NOT NULL" for c in ("boundary", "place") if c in cols]
            if "other_tags" in cols:
                where_parts.append("other_tags IS NOT NULL")
            where = " OR ".join(where_parts) or "0"
            for blob, name, boundary, admin_level, place, other_tags in cur.execute(
                f'SELECT {sql_cols} FROM "multipolygons" WHERE name IS NOT NULL AND ({where})'
            ):
                columns = {"name": name, "boundary": boundary, "admin_level": admin_level, "place": place}
                if not _is_city_area({**parse_hstore_tags(other_tags), **{k: v for k, v in columns.items() if v}}):
                    continue
                if decoded := decode_gpkg_geom(blob):
                    rings = [_thin_ring(ring) for ring in _extract_outer_rings(*decoded)]
                    if rings:
                        ds.city_areas.append(PolygonFeature(rings, CITY_AREA, name))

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
                        "other_tags LIKE '%TMC:cid%'",
                    ]
                )
            if "barrier" in cols:
                where_parts.append("barrier IS NOT NULL")
            elif has_other:
                where_parts.append("other_tags LIKE '%barrier%'")
            wanted = (geom_col, "name", "place", "barrier", "highway", "ref", "other_tags")
            sql_cols = ", ".join(c if c in cols else "NULL" for c in wanted)
            for blob, name, place, barrier, highway, ref, other_tags in cur.execute(
                f'SELECT {sql_cols} FROM "points" WHERE {" OR ".join(where_parts)}'
            ):
                decoded = decode_gpkg_geom(blob)
                if not decoded or decoded[0] != "Point":
                    continue
                lon, lat = decoded[1]  # type: ignore[misc]
                tags = parse_hstore_tags(other_tags) if other_tags else {}
                if is_car_barrier({**tags, "barrier": barrier} if barrier else tags):
                    ds.barriers.append((lon, lat))
                if bbox and not (bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]):
                    continue
                # shortcut: only TMC codes on points, the relations of a GeoPackage carry no member list
                columns = {"name": name, "highway": highway, "ref": ref}
                for loc in parse_tmc_tags({**tags, **{k: v for k, v in columns.items() if v}}):
                    loc.lon, loc.lat = lon, lat
                    ds.tmc.append(loc)
                if place in SUPPORTED_PLACES and name:
                    ds.places.append(
                        PlaceFeature(
                            lon=lon,
                            lat=lat,
                            name=name,
                            place=place,
                            population=_parse_population(tags.get("population")),
                        )
                    )
                if tags:
                    hn = tags.get("addr:housenumber")
                    st_name = tags.get("addr:street")
                    if hn and st_name:
                        ds.addresses.append(
                            AddressPoint(lon=lon, lat=lat, street=st_name, housenumber=hn, postcode=tags.get("addr:postcode"), city=tags.get("addr:city"))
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
                            AddressPoint(lon=lon, lat=lat, street=st_name, housenumber=hn, postcode=tags.get("addr:postcode"), city=tags.get("addr:city"))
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
    {"highway", "railway", "waterway", "natural", "water", "landuse", "leisure", "addr:housenumber", "amenity", "tourism", "shop", "place"}
)
_NODE_KV_KEYS = (
    "place",
    "name",
    "population",
    "addr:housenumber",
    "addr:street",
    "addr:postcode",
    "addr:city",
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
    "barrier",
    "highway",
    "ref",
    "exit_to",
    "toilets",
)


def _blob_payload(blob: bytes) -> bytes:
    for fnum, wtype, val in _iter_pb_fields(blob):
        if fnum == 1 and wtype == 2:
            return bytes(val)  # type: ignore[arg-type]
        if fnum == 3 and wtype == 2:
            return zlib.decompress(val)  # type: ignore[arg-type]
    raise ValueError("Unsupported PBF Blob compression")


def _list_blobs(path: Path) -> list[tuple[str, int, int]]:
    """Return (type, offset, size) of every blob without reading the blobs."""
    out: list[tuple[str, int, int]] = []
    with path.open("rb") as f:
        while hdr_len_raw := f.read(4):
            if len(hdr_len_raw) < 4:
                raise ValueError("Truncated PBF BlobHeader length")
            hdr_bytes = f.read(struct.unpack(">I", hdr_len_raw)[0])
            blob_type, datasize = "", 0
            for fnum, wtype, val in _iter_pb_fields(hdr_bytes):
                if fnum == 1 and wtype == 2:
                    blob_type = bytes(val).decode("utf-8")  # type: ignore[arg-type]
                elif fnum == 3 and wtype == 0:
                    datasize = int(val)  # type: ignore[arg-type]
            out.append((blob_type, f.tell(), datasize))
            f.seek(datasize, 1)
    return out


def _read_blob(path: str, offset: int, size: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(offset)
        blob = f.read(size)
    if len(blob) < size:
        raise ValueError("Truncated PBF Blob")
    return _blob_payload(blob)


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


def _iter_nodes(groups: list[memoryview], want_tags: bool) -> Iterator[tuple[list[int], list[int], list[int], list[int]]]:
    """Yield (ids, raw lats, raw lons, dense key/value list) per node group; ids and coordinates are absolute."""
    for grp in groups:
        plain: tuple[list[int], list[int], list[int], list[int]] = ([], [], [], [])
        for gf, gw, gv in _iter_pb_fields(grp):
            if gf == 1 and gw == 2:  # Node
                nid = nlat = nlon = 0
                keys: list[int] = []
                vals: list[int] = []
                for nf, nw, nv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                    if nf == 1 and nw == 0:
                        nid = _zigzag(int(nv))  # type: ignore[arg-type]
                    elif nf == 2 and nw == 2 and want_tags:
                        keys = _unpack_varints(nv)  # type: ignore[arg-type]
                    elif nf == 3 and nw == 2 and want_tags:
                        vals = _unpack_varints(nv)  # type: ignore[arg-type]
                    elif nf == 8 and nw == 0:
                        nlat = _zigzag(int(nv))  # type: ignore[arg-type]
                    elif nf == 9 and nw == 0:
                        nlon = _zigzag(int(nv))  # type: ignore[arg-type]
                plain[0].append(nid)
                plain[1].append(nlat)
                plain[2].append(nlon)
                plain[3].extend([v for pair in zip(keys, vals) for v in pair] + [0])
            elif gf == 2 and gw == 2:  # DenseNodes
                dense: dict[int, list[int]] = {}
                for df, dw, dv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                    if dw == 2 and df in (1, 8, 9):
                        dense[df] = list(accumulate(_unpack_svarints(dv)))  # type: ignore[arg-type]
                    elif dw == 2 and df == 10 and want_tags:
                        dense[df] = _unpack_varints(dv)  # type: ignore[arg-type]
                yield dense.get(1, []), dense.get(8, []), dense.get(9, []), dense.get(10, [])
        if plain[0]:
            yield plain


def _inside(lon: float, lat: float, bbox: BBox | None) -> bool:
    return bbox is None or (bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3])


def _parse_relations(
    groups: list[memoryview], st: list[str]
) -> tuple[list[tuple[str, str | None, list[int]]], list[tuple[TmcLocation, list[int], list[int]]]]:
    """Return (kind, name, outer way IDs) of the shown multipolygons and (location, node IDs, way IDs) for TMC."""
    out: list[tuple[str, str | None, list[int]]] = []
    tmc: list[tuple[TmcLocation, list[int], list[int]]] = []
    for grp in groups:
        for gf, gw, gv in _iter_pb_fields(grp):
            if gf != 4 or gw != 2:
                continue
            lists: dict[int, list[int]] = {}
            for rf, rw, rv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                if rw == 2 and rf in (2, 3, 8, 10):
                    lists[rf] = _unpack_varints(rv)  # type: ignore[arg-type]
                elif rw == 2 and rf == 9:
                    lists[rf] = list(accumulate(_unpack_svarints(rv)))  # type: ignore[arg-type]
            tags = {st[k]: st[v] for k, v in zip(lists.get(2, ()), lists.get(3, ())) if k < len(st) and v < len(st)}
            for loc in parse_tmc_tags(tags, relation=True):
                nodes, ways = (
                    [mid for mid, mt in zip(lists.get(9, ()), lists.get(10, ())) if mt == wanted] for wanted in (0, 1)
                )
                # A segment only needs its ways to find its points, and a whole road has too many of them
                whole = loc.kind == "A" or (loc.kind == "L" and "route" in tags)
                tmc.append((loc, [] if loc.kind != "P" else nodes, [] if whole else ways))
            kind = _classify_polygon(tags) if tags.get("type") == "multipolygon" else None
            if not kind and tags.get("type") in ("boundary", "multipolygon") and _is_city_area(tags):
                kind = CITY_AREA
            if not kind:
                continue
            outer = [
                mid
                for r_sid, mid, mt in zip(lists.get(8, ()), lists.get(9, ()), lists.get(10, ()))
                if mt == 1 and (st[r_sid] if r_sid < len(st) else "") in ("outer", "")
            ]
            if outer:
                out.append((kind, tags.get("name"), outer))
    return out, tmc


def _scan_blob(task: tuple[str, int, int, BBox | None]) -> tuple[Any, ...]:
    """First pass over one blob: node ID range, tagged nodes, IDs near the bbox, ways present, multipolygons, TMC."""
    path, offset, size, bbox = task
    st_mv, groups, granularity, lat_offset, lon_offset = _parse_pbf_block_header(_read_blob(path, offset, size))
    kinds = {gf for grp in groups for gf, gw, _gv in _iter_pb_fields(grp) if gw == 2}
    st = _parse_stringtable(st_mv) if st_mv is not None and kinds & {1, 2, 4} else []
    relations, tmc_relations = _parse_relations(groups, st) if 4 in kinds else ([], [])
    tmc_nodes: list[tuple[int, TmcLocation]] = []
    id_range = None
    near = array("q")
    places: list[tuple] = []
    addresses: list[tuple] = []
    pois: list[tuple] = []
    barriers: list[tuple[float, float]] = []
    hw_facilities: list[tuple] = []
    if kinds & {1, 2}:
        keys = {sid: k for sid, k in enumerate(st) if k in _NODE_KV_KEYS or _POI_TAG_RE.match(k)}
        has_tmc = b"TMC:cid_" in bytes(st_mv or b"")
        if has_tmc:
            keys.update((sid, k) for sid, k in enumerate(st) if k in ("highway", "ref") or k.startswith("TMC:cid_"))
        poi_keys = {"place", "addr:housenumber", "amenity", "tourism", "railway", "shop", "barrier", "highway"}
        want_tags = has_tmc or not poi_keys.isdisjoint(st)
        if bbox is not None:
            pad = 0.05
            lon0 = math.floor(((bbox[0] - pad) * 1e9 - lon_offset) / granularity) - 1
            lon1 = math.ceil(((bbox[2] + pad) * 1e9 - lon_offset) / granularity) + 1
            lat0 = math.floor(((bbox[1] - pad) * 1e9 - lat_offset) / granularity) - 1
            lat1 = math.ceil(((bbox[3] + pad) * 1e9 - lat_offset) / granularity) + 1
        lo, hi = [], []
        for ids, lats, lons, kvs in _iter_nodes(groups, want_tags):
            if not ids:
                continue
            lo.append(min(ids))
            hi.append(max(ids))
            if bbox is not None:
                near.extend(
                    [n for n, y, x in zip(ids, lats, lons) if lon0 <= x <= lon1 and lat0 <= y <= lat1]
                )
            pos, end = 0, len(kvs)
            for nid, y, x in zip(ids, lats, lons):
                if pos >= end:
                    break
                if kvs[pos] == 0:
                    pos += 1
                    continue
                tags: dict[str, str] = {}
                while pos < end and kvs[pos]:
                    key = keys.get(kvs[pos])
                    if key is not None and pos + 1 < end and kvs[pos + 1] < len(st):
                        tags[key] = st[kvs[pos + 1]]
                    pos += 2
                pos += 1
                if not tags:
                    continue
                lat = (lat_offset + granularity * y) * 1e-9
                lon = (lon_offset + granularity * x) * 1e-9
                if is_car_barrier(tags):
                    barriers.append((lon, lat))
                if not _inside(lon, lat, bbox):
                    continue
                if has_tmc:
                    for loc in parse_tmc_tags(tags):
                        loc.lon, loc.lat = lon, lat
                        tmc_nodes.append((nid, loc))
                name, place = tags.get("name"), tags.get("place")
                if place in SUPPORTED_PLACES and name:
                    places.append((lon, lat, name, place, _parse_population(tags.get("population"))))
                number, street = tags.get("addr:housenumber"), tags.get("addr:street")
                if number and street:
                    addresses.append((lon, lat, street, number, tags.get("addr:postcode"), tags.get("addr:city")))
                if (poi := _classify_poi(tags)) is not None:
                    ctgy, pname, address, phone = poi
                    pois.append((lon, lat, pname, ctgy, address, phone))
                nhw = tags.get("highway")
                if nhw == "motorway_junction":
                    jref = (tags.get("ref") or "").strip() or None
                    jname = (tags.get("name") or "").strip() or None
                    jkind = "exit" if jref else "interchange"
                    hw_facilities.append((lon, lat, jkind, jref, jname, False, False, False))
                elif nhw in ("services", "rest_area"):
                    hw_facilities.append(
                        (
                            lon,
                            lat,
                            nhw,
                            None,
                            (tags.get("name") or "").strip() or None,
                            nhw == "services",
                            nhw == "services",
                            _parse_bool_tag(tags.get("toilets")),
                        )
                    )
        id_range = (min(lo), max(hi)) if lo else None
    return id_range, 3 in kinds, near.tobytes(), places, addresses, pois, barriers, relations, tmc_nodes, tmc_relations, hw_facilities


def _contains(ids: Any, value: int) -> bool:
    pos = bisect_left(ids, value)
    return pos < len(ids) and ids[pos] == value


def _scan_ways(
    task: tuple[str, int, int, Any, Any],
) -> tuple[bytes, bytes, list[tuple[int, bytes, bool]], list[tuple[TmcLocation, int]]]:
    """Second pass over one blob: (marshalled map features with node IDs, node IDs they need, relation members, TMC).

    ``near`` holds the sorted node IDs around the bbox (None = whole file), ``members`` the ways of multipolygons.
    """
    path, offset, size, near_handle, members_handle = task
    near = None if near_handle is None else shared_view(near_handle)
    members = shared_view(members_handle)
    st_mv, groups, _g, _lao, _loo = _parse_pbf_block_header(_read_blob(path, offset, size))
    st = _parse_stringtable(st_mv) if st_mv is not None else []
    relevant = {i for i, s in enumerate(st) if s in _WAY_FILTER_KEYS or s.startswith("TMC:cid_")}
    tmc_ways: list[tuple[TmcLocation, int]] = []
    roads: list[tuple] = []
    bg_lines: list[tuple] = []
    polygons: list[tuple] = []
    addresses: list[tuple] = []
    pois: list[tuple] = []
    hw_facilities: list[tuple] = []
    rel_ways: list[tuple[int, bytes, bool]] = []
    needed: set[int] = set()
    for grp in groups:
        for gf, gw, gv in _iter_pb_fields(grp):
            if gf != 3 or gw != 2:
                continue
            wid = 0
            keys: list[int] = []
            vals: list[int] = []
            refs_mv = None
            for wf, ww, wv in _iter_pb_fields(gv):  # type: ignore[arg-type]
                if wf == 1 and ww == 0:
                    wid = int(wv)  # type: ignore[arg-type]
                elif wf == 2 and ww == 2:
                    keys = _unpack_varints(wv)  # type: ignore[arg-type]
                elif wf == 3 and ww == 2:
                    vals = _unpack_varints(wv)  # type: ignore[arg-type]
                elif wf == 8 and ww == 2:
                    refs_mv = wv
            is_member = _contains(members, wid)
            if not refs_mv or not (is_member or any(k in relevant for k in keys)):
                continue
            refs = list(accumulate(_unpack_svarints(refs_mv)))  # type: ignore[arg-type]
            raw = array("q", refs).tobytes()
            touches = near is None or any(_contains(near, r) for r in refs)
            if is_member:
                rel_ways.append((wid, raw, touches))
            elif not touches:
                continue
            tags = {st[k]: st[v] for k, v in zip(keys, vals) if k < len(st) and v < len(st)}
            tmc_ways.extend((loc, refs[len(refs) // 2]) for loc in parse_tmc_tags(tags) if loc.kind == "P")
            name = tags.get("name")
            before = len(roads) + len(bg_lines) + len(polygons) + len(addresses) + len(pois) + len(hw_facilities)
            hw = tags.get("highway")
            if hw in SUPPORTED_HIGHWAYS and len(refs) >= 2 and (use := road_use(tags, hw)) is not None:
                oneway = road_oneway(tags, hw)
                dest = (
                    tags.get("destination")
                    or (tags.get("destination:backward") if oneway == -1 else tags.get("destination:forward"))
                    or tags.get("exit_to")
                )
                dest_ref = tags.get("destination:ref") or (
                    tags.get("destination:ref:backward") if oneway == -1 else tags.get("destination:ref:forward")
                )
                roads.append(
                    (
                        raw,
                        hw,
                        name,
                        tags.get("ref"),
                        oneway,
                        _parse_bool_tag(tags.get("tunnel")),
                        _parse_bool_tag(tags.get("bridge")),
                        road_maxspeed(tags),
                        tags.get("junction") in _ROUNDABOUT,
                        use,
                        road_limits(tags, oneway),
                        False,
                        dest,
                        dest_ref,
                        tags.get("junction:ref"),
                    )
                )
            elif hw in ("services", "rest_area") and len(refs) >= 3:
                hw_facilities.append(
                    (
                        raw,
                        hw,
                        None,
                        name,
                        hw == "services",
                        hw == "services",
                        _parse_bool_tag(tags.get("toilets")),
                    )
                )
            if (bg_kind := _classify_bg_line(tags)) and len(refs) >= 2:
                bg_lines.append((raw, bg_kind, name))
            if refs[0] == refs[-1] and len(refs) >= 4:
                if kind := _classify_polygon(tags):
                    polygons.append((raw, kind, name))
                if "place" in tags and _is_city_area(tags):
                    polygons.append((raw, CITY_AREA, name))
            if len(refs) >= 3:
                number, street = tags.get("addr:housenumber"), tags.get("addr:street")
                if number and street:
                    addresses.append((raw, street, number, tags.get("addr:postcode"), tags.get("addr:city")))
                if (poi := _classify_poi(tags)) is not None:
                    ctgy, pname, address, phone = poi
                    pois.append((raw, pname, ctgy, address, phone))
            if len(roads) + len(bg_lines) + len(polygons) + len(addresses) + len(pois) + len(hw_facilities) > before:
                needed.update(refs)
    features = marshal.dumps((roads, bg_lines, polygons, addresses, pois, hw_facilities))
    return features, array("q", sorted(needed)).tobytes(), rel_ways, tmc_ways


_ID_BUCKET = 1 << 22  # node IDs per bucket; one bucket is sorted at a time


def _unique_sorted(raw: bytes) -> bytes:
    return array("q", sorted(set(memoryview(raw).cast("q")))).tobytes()


def _bucket_ids(buckets: dict[int, bytearray], ids: Any) -> None:
    """Add sorted node IDs to the buckets of their ID range."""
    pos, n = 0, len(ids)
    while pos < n:
        bucket = ids[pos] // _ID_BUCKET
        end = bisect_left(ids, (bucket + 1) * _ID_BUCKET, pos)
        buckets.setdefault(bucket, bytearray()).extend(ids[pos:end].tobytes())
        pos = end


MISSING = -(1 << 31)  # longitude of a node that the file does not contain


def _locate_nodes(task: tuple[str, int, int, bytes]) -> tuple[bytes, bytes]:
    """Return the coordinates (1e-7 degrees) of the wanted node IDs that lie in one blob, else MISSING."""
    path, offset, size, wanted_raw = task
    wanted = memoryview(wanted_raw).cast("q")
    found: dict[int, tuple[int, int]] = dict.fromkeys(wanted, (MISSING, 0))
    _st, groups, granularity, lat_offset, lon_offset = _parse_pbf_block_header(_read_blob(path, offset, size))
    for ids, lats, lons, _kvs in _iter_nodes(groups, False):
        for nid, y, x in zip(ids, lats, lons):
            if nid in found:
                found[nid] = (lon_offset + granularity * x) // 100, (lat_offset + granularity * y) // 100
    lon_lat = found.values()
    return array("i", [p[0] for p in lon_lat]).tobytes(), array("i", [p[1] for p in lon_lat]).tobytes()


NodeTable = tuple[Any, Any, Any]  # handles of the sorted node IDs, longitudes and latitudes


def _resolver(table: NodeTable) -> Callable[[Any], bytes | None]:
    """Return f(node IDs) -> raw LonLatArray bytes, None if a node is missing."""
    ids, lons, lats = (shared_view(h) for h in table)
    n = len(ids)

    def resolve(refs: Any) -> bytes | None:
        out: list[int] = []
        for ref in refs:
            pos = bisect_left(ids, ref)
            if pos >= n or ids[pos] != ref or lons[pos] == MISSING:
                return None
            out += (lons[pos], lats[pos])
        return array("i", out).tobytes()

    return resolve


def _resolve_ways(task: tuple[bytes, NodeTable, BBox | None]) -> bytes:
    """Replace the node IDs in the features of _scan_ways by coordinates and drop what lies outside the bbox."""
    raw, table, bbox = task
    resolve = _resolver(table)
    roads, bg_lines, polygons, addresses, pois, hw_facilities = marshal.loads(raw)

    def lines(items: list[tuple]) -> list[tuple]:
        out = []
        for refs, *rest in items:
            pts = resolve(memoryview(refs).cast("q"))
            if pts and (not bbox or _bbox_intersects(LonLatArray(pts), bbox)):
                out.append((pts, *rest))
        return out

    def centres(items: list[tuple]) -> list[tuple]:
        out = []
        for refs, *rest in items:
            pts = resolve(memoryview(refs).cast("q"))
            if pts:
                lon, lat = _ring_centroid(list(LonLatArray(pts)))
                if _inside(lon, lat, bbox):
                    out.append((lon, lat, *rest))
        return out

    return marshal.dumps((lines(roads), lines(bg_lines), lines(polygons), centres(addresses), centres(pois), centres(hw_facilities)))


def _resolve_relations(task: tuple[list[tuple[str, str | None, list[bytes]]], NodeTable, BBox | None]) -> list[tuple]:
    """Stitch the outer ways of multipolygons and return (kind, name, [raw rings])."""
    relations, table, bbox = task
    resolve = _resolver(table)
    out = []
    for kind, name, ways in relations:
        rings = [resolve(ring) for ring in _stitch_rings([list(memoryview(w).cast("q")) for w in ways])]
        rings = [r for r in rings if r and (not bbox or _bbox_intersects(LonLatArray(r), bbox))]
        if rings:
            out.append((kind, name, rings))
    return out


def _same(text: str | None) -> str | None:
    """Share one string object between all features that carry the same text."""
    return sys.intern(text) if text else text


def read_pbf(path: Path, bbox: BBox | None = None, pool: WorkerPool | None = None) -> OsmDataset:
    """Read OSM features from an .osm.pbf file.

    Three passes over independent blobs, so they run in parallel: relations and tagged nodes, ways, and the
    coordinates of only those nodes that the ways need. Node IDs and coordinates live in sorted arrays.
    """
    pool = pool or WorkerPool(1)
    blobs = _list_blobs(path)
    file = str(path)
    header_bbox: BBox | None = None
    for btype, offset, size in blobs:
        if btype == "OSMHeader":
            header_bbox = _parse_header_bbox(_read_blob(file, offset, size))
    data_blobs = [(offset, size) for btype, offset, size in blobs if btype == "OSMData"]

    ds = OsmDataset()

    def add_addresses(rows: list[tuple]) -> None:
        for lon, lat, *texts in rows:
            ds.addresses.append(AddressPoint(lon, lat, *map(_same, texts)))  # type: ignore[arg-type]

    def add_polygon(kind: str, name: str | None, rings: list[bytes]) -> None:
        if kind == CITY_AREA:
            ds.city_areas.append(PolygonFeature([_thin_ring(LonLatArray(r)) for r in rings], kind, _same(name)))
        else:
            ds.polygons.append(PolygonFeature([LonLatArray(r) for r in rings], _same(kind), _same(name)))  # type: ignore[arg-type]

    relations: list[tuple[str, str | None, list[int]]] = []
    node_blobs: list[tuple[int, int, int, int]] = []
    way_blobs: list[tuple[int, int]] = []
    near = array("q")
    tmc_nodes: dict[int, list[TmcLocation]] = {}
    tmc_relations: list[tuple[TmcLocation, list[int], list[int]]] = []
    scans = pool.map(_scan_blob, ((file, offset, size, bbox) for offset, size in data_blobs))
    for (offset, size), scan in zip(data_blobs, scans):
        id_range, has_ways, near_raw, places, addresses, pois, barriers, rels, tmc_points, tmc_rels, hw_facs = scan
        if id_range:
            node_blobs.append((offset, size, *id_range))
        if has_ways:
            way_blobs.append((offset, size))
        near.frombytes(near_raw)
        ds.places.extend(PlaceFeature(*p) for p in places)
        add_addresses(addresses)
        ds.pois.extend(PoiFeature(*p) for p in pois)
        ds.barriers.extend(barriers)
        ds.highway_facilities.extend(HighwayFacility(*h) for h in hw_facs)
        relations.extend(rels)
        tmc_relations.extend(tmc_rels)
        for nid, loc in tmc_points:
            tmc_nodes.setdefault(nid, []).append(loc)
            ds.tmc.append(loc)
    # Villages, counties and states have areas as well, but only those of the cities and towns are of use
    towns = {p.name for p in ds.places if p.place in ("city", "town")}
    relations = [rel for rel in relations if rel[0] != CITY_AREA or rel[1] in towns]
    if any(a[3] >= b[2] for a, b in zip(node_blobs, node_blobs[1:])):  # file is not sorted by ID
        near = array("q", sorted(near))

    try:
        members = pool.share(array("q", sorted({wid for _a, _b, wids in (*relations, *tmc_relations) for wid in wids})))
        near_handle = None if bbox is None else pool.share(near)
        features: list[bytes] = []
        member_refs: dict[int, tuple[bytes, bool]] = {}
        buckets: dict[int, bytearray] = {}
        tmc_places: list[tuple[TmcLocation, int]] = []  # locations that lie where a node is
        for raw, needed_raw, rel_ways, tmc_ways in pool.map(
            _scan_ways, ((file, offset, size, near_handle, members) for offset, size in way_blobs)
        ):
            features.append(raw)
            _bucket_ids(buckets, memoryview(needed_raw).cast("q"))
            member_refs.update((wid, (refs, touches)) for wid, refs, touches in rel_ways)
            tmc_places.extend(tmc_ways)
        pool.free_shared()
        del near, near_handle, members

        shapes: list[tuple[str, str | None, list[bytes]]] = []
        for kind, name, wids in relations:
            ways = [member_refs[wid] for wid in wids if wid in member_refs]
            if any(touches for _refs, touches in ways):
                shapes.append((kind, name, [refs for refs, _t in ways]))
        for loc, nodes, wids in tmc_relations:
            refs = [memoryview(member_refs[wid][0]).cast("q") for wid in wids if wid in member_refs]
            if loc.kind == "L":
                for nid in {n for way in refs for n in way if n in tmc_nodes}:
                    for point in tmc_nodes[nid]:
                        if point.kind == "P" and (point.cid, point.table) == (loc.cid, loc.table):
                            point.linear = loc.code
                ds.tmc.append(loc)
            elif loc.kind == "A":
                ds.tmc.append(loc)
            elif nodes or refs:
                tmc_places.append((loc, nodes[0] if nodes else refs[0][len(refs[0]) // 2]))
        _bucket_ids(buckets, memoryview(array("q", sorted({n for _loc, n in tmc_places}))))
        del relations, tmc_relations, tmc_nodes, member_refs
        for group in chunked(shapes, 500):
            rel_ids = {r for _k, _n, ways in group for refs in ways for r in memoryview(refs).cast("q")}
            _bucket_ids(buckets, memoryview(array("q", sorted(rel_ids))))

        node_ids = array("q")
        for raw in pool.map(_unique_sorted, (bytes(buckets.pop(b)) for b in sorted(buckets))):
            node_ids.frombytes(raw)
        lons = array("i", [MISSING]) * len(node_ids)
        lats = array("i", [0]) * len(node_ids)

        wanted: list[tuple[int, int, int, int]] = []
        for offset, size, first, last in node_blobs:
            a, b = bisect_left(node_ids, first), bisect_right(node_ids, last)
            if a < b:
                wanted.append((offset, size, a, b))
        for (_o, _s, a, b), (lon_raw, lat_raw) in zip(
            wanted, pool.map(_locate_nodes, ((file, o, s, node_ids[a:b].tobytes()) for o, s, a, b in wanted))
        ):
            got_lon, got_lat = array("i", lon_raw), array("i", lat_raw)
            if MISSING not in got_lon:
                lons[a:b], lats[a:b] = got_lon, got_lat
                continue
            for i, (x, y) in enumerate(zip(got_lon, got_lat), a):
                if x != MISSING:
                    lons[i], lats[i] = x, y

        for loc, nid in tmc_places:
            pos = bisect_left(node_ids, nid)
            if pos < len(node_ids) and node_ids[pos] == nid and lons[pos] != MISSING:
                loc.lon, loc.lat = lons[pos] * 1e-7, lats[pos] * 1e-7
                if _inside(loc.lon, loc.lat, bbox):
                    ds.tmc.append(loc)

        table = tuple(pool.share(arr) for arr in (node_ids, lons, lats))
        if pool.workers > 1:
            del node_ids, lons, lats
        features.reverse()
        for raw in pool.map(_resolve_ways, ((features.pop(), table, bbox) for _ in range(len(features)))):
            roads, bg_lines, polygons, addresses, pois, hw_facs = marshal.loads(raw)
            for pts, highway, name, ref, *rest in roads:
                ds.roads.append(RoadFeature(LonLatArray(pts), _same(highway), _same(name), _same(ref), *rest))  # type: ignore[arg-type]
            for pts, kind, name in bg_lines:
                ds.bg_lines.append(BackgroundLineFeature(LonLatArray(pts), _same(kind), _same(name)))  # type: ignore[arg-type]
            for pts, kind, name in polygons:
                add_polygon(kind, name, [pts])
            add_addresses(addresses)
            ds.pois.extend(PoiFeature(*p) for p in pois)
            ds.highway_facilities.extend(HighwayFacility(*h) for h in hw_facs)
        for resolved in pool.map(_resolve_relations, ((group, table, bbox) for group in chunked(shapes, 100))):
            for kind, name, rings in resolved:
                add_polygon(kind, name, rings)
    finally:
        pool.free_shared()

    _enrich_highway_facilities(ds)
    ds.bbox = bbox if bbox else (header_bbox if header_bbox else _compute_dataset_bbox(ds))
    return ds


def _enrich_highway_facilities(ds: OsmDataset) -> None:
    """Deduplicate rest areas/services, enrich with nearby fuel/restaurant POIs, and add motorway parking."""
    mway_pts: list[tuple[float, float]] = []
    for road in ds.roads:
        if road.highway == "motorway":
            pts = list(road.coords)
            for i in range(0, len(pts), max(1, len(pts) // 8)):
                mway_pts.append(pts[i])
            if pts:
                mway_pts.append(pts[-1])
    if not mway_pts and not ds.highway_facilities:
        return

    cell = 0.005  # ~550 m latitude
    poi_grid: dict[tuple[int, int], list[PoiFeature]] = {}
    for poi in ds.pois:
        if poi.ctgy in (0x1080, 0x3200):
            poi_grid.setdefault((int(poi.lon / cell), int(poi.lat / cell)), []).append(poi)

    def near_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
        cos_l = math.cos(math.radians(0.5 * (lat1 + lat2)))
        return math.hypot((lon2 - lon1) * 111_320.0 * cos_l, (lat2 - lat1) * 111_320.0)

    deduped: list[HighwayFacility] = []
    rest_grid: dict[tuple[int, int], list[HighwayFacility]] = {}
    for fac in ds.highway_facilities:
        if fac.kind in ("services", "rest_area"):
            gx, gy = int(fac.lon / cell), int(fac.lat / cell)
            dup = None
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for other in rest_grid.get((gx + dx, gy + dy), ()):
                        if near_m(fac.lon, fac.lat, other.lon, other.lat) <= 250.0:
                            dup = other
                            break
                    if dup:
                        break
            if dup is not None:
                dup.has_restaurant = dup.has_restaurant or fac.has_restaurant
                dup.has_fuel = dup.has_fuel or fac.has_fuel
                dup.has_toilets = dup.has_toilets or fac.has_toilets
                if not dup.name and fac.name:
                    dup.name = fac.name
                continue
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for poi in poi_grid.get((gx + dx, gy + dy), ()):
                        if near_m(fac.lon, fac.lat, poi.lon, poi.lat) <= 350.0:
                            if poi.ctgy == 0x1080:
                                fac.has_restaurant = True
                            elif poi.ctgy == 0x3200:
                                fac.has_fuel = True
            rest_grid.setdefault((gx, gy), []).append(fac)
        deduped.append(fac)

    # Also add motorway-adjacent parking POIs not already covered by a rest area / services
    if mway_pts:
        mgrid: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for mlon, mlat in mway_pts:
            mgrid.setdefault((int(mlon / cell), int(mlat / cell)), []).append((mlon, mlat))
        for poi in ds.pois:
            if poi.ctgy != 0x3100:
                continue
            gx, gy = int(poi.lon / cell), int(poi.lat / cell)
            near_mway = False
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for mlon, mlat in mgrid.get((gx + dx, gy + dy), ()):
                        if near_m(poi.lon, poi.lat, mlon, mlat) <= 140.0:
                            near_mway = True
                            break
                    if near_mway:
                        break
            if not near_mway:
                continue
            covered = any(
                near_m(poi.lon, poi.lat, other.lon, other.lat) <= 300.0
                for dx in (-1, 0, 1)
                for dy in (-1, 0, 1)
                for other in rest_grid.get((gx + dx, gy + dy), ())
            )
            if not covered:
                pfac = HighwayFacility(poi.lon, poi.lat, "parking", None, poi.name)
                rest_grid.setdefault((gx, gy), []).append(pfac)
                deduped.append(pfac)

    ds.highway_facilities = deduped


def _point_key(lon: float, lat: float) -> int:
    """One integer per point, 1e-7 degrees (~1.1 cm) precise."""
    return (int(round(lon * 1e7)) + (1 << 31)) << 32 | (int(round(lat * 1e7)) + (1 << 31))


def _cleaned_road(road: RoadFeature) -> tuple[list[tuple[float, float]], list[int]]:
    """Return the points without repeated neighbours, and one integer key (1e-7 degrees, ~1.1 cm) per point."""
    pts: list[tuple[float, float]] = []
    keys: list[int] = []
    for pt in road.coords:
        key = _point_key(*pt)
        if not keys or key != keys[-1]:
            pts.append(pt)
            keys.append(key)
    return pts, keys


BARRIER_GAP_M = 3.0  # far enough that the ends stay apart after rounding to map units


def _shortened(pts: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return a line without its first BARRIER_GAP_M metres, [] if nothing is left."""
    todo = BARRIER_GAP_M
    for i, (a, b) in enumerate(zip(pts, pts[1:]), 1):
        length = math.hypot((b[0] - a[0]) * math.cos(math.radians(a[1])), b[1] - a[1]) * 111_320.0
        if length > todo:
            t = todo / length
            return [(a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])), *pts[i:]]
        todo -= length
    return []


def cut_at_barriers(roads: list[RoadFeature], barriers: list[tuple[float, float]]) -> list[RoadFeature]:
    """Leave a small gap in the road where a barrier closes it, so that no route leads through.

    A barrier on a junction of three or more roads is ignored: it does not say which of them it closes.
    """
    wanted = {_point_key(*pt) for pt in barriers}
    ends: Counter[int] = Counter()  # barrier -> road ends that meet there
    hits: dict[int, list[int]] = {}  # road -> positions of barriers
    for n, road in enumerate(roads if wanted else ()):
        if not road.routable:
            continue
        _pts, keys = _cleaned_road(road)
        for i, key in enumerate(keys):
            if key in wanted:
                ends[key] += 2 if 0 < i < len(keys) - 1 else 1
                hits.setdefault(n, []).append(i)
    if not hits:
        return roads
    done: set[int] = set()
    out: list[RoadFeature] = []
    for n, road in enumerate(roads):
        pts, keys = _cleaned_road(road) if n in hits else ([], [])
        cuts = [i for i in hits.get(n, ()) if ends[keys[i]] == 2 and keys[i] not in done]
        done.update(keys[i] for i in cuts)
        if not cuts:
            out.append(road)
            continue
        marks = sorted({0, *cuts, len(pts) - 1})
        for a, b in zip(marks, marks[1:]):
            part = pts[a : b + 1]
            if a in cuts:
                part = _shortened(part)
            if b in cuts and b == len(pts) - 1:
                part = _shortened(part[::-1])[::-1]
            if len(part) >= 2:
                out.append(replace(road, coords=part))
    return out


def shared_vertices(roads: list[RoadFeature]) -> set[int]:
    """Return the keys of all points that occur at least twice in the network of roads open to cars."""
    buckets: dict[int, array] = {}
    for road in roads:
        if not road.routable:
            continue
        _pts, keys = _cleaned_road(road)
        if len(keys) >= 2:
            for key in keys[:-1] if keys[0] == keys[-1] else keys:
                buckets.setdefault(key >> 51, array("Q")).append(key)  # one bucket is about 0.05 degrees wide
    out: set[int] = set()
    while buckets:
        ordered = sorted(buckets.popitem()[1])
        out.update(a for a, b in zip(ordered, ordered[1:]) if a == b)
    return out


def split_points(road: RoadFeature, shared: Container[int]) -> list[int]:
    """Return the indices, within the cleaned points, at which split_road() cuts a road."""
    _pts, keys = _cleaned_road(road)
    cuts = [i for i in range(1, len(keys) - 1) if keys[i] in shared]
    if not cuts and len(keys) >= 4 and keys[0] == keys[-1]:
        cuts = [len(keys) // 2]
    return cuts


def split_road(road: RoadFeature, cuts: list[int], in_junction: Container[int] = ()) -> list[RoadFeature]:
    """Cut a road at the given point indices, keeping all tags; ``in_junction`` holds numbers of parts."""
    pts, _keys = _cleaned_road(road)
    marks = [0, *cuts, len(pts) - 1]
    return [
        replace(road, coords=pts[a : b + 1], in_junction=n in in_junction)
        for n, (a, b) in enumerate(zip(marks, marks[1:]))
        if b > a
    ]


JUNCTION_LINK_M = 70.0  # longest piece of road inside a junction; the reference has 97 % below 91 m
JUNCTION_LOOP_M = 220.0  # longest way around a traffic island
CROSSING_LINK_M = 40.0  # widest gap between the two carriageways of a road


def _length_m(pts: Sequence[tuple[float, float]]) -> float:
    squeeze = math.cos(math.radians(pts[0][1]))
    return 111_320 * sum(math.hypot((bx - ax) * squeeze, by - ay) for (ax, ay), (bx, by) in zip(pts, pts[1:]))


def junction_links(roads: Sequence[RoadFeature], cuts: Sequence[list[int]]) -> dict[int, set[int]]:
    """Return {road: numbers of its parts that lie inside a junction}; ``cuts`` are the split points per road.

    OSM draws a junction with traffic islands as several junctions. The parts between them are around an island,
    or cross the gap between two carriageways. The firmware needs them marked to announce one manoeuvre only.
    """
    short: list[tuple[int, int, float, bool, tuple[int, int]]] = []  # end, end, metres, one-way, (road, part)
    for n, road in enumerate(roads):
        if not road.routable or road.roundabout:
            continue
        pts, keys = _cleaned_road(road)
        marks = [0, *cuts[n], len(pts) - 1]
        for i, (a, b) in enumerate(zip(marks, marks[1:])):
            if b > a and keys[a] != keys[b]:
                metres = _length_m(pts[a : b + 1])
                if metres <= JUNCTION_LINK_M:
                    short.append((keys[a], keys[b], metres, bool(road.oneway), (n, i)))
    at: dict[int, list[int]] = {}
    for s, (a, b, *_rest) in enumerate(short):
        at.setdefault(a, []).append(s)
        at.setdefault(b, []).append(s)

    one_way_ends: Counter[int] = Counter()
    for n, road in enumerate(roads):
        if road.oneway and road.routable and not road.roundabout:
            _pts, keys = _cleaned_road(road)
            for i in (0, *cuts[n], len(keys) - 1):
                if keys[i] in at:
                    one_way_ends[keys[i]] += 2 if 0 < i < len(keys) - 1 else 1

    inside: set[int] = set()
    for s, (a, b, metres, one_way, _part) in enumerate(short):
        if not one_way and metres <= CROSSING_LINK_M and one_way_ends[a] >= 2 and one_way_ends[b] >= 2:
            inside.add(s)
        paths = [(b, metres, (s,))]  # ways around an island of up to four parts, back to the start
        while paths:
            node, total, path = paths.pop()
            for t in at[node]:
                if t in path or total + short[t][2] > JUNCTION_LOOP_M:
                    continue
                loop = (*path, t)
                onward = short[t][1] if short[t][0] == node else short[t][0]
                if onward == a:
                    if len(loop) < 4 or sum(short[x][3] for x in loop) >= 2:  # else a small block of houses
                        inside.update(loop)
                elif len(loop) < 4:
                    paths.append((onward, total + short[t][2], loop))
    out: dict[int, set[int]] = {}
    for s in inside:
        n, i = short[s][4]
        out.setdefault(n, set()).add(i)
    return out


def split_roads_at_junctions(roads: list[RoadFeature]) -> list[RoadFeature]:
    """Split road polylines at every shared intersection vertex (used by >= 2 ways).

    Also splits isolated closed-loop ways at their midpoint so no road segment has
    identical start and end nodes in the routing graph. Preserves all road tags.
    """
    shared = shared_vertices(roads)
    return [part for road in roads for part in split_road(road, split_points(road, shared))]


def read_osm(path: str | Path, bbox: BBox | None = None, pool: WorkerPool | None = None) -> OsmDataset:
    """Auto-detect .osm.pbf or .gpkg and read OSM features."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Input file not found: {p}")
    low = p.name.lower()
    if low.endswith(".pbf"):
        ds = read_pbf(p, bbox=bbox, pool=pool)
    elif low.endswith(".gpkg"):
        ds = read_gpkg(p, bbox=bbox)
    else:
        raise ValueError(f"Unsupported input format (expected .osm.pbf or .gpkg): {p.name}")
    ds.roads = cut_at_barriers(ds.roads, ds.barriers)
    ds.pois = drop_customer_parking(dedupe_pois(ds.pois))
    return ds


def merge_datasets(datasets: Sequence[OsmDataset], bbox: BBox | None = None) -> OsmDataset:
    """Merge multiple OsmDatasets (e.g. adjacent Geofabrik country extracts) with border-overlap deduplication."""
    if not datasets:
        return OsmDataset(bbox=bbox)
    if len(datasets) == 1:
        return datasets[0] if bbox is None else replace(datasets[0], bbox=bbox)

    merged = OsmDataset()

    # 1. Roads: deduplicate identical border ways (endpoints + symmetric midpoint + highway/name/ref/oneway)
    seen_roads: set[tuple[Any, ...]] = set()
    for ds in datasets:
        for road in ds.roads:
            pts = road.coords
            if len(pts) < 2:
                continue
            p0 = _point_key(pts[0][0], pts[0][1])
            p1 = _point_key(pts[-1][0], pts[-1][1])
            mid_idx = len(pts) // 2
            # Normalize undirected signature for two-way roads so reversed copies (including even-length ways) dedupe
            if road.oneway == 0 and p1 < p0:
                p0, p1 = p1, p0
                mid_idx = len(pts) - 1 - mid_idx
            pm = _point_key(pts[mid_idx][0], pts[mid_idx][1])
            rkey = (p0, pm, p1, len(pts), road.highway, road.name or "", road.ref or "", road.oneway, road.routable)
            if rkey in seen_roads:
                continue
            seen_roads.add(rkey)
            merged.roads.append(road)

    # 2. Background lines
    seen_bg: set[tuple[Any, ...]] = set()
    for ds in datasets:
        for bl in ds.bg_lines:
            pts = bl.coords
            if len(pts) < 2:
                continue
            bkey = (
                bl.kind,
                _point_key(pts[0][0], pts[0][1]),
                _point_key(pts[-1][0], pts[-1][1]),
                len(pts),
                bl.name or "",
            )
            if bkey in seen_bg:
                continue
            seen_bg.add(bkey)
            merged.bg_lines.append(bl)

    # 3. Polygons
    seen_poly: set[tuple[Any, ...]] = set()
    for ds in datasets:
        for poly in ds.polygons:
            if not poly.rings or not poly.rings[0]:
                continue
            r0 = poly.rings[0]
            pkey = (
                poly.kind,
                len(poly.rings),
                len(r0),
                _point_key(r0[0][0], r0[0][1]),
                _point_key(r0[len(r0) // 2][0], r0[len(r0) // 2][1]),
            )
            if pkey in seen_poly:
                continue
            seen_poly.add(pkey)
            merged.polygons.append(poly)

    # 4. Places: deduplicate by (name, place, ~100m grid), keeping largest population
    places_by_key: dict[tuple[str, str, int, int], PlaceFeature] = {}
    for ds in datasets:
        for pl in ds.places:
            key = (pl.name.strip().lower(), pl.place, round(pl.lon * 1000), round(pl.lat * 1000))
            prev = places_by_key.get(key)
            if prev is None or pl.population > prev.population:
                places_by_key[key] = pl
    merged.places = list(places_by_key.values())

    # 5. Addresses
    seen_addr: set[tuple[str, str, str, int, int]] = set()
    for ds in datasets:
        for addr in ds.addresses:
            akey = (
                addr.street.strip().lower(),
                addr.housenumber.strip().lower(),
                (addr.city or "").strip().lower(),
                round(addr.lon * 10_000),
                round(addr.lat * 10_000),
            )
            if akey in seen_addr:
                continue
            seen_addr.add(akey)
            merged.addresses.append(addr)

    # 6. POIs
    all_pois = [poi for ds in datasets for poi in ds.pois]
    merged.pois = drop_customer_parking(dedupe_pois(all_pois))

    # 7. Barriers (re-apply across merged border roads so a barrier present in only one extract cuts border ways)
    seen_barriers: set[int] = set()
    for ds in datasets:
        for lon, lat in ds.barriers:
            bk = _point_key(lon, lat)
            if bk not in seen_barriers:
                seen_barriers.add(bk)
                merged.barriers.append((lon, lat))
    if merged.barriers:
        merged.roads = cut_at_barriers(merged.roads, merged.barriers)

    # 8. TMC locations (keep all; tmc_writer._merged merges duplicate codes cleanly)
    for ds in datasets:
        merged.tmc.extend(ds.tmc)

    # 9. City areas (municipal polygons for district-under-city search)
    seen_areas: set[tuple[str, int, int]] = set()
    for ds in datasets:
        for area in ds.city_areas:
            if not area.rings or not area.rings[0]:
                continue
            r0 = area.rings[0]
            akey = ((area.name or "").strip().lower(), len(r0), _point_key(r0[0][0], r0[0][1]))
            if akey in seen_areas:
                continue
            seen_areas.add(akey)
            merged.city_areas.append(area)

    # 10. Highway facilities
    seen_facs: set[tuple[str, int, int, str]] = set()
    for ds in datasets:
        for fac in ds.highway_facilities:
            fkey = (fac.kind, round(fac.lon * 10_000), round(fac.lat * 10_000), (fac.ref or fac.name or "").lower())
            if fkey in seen_facs:
                continue
            seen_facs.add(fkey)
            merged.highway_facilities.append(fac)

    # 11. Overall bounding box (union of sub-datasets, constrained by explicit bbox if given)
    boxes = [ds.bbox for ds in datasets if ds.bbox is not None]
    if bbox is not None:
        merged.bbox = bbox
    elif boxes:
        merged.bbox = (
            min(b[0] for b in boxes),
            min(b[1] for b in boxes),
            max(b[2] for b in boxes),
            max(b[3] for b in boxes),
        )
    return merged


def read_osm_multi(
    paths: Sequence[str | Path],
    bbox: BBox | None = None,
    pool: WorkerPool | None = None,
) -> OsmDataset:
    """Read one or more .osm.pbf / .gpkg files and merge them into a single OsmDataset."""
    if not paths:
        raise ValueError("At least one input file is required.")
    if len(paths) == 1:
        return read_osm(paths[0], bbox=bbox, pool=pool)
    datasets = [read_osm(p, bbox=bbox, pool=pool) for p in paths]
    return merge_datasets(datasets, bbox=bbox)
