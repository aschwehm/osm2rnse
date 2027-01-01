"""Clean-room Audi RNS-E SDS (Speech Dialogue System) SML spelling list writer.

Generates the ISO-9660 ``/SDS/SML/`` directory tree required by the RNS-E 193
speech dialogue engine (``SpellmatcherService``) when entering cities
(``"Zielort eingeben"``) or streets (``"Straße eingeben"``) by letter-by-letter
spelling:

- ``SDS/SML/SMLFILE.CSV`` — index of prebuilt city (type ``1``) and large-city
  street (type ``2``) SML files keyed by international country plate code
  (``D``, ``A``, ``CH``, ``FL``, ``F``, ``NL``, ``B``, ``L``) and uppercase
  ISO-8859-1 city name.
- ``SDS/SML/CT_<PLATE>.SML`` — per-country sorted ISO-8859-1 city spelling list.
- ``SDS/SML/ST_<PREFIX><NN>.SML`` — optional prebuilt street spelling lists for
  large cities (>= ``min_prebuilt_streets`` unique streets). Smaller towns use
  the unit's built-in dynamic RAM SML builder reading ``IDX/SADSR*.IDX``.

All files under ``SDS/SML/`` are plain ISO-8859-1 text derived strictly from
OpenStreetMap data and must remain uncompressed (never listed in ``05.CMP``).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass

from osm2rnse.countries import COUNTRIES, country_at
from osm2rnse.index_writer import (
    CityFinder,
    _collect_sorted_cities,
    _country_part,
    _to_latin1_upper,
    _to_search_key,
    collect_streets,
)
from osm2rnse.osm_reader import OsmDataset

# Firmware allocates a 65-byte buffer (64 chars + NUL) for each SML column-1
# orthography string and a 64-byte buffer (63 chars + NUL) for city names in
# SMLFILE.CSV.
MAX_SML_NAME_BYTES = 60
MAX_CSV_CITY_BYTES = 63

# Cities with at least this many unique streets get a prebuilt ST_*.SML file on
# disc so street spelling opens immediately without waiting for RAM generation.
DEFAULT_MIN_PREBUILT_STREETS = 500

# Header lines written by both prebuilt SML files and the unit's own dynamic
# SML builder (note the historical spelling in the comment line).
_SML_HEADER_TEMPLATE = (
    b"#SML V1.0 ISO-8859-1 de;\r\n"
    b"#specifiles the colum with their contents\r\n"
    b"#Column1 Ortho\r\n"
    b"#Column2 %b\r\n"
    b"#Column3 1\r\n"
    b"#Sort Ortho\r\n"
    b"#Separator 0x3b\r\n"
)


@dataclass(slots=True)
class SdsStats:
    """Build statistics for clean-room /SDS/SML/ generation."""

    countries: int = 0
    cities: int = 0
    street_files: int = 0
    streets: int = 0
    total_bytes: int = 0


def sanitize_sml_name(name: str | bytes, max_len: int = MAX_SML_NAME_BYTES) -> bytes:
    """Normalize a city or street name to an uppercase ISO-8859-1 SML Column1 token.

    Replaces the SML field separator ``;`` (0x3B), CR/LF, and control bytes with
    spaces, converts ``ß`` to ``SS``, collapses whitespace, and caps length to
    ``max_len`` bytes.
    """
    if isinstance(name, bytes):
        text = name.decode("latin-1", errors="ignore")
    else:
        text = name
    # Remove SML delimiter and control characters before Latin-1 uppercasing
    cleaned = "".join(" " if (ch == ";" or ord(ch) < 0x20) else ch for ch in text)
    encoded = _to_latin1_upper(cleaned, max_len=max_len)
    # Guard against any stray semicolon or control byte after encoding
    if b";" in encoded:
        encoded = b" ".join(encoded.replace(b";", b" ").split())[:max_len].rstrip()
    return encoded


def format_sml_file(names: Iterable[str | bytes], column2: str = "CITY") -> tuple[bytes, int]:
    """Serialize a clean-room ISO-8859-1 ``.SML`` spelling file.

    Entries are sanitized, deduplicated, sorted in raw ISO-8859-1 byte order
    (matching ``#Sort Ortho``), and assigned sequential 0-based indices in
    Column 2 with ``0`` in Column 3.

    Returns ``(file_bytes, entry_count)``.
    """
    col2_bytes = column2.strip().upper().encode("ascii")
    if col2_bytes not in (b"CITY", b"STREET"):
        raise ValueError(f"Unsupported SML Column2 type: {column2!r}")

    unique: set[bytes] = set()
    for raw in names:
        tok = sanitize_sml_name(raw)
        if tok:
            unique.add(tok)

    ordered = sorted(unique)
    out = bytearray(_SML_HEADER_TEMPLATE % col2_bytes)
    for idx, tok in enumerate(ordered):
        out.extend(tok)
        out.extend(f";{idx};0\n".encode("ascii"))
    return bytes(out), len(ordered)


def format_smlfile_csv(entries: Sequence[tuple[str, int, str, bytes]]) -> bytes:
    """Serialize ``SDS/SML/SMLFILE.CSV`` with CRLF line endings and no blank lines.

    Each entry is ``(filename, kind, country_plate, city_name_latin1)`` where:
    - ``filename`` is an uppercase ISO-9660 8.3 filename (<= 31 bytes)
    - ``kind`` is ``1`` (city list) or ``2`` (street list)
    - ``country_plate`` is the international plate code (<= 3 ASCII chars, e.g. ``"D"``)
    - ``city_name_latin1`` is ``b"0"`` for kind ``1`` or uppercase ISO-8859-1 city name
      (<= 63 bytes, no commas or newlines) for kind ``2``
    """
    if not entries:
        raise ValueError("SMLFILE.CSV must contain at least one entry")

    out = bytearray()
    for filename, kind, plate, city_bytes in entries:
        fn_b = filename.strip().upper().encode("ascii")
        if not fn_b or len(fn_b) > 31 or b"," in fn_b:
            raise ValueError(f"Invalid SML filename for SMLFILE.CSV: {filename!r}")
        if kind not in (1, 2):
            raise ValueError(f"Invalid SML entry kind (expected 1 or 2): {kind!r}")
        plate_b = plate.strip().upper().encode("ascii")
        if not plate_b or len(plate_b) > 3 or b"," in plate_b:
            raise ValueError(f"Invalid country plate for SMLFILE.CSV: {plate!r}")
        if kind == 1:
            city_col = b"0"
        else:
            city_col = sanitize_sml_name(city_bytes, max_len=MAX_CSV_CITY_BYTES)
            if not city_col or b"," in city_col:
                raise ValueError(f"Invalid city name for SMLFILE.CSV type 2: {city_bytes!r}")
        out.extend(fn_b + b"," + str(kind).encode("ascii") + b"," + plate_b + b"," + city_col + b"\r\n")
    return bytes(out)


def _street_sml_filename(city_disp: bytes, used_names: set[str]) -> str:
    """Allocate a unique ISO-9660 8.3 ``ST_<PREFIX><NN>.SML`` filename."""
    key = _to_search_key(city_disp.decode("latin-1", errors="ignore"), max_len=16).decode("ascii", errors="ignore")
    alnum = "".join(ch for ch in key if ch.isalnum())
    prefix = (alnum[:3] if alnum else "CTY").ljust(3, "X")
    for seq in range(1, 100):
        cand = f"ST_{prefix}{seq:02d}.SML"
        if cand not in used_names:
            used_names.add(cand)
            return cand
    # Fallback using 2-char prefix + 3-digit sequence (still <= 8.3)
    prefix2 = prefix[:2]
    for seq in range(1, 1000):
        cand = f"ST_{prefix2}{seq:03d}.SML"
        if cand not in used_names:
            used_names.add(cand)
            return cand
    raise RuntimeError(f"Exhausted 8.3 ST_*.SML filenames for prefix {prefix!r}")


def build_sds_files(
    dataset: OsmDataset,
    countries: tuple[str, ...],
    *,
    min_prebuilt_streets: int = DEFAULT_MIN_PREBUILT_STREETS,
    precollected: Mapping[str, tuple[Sequence[bytes], Mapping[bytes, Sequence[bytes]]]] | None = None,
) -> tuple[dict[str, bytes], SdsStats]:
    """Build clean-room ``SDS/SML/SMLFILE.CSV``, ``CT_<PLATE>.SML``, and large-city ``ST_*.SML`` files.

    Parameters
    ----------
    dataset:
        Parsed OpenStreetMap dataset.
    countries:
        Ordered tuple of ISO country codes present on the map (from ``map_countries``).
    min_prebuilt_streets:
        Minimum number of unique streets in a city to emit a prebuilt ``ST_*.SML`` file.
        Set to ``0`` to emit ``ST_*.SML`` for every city with streets, or a large number
        to rely on the unit's dynamic RAM SML builder for streets.
    precollected:
        Optional pre-extracted ``{iso: (city_display_names, {city_display: street_display_names})}``
        from ``build_address_index_files`` to avoid recomputing ``CityFinder`` / ``collect_streets``.
    """
    if not countries:
        raise ValueError("countries must be non-empty")

    files: dict[str, bytes] = {}
    csv_city_entries: list[tuple[str, int, str, bytes]] = []
    csv_street_entries: list[tuple[str, int, str, bytes]] = []
    used_st_names: set[str] = set()
    stats = SdsStats()

    # Collect cities & streets per country if not already provided by index_writer
    per_country: dict[str, tuple[list[bytes], dict[bytes, list[bytes]]]] = {}
    if precollected is not None:
        for iso in countries:
            if iso in precollected:
                c_names, st_map = precollected[iso]
                per_country[iso] = (list(c_names), {k: list(v) for k, v in st_map.items()})
    else:
        all_cities = _collect_sorted_cities(dataset)
        for iso in countries:
            part, _ = _country_part(dataset, [], iso) if len(countries) > 1 else (dataset, [])
            cities = [c for c in all_cities if len(countries) == 1 or country_at(c[4], c[3]) == iso]
            cities = [(i, *c[1:]) for i, c in enumerate(cities)]
            city_names = [c[2] for c in cities]
            street_map: dict[bytes, list[bytes]] = {}
            if cities and part.roads:
                finder = CityFinder(cities, part)
                _global_st, city_st = collect_streets(part, finder)
                for c in cities:
                    st_entries = city_st.get(c[0])
                    if st_entries:
                        street_map.setdefault(c[2], []).extend(disp for _kych, disp in st_entries)
            per_country[iso] = (city_names, street_map)

    seen_plates: set[str] = set()
    for iso in countries:
        plate = COUNTRIES[iso].plate
        if plate in seen_plates:
            continue
        seen_plates.add(plate)

        city_names, street_map = per_country.get(iso, ([], {}))
        if not city_names:
            city_names = [b"MAP"]

        ct_filename = f"CT_{plate}.SML"
        ct_bytes, n_cities = format_sml_file(city_names, column2="CITY")
        if n_cities == 0:
            ct_bytes, n_cities = format_sml_file([b"MAP"], column2="CITY")

        files[f"SDS/SML/{ct_filename}"] = ct_bytes
        csv_city_entries.append((ct_filename, 1, plate, b"0"))
        stats.countries += 1
        stats.cities += n_cities

        # Prebuilt street SMLs for large cities (skip disambiguated names containing ',' which
        # would break the CSV column-4 parser in SMLFILE.CSV, and merge normalized duplicates)
        norm_streets: dict[bytes, list[bytes]] = {}
        for city_disp, st_names in street_map.items():
            city_tok = sanitize_sml_name(city_disp, max_len=MAX_CSV_CITY_BYTES)
            if not city_tok or b"," in city_tok:
                continue
            norm_streets.setdefault(city_tok, []).extend(st_names)

        for city_tok in sorted(norm_streets):
            st_names = norm_streets[city_tok]
            if len(st_names) < min_prebuilt_streets:
                continue
            st_bytes, n_streets = format_sml_file(st_names, column2="STREET")
            if n_streets < min_prebuilt_streets or n_streets == 0:
                continue
            st_filename = _street_sml_filename(city_tok, used_st_names)
            files[f"SDS/SML/{st_filename}"] = st_bytes
            csv_street_entries.append((st_filename, 2, plate, city_tok))
            stats.street_files += 1
            stats.streets += n_streets

    csv_bytes = format_smlfile_csv([*csv_city_entries, *csv_street_entries])
    files["SDS/SML/SMLFILE.CSV"] = csv_bytes
    stats.total_bytes = sum(len(b) for b in files.values())
    return files, stats
