"""Countries the RNS-E knows: firmware codes, names, and which country a map belongs to."""

from __future__ import annotations

import math
from collections import Counter
from typing import NamedTuple

from osm2rnse.country_borders import COUNTRY_BORDERS
from osm2rnse.osm_reader import OsmDataset


class Country(NamedTuple):
    zone: int  # SZCD: number of the country within our index files, free to choose
    code: int  # firmware country code, also used by the country polygons of the map
    names: tuple[str, ...]  # English, German, French, Spanish, Italian, Dutch, Danish, Portuguese
    plate: str


# Codes of DE, AT, CH, LI: read from ZONESEL.IDX and the map polygons of the reference disc.
# FR, BE, NL, LU are on the other disc of the set: their codes follow from the firmware's country list,
# which is sorted by code (ita fra deu bel nld lux che aut vat mco lie ...).
COUNTRIES: dict[str, Country] = {
    "DE": Country(1, 3, ("Germany", "Deutschland", "Allemagne", "Alemania", "Germania", "Duitsland", "Tyskland", "Alemanha"), "D"),
    "LI": Country(2, 11, ("Liechtenstein",) * 8, "FL"),
    "AT": Country(3, 8, ("Austria", "Österreich", "Autriche", "Austria", "Austria", "Oostenrijk", "Østrig", "Áustria"), "A"),
    "CH": Country(4, 7, ("Switzerland", "Schweiz", "Suisse", "Suiza", "Svizzera", "Zwitserland", "Schweiz", "Suíça"), "CH"),
    "FR": Country(5, 2, ("France", "Frankreich", "France", "Francia", "Francia", "Frankrijk", "Frankrig", "França"), "F"),
    "NL": Country(
        6, 5, ("Netherlands", "Niederlande", "Pays-Bas", "Países Bajos", "Paesi Bassi", "Nederland", "Holland", "Países Baixos"), "NL"
    ),
    "BE": Country(7, 4, ("Belgium", "Belgien", "Belgique", "Bélgica", "Belgio", "België", "Belgien", "Bélgica"), "B"),
    "LU": Country(
        8, 6, ("Luxembourg", "Luxemburg", "Luxembourg", "Luxemburgo", "Lussemburgo", "Luxemburg", "Luxembourg", "Luxemburgo"), "L"
    ),
}


_BOUNDS = {
    iso: (min(x for x, _ in ring), min(y for _, y in ring), max(x for x, _ in ring), max(y for _, y in ring))
    for iso, ring in COUNTRY_BORDERS.items()
}


_CELL = 0.05  # degrees


def _cell(lon: float, lat: float) -> tuple[int, int]:
    return math.floor(lon / _CELL), math.floor(lat / _CELL)


def _edges_by_row(ring: tuple[tuple[float, float], ...]) -> dict[int, list[tuple[float, float, float, float]]]:
    """Group the edges of a border by the grid rows they cross."""
    out: dict[int, list[tuple[float, float, float, float]]] = {}
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        for row in range(_cell(0.0, min(y0, y1))[1], _cell(0.0, max(y0, y1))[1] + 1):
            out.setdefault(row, []).append((x0, y0, x1, y1))
    return out


_EDGES = {iso: _edges_by_row(ring) for iso, ring in COUNTRY_BORDERS.items()}


def _inside(lon: float, lat: float, iso: str) -> bool:
    hit = False
    for x0, y0, x1, y1 in _EDGES[iso].get(_cell(lon, lat)[1], ()):
        if (y0 > lat) != (y1 > lat) and lon < x0 + (lat - y0) * (x1 - x0) / (y1 - y0):
            hit = not hit
    return hit


def _border_cells() -> set[tuple[int, int]]:
    """Return every grid cell that a border may pass through."""
    out: set[tuple[int, int]] = set()
    for ring in COUNTRY_BORDERS.values():
        for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
            cx0, cy0 = _cell(min(x0, x1), min(y0, y1))
            cx1, cy1 = _cell(max(x0, x1), max(y0, y1))
            out.update((cx, cy) for cx in range(cx0, cx1 + 1) for cy in range(cy0, cy1 + 1))
    return out


_BORDER_CELLS = _border_cells()
_inland: dict[tuple[int, int], str] = {}  # cells away from borders lie in one country as a whole


def country_at(lon: float, lat: float) -> str:
    """Return the ISO code of the supported country at a place, else of the one with the nearest border."""
    cell = _cell(lon, lat)
    if cell in _inland:
        return _inland[cell]
    for iso in COUNTRY_BORDERS:
        x0, y0, x1, y1 = _BOUNDS[iso]
        if x0 <= lon <= x1 and y0 <= lat <= y1 and _inside(lon, lat, iso):
            if cell not in _BORDER_CELLS:
                _inland[cell] = iso
            return iso
    return min(COUNTRY_BORDERS, key=lambda iso: min((x - lon) ** 2 + (y - lat) ** 2 for x, y in COUNTRY_BORDERS[iso]))


def map_countries(
    dataset: OsmDataset | None,
    bbox: tuple[float, float, float, float] | None,
    country: str = "auto",
) -> tuple[str, ...]:
    """Return the ISO codes of the countries with places on the map, the main one first.

    A fixed country takes the whole map. Without places the centre of the map decides.
    """
    iso = country.strip().upper()
    if iso in COUNTRIES:
        return (iso,)
    if iso != "AUTO":
        raise ValueError(f"Unknown country {country!r}, expected auto or one of {', '.join(COUNTRIES)}")
    count = Counter(country_at(p.lon, p.lat) for p in dataset.places) if dataset is not None else Counter()
    if count:
        return tuple(c for c, _ in count.most_common())
    x0, y0, x1, y1 = bbox or (0.0, 0.0, 0.0, 0.0)
    return (country_at(0.5 * (x0 + x1), 0.5 * (y0 + y1)),)
