"""Clean-room KIWI POI index writers: IDX/ARGSR001.IDX, IDX/ARSSR001.IDX, IDX/POIDT001.IDX, and extended INDEXDAT.KWI."""

from __future__ import annotations

import struct
from collections.abc import Sequence
from dataclasses import dataclass

from osm2rnse.countries import COUNTRIES, country_at
from osm2rnse.custom_pois import CUSTOM_GROUP_CODE, CUSTOM_GROUP_NAMES, CustomPoiSet
from osm2rnse.index_writer import (
    FMCDT_HDR_WORDS,
    CityFinder,
    IndexSection,
    _collect_sorted_cities,
    _encode_s24_geonum,
    _encode_s24_rlxy,
    _lang_block,
    _path_block,
    _srha_data_desc,
    _title_block,
    _to_latin1_upper,
    _to_search_key,
    build_area_chain,
    build_dfsr,
    build_znsadsrc_idx,
    city_records,
    dfsr_header_words,
    make_link_resolver,
    name_section,
    name_variants,
    pack_linked_records,
    to_latin1,
)
from osm2rnse.osm_reader import OsmDataset, PoiFeature

NONE = 0xFFFFFFFF
LON0_UNITS = -910800  # SW origin of ARSSR Morton mesh in 1/28800 deg (-31.625 deg), lat 0

# Category code constants
CTGY_RESTAURANT = 0x1080
CTGY_HOTEL = 0x2080
CTGY_PARKING = 0x3100
CTGY_FUEL = 0x3200
CTGY_STATION = 0x4200
CTGY_HOSPITAL = 0x7200
CTGY_SUPERMARKET = 0x7480
CTGY_PHARMACY = 0x7500


@dataclass(slots=True)
class PoiIndexStats:
    pois: int = 0
    meshes: int = 0
    poidt_bytes: int = 0
    arssr_bytes: int = 0
    argsr_bytes: int = 0
    poisr_bytes: int = 0


def _u16(*vals: int) -> bytes:
    return struct.pack(f">{len(vals)}H", *vals)


def _u32(*vals: int) -> bytes:
    return struct.pack(f">{len(vals)}I", *vals)


def _even(data: bytes) -> bytes:
    return data + b"\x00" * (len(data) & 1)


def _fields(tag: bytes, spec: list[str], count: int | None = None) -> bytes:
    """Serialize DCTF/DCSF REAL descriptor block."""
    parsed = [s.split() for s in spec]
    out = bytearray(tag + b"REAL" + _u32(0, len(parsed) if count is None else count))
    for name, typ, arg in parsed:
        f = (name + typ).encode("ascii")
        if arg == "0":  # variable-length field without a character set
            out.extend(f.ljust(16, b"\x00"))
        elif arg.isdigit():
            out.extend(f + struct.pack(">HI", int(arg), 0))
        elif arg == "-":
            out.extend(f.ljust(16, b"\x00"))
        else:
            out.extend(f + arg.encode("ascii").ljust(16 - len(f), b"\x00"))
    return bytes(out)


def _paths(own: str, *words: int) -> bytes:
    pb = _path_block(own)
    return b"".join(_u32(w) + pb for w in words)


def _names8(en: str, de: str, fr: str, es: str, it: str, nl: str, pt: str) -> tuple[str, ...]:
    return (en, de, fr, es, it, nl, en, pt)


# 5 main groups covering all 8 supported POI categories in 8 language slots (en, de, fr, es, it, nl, en, pt)
POI_CATEGORIES: list[tuple[int, tuple[str, ...], list[tuple[int, tuple[str, ...], tuple[int, int, int]]]]] = [
    (
        0x1000,
        _names8("Restaurant", "Restaurant", "Restaurant", "Restaurante", "Ristorante", "Restaurant", "Restaurante"),
        [
            (
                CTGY_RESTAURANT,
                _names8("Restaurant", "Restaurant", "Restaurant", "Restaurante", "Ristorante", "Restaurant", "Restaurante"),
                (50, 400, 1),
            )
        ],
    ),
    (
        0x2000,
        _names8(*(["Hotel"] * 7)),
        [(CTGY_HOTEL, _names8(*(["Hotel"] * 7)), (50, 400, 2))],
    ),
    (
        0x3000,
        _names8("Car", "Auto", "Auto", "Coche", "Auto", "Auto", "Carro"),
        [
            (
                CTGY_PARKING,
                _names8("Car park", "Parkplatz", "Parking", "Aparcamiento", "Parcheggio", "Parkeerplaats", "Estacionamento"),
                (50, 400, 3),
            ),
            (
                CTGY_FUEL,
                _names8("Petrol station", "Tankstelle", "Station-service", "Gasolinera", "Distributore", "Tankstation", "Posto"),
                (50, 400, 4),
            ),
        ],
    ),
    (
        0x4000,
        _names8("Travel", "Reise", "Voyage", "Viaje", "Viaggio", "Reis", "Viagem"),
        [
            (
                CTGY_STATION,
                _names8("Railway station", "Bahnhof", "Gare", "Estación", "Stazione", "Station", "Estação"),
                (50, 1000, 5),
            )
        ],
    ),
    (
        0x7000,
        _names8("Community", "Gemeinde", "Commune", "Comunidad", "Comune", "Gemeente", "Comunidade"),
        [
            (
                CTGY_HOSPITAL,
                _names8("Hospital", "Krankenhaus", "Hôpital", "Hospital", "Ospedale", "Ziekenhuis", "Hospital"),
                (50, 750, 6),
            ),
            (
                CTGY_SUPERMARKET,
                _names8("Supermarket", "Supermarkt", "Supermarché", "Supermercado", "Supermercato", "Supermarkt", "Supermercado"),
                (50, 400, 7),
            ),
            (
                CTGY_PHARMACY,
                _names8("Pharmacy", "Apotheke", "Pharmacie", "Farmacia", "Farmacia", "Apotheek", "Farmácia"),
                (50, 400, 8),
            ),
        ],
    ),
]


PoiCategoryTree = list[tuple[int, tuple[str, ...], list[tuple[int, tuple[str, ...], tuple[int, int, int]]]]]


def poi_categories_with_custom(custom_poi_sets: Sequence[CustomPoiSet] | None = None) -> PoiCategoryTree:
    """Return built-in POI_CATEGORIES extended with the 0x8000 Custom group if custom POI sets are present."""
    cats: PoiCategoryTree = list(POI_CATEGORIES)
    if not custom_poi_sets:
        return cats
    leaves: list[tuple[int, tuple[str, ...], tuple[int, int, int]]] = []
    for idx, cset in enumerate(custom_poi_sets):
        label = (cset.name or f"Custom {idx + 1}")[:40]
        leaves.append((cset.ctgy, (label,) * 8, (50, 400, 9 + idx)))
    cats.append((CUSTOM_GROUP_CODE, CUSTOM_GROUP_NAMES, leaves))
    return cats


def _lang_u16(texts: tuple[str, ...]) -> bytes:
    """u16 byte length, 8 x u16 word offsets from offset table start, u16-length Latin-1 strings."""
    body = bytearray()
    seen: dict[str, int] = {}
    offs: list[int] = []
    for t in texts:
        if t not in seen:
            seen[t] = 8 + len(body) // 2
            enc = t.encode("latin-1", "replace")
            body.extend(_even(_u16(len(enc)) + enc))
        offs.append(seen[t])
    return _u16(16 + len(body)) + _u16(*offs) + bytes(body)


def build_argsr_idx(
    own: str = "IDX\\ARGSR001.IDX",
    categories: PoiCategoryTree | None = None,
) -> bytes:
    """Build 2-level POI category tree IDX/ARGSR001.IDX (DFSR / SRAG)."""
    cats = POI_CATEGORIES if categories is None else categories

    def rec(code: int, span: int, texts: tuple[str, ...], child_w: int | None, param: tuple[int, int, int] | None) -> bytes:
        flags = b"\xbf\x00" if param is None else b"\xb8\x01"
        r = bytearray(b"\x00\x00" + flags)
        if param is None and child_w is not None:
            r.extend(b"\x10" + _u32(child_w))
        r.extend(b"SDME" + _u16(code, code + span) + _lang_u16(texts))
        if param is not None:
            p_str = f"%{param[0]}%{param[1]}%{param[2]}"
            r.extend(_lang_u16((p_str,) * 8))
        return _even(bytes(r))

    def level(rows: list[bytes], base_w: int) -> bytes:
        out = bytearray()
        offs: list[int] = []
        prev = 0
        for i, row in enumerate(rows):
            n_w = (len(row) + 4) // 2
            offs.append(base_w + 7 + len(out) // 2)
            out.extend(_u16(prev, n_w if i < len(rows) - 1 else 0) + row)
            prev = n_w
        return _u16(0) + _u32(offs[0], offs[-1], len(rows)) + bytes(out)

    def build_top(ch_offs: list[int]) -> bytes:
        return level([rec(c, 0xFFF, texts, ch_w, None) for (c, texts, _), ch_w in zip(cats, ch_offs)], 0)

    root_w = len(build_top([0] * len(cats))) // 2
    ch_offs: list[int] = []
    kids = bytearray()
    for _c, _t, leaves in cats:
        cur_w = root_w + len(kids) // 2
        ch_offs.append(cur_w)
        kids.extend(level([rec(lc, 0x7F, lt, None, lp) for lc, lt, lp in leaves], cur_w))
    data = build_top(ch_offs) + bytes(kids)

    biggest_w = max(
        len(rec(lc, 0x7F, lt, None, lp)) // 2 + 2
        for _c, _t, leaves in cats
        for lc, lt, lp in leaves
    )
    desc = _fields(
        b"DCTF",
        ["JPTB VRBLUB UWG2CT", "SFTO OFSTLG 1", "SFBO OFSTLG 1", "SELN NORMUL 1"],
        0x13,
    ) + _fields(
        b"DCSF",
        [
            "BFRL FDRLUW 1",
            "NFRL FDRLUW 1",
            "KYCH NORMUB 1",
            "KBTP NORMUB 1",
            "STFG NORMUB 2",
            "NXKD NORMUH 1",
            "NXFN NORMUH 1",
            "NXST OFSTLG 1",
            "DSRA ACTNSG 1",
            "CTGY NORMUW 1",
            "CTG2 NORMUW 1",
            "VOID NORMUL 1",
            "NAME VRBLMCUW -",
            "TPNM VRBLMCUW -",
        ],
    )
    d_w = 0x59
    hdr = (
        b"SRAG"
        + _u32(0, NONE, len(desc) // 2, 0x3B, len(data) // 2, 0x46)
        + b"KBGN"
        + _u32(7, biggest_w, root_w, len(cats), 0)
        + b"KBGN"
        + _u32(0, NONE, 0, NONE, 0, 0, 0, 0, NONE)
        + _title_block("Q-POI")
        + _paths(own, d_w, d_w + len(desc) // 2)
    )
    assert len(hdr) // 2 == 0x51
    return b"DFSR" + _u32(1, 0x51, 8) + hdr + desc + data


def encode_phone_bcd(tel: str) -> bytes:
    """Encode phone string to KIWI nibble BCD (u4 count + digits, '+' -> 0xD, padded with 0xF)."""
    nibbles = [13 if ch == "+" else int(ch) for ch in tel if ch == "+" or ch.isdigit()][:15]
    seq = [len(nibbles)] + nibbles
    if len(seq) & 1:
        seq.append(15)
    return bytes((seq[i] << 4) | seq[i + 1] for i in range(0, len(seq), 2))


def build_poidt_idx(
    pois: list[dict],
    own: str = "IDX\\POIDT001.IDX",
) -> bytes:
    """Build POI data records file IDX/POIDT001.IDX (PINR / DPOI).

    Mutates each entry in ``pois`` in-place setting ``p['w']`` to its word offset.
    """
    pois.sort(key=lambda p: (p["arcd"], p["lat"], p["lon"]))
    rows: list[bytes] = []
    for p in pois:
        nm = to_latin1(p["name"])[:60]
        ad = to_latin1(p.get("addr", ""))[:60]
        tel = p.get("tel", "")
        r = bytearray(_u32(p["arcd"]) + _encode_s24_rlxy(p["lat"], p["lon"]) + bytes([len(nm)]) + nm)
        flags = (4 if ad else 0) | (1 if tel else 0)
        r.extend(bytes([0x2D, flags, 0, p.get("side", 0)]))
        r.extend(_u32(p["lkid"]) + b"\x01" + _u16(p["ctgy"]))
        if tel:
            r.extend(encode_phone_bcd(tel))
        if ad:
            r.extend(bytes([len(ad)]) + ad)
        rows.append(_even(bytes(r)))

    out = bytearray()
    prev_w = 0
    for i, (p, r) in enumerate(zip(pois, rows)):
        n_w = (len(r) + 4) // 2
        p["w"] = len(out) // 2
        out.extend(_u16(prev_w, n_w if i < len(rows) - 1 else 0) + r)
        prev_w = n_w

    max_rec_w = (max(len(r) for r in rows) // 2 + 2) if rows else 0
    c = "CMCH"
    desc = _fields(
        b"DCTF",
        [
            "BFRL FDRLUW 1",
            "NFRL FDRLUW 1",
            "ARCD NORMUL 1",
            "RLXY NORMP6 1",
            f"NAME VRBLCHUB {c}",
            "STFG NORMUB 2",
            "LVXY NORMUH 1",
            "MPSC NORMUB 1",
            "GLKI NORMUB 1",
            "LKID NORMUL 1",
            "GDXY NORMP6 1",
            "CTGY VRBLUWUB -",
            "LGNO NORMUB 1",
            f"YOMI VRBLCHUB {c}",
            "TELE VRBLUHUH CMBD",
            f"ZIPN VRBLCHUB {c}",
            f"ADNM VRBLCHUB {c}",
            f"TELC VRBLCHUB {c}",
        ],
    )
    hdr = (
        b"DPOI"
        + _u32(0, NONE, len(desc) // 2, 0x12, len(out) // 2, 0x1D, max_rec_w, len(rows))
        + _paths(own, 0x30, 0x30 + len(desc) // 2)
    )
    assert len(hdr) // 2 == 0x28
    return b"PINR" + _u32(1, 0x28, 8) + hdr + desc + bytes(out)


def morton_mesh_code(lat_u: int, lon_u: int, level: int = 5) -> int:
    """Compute ARSSR Morton code from (lat/256, (lon+910800)/256) with bottom 2*level bits cleared."""
    a = max(0, lat_u) >> 8
    b = max(0, lon_u - LON0_UNITS) >> 8
    v = 0
    for i in range(13):
        v |= ((a >> i) & 1) << (2 * i) | ((b >> i) & 1) << (2 * i + 1)
    return (v >> (2 * level)) << (2 * level)


def build_arssr_idx(
    pois: list[dict],
    poig: int = 1,
    own: str = "IDX\\ARSSR001.IDX",
    cap: int = 3500,
) -> tuple[bytes, int]:
    """Build Morton spatial + category POI index IDX/ARSSR001.IDX (DFSM/SRME + DFSR/SRAR)."""
    cells: dict[int, tuple[int, list[dict]]] = {}

    def _partition(ps: list[dict], lv: int) -> None:
        by_mesh: dict[int, list[dict]] = {}
        for p in ps:
            m = morton_mesh_code(round(p["lat"] * 28800.0), round(p["lon"] * 28800.0), lv)
            by_mesh.setdefault(m, []).append(p)
        for m, q in by_mesh.items():
            if len(q) > cap and lv > 2:
                _partition(q, lv - 1)
            else:
                cells[m] = (lv, q)

    if pois:
        _partition(pois, 5)

    lists = bytearray()
    groups = bytearray()
    meshes = bytearray()
    biggest = 1
    first = 0
    for m in sorted(cells):
        lv, q = cells[m]
        q.sort(key=lambda p: (p["ctgy"], p["w"]))
        mesh_groups: list[bytes] = []
        for main in sorted({p["ctgy"] >> 12 for p in q}):
            sub = [p for p in q if (p["ctgy"] >> 12) == main]
            mesh_groups.append(_u16(sub[0]["ctgy"], sub[-1]["ctgy"]) + _u32(len(lists) // 2, len(sub)))
            for p in sub:
                lists.extend(_u16(p["ctgy"]) + _encode_s24_rlxy(p["lat"], p["lon"]) + _u16(poig) + _u32(p["w"]))
        meshes.extend(_u32(m) + bytes([lv, 0x41]) + _u32(len(groups) // 2))
        groups.extend(_u16(len(mesh_groups)) + b"".join(mesh_groups))
        biggest = max(biggest, 1 + 6 * len(mesh_groups))
        if first == 0:
            first = len(mesh_groups)

    tops = sorted({m >> 24 for m in cells})
    runs = [sum(1 for m in cells if (m >> 24) == t) for t in tops]
    key = bytearray(_u32(0, len(cells)) + _u16(len(tops)))
    at_w = 0
    for t, n in zip(tops, runs):
        key.extend(bytes([t, 0x21]) + _u32(at_w, 5 * n))
        at_w += 5 * n

    kd = _fields(b"DCTF", ["FNST OFSTUL 1", "FNCT NORMUL 1", "SELN NORMUW 1"], 9) + _fields(
        b"DCSF",
        ["KYME NORMUB 1", "NXKD NORMUH 1", "NXFN NORMUH 1", "NXST OFSTLG 1", "NXSZ NORMLG 1"],
    )
    md = _fields(b"DCTF", ["SMEN NORMUL 1", "SMEL NORMUB 1", "NXKD NORMUH 1", "NXFN NORMUH 1", "NXST OFSTLG 1"])
    gd = _fields(b"DCTF", ["SELN NORMUW 1"], 6) + _fields(
        b"DCSF", ["CTGY NORMUW 1", "CTG2 NORMUW 1", "FNST OFSTLG 1", "FNCT NORMUL 1"]
    )
    ld = _fields(b"DCTF", ["CTGY NORMUW 1", "RLXY NORMP6 1", "POIG NORMUW 1", "POIO OFSTLG 1"])

    w_of = lambda b: len(b) // 2  # noqa: E731
    a = 0x7D
    b = a + w_of(kd)
    c = b + w_of(md)
    d = c + w_of(key)
    e = d + w_of(meshes)
    srme = (
        b"SRME"
        + _u32(0, NONE, w_of(kd), 0x3E, w_of(key), 0x49, 0, 5, 5, w_of(key), len(tops), 0, 0)
        + _u32(w_of(md), 0x54, w_of(meshes), 0x5F, 5, len(cells), 0, 0x6C, 0x6A)
        + _title_block("MESH SEARCH")
        + _paths(own, a, c, b, d, e)
    )
    assert w_of(srme) == 0x75

    g0 = e + 0x6C
    g1 = g0 + w_of(gd)
    g2 = g1 + w_of(ld)
    g3 = g2 + w_of(groups)
    srar = (
        b"SRAR"
        + _u32(0, NONE, w_of(gd), 0x38, w_of(groups), 0x43, 0, 1, 6, biggest, first, 0, 0)
        + _u32(w_of(ld), 0x4E, w_of(lists), 0x59, 7, len(lists) // 14, 0, 0, NONE)
        + _title_block("")
        + _paths(own, g0, g2, g1, g3)
    )
    assert w_of(srar) == 0x64
    blob = (
        b"DFSM"
        + _u32(1, 0x75, 8)
        + srme
        + kd
        + md
        + bytes(key)
        + bytes(meshes)
        + b"DFSR"
        + _u32(1, 0x64, 8)
        + srar
        + gd
        + ld
        + bytes(groups)
        + bytes(lists)
    )
    return blob, len(cells)


def _poisr_desc() -> bytes:
    """Field description of a POISR name record."""
    nx = ["NXKD NORMUH 1", "NXFN NORMUH 1", "NXST OFSTLG 1", "NXCT NORMUL 1"]
    return _fields(
        b"DCTF",
        ["BFRL FDRLUB 1", "NFRL FDRLUB 1", "ARCD VRBLULUB 0", "FGFZ NORMUB 1", "STFG NORMUB 3", "CTGY NORMUW 1"]
        + ["ZIPN VRBLCHUB CMCH", "RLXY NORMP6 1", *nx, "LGNO NORMUB 1", "KYCH VRBLCHUB CMCH", "NAME VRBLCHUB CMCH"]
        + ["RPLV NORMUB 1", "RPAT NORMBF 8", "RPCN NORMUL 1", "RPLN NORMUL 1", "RPST FDRLLG 1", "RPSO FDRLLG 1"]
        + ["RPNK NORMUH 1", "RPNF NORMUH 1", "RPNS OFSTLG 1", "RPNC NORMUL 1"],
    )


def _poisr_category_desc(n: int) -> bytes:
    """Field description of a category tree whose entries carry ``n`` pointers."""
    return _fields(
        b"DCTF", ["JPTB VRBLUB UWG2CT", "SFTO OFSTLG 1", "SFBO OFSTLG 1", "SELN NORMUL 1"], 0x13
    ) + _fields(
        b"DCSF",
        ["BFRL FDRLUB 1", "NFRL FDRLUB 1", "KBTP NORMUB 1", "MXSG ACTNSG 1", "MXKY ACTNUW 1", "MXK2 ACTNUW 1"]
        + ["MXAB ACTNBF 8", "NAME VRBLMCUB 0", "STFG NORMUB 1", f"NXKD NORMUH {n}", f"NXFN NORMUH {n}"]
        + [f"NXST OFSTLG {n}", f"NXSZ NORMLG {n}", "TPNM VRBLMCUB 0"],
    )


def _poi_groups(groups: list[list[tuple[dict, int]]]) -> list[list[tuple[bytes, object, bytes]]]:
    """Name records (search key, entry, body) that point at the POIDT records of the POIs."""
    out = []
    for g in groups:
        rows = []
        for p, arcd in g:
            for key, fgfz, name in name_variants(p["kych"], p["disp"]):
                body = b"\x01" + _u32(arcd) + bytes([fgfz, 0x7D, 3 if name else 1, 0]) + _u16(p["ctgy"])
                body += _encode_s24_rlxy(p["lat"], p["lon"]) + b"\x30" + _u32(p["w"], 1) + bytes([len(key)]) + key + name
                rows.append((key, (p["disp"], p["w"]), body))
        out.append(rows)
    return out


def _city_groups(rows: list[tuple[tuple, bytes, list[int]]]) -> list[tuple[bytes, object, bytes]]:
    return [(key, city[0], body) for city, kinds, offs in rows for key, body in city_records(city, kinds, offs)]


def _category_tree(
    leaves: dict[int, tuple[bytes, list[tuple[int, int]]]],
    base_w: int,
    categories: PoiCategoryTree | None = None,
) -> tuple[bytes, int, int, int]:
    """Two-level category tree. leaves: code -> (NXKD/NXFN nibbles, [(offset, size) per pointer]).

    Returns (bytes, longest record, words of the root list, entries of the root list).
    """
    cats = POI_CATEGORIES if categories is None else categories

    def rec(code: int, last: int, names: tuple[str, ...], kinds: bytes, ptrs: list[tuple[int, int]]) -> bytes:
        body = b"\x00CTGY" + _u16(code, last) + b"\x00" + _lang_block(list(names)) + b"\x0f" + kinds
        return body + _u32(*(o for o, _s in ptrs), *(s for _o, s in ptrs))

    def level(bodies: list[bytes], at_w: int) -> tuple[bytes, int]:
        data, offs, longest = pack_linked_records(bodies)
        return _u16(0) + _u32(at_w + 7 + offs[0], at_w + 7 + offs[-1], len(bodies)) + data, longest

    n = len(next(iter(leaves.values()))[1])
    mains = [(c, t, [x for x in kids if x[0] in leaves]) for c, t, kids in cats]
    mains = [m for m in mains if m[2]]
    child_kind = b"\x11\x00" if n == 2 else b"\x10"

    def top(ptr: list[tuple[int, int]]) -> tuple[bytes, int]:
        return level([rec(c, c + 0xFFF, t, child_kind, [p] * n) for (c, t, _k), p in zip(mains, ptr)], base_w)

    root_w = len(top([(0, 0)] * len(mains))[0]) // 2
    kids, ptr, longest = b"", [], 0
    for _c, _t, sub in mains:
        at = base_w + root_w + len(kids) // 2
        data, m = level([rec(c, c + 0x7F, t, *leaves[c]) for c, t, _p in sub], at)
        ptr.append((at, len(data) // 2))
        kids += data
        longest = max(longest, m)
    root, m = top(ptr)
    return root + kids, max(longest, m), root_w, len(mains)


def build_poisr_idx(
    pois: list[dict],
    cities: list,
    own: str,
    poig: int = 1,
    categories: PoiCategoryTree | None = None,
) -> bytes:
    """Build IDX/POISRnnn.IDX: POI search by name, by city and by category.

    Four linked DFSR blocks: all POIs / cities / categories; within one city; within one category;
    within one city and category. ``pois`` need ``w`` (POIDT word offset) and ``cities`` (city indices).
    """
    by_city: dict[int, list[dict]] = {}
    by_cat: dict[int, list[dict]] = {}
    for p in pois:
        by_cat.setdefault(p["ctgy"], []).append(p)
        for c in p["cities"]:
            by_city.setdefault(c, []).append(p)
    arcd = {c[0]: c[5] for c in cities}
    used = [c for c in cities if c[0] in by_city]  # already sorted by search key
    cats = sorted(by_cat)
    desc, title = _poisr_desc(), "POINT OF INTEREST"

    # Level 4: city x category
    cells = [(c[0], g) for c in used for g in cats if any(p["ctgy"] == g for p in by_city[c[0]])]
    l4, l4_roots = name_section(
        b"SRMX", title, _poi_groups([[(p, arcd[c]) for p in by_city[c] if p["ctgy"] == g] for c, g in cells]), desc, poig
    )
    cell = dict(zip(cells, l4_roots))
    l4_words = dfsr_header_words([l4], own, [None])

    # Level 2: within a city, by name or by category
    l2, l2_roots = name_section(b"SRMX", title, _poi_groups([[(p, arcd[c[0]]) for p in by_city[c[0]]] for c in used]), desc, poig)
    trees, tree_w, longest = b"", [], 0
    first_root = (0, 0)
    for c in used:
        at = len(trees) // 2
        leaves = {g: (b"\x41", [(cell[(c[0], g)][0], cell[(c[0], g)][1])]) for g in cats if (c[0], g) in cell}
        data, m, root_w, root_n = _category_tree(leaves, at, categories=categories)
        first_root = first_root if at else (root_w, root_n)
        tree_w.append(at)
        trees += data
        longest = max(longest, m)
    l2_cat = IndexSection(b"SRHG", "CATEGORY", b"KBGN", _poisr_category_desc(1), trees, (7, longest, *first_root, 0))

    # Level 3: within a category, by name or by city
    l3, l3_roots = name_section(b"SRMX", title, _poi_groups([[(p, p["arcd"]) for p in by_cat[g]] for g in cats]), desc, poig)
    l3_city, l3_city_roots = name_section(
        b"SRHA",
        "CITY",
        [_city_groups([(c, b"\x41", [cell[(c[0], g)][0]]) for c in used if (c[0], g) in cell]) for g in cats],
        _srha_data_desc(),
    )

    # Level 1: whole zone
    l1, _ = name_section(b"SRMX", title, _poi_groups([[(p, p["arcd"]) for p in pois]]), desc, poig)
    # "Ort/PLZ" reads this list, not the one in SADSR: a city without POIs belongs in it too, without pointers
    lists_of = {c[0]: (b"\x44\x12", [r[0], t]) for c, r, t in zip(used, l2_roots, tree_w)}
    l1_city, _ = name_section(
        b"SRHA",
        "CITY",
        [_city_groups([(c, *lists_of.get(c[0], (b"", []))) for c in cities])],
        _srha_data_desc(2),
    )
    tree, longest, root_w, root_n = _category_tree(
        {g: (b"\x44\x12", [(a[0], a[1]), (b[0], b[1])]) for g, a, b in zip(cats, l3_roots, l3_city_roots)},
        0,
        categories=categories,
    )
    l1_cat = IndexSection(b"SRHG", "CATEGORY", b"KBGN", _poisr_category_desc(2), tree, (7, longest, root_w, root_n, 0))

    dummy = (0, 0)
    l2_words = dfsr_header_words([l2, l2_cat], own, [None, dummy])
    l3_words = dfsr_header_words([l3, l3_city], own, [None, dummy])

    def blocks(w2: int, w3: int, w4: int) -> list[bytes]:
        return [
            build_dfsr([l1, l1_city, l1_cat], 0, own, [None, (w2, l2_words), (w3, l3_words)]),
            build_dfsr([l2, l2_cat], w2, own, [None, (w4, l4_words)]),
            build_dfsr([l3, l3_city], w3, own, [None, (w4, l4_words)]),
            build_dfsr([l4], w4, own, [None]),
        ]

    size = [len(b) // 2 for b in blocks(0, 0, 0)]
    return b"".join(blocks(size[0], size[0] + size[1], size[0] + size[1] + size[2]))


def build_poi_indexdat_kwi(
    bbox: tuple[float, float, float, float],
    poidt_paths: tuple[str, ...] = ("IDX\\POIDT001.IDX",),
    itsdt_paths: tuple[str, ...] = (),
) -> bytes:
    """Build INDEXDAT.KWI: address search, plus POI search and/or intersection search (FITS + PINR PKIT).

    ITSDT comes first among the PINR entries; index files store the 1-based position (POIG) of their data file.
    """
    w, s, e, n = bbox
    box = b"".join(_encode_s24_geonum(v) for v in (s, w, n, e))
    square = b"".join(_encode_s24_geonum(v / 28800.0) for v in (0, LON0_UNITS, 1 << 21, LON0_UNITS + (1 << 21)))

    def rec(tag: bytes, norm: bytes, area: bytes, desc_w: int, path: str) -> bytes:
        r = tag + b"FNME" + _u32(0, NONE) + norm + area + _u32(desc_w, 0x27) + _title_block("POI_SEARCH") + _u32(0) + _path_block(path)
        assert len(r) <= 100
        return r.ljust(100, b"\x00")

    src = [
        rec(b"DSRC" + t, b"NORM", box, d_w, "IDX\\" + fname)
        for t, d_w, fname in (
            (b"FSLZ", 0x5C, "ZONESEL.IDX"),
            (b"FSAD", 0x5C, "ZNSADSRC.IDX"),
            *([(b"FITS", 0x5C, "ZNITSSRC.IDX")] if itsdt_paths else []),
            *([(b"FPOI", 0x5C, "ZNPOISRC.IDX"), (b"FARG", 0x59, "ARGSR001.IDX")] if poidt_paths else []),
        )
    ]
    if poidt_paths:
        src.append(rec(b"DFSMFMES", b"NORM", square, 0x7D, "IDX\\ARSSR001.IDX"))
    pin = [rec(b"PINRPKIT", _u32(0), box, 0x30, p) for p in itsdt_paths]
    pin += [rec(b"PINRPKNR", _u32(0), box, 0x30, p) for p in poidt_paths]

    ti = _title_block("POI SEARCH")
    first_w = (0x5C + len(ti)) // 2
    p0_w = first_w + 50 * len(src)
    end_w = p0_w + 50 * len(pin)
    out = bytearray(
        b"DCTR OSM2RNSE".ljust(0x38, b"\x00")
        + _u32(NONE, 0x1E, end_w, len(src), 50, first_w, len(pin), 50, p0_w)
        + ti
    )
    out.extend(b"".join(src + pin))
    out.extend(build_area_chain(end_w, "IDX\\FMCDT001.IDX", FMCDT_HDR_WORDS))
    rem = (-len(out)) % 2048
    if rem:
        out.extend(b"\x00" * rem)
    return bytes(out)


def build_poi_index_files(
    dataset: OsmDataset,
    links=(),
    countries: tuple[str, ...] = ("DE",),
    poig: int = 1,
    custom_poi_sets: Sequence[CustomPoiSet] | None = None,
) -> tuple[dict[str, bytes], PoiIndexStats]:
    """Build ARGSR001, ARSSR001, POIDT001, ZNPOISRC.IDX and one POISRnnn per country from dataset.pois."""
    active_custom: Sequence[CustomPoiSet] = (
        custom_poi_sets if custom_poi_sets is not None else getattr(dataset, "custom_poi_sets", ())
    )
    categories = poi_categories_with_custom(active_custom)
    resolve_link = make_link_resolver(links) if links else None
    cities = _collect_sorted_cities(dataset)
    finder = CityFinder(cities, dataset)
    home = {c[0]: country_at(c[4], c[3]) if len(countries) > 1 else countries[0] for c in cities}

    raw_pois: list[PoiFeature] = list(getattr(dataset, "pois", ()))
    if custom_poi_sets:
        existing_custom_ctgy = {p.ctgy for p in raw_pois}
        for cset in custom_poi_sets:
            if cset.ctgy not in existing_custom_ctgy:
                for entry in cset.pois:
                    raw_pois.append(
                        PoiFeature(
                            lon=entry.lon,
                            lat=entry.lat,
                            name=entry.name,
                            ctgy=cset.ctgy,
                            address=entry.address,
                            phone=entry.phone,
                        )
                    )

    poi_dicts: list[dict] = []
    for poi in raw_pois:
        near = finder.at(poi.lat, poi.lon)
        lid = resolve_link(poi.lat, poi.lon)[0] if resolve_link is not None else 0x00010001
        poi_dicts.append(
            {
                "arcd": near[0][5],
                "country": home[near[0][0]],
                "cities": [c[0] for c in near if home[c[0]] == home[near[0][0]]],
                "kych": _to_search_key(poi.name, max_len=48),
                "disp": _to_latin1_upper(poi.name, max_len=48),
                "lat": poi.lat,
                "lon": poi.lon,
                "name": poi.name,
                "ctgy": poi.ctgy,
                "lkid": lid,
                "addr": poi.address or "",
                "tel": poi.phone or "",
                "side": 0,
            }
        )

    poidt_bytes = build_poidt_idx(poi_dicts)
    arssr_bytes, n_meshes = build_arssr_idx(poi_dicts, poig)
    argsr_bytes = build_argsr_idx(categories=categories)

    files = {
        "IDX/ARGSR001.IDX": argsr_bytes,
        "IDX/ARSSR001.IDX": arssr_bytes,
        "IDX/POIDT001.IDX": poidt_bytes,
    }
    poisr_size = 0
    zones: list[tuple[int, str]] = []
    for iso in countries:
        zone = COUNTRIES[iso].zone
        searchable = [p for p in poi_dicts if p["kych"] and p["country"] == iso]
        own = f"IDX\\POISR{zone:03d}.IDX"
        if searchable:
            poisr = build_poisr_idx(
                searchable,
                [c for c in cities if home[c[0]] == iso],
                own,
                poig,
                categories=categories,
            )
            files[own.replace("\\", "/")] = poisr
            poisr_size += len(poisr)
        # Every country needs an entry: "Ort/PLZ" does not open for a zone that is missing here
        zones.append((zone, own if searchable else f"IDX\\SADSR{zone:03d}.IDX"))
    files["IDX/ZNPOISRC.IDX"] = build_znsadsrc_idx(sorted(zones), own_path="IDX\\ZNPOISRC.IDX")
    stats = PoiIndexStats(
        pois=len(poi_dicts),
        meshes=n_meshes,
        poidt_bytes=len(poidt_bytes),
        arssr_bytes=len(arssr_bytes),
        argsr_bytes=len(argsr_bytes),
        poisr_bytes=poisr_size,
    )
    return files, stats
