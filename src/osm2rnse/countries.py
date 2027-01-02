"""Countries the RNS-E knows: firmware codes, names, and which country a map belongs to."""

from __future__ import annotations

import math
from collections import Counter
from typing import NamedTuple

from osm2rnse.country_borders import COUNTRY_BORDERS, COUNTRY_ISLANDS
from osm2rnse.osm_reader import OsmDataset


class Country(NamedTuple):
    zone: int  # SZCD: number of the country within our index files, free to choose
    code: int  # firmware country code, also used by the country polygons of the map
    names: tuple[str, ...]  # English, German, French, Spanish, Italian, Dutch, Danish, Portuguese
    plate: str


# Zone numbers (SZCD) match the OEM EU DVD2 ZONESEL.IDX (AT=1, CH=4, DE=5, LI=9) so destinations
# stored in the unit's NVRAM on an OEM disc keep their country label on an osm2rnse disc.
# The other 20 European countries occupy unique zone IDs across 1..24.
# Firmware country codes (VDID) follow the unit's country table (ita=1, fra=2, deu=3, bel=4, nld=5,
# lux=6, che=7, aut=8, lie=11, esp=13, swe=14, gbr=15, dnk=19, irl=21, nor=22, fin=23, prt=24,
# cze=32, grc=33, pol=34, svk=36, hun=37, svn=38, hrv=39).
COUNTRIES: dict[str, Country] = {
    "DE": Country(5, 3, ("Germany", "Deutschland", "Allemagne", "Alemania", "Germania", "Duitsland", "Tyskland", "Alemanha"), "D"),
    "LI": Country(9, 11, ("Liechtenstein",) * 8, "FL"),
    "AT": Country(1, 8, ("Austria", "Österreich", "Autriche", "Austria", "Austria", "Oostenrijk", "Østrig", "Áustria"), "A"),
    "CH": Country(4, 7, ("Switzerland", "Schweiz", "Suisse", "Suiza", "Svizzera", "Zwitserland", "Schweiz", "Suíça"), "CH"),
    "FR": Country(8, 2, ("France", "Frankreich", "France", "Francia", "Francia", "Frankrijk", "Frankrig", "França"), "F"),
    "NL": Country(
        16, 5, ("Netherlands", "Niederlande", "Pays-Bas", "Países Bajos", "Paesi Bassi", "Nederland", "Holland", "Países Baixos"), "NL"
    ),
    "BE": Country(2, 4, ("Belgium", "Belgien", "Belgique", "Bélgica", "Belgio", "België", "Belgien", "Bélgica"), "B"),
    "LU": Country(
        13, 6, ("Luxembourg", "Luxemburg", "Luxembourg", "Luxemburgo", "Lussemburgo", "Luxemburg", "Luxembourg", "Luxemburgo"), "L"
    ),
    "IT": Country(11, 1, ("Italy", "Italien", "Italie", "Italia", "Italia", "Italië", "Italien", "Itália"), "I"),
    "ES": Country(7, 13, ("Spain", "Spanien", "Espagne", "España", "Spagna", "Spanje", "Spanien", "Espanha"), "E"),
    "PT": Country(18, 24, ("Portugal",) * 8, "P"),
    "DK": Country(6, 19, ("Denmark", "Dänemark", "Danemark", "Dinamarca", "Danimarca", "Denemarken", "Danmark", "Dinamarca"), "DK"),
    "SE": Country(19, 14, ("Sweden", "Schweden", "Suède", "Suecia", "Svezia", "Zweden", "Sverige", "Suécia"), "S"),
    "NO": Country(15, 22, ("Norway", "Norwegen", "Norvège", "Noruega", "Norvegia", "Noorwegen", "Norge", "Noruega"), "N"),
    "FI": Country(10, 23, ("Finland", "Finnland", "Finlande", "Finlandia", "Finlandia", "Finland", "Finland", "Finlândia"), "FIN"),
    "GB": Country(
        12,
        15,
        ("United Kingdom", "Großbritannien", "Royaume-Uni", "Reino Unido", "Regno Unito", "Verenigd Koninkrijk", "Storbritannien", "Reino Unido"),
        "GB",
    ),
    "IE": Country(14, 21, ("Ireland", "Irland", "Irlande", "Irlanda", "Irlanda", "Ierland", "Irland", "Irlanda"), "IRL"),
    "PL": Country(17, 34, ("Poland", "Polen", "Pologne", "Polonia", "Polonia", "Polen", "Polen", "Polónia"), "PL"),
    "CZ": Country(3, 32, ("Czech Republic", "Tschechien", "Tchéquie", "Chequia", "Cechia", "Tsjechië", "Tjekkiet", "Chéquia"), "CZ"),
    "SK": Country(21, 36, ("Slovakia", "Slowakei", "Slovaquie", "Eslovaquia", "Slovacchia", "Slowakije", "Slovakiet", "Eslováquia"), "SK"),
    "HU": Country(20, 37, ("Hungary", "Ungarn", "Hongrie", "Hungría", "Ungheria", "Hongarije", "Ungarn", "Hungria"), "H"),
    "SI": Country(22, 38, ("Slovenia", "Slowenien", "Slovénie", "Eslovenia", "Slovenia", "Slovenië", "Slovenien", "Eslovénia"), "SLO"),
    "HR": Country(23, 39, ("Croatia", "Kroatien", "Croatie", "Croacia", "Croazia", "Kroatië", "Kroatien", "Croácia"), "HR"),
    "GR": Country(24, 33, ("Greece", "Griechenland", "Grèce", "Grecia", "Grecia", "Griekenland", "Grækenland", "Grécia"), "GR"),
}

# ISO code -> (ISO 3166-1 alpha-3 bytes, ISO 639-2 language bytes, left_hand_traffic)
COUNTRY_METADATA: dict[str, tuple[bytes, bytes, bool]] = {
    "IT": (b"ita", b"ita", False),
    "FR": (b"fra", b"fre", False),
    "DE": (b"deu", b"ger", False),
    "BE": (b"bel", b"fre", False),
    "NL": (b"nld", b"dut", False),
    "LU": (b"lux", b"fre", False),
    "CH": (b"che", b"ger", False),
    "AT": (b"aut", b"ger", False),
    "LI": (b"lie", b"ger", False),
    "ES": (b"esp", b"spa", False),
    "SE": (b"swe", b"swe", False),
    "GB": (b"gbr", b"eng", True),
    "DK": (b"dnk", b"dan", False),
    "IE": (b"irl", b"eng", True),
    "NO": (b"nor", b"nor", False),
    "FI": (b"fin", b"fin", False),
    "PT": (b"prt", b"por", False),
    "CZ": (b"cze", b"cze", False),
    "GR": (b"grc", b"gre", False),
    "PL": (b"pol", b"pol", False),
    "SK": (b"SVK", b"slo", False),
    "HU": (b"HUN", b"hun", False),
    "SI": (b"SVN", b"slv", False),
    "HR": (b"HRV", b"scr", False),
}


_ALL_RINGS: tuple[tuple[str, tuple[tuple[float, float], ...]], ...] = (
    *COUNTRY_BORDERS.items(),
    *COUNTRY_ISLANDS,
)

_RING_BOUNDS = [
    (iso, min(x for x, _ in ring), min(y for _, y in ring), max(x for x, _ in ring), max(y for _, y in ring))
    for iso, ring in _ALL_RINGS
]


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


_RING_EDGES = [_edges_by_row(ring) for _, ring in _ALL_RINGS]


def _inside(lon: float, lat: float, edges: dict[int, list[tuple[float, float, float, float]]]) -> bool:
    hit = False
    for x0, y0, x1, y1 in edges.get(_cell(lon, lat)[1], ()):
        if (y0 > lat) != (y1 > lat) and lon < x0 + (lat - y0) * (x1 - x0) / (y1 - y0):
            hit = not hit
    return hit


def _border_cells() -> set[tuple[int, int]]:
    """Return every grid cell that a border may pass through."""
    out: set[tuple[int, int]] = set()
    for _, ring in _ALL_RINGS:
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
    for (iso, x0, y0, x1, y1), edges in zip(_RING_BOUNDS, _RING_EDGES):
        if x0 <= lon <= x1 and y0 <= lat <= y1 and _inside(lon, lat, edges):
            if cell not in _BORDER_CELLS:
                _inland[cell] = iso
            return iso
    return min(_ALL_RINGS, key=lambda item: min((x - lon) ** 2 + (y - lat) ** 2 for x, y in item[1]))[0]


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
