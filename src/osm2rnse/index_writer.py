"""Synthetic KIWI /INDEXDAT.KWI, /IDX/ZONESEL.IDX, /IDX/ZNSADSRC.IDX, and /IDX/SADSR*.IDX writers."""

from __future__ import annotations

import collections
import functools
import itertools
import math
import re
import struct
import unicodedata
from dataclasses import dataclass, replace

from osm2rnse.kiwi_geo import LEVEL_BY_ID, grid_index_for_lonlat, locate_parcel, wgs84_to_parcel_local
from osm2rnse.osm_reader import OsmDataset
from osm2rnse.countries import COUNTRIES, Country, country_at
from osm2rnse.region_writer import _l0_global_to_lonlat

SECTOR_SIZE = 2048
MIN_POSTCODE_SHARE = 0.05  # of the addresses of a town, for a postcode to count as its own

_PLACE_RANK = {"city": 0, "town": 1, "village": 2, "suburb": 3, "hamlet": 4}

_LATIN1_CLEAN = str.maketrans(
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

# Letters without a Unicode decomposition: spelling in search keys, and in names if Latin-1 lacks them
_ASCII_SPELLING = str.maketrans(
    {"ẞ": "SS", "Æ": "AE", "Œ": "OE", "Ø": "O", "Ł": "L", "Đ": "D", "Ð": "D", "Þ": "TH", "Ħ": "H", "Ŧ": "T", "Ŋ": "N", "ı": "I"}
)
_ASCII_SPELLING_LOWER = str.maketrans(
    {"ß": "ss", "æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "đ": "d", "ð": "d", "þ": "th", "ħ": "h", "ŧ": "t", "ŋ": "n"}
)


@dataclass(slots=True)
class AddressIndexStats:
    zones: int = 0
    cities: int = 0
    streets: int = 0
    city_street_links: int = 0
    housenumber_ranges: int = 0
    sadsr_bytes: dict[str, int] | None = None
    city_coords_arcd: tuple[tuple[float, float, int], ...] = ()
    szcd: int = 1
    intersection_streets: int = 0


def _encode_s24_geonum(deg: float) -> bytes:
    units = int(round(abs(deg) * 28800.0))
    if deg < 0:
        units |= 0x800000
    return units.to_bytes(3, "big") + b"\x00"


def _encode_s24_rlxy(lat: float, lon: float) -> bytes:
    """Encode (lat, lon) as 6-byte NORMP6 (2 x signed-magnitude 24-bit 1/28800 deg)."""
    u_lat = int(round(abs(lat) * 28800.0)) | (0x800000 if lat < 0 else 0)
    u_lon = int(round(abs(lon) * 28800.0)) | (0x800000 if lon < 0 else 0)
    return u_lat.to_bytes(3, "big") + u_lon.to_bytes(3, "big")


def _to_ascii(text: str) -> str:
    """Drop accents (Ä -> A, É -> E, Ł -> L) and everything that has no ASCII form."""
    folded = unicodedata.normalize("NFKD", text.translate(_ASCII_SPELLING).translate(_ASCII_SPELLING_LOWER))
    return folded.encode("ascii", "ignore").decode("ascii")


def to_latin1(text: str) -> bytes:
    """Encode a name as Latin-1; letters outside of it lose their accent (Č -> C) instead of becoming '?'."""
    s = " ".join(unicodedata.normalize("NFC", text).translate(_LATIN1_CLEAN).split())
    s = "".join(ch if "\x20" <= ch <= "\x7e" or "\xa1" <= ch <= "\xff" else _to_ascii(ch) for ch in s)
    return " ".join(s.split()).encode("latin-1")


def _to_latin1_upper(text: str, max_len: int = 60) -> bytes:
    return to_latin1(unicodedata.normalize("NFC", text).upper())[:max_len].rstrip()


def _to_search_key(text: str, max_len: int = 60) -> bytes:
    """Normalize name to uppercase ASCII search key (e.g. MÜHLWEG -> MUHLWEG, STRASSE)."""
    s = _to_ascii(unicodedata.normalize("NFC", text).translate(_LATIN1_CLEAN).upper())
    return " ".join(s.split())[:max_len].rstrip().encode("ascii")


def name_variants(kych: bytes, disp: bytes) -> list[tuple[bytes, int, bytes]]:
    """Index entries of one name as (search key, FGFZ, NAME field).

    LISTE shows only records with FGFZ bit 7, whose key is also the name. A name with an accent therefore has two
    records: the plain spelling, which only the speller finds, and the real one. The low bits of the latter hold
    the position where both start to differ.
    """
    if kych == disp:
        return [(kych, 0x80, b"")]
    pos = next((i for i, (a, b) in enumerate(zip(kych, disp)) if a != b), min(len(kych), len(disp)))
    return [(kych, 0x00, bytes([len(disp)]) + disp), (disp, 0x80 | pos, b"")]


def _lang_block(names: list[str]) -> bytes:
    """Encode 8 language slots: u8 total_len, 8 x u8 word_offset, length-prefixed even-padded Latin-1."""
    if len(names) != 8:
        raise ValueError(f"Expected 8 language slots, got {len(names)}")
    body = bytearray()
    offs: list[int] = []
    seen: dict[bytes, int] = {}
    for text in names:
        enc = text.encode("latin-1", "replace")
        if enc not in seen:
            seen[enc] = 4 + len(body) // 2
            seg = bytes([len(enc)]) + enc
            body.extend(seg)
            if len(seg) % 2:
                body.append(0)
        offs.append(seen[enc])
    return bytes([8 + len(body)]) + bytes(offs) + bytes(body)


def _title_block(text: str) -> bytes:
    raw = text.encode("ascii", "replace")
    if len(raw) % 2:
        raw += b"\x00"
    w = len(raw) // 2
    return struct.pack(">H", 10 + w) + struct.pack(">8H", *([9] * 8)) + struct.pack(">H", w) + raw


def _path_block(rel_path: str) -> bytes:
    raw = rel_path.encode("ascii", "replace")
    if len(raw) % 2:
        raw += b"\x00"
    return struct.pack(">H", len(raw) // 2) + raw


def _dcsf_fields(tag: bytes, fields: list[tuple[str, str, int | None]], header_count: int | None = None) -> bytes:
    cnt_val = len(fields) if header_count is None else header_count
    out = bytearray(tag + b"REAL" + struct.pack(">II", 0, cnt_val))
    for name, ftype, cnt in fields:
        out.extend((name + ftype).encode("ascii"))
        if cnt is None:
            out.extend(struct.pack(">I", 0))
        else:
            out.extend(struct.pack(">HI", cnt, 0))
    return bytes(out)


def _trie_schema_desc() -> bytes:
    return _dcsf_fields(
        b"DCTF",
        [
            ("FNST", "OFSTLG", 1),
            ("FNCT", "NORMUL", 1),
            ("FNLT", "NORMUL", 1),
            ("SELN", "NORMUB", 1),
        ],
        header_count=8,
    ) + _dcsf_fields(
        b"DCSF",
        [
            ("KYCH", "NORMUB", 1),
            ("NEXT", "OFSTLG", 1),
            ("NTSZ", "NORMUW", 1),
        ],
    )


def _srmx_data_desc() -> bytes:
    return _dcsf_fields(
        b"DCTF",
        [
            ("BFRL", "FDRLUB", 1),
            ("NFRL", "FDRLUB", 1),
            ("FGFZ", "NORMUB", 1),
            ("STFG", "NORMUB", 3),
            ("STID", "NORMUL", 1),
            ("NXKD", "NORMUH", 1),
            ("NXFN", "NORMUH", 1),
            ("NXST", "OFSTLG", 1),
            ("NXCT", "NORMUL", 1),
            ("KYCH", "VRBLCHUB", None),  # encoded as VRBLCHUBCMCH below
            ("LGNO", "NORMUB", 1),
            ("NAME", "VRBLCHUB", None),
            ("RPLV", "NORMUB", 1),
            ("RPAT", "NORMBF", 8),
            ("RPCN", "NORMUL", 1),
            ("RPLN", "NORMUL", 1),
            ("RPST", "FDRLLG", 1),
            ("RPSO", "FDRLLG", 1),
            ("RPNK", "NORMUH", 1),
            ("RPNF", "NORMUH", 1),
            ("RPNS", "OFSTLG", 1),
            ("RPNC", "NORMUL", 1),
        ],
    )


def _fix_vrbl_cmch(desc: bytes) -> bytes:
    return desc.replace(b"VRBLCHUB\x00\x00\x00\x00", b"VRBLCHUBCMCH")


def _srha_data_desc(next_count: int = 1) -> bytes:
    return _fix_vrbl_cmch(
        _dcsf_fields(
            b"DCTF",
            [
                ("BFRL", "FDRLUB", 1),
                ("NFRL", "FDRLUB", 1),
                ("MXSG", "ACTNSG", 1),
                ("MXKY", "ACTNUL", 1),
                ("FGFZ", "NORMUB", 1),
                ("KYCH", "VRBLCHUB", None),
                ("STFG", "NORMUB", 2),
                ("NXKD", "NORMUH", next_count),
                ("NXFN", "NORMUH", next_count),
                ("NXST", "OFSTLG", next_count),
                ("LGNO", "NORMUB", 1),
                ("NAME", "VRBLCHUB", None),
                ("RLXY", "NORMP6", 1),
                ("RPLV", "NORMUB", 1),
                ("RPAT", "NORMBF", 8),
                ("RPCN", "NORMUL", 1),
                ("RPLN", "NORMUL", 1),
                ("RPST", "FDRLLG", 1),
                ("RPSO", "FDRLLG", 1),
            ],
        )
    )


def _city_list_desc() -> bytes:
    return _fix_vrbl_cmch(
        _dcsf_fields(
            b"DCTF",
            [
                ("BFRL", "FDRLUB", 1),
                ("NFRL", "FDRLUB", 1),
                ("FGFZ", "NORMUB", 1),
                ("RLXY", "NORMP6", 1),
                ("ARCD", "NORMUL", 1),
                ("KYCH", "VRBLCHUB", None),
                ("NAME", "VRBLCHUB", None),
                ("STID", "NORMUL", 1),
                ("NXKD", "NORMUH", 1),
                ("NXFN", "NORMUH", 1),
                ("NXST", "OFSTLG", 1),
                ("NXCT", "NORMUL", 1),
            ],
        )
    )


def _srt1_data_desc() -> bytes:
    return _fix_vrbl_cmch(
        _dcsf_fields(
            b"DCTF",
            [
                ("BFRL", "FDRLUB", 1),
                ("NFRL", "FDRLUB", 1),
                ("FGSA", "NORMUB", 1),
                ("ARCD", "VRBLULUB", None),
                ("RLXY", "NORMP6", 1),
                ("LKID", "NORMUL", 1),
                ("STFG", "NORMUB", 1),
                ("ZIPN", "VRBLCHUB", None),
                ("PRFX", "VRBLCHUB", None),
                ("STAD", "NORMUL", 2),
                ("SPFX", "VRBLCHUB", None),
                ("SSFX", "VRBLCHUB", None),
                ("STYP", "VRBLCHUB", None),
            ],
        )
    )


def build_zonesel_idx(zones: list[Country] | None = None) -> bytes:
    """Build synthetic /IDX/ZONESEL.IDX (DFSR + SRSZ + DCTF/DCSF + country records)."""
    zone_list = zones if zones is not None else list(COUNTRIES.values())
    if not zone_list:
        raise ValueError("zones must not be empty")

    recs: list[bytes] = []
    for idx, code, names, plate in sorted(zone_list):
        rec = bytearray(struct.pack(">II", idx, code) + _lang_block(names) + _lang_block([plate] * 8))
        if len(rec) % 2:
            rec.append(0)
        recs.append(bytes(rec))

    lengths = [(len(r) + 2) // 2 for r in recs]
    data = bytearray()
    top = 9
    pos: list[int] = []
    for k, rec in enumerate(recs):
        pos.append(top + len(data) // 2)
        prev_len = lengths[k - 1] if k else 0
        next_len = lengths[k] if k < len(recs) - 1 else 0
        data.extend(bytes([prev_len, next_len]))
        data.extend(rec)

    block = struct.pack(">IHIII", 0, 3, top, pos[-1], len(recs)) + bytes(data)

    desc_buf = bytearray(b"DCTFREAL" + struct.pack(">II", 0, 12))
    for name, ftype in (
        ("VDID", "NORMUL"),
        ("DESL", "NORMUW"),
        ("SFTO", "OFSTLG"),
        ("SFBO", "OFSTLG"),
        ("SELN", "NORMLG"),
    ):
        desc_buf.extend((name + ftype).encode("ascii") + struct.pack(">HI", 1, 0))

    desc_buf.extend(b"DCSFREAL" + struct.pack(">II", 0, 6))
    for name, ftype, has_cnt in (
        ("BFRL", "FDRLUB", 1),
        ("NFRL", "FDRLUB", 1),
        ("SZCD", "NORMUL", 1),
        ("VDID", "NORMUL", 1),
        ("NAME", "VRBLMCUB", None),
        ("TPNM", "VRBLMCUB", None),
    ):
        desc_buf.extend((name + ftype).encode("ascii") + (struct.pack(">HI", 1, 0) if has_cnt else struct.pack(">I", 0)))

    ti = _title_block("ZONE SELECT")
    fn = _path_block("IDX\\ZONESEL.IDX")

    r1 = 0x5C + len(ti)
    r2 = r1 + 4 + len(fn)
    end = 0x10 + r2 + 4 + len(fn)
    desc_off = end + (-end % 8)
    dat_off = desc_off + len(desc_buf)

    rec_hdr = bytearray(
        b"SRSZ"
        + struct.pack(">IIIIII", 0, 0xFFFFFFFF, len(desc_buf) // 2, r1 // 2, len(block) // 2, r2 // 2)
        + b"KBC1"
        + struct.pack(">IIIII", 9, max(lengths), len(block) // 2, len(recs), 0)
        + b"KBC1"
        + struct.pack(">IIIIIIIIII", 0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0, 0, 0, 0, 0, 0)[:36]
    )
    rec_hdr[0x58:0x5C] = b"\xff" * 4
    rec_hdr.extend(ti)
    rec_hdr.extend(struct.pack(">I", desc_off // 2) + fn)
    rec_hdr.extend(struct.pack(">I", dat_off // 2) + fn)

    out = bytearray(b"DFSR" + struct.pack(">III", 1, len(rec_hdr) // 2, 8) + bytes(rec_hdr))
    out.extend(bytes(desc_off - len(out)))
    out.extend(desc_buf)
    out.extend(block)
    return bytes(out)


def build_znsadsrc_idx(
    zone_files: list[tuple[int, str]] | None = None,
    own_path: str = "IDX\\ZNSADSRC.IDX",
) -> bytes:
    """Build synthetic /IDX/ZNSADSRC.IDX (or ZNPOISRC.IDX) mapping SZCD -> IDX\\SADSRnnn.IDX."""
    zf = zone_files if zone_files is not None else [(1, "IDX\\SADSR001.IDX"), (2, "IDX\\SADSR002.IDX")]
    if not zf:
        raise ValueError("zone_files must not be empty")

    desc_buf = _dcsf_fields(
        b"DCTF",
        [("SELN", "NORMLG", 1)],
        header_count=8,
    ) + _dcsf_fields(
        b"DCSF",
        [
            ("SZCD", "NORMUL", 1),
            ("DCFN", "NORMUB", 1),
            ("NXKD", "NORMUH", 1),
            ("NXFN", "NORMUH", 1),
            ("NXST", "OFSTLG", 1),
            ("NXFM", "NORMCH", 16),
        ],
    )

    data_buf = bytearray(struct.pack(">I", len(zf)))
    for szcd, rel_path in zf:
        p16 = rel_path.encode("ascii")
        if len(p16) > 16:
            raise ValueError(f"SADSR path exceeds 16 bytes: {rel_path}")
        data_buf.extend(struct.pack(">I6s16s", szcd, bytes(6), p16.ljust(16, b"\x00")))

    data_words = len(data_buf) // 2
    ti = _title_block("SEARCH ZONE")
    fn = _path_block(own_path)

    srzn = bytearray(
        b"SRZN"
        + struct.pack(">IIIIIII", 0, 0xFFFFFFFF, 0x48, 0x3E, data_words, 0x49, 0)
        + struct.pack(">IIIIII", 2, 0x0D, data_words, len(zf), 0, 0)
        + struct.pack(">IIIIIIIII", 0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0, 0, 0, 0, 0xFFFFFFFF)
    )
    srzn.extend(ti)
    srzn.extend(struct.pack(">I", 0x5C) + fn)
    srzn.extend(struct.pack(">I", 0xA4) + fn)

    out = bytearray(b"DFSA" + struct.pack(">III", 1, len(srzn) // 2, 8) + bytes(srzn))
    assert len(out) == 0xB8
    out.extend(desc_buf)
    assert len(out) == 0x148
    out.extend(data_buf)
    return bytes(out)


def _pack_street_records(
    items: list[tuple[bytes, bytes, int, int, int]],
    city_lists: dict[int, tuple[int, int]] | None = None,
    lists_w: int = 0,
) -> tuple[bytes, list[tuple[bytes, int, int]], int]:
    """Pack SRMX / SRHA_extra street records: (kych, disp_name, stid, rpst_w, rpcn).

    ``city_lists`` maps a stid to its (trie word offset, cities) in the city list section at file word ``lists_w``;
    such a street points there instead of at its address ranges.
    Returns (records_bytes, trie items (key, record word offset, stid), max_rec_words).
    """
    rows: list[tuple[bytes, int, bytes]] = []
    for kych, disp, stid, rpst_w, rpcn in items:
        for key, fgfz, name in name_variants(kych, disp):
            text = bytes([len(key)]) + key + name
            if city_lists and stid in city_lists:
                stfg = b"\xaf\xc2\x03" if name else b"\x2f\xc2\x03"
                body = struct.pack(">B3sIBI", fgfz, stfg, stid, 0, lists_w) + text
                body += struct.pack(">BBII", 0x20, 0x91, *city_lists[stid])
            else:
                stfg = b"\xbf\x00\x00" if name else b"\x3f\x00\x00"
                body = struct.pack(">B3sIBII", fgfz, stfg, stid, 0x51, rpst_w, rpcn) + text
            rows.append((key, stid, body))
    rows.sort()
    data, offs_w, max_w = pack_linked_records([body for _k, _s, body in rows])
    return data, [(key, off, stid) for (key, stid, _b), off in zip(rows, offs_w)], max_w


def _build_flat_or_1level_trie(
    items: list[tuple[bytes, int, object]],
    base_word_off: int = 0,
    threshold: int = 40,
    trie_base_w: int = 0,
) -> tuple[bytes, int, int]:
    """Build either a flat SELN=0 trie header (14B) or a 1-level initial-char trie.

    ``items`` is a sorted list of (kych_bytes, word_offset_from_records_start, entry). Records of the same entry
    (plain and accented spelling) count once in FNLT, the number of rows in LISTE.
    Returns (trie_bytes, root_node_words, root_seln).
    """
    n = len(items)
    rows = len({entry for _k, _o, entry in items})
    if n == 0 or n <= threshold:
        node = struct.pack(">IIIH", base_word_off, n, rows, 0)
        return node, 7, 0

    # Group by first byte of kych
    buckets: list[tuple[int, int, int]] = []  # (ch_byte, start_idx, count)
    cur_ch = items[0][0][0]
    start_i = 0
    for i, (kych, _off_w, _entry) in enumerate(items):
        ch = kych[0]
        if ch != cur_ch:
            buckets.append((cur_ch, start_i, i - start_i))
            cur_ch = ch
            start_i = i
    buckets.append((cur_ch, start_i, n - start_i))

    if len(buckets) <= 1:
        node = struct.pack(">IIIH", base_word_off, n, rows, 0)
        return node, 7, 0

    root_raw_len = 13 + len(buckets) * 8
    root_padded_len = root_raw_len + (root_raw_len % 2)
    root_words = root_padded_len // 2

    root = bytearray(struct.pack(">IIIB", base_word_off, n, rows, len(buckets)))
    leaves = bytearray()
    cur_leaf_w = trie_base_w + root_words  # NEXT counts from the start of the trie section
    for ch, s_idx, cnt in buckets:
        leaf_off_w = items[s_idx][1]
        root.extend(struct.pack(">HIH", ch, cur_leaf_w, 7))
        leaf_rows = len({entry for _k, _o, entry in items[s_idx : s_idx + cnt]})
        leaves.extend(struct.pack(">IIIH", leaf_off_w, cnt, leaf_rows, 0))
        cur_leaf_w += 7
    if len(root) < root_padded_len:
        root.append(0)
    return bytes(root) + bytes(leaves), root_words, len(buckets)


def _build_srmx_header(
    tag: bytes,
    title_str: str,
    rel_path: str,
    trie_desc_w: int,
    trie_root_w: int,
    data_desc_w: int,
    recs_start_w: int,
    extra_w: int,
    trie_len_w: int,
    root_node_w: int,
    data_desc_len_w: int,
    recs_len_w: int,
    max_rec_w: int,
    total_recs: int,
    schema_consts: tuple[int, int, int, int, int, int],
    root_seln: int = 0,
) -> bytes:
    """Build 236-byte SRMX / SRHA / SRHA_extra header record."""
    c_t1, c_t2, c_k1, c_k2, c_k3, c_k4 = schema_consts
    fn = _path_block(rel_path)
    title_raw = title_str.encode("ascii")
    if len(title_raw) % 2:
        title_raw += b"\x00"
    tw = len(title_raw) // 2
    ti = struct.pack(">H", 10 + tw) + struct.pack(">8H", *([9] * 8)) + struct.pack(">H", tw) + title_raw

    hdr = bytearray(
        tag
        + struct.pack(">IIIIII", 0, 0xFFFFFFFF, 0x48, c_t1, trie_len_w, c_t2)
        + b"KBA2"
        + struct.pack(">IIIII", 7, 4, root_node_w, root_seln, 0)
        + b"KBA2"
        + struct.pack(">IIIIIIIII", data_desc_len_w, c_k1, recs_len_w, c_k2, max_rec_w, total_recs, 0, c_k3, c_k4)
        + ti
        + struct.pack(">I", trie_desc_w)
        + fn
        + struct.pack(">I", trie_root_w)
        + fn
        + struct.pack(">I", data_desc_w)
        + fn
        + struct.pack(">I", recs_start_w)
        + fn
        + struct.pack(">I", extra_w)
        + fn
    )
    return bytes(hdr)


def _pack_area_names(names: list[bytes]) -> tuple[bytes, list[int], int]:
    """Pack FMCDT name records (u8 prev_words, u8 own_words, u8 len, chars, even pad)."""
    if not names:
        return b"", [], 0
    raw = [bytes([len(n)]) + n + bytes((len(n) + 1) % 2) for n in names]
    words = [(len(r) + 2) // 2 for r in raw]
    out = bytearray()
    offs_w: list[int] = []
    for i, r in enumerate(raw):
        offs_w.append(len(out) // 2)
        out += bytes([words[i - 1] if i else 0, words[i] if i < len(raw) - 1 else 0]) + r
    return bytes(out), offs_w, max(words)


def build_fmcdt_idx(names: list[bytes], rel_path: str = "IDX\\FMCDT001.IDX") -> bytes:
    """Build the AREA CODE DICTIONARY: ARCD = 0x1E000000 | word offset of the name record."""
    if not names:
        raise ValueError("names must not be empty")
    data, offs_w, max_w = _pack_area_names(names)
    desc_key = _dcsf_fields(b"DCTF", [("SELN", "NORMUL", 1)], header_count=6) + _dcsf_fields(
        b"DCSF",
        [("ARCD", "NORMUL", 1), ("NXKD", "NORMUH", 1), ("NXFN", "NORMUH", 1), ("NXST", "OFSTLG", 1)],
    )
    desc_name = _fix_vrbl_cmch(
        _dcsf_fields(
            b"DCTF",
            [("BFRL", "FDRLUB", 1), ("NFRL", "FDRLUB", 1), ("NAME", "VRBLCHUB", None)],
        )
    )
    # Two-level key table: top = last ARCD of each leaf block, leaf = ARCD -> name offset
    blocks = [offs_w[i : i + 0x1999] for i in range(0, len(offs_w), 0x1999)]
    top = bytearray(struct.pack(">I", len(blocks)))
    leaves = bytearray()
    for blk in blocks:
        top += struct.pack(">IBIB", 0x1E000000 | blk[-1], 0x10, 2 + 5 * len(blocks) + len(leaves) // 2, 0)
        leaves += struct.pack(">I", len(blk))
        for off in blk:
            leaves += struct.pack(">IBIB", 0x1E000000 | off, 0x20, off, 0)
    table = bytes(top + leaves)
    fn = _path_block(rel_path)
    title = _title_block("AREA CODE DICTIONARY")
    hdr_len = 0x5C + len(title) + 4 * (4 + len(fn))
    key_w = (16 + hdr_len) // 2
    name_w = key_w + len(desc_key) // 2
    table_w = name_w + len(desc_name) // 2
    data_w = table_w + len(table) // 2
    hdr = (
        b"SRBT"
        + struct.pack(">6I", 0, 0xFFFFFFFF, len(desc_key) // 2, 0x42, len(table) // 2, 0x4D)
        + b"ARCD"
        + struct.pack(">6I", 2, 5, 0x7FFF, len(blocks), 0, 0)
        + struct.pack(">9I", len(desc_name) // 2, 0x58, len(data) // 2, 0x63, max_w, len(names), 0, 0, 0)
        + title
        + b"".join(struct.pack(">I", w) + fn for w in (key_w, table_w, name_w, data_w))
    )
    assert len(hdr) == hdr_len
    return b"DFM2" + struct.pack(">III", 1, hdr_len // 2, 8) + hdr + desc_key + desc_name + table + data


# DFM2 prefix (8 words) + header (0x6E words); constant while the dictionary path length is unchanged
FMCDT_HDR_WORDS = 0x76


def build_area_chain(base_w: int, dict_path: str, dict_hdr_words: int) -> bytes:
    """Build INDEXDAT section at word base_w: DFDA -> DFCF -> DFC1 -> DFM2 dictionary file."""

    def fnme(path: str, off_w: int) -> bytes:
        return b"FNME" + bytes([len(path)]) + path.encode("ascii") + struct.pack(">I", off_w)

    dfcf_w = base_w + 0x1E
    dfc1_w = dfcf_w + 0x30
    head = struct.pack(">III", 0, 0, 1)
    dfda = b"DFDA" + head + b"DFCF" + b"\xff" * 12 + struct.pack(">I", 0x30) + fnme("INDEXDAT.KWI", dfcf_w)
    dfcf = b"DFCF" + head + b"DFC1" + struct.pack(">I", 0x32) + fnme("INDEXDAT.KWI", dfc1_w)
    dfc1 = b"DFC1" + head + b"DFM2" + struct.pack(">I", dict_hdr_words) + fnme(dict_path, 0)
    return dfda.ljust(0x3C, b"\0") + dfcf.ljust(0x60, b"\0") + dfc1.ljust(0x64, b"\0")


def make_link_resolver(links):
    """Return f(lat, lon) -> (link_id, lat, lon) snapped onto the nearest suitable L0 link.

    The parcels around the point's own one are searched if they may hold something closer. A road gets a
    handicap if it is probably not the one a place belongs to: motorways and unnamed service roads.
    """
    spec = LEVEL_BY_ID[0]
    by_parcel: dict[tuple[int, int], list] = {}
    for lnk in links:
        xs, ys = [p[0] for p in lnk.points], [p[1] for p in lnk.points]
        x0, y0 = min(xs), min(ys)
        extra = 90.0 if lnk.rtype <= 1 else 50.0 if lnk.rtype == 7 and not lnk.name else 0.0  # units of about 0.5 m
        by_parcel.setdefault((x0 // 4096, y0 // 4096), []).append((x0, y0, max(xs), max(ys), lnk, extra))

    def resolve(lat: float, lon: float) -> tuple[int, float, float]:
        gx, gy = grid_index_for_lonlat(lon, lat, spec)
        ll_lon, ll_lat = locate_parcel(gx, gy, spec)[5:7]
        x, y = wgs84_to_parcel_local(lon, lat, ll_lon, ll_lat, spec)
        x += gx * 4096
        y += gy * 4096
        squeeze = math.cos(math.radians(lat)) * spec.dlon / spec.dlat  # units are shorter from west to east
        best = (math.inf, 0, x, y)
        in_x, in_y = x - gx * 4096, y - gy * 4096
        edge = min(min(in_x, 4096 - in_x) * squeeze, in_y, 4096 - in_y)

        def candidates():
            yield from by_parcel.get((gx, gy), ())
            if best[0] > edge:
                for dx in range(-3, 4):
                    for dy in range(-3, 4):
                        if dx or dy:
                            yield from by_parcel.get((gx + dx, gy + dy), ())

        for x0, y0, x1, y1, lnk, extra in candidates():
            if math.hypot(max(x0 - x, 0, x - x1) * squeeze, max(y0 - y, 0, y - y1)) + extra > best[0]:
                continue
            for (ax, ay), (bx, by) in zip(lnk.points, lnk.points[1:]):
                dx, dy = bx - ax, by - ay
                if not (dx or dy):
                    continue
                t = ((x - ax) * dx * squeeze**2 + (y - ay) * dy) / (dx * dx * squeeze**2 + dy * dy)
                t = min(0.95, max(0.05, t))  # stay inside the segment, never on a parcel edge
                qx, qy = ax + t * dx, ay + t * dy
                best = min(best, (math.hypot((x - qx) * squeeze, y - qy) + extra, lnk.link_id, qx, qy))
        _d, lid, qx, qy = best
        return lid, ll_lat + (qy / 4096 - gy) * spec.dlat, ll_lon + (qx / 4096 - gx) * spec.dlon

    return resolve


_NUM_RE = re.compile(r"\d+")


def _parse_housenumbers(raw: str) -> list[int]:
    """Extract numeric house numbers in 1..99999 from an OSM addr:housenumber tag."""
    out: list[int] = []
    for tok in _NUM_RE.findall(raw):
        val = int(tok)
        if 1 <= val <= 99999:
            out.append(val)
    return out


def _normalize_postcode(raw: str | None) -> bytes | None:
    """Extract 4- or 5-digit ASCII postcode for SRT1 ZIPN."""
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if 4 <= len(digits) <= 5:
        return digits.encode("ascii")
    return None


def build_srt1_record(
    primary: bool,
    arcd: int,
    lat: float,
    lon: float,
    link_id: int,
    postcode: bytes | None = None,
    lo: int | None = None,
    hi: int | None = None,
) -> bytes:
    """Build one SRT1 record (20 B bare, or 28/32/34 B with STAD + optional ZIPN).

    BFRL and NFRL (bytes 0..1) are initialized to 0 and patched across the SRT1 table.
    A range holds the odd or the even numbers from lo to hi, never both: the unit offers no others for input.
    """
    if lo is not None and hi is not None:
        fgsa = (0x80 if primary else 0) | (0x04 if lo % 2 else 0x02)
        if postcode is not None and 4 <= len(postcode) <= 5:
            tail = (
                struct.pack(">IBB", link_id, 0x05, len(postcode))
                + postcode
                + struct.pack(">II", lo, hi)
            )
        else:
            tail = struct.pack(">IBII", link_id, 0x04, lo, hi)
    else:
        fgsa = 0x80 if primary else 0x00
        tail = struct.pack(">IH", link_id, 0)

    rec = bytearray(
        struct.pack(">BBBBB", 0, 0, fgsa, 0x01, (arcd >> 24) & 0xFF)
        + struct.pack(">I", arcd)[1:]
        + _encode_s24_rlxy(lat, lon)
        + tail
    )
    if len(rec) % 2:
        rec.append(0)
    return bytes(rec)


# The unit takes up to 99 cities from a street's address ranges; a street in more cities needs a city list of its own
MAX_INLINE_CITIES = 99


def _with_town(cities: list[tuple[int, bytes, bytes, float, float]]) -> list[tuple[int, bytes, bytes, float, float]]:
    """Tell places of the same name apart in the list: "NEUDORF, <nearest town>"; a town keeps its plain name."""
    towns = [c for c in cities if c[0] <= 1]
    count = collections.Counter(c[2] for c in cities)
    out = []
    for c in cities:
        rank, kych, disp, lat, lon = c
        if count[disp] > 1 and rank > 1 and towns:
            cos = math.cos(math.radians(lat))
            town = min(towns, key=lambda t: ((t[3] - lat) ** 2 + ((t[4] - lon) * cos) ** 2, t[2]))
            if town[2] != disp:
                c = (rank, (kych + b", " + town[1])[:48], (disp + b", " + town[2])[:48], lat, lon)
        out.append(c)
    return out


def _collect_sorted_cities(dataset: OsmDataset) -> list[tuple[int, bytes, bytes, float, float, int]]:
    """Collect, deduplicate, sort, and assign FMCDT ARCDs to dataset cities."""
    city_map: dict[tuple[bytes, int, int], tuple[int, bytes, bytes, float, float]] = {}
    for pl in dataset.places:
        kych = _to_search_key(pl.name, max_len=48)
        disp = _to_latin1_upper(pl.name, max_len=48)
        if not kych:
            continue
        key = (kych, int(round(pl.lat * 200)), int(round(pl.lon * 200)))
        rank = _PLACE_RANK.get(pl.place, 9)
        prev = city_map.get(key)
        if prev is None or rank < prev[0]:
            city_map[key] = (rank, kych, disp, pl.lat, pl.lon)

    if not city_map:
        min_lon, min_lat, max_lon, max_lat = dataset.bbox or (0.0, 0.0, 0.0, 0.0)
        clat = 0.5 * (min_lat + max_lat)
        clon = 0.5 * (min_lon + max_lon)
        city_map[(b"MAP", 0, 0)] = (0, b"MAP", b"MAP", clat, clon)

    cities_sorted = sorted(_with_town(list(city_map.values())), key=lambda c: c[1:])
    cities: list[tuple[int, bytes, bytes, float, float, int]] = []
    _names, name_offs_w, _max_w = _pack_area_names([c[2] for c in cities_sorted])
    for idx, (_rank, kych, disp, lat, lon) in enumerate(cities_sorted):
        arcd = 0x1E000000 | name_offs_w[idx]
        cities.append((idx, kych, disp, lat, lon, arcd))
    return cities


def major_cities_of(dataset: OsmDataset, cities: list) -> list:
    """Cities and towns; streets and places near them are listed there in addition to the nearest suburb."""
    major = {(pl.lat, pl.lon) for pl in dataset.places if _PLACE_RANK.get(pl.place, 9) <= 1}
    return [c for c in cities if (c[3], c[4]) in major]


class NearestPoint:
    """Finds the nearest of many points, with the same result as a search through all of them."""

    def __init__(self, points: list[tuple[float, float]], cell: float = 0.02) -> None:
        self.points = points  # (lat, lon)
        self.cell = cell
        self.grid: dict[tuple[int, int], list[int]] = {}
        for i, (lat, lon) in enumerate(points):
            self.grid.setdefault((math.floor(lat / cell), math.floor(lon / cell)), []).append(i)
        rows, cols = [k[0] for k in self.grid], [k[1] for k in self.grid]
        self.box = min(rows), max(rows), min(cols), max(cols)

    def find(self, lat: float, lon: float, lon_scale: float) -> int:
        """Return the index of the point with the least dlat² + (dlon · lon_scale)²; lon_scale is at most 1."""
        row, col = math.floor(lat / self.cell), math.floor(lon / self.cell)
        r0, r1, c0, c1 = self.box
        ring = max(0, r0 - row, row - r1, c0 - col, col - c1)
        best = (math.inf, -1)
        # A point outside of ring n is at least n cells away, in the shorter direction
        while best[0] > (max(0, ring - 1) * self.cell * lon_scale) ** 2:
            for r in range(max(r0, row - ring), min(r1, row + ring) + 1):
                edge = abs(r - row) == ring
                for c in range(max(c0, col - ring), min(c1, col + ring) + 1) if edge else {col - ring, col + ring}:
                    for i in self.grid.get((r, c), ()):
                        y, x = self.points[i]
                        best = min(best, ((lat - y) ** 2 + ((lon - x) * lon_scale) ** 2, i))
            ring += 1
        return best[1]


class CityFinder:
    """Assigns places on the map to the cities of the index."""

    def __init__(self, cities: list, major_cities: list) -> None:
        self.cities, self.major = cities, major_cities
        self._all = NearestPoint([(c[3], c[4]) for c in cities])
        self._major = NearestPoint([(c[3], c[4]) for c in major_cities]) if major_cities else None

    def at(self, lat: float, lon: float, lon_scale: float | None = None) -> list:
        """The nearest city plus, within ~3.5 km, the nearest town or city."""
        scale = math.cos(math.radians(lat)) if lon_scale is None else lon_scale
        out = [self.cities[self._all.find(lat, lon, scale)]]
        if self._major is not None:
            maj = self.major[self._major.find(lat, lon, scale)]
            if maj[0] != out[0][0] and (lat - maj[3]) ** 2 + ((lon - maj[4]) * scale) ** 2 <= 0.032 * 0.032:
                out.append(maj)
        return out


def collect_streets(dataset: OsmDataset, finder: CityFinder):
    """Named streets as (all, per city index): {(key, display): (lat, lon, ARCD)}."""
    global_streets: dict[tuple[bytes, bytes], tuple[float, float, int]] = {}
    city_streets: dict[int, dict[tuple[bytes, bytes], tuple[float, float, int]]] = {c[0]: {} for c in finder.cities}
    for road in dataset.roads:
        street = _street_name_key(road.name)
        if not street or not road.coords:
            continue
        rlon, rlat = road.coords[len(road.coords) // 2][:2]
        for i, c in enumerate(finder.at(rlat, rlon)):
            if i == 0:
                global_streets.setdefault(street, (rlat, rlon, c[5]))
            city_streets[c[0]].setdefault(street, (rlat, rlon, c[5]))
    return global_streets, city_streets


def _number_ranges(link_of: dict[int, int]) -> list[tuple[int, int, int]]:
    """Turn {house number: link} into ranges (lo, hi, link) that hold the odd or the even numbers and never overlap.

    Numbers missing in between belong to the closest number, so that they can be entered.
    """
    out: list[tuple[int, int, int]] = []
    for parity in (0, 1):
        numbers = [n for n in sorted(link_of) if n % 2 == parity]
        runs = [(link, list(run)) for link, run in itertools.groupby(numbers, key=link_of.__getitem__)]
        lo = numbers[0] if numbers else 0
        for (link, run), (_link, following) in itertools.pairwise([*runs, (0, [math.inf])]):
            hi = run[-1]
            if following[0] < math.inf:
                hi += (following[0] - hi) // 4 * 2
            out.append((lo, hi, link))
            lo = hi + 2
    return sorted(out)


def build_sadsr_idx(
    dataset: OsmDataset,
    rel_path: str = "IDX\\SADSR001.IDX",
    country_code: int = 3,
    links=(),
    cities: list | None = None,
    streets: tuple[dict, dict] | None = None,
) -> tuple[bytes, int, int, int, int, list[bytes]]:
    """Build a complete synthetic IDX\\SADSRnnn.IDX from OSM places, roads, and house numbers.

    Returns (idx_bytes, n_cities, n_global_streets, n_city_street_links, n_hn_ranges, city_names).
    """
    cities = cities or _collect_sorted_cities(dataset)

    finder = CityFinder(cities, major_cities_of(dataset, cities))
    global_streets, city_streets = streets or collect_streets(dataset, finder)
    # One street ID everywhere: the intersection index finds a street by STID + ARCD
    stids = {street: i for i, street in enumerate(sorted(global_streets), 1)}

    # Index named L0 links & attach real OSM addr:housenumber ranges per link
    links_by_street: dict[tuple[bytes, bytes], list[tuple[int, float, float]]] = collections.defaultdict(list)
    line_points: dict[tuple[bytes, bytes], list[tuple[float, float, int]]] = collections.defaultdict(list)
    for lnk in links:
        if not getattr(lnk, "name", None) or not lnk.points:
            continue
        street = _street_name_key(lnk.name)
        if not street:
            continue
        # Centre of the middle segment: an end point is a junction and may lie in the next parcel
        k = (len(lnk.points) - 1) // 2
        (ax, ay), (bx, by) = lnk.points[k], lnk.points[k + 1]
        mid_lon, mid_lat = _l0_global_to_lonlat(((ax + bx) / 2, (ay + by) / 2))
        row = len(links_by_street[street])
        links_by_street[street].append((lnk.link_id, mid_lon, mid_lat))
        # Points along the whole line, 25 m apart: the link beside a house is not always the one with the closest centre.
        # None at the ends, which links share.
        line = [_l0_global_to_lonlat(p) for p in lnk.points]
        for (lon0, lat0), (lon1, lat1) in zip(line, line[1:]):
            steps = int(max(abs(lon1 - lon0), abs(lat1 - lat0)) / 0.0003) + 1
            line_points[street] += [
                (lat0 + (lat1 - lat0) * (i + 0.5) / steps, lon0 + (lon1 - lon0) * (i + 0.5) / steps, row) for i in range(steps)
            ]

    resolve_link = make_link_resolver(links)
    spellings: dict[bytes, list[tuple[bytes, bytes]]] = collections.defaultdict(list)
    for street in sorted(global_streets):
        spellings[street[0]].append(street)
    nearest_link: dict[tuple[bytes, bytes], NearestPoint] = {}
    # Per (street, link_id): (lat, lon, {house number: Counter[postcode]})
    hn_by_link: dict[tuple[tuple[bytes, bytes], int], tuple[float, float, dict[int, collections.Counter]]] = {}
    street_postcodes: dict[tuple[bytes, bytes], collections.Counter[bytes]] = collections.defaultdict(collections.Counter)
    for addr in getattr(dataset, "addresses", ()):
        street = _street_name_key(addr.street)
        nums = _parse_housenumbers(addr.housenumber)
        if not street or not nums:
            continue
        # The address may spell the street without its accents, or the other way round
        for street in [street] if street in global_streets else spellings.get(street[0], ()):
            squeeze = math.cos(math.radians(addr.lat))
            line = line_points.get(street)
            if line:
                if street not in nearest_link:
                    nearest_link[street] = NearestPoint([p[:2] for p in line])
                lat, lon, row = line[nearest_link[street].find(addr.lat, addr.lon, squeeze)]
            if line and (addr.lat - lat) ** 2 + ((addr.lon - lon) * squeeze) ** 2 <= 0.003 * 0.003:
                best_lid, best_lon, best_lat = links_by_street[street][row]
            elif links:  # closed to cars here (the name may exist elsewhere): lead to the nearest open road
                best_lid, best_lat, best_lon = resolve_link(addr.lat, addr.lon)
            else:
                continue
            if (addr.lat - best_lat) ** 2 + ((addr.lon - best_lon) * squeeze) ** 2 > 0.025 * 0.025:
                continue
            plz = _normalize_postcode(addr.postcode)
            numbers = hn_by_link.setdefault((street, best_lid), (best_lat, best_lon, {}))[2]
            for num in nums:
                numbers.setdefault(num, collections.Counter())[plz] += 1
            if plz:
                street_postcodes[street][plz] += 1

    # The links that every city offers for a number; a city that has numbers of a street also lists the street
    offers: dict[tuple[int, tuple[bytes, bytes]], dict[int, list[int]]] = collections.defaultdict(dict)
    city_postcodes: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    for (street, lid), (l_lat, l_lon, numbers) in hn_by_link.items():
        for i, c in enumerate(finder.at(l_lat, l_lon)):
            city_streets[c[0]].setdefault(street, (l_lat, l_lon, c[5]))
            for num, found in numbers.items():
                offers[(c[0], street)].setdefault(num, []).append(lid)
                if i == 0:
                    city_postcodes[c[0]].update(found)

    # A town also lists the streets of the villages around it. Where two streets of one name have the same number,
    # the one with a postcode of the town counts, then the one closer to its centre.
    centre = {c[0]: (c[3], c[4]) for c in cities}
    city_hn_ranges: dict[tuple[int, tuple[bytes, bytes]], list[tuple[int, float, float, bytes | None, int, int]]] = {}
    for (c_idx, street), by_number in offers.items():
        lat0, lon0 = centre[c_idx]
        squeeze = math.cos(math.radians(lat0))
        own = city_postcodes[c_idx]
        own_plz = {plz for plz, n in own.items() if plz and n >= MIN_POSTCODE_SHARE * own.total()}

        def rank(lid: int, num: int) -> tuple:
            l_lat, l_lon, numbers = hn_by_link[(street, lid)]
            away = (l_lat - lat0) ** 2 + ((l_lon - lon0) * squeeze) ** 2
            return own_plz.isdisjoint(numbers[num]), away, lid

        link_of = {num: min(lids, key=lambda lid: rank(lid, num)) for num, lids in by_number.items()}
        ranges = city_hn_ranges[(c_idx, street)] = []
        for lo, hi, lid in _number_ranges(link_of):
            l_lat, l_lon, numbers = hn_by_link[(street, lid)]
            plzs = collections.Counter()
            for num, found in numbers.items():
                if lo <= num <= hi and num % 2 == lo % 2:
                    plzs.update({plz: n for plz, n in found.items() if plz})
            best = (plzs or street_postcodes[street]).most_common(1)
            ranges.append((lid, l_lat, l_lon, best[0][0] if best else None, lo, hi))

    # Build SRT1 (ADDRESS RANGE) records: 20 B bare or 28/32/34 B with OSM house-number ranges
    raw_srt1_recs: list[bytes] = []
    srt1_cur_w = 0
    hn_range_count = 0

    def _emit_street_srt1(
        arcd: int,
        fallback_lat: float,
        fallback_lon: float,
        hn_list: list[tuple[int, float, float, bytes | None, int, int]],
    ) -> tuple[int, int]:
        nonlocal srt1_cur_w, hn_range_count
        first_w = srt1_cur_w
        if hn_list:
            for idx, (lid, l_lat, l_lon, plz, lo_n, hi_n) in enumerate(hn_list):
                rec = build_srt1_record(
                    primary=(idx == 0),
                    arcd=arcd,
                    lat=l_lat,
                    lon=l_lon,
                    link_id=lid,
                    postcode=plz,
                    lo=lo_n,
                    hi=hi_n,
                )
                raw_srt1_recs.append(rec)
                srt1_cur_w += len(rec) // 2
                hn_range_count += 1
            return first_w, len(hn_list)

        link_id, s_lat, s_lon = resolve_link(fallback_lat, fallback_lon)
        rec = build_srt1_record(primary=True, arcd=arcd, lat=s_lat, lon=s_lon, link_id=link_id)
        raw_srt1_recs.append(rec)
        srt1_cur_w += len(rec) // 2
        return first_w, 1

    # The records of a street stand together, one group per city with a primary record each: without a city the
    # unit asks which one is meant. A city's street list points at its own group.
    street_cities: dict[tuple[bytes, bytes], list[int]] = collections.defaultdict(list)
    for c_idx in city_streets:
        for street in city_streets[c_idx]:
            street_cities[street].append(c_idx)
    arcds = {c[0]: c[5] for c in cities}
    srt1_of: dict[tuple[int, tuple[bytes, bytes]], tuple[int, int]] = {}
    global_items: list[tuple[bytes, bytes, int, int, int]] = []
    for street, stid in stids.items():
        rpst_w, rpcn = srt1_cur_w, 0
        for c_idx in sorted(street_cities[street]):
            rlat, rlon, _a = city_streets[c_idx][street]
            part = _emit_street_srt1(arcds[c_idx], rlat, rlon, city_hn_ranges.get((c_idx, street), []))
            srt1_of[(c_idx, street)] = part
            rpcn += part[1]
        global_items.append((*street, stid, rpst_w, rpcn))

    # Fallback dummy street if dataset has no named roads
    if not global_items:
        rpst_w, rpcn = _emit_street_srt1(cities[0][5], cities[0][3], cities[0][4], [])
        global_items.append((b"STRASSE", b"STRASSE", 1, rpst_w, rpcn))

    # Per-city street records for SRHA_extra (STREET ADDRESS / CITY)
    city_street_blocks: list[bytes] = []
    city_trie_blocks: list[bytes] = []
    city_trie_offs_w: list[int] = []
    cur_extra_recs_w = 0
    cur_extra_trie_w = 0
    extra_max_w = 0
    total_city_street_recs = 0

    for c_idx, _ck, _cd, clat, clon, arcd in cities:
        st_dict = city_streets[c_idx]
        if not st_dict:
            rpst_w, rpcn = _emit_street_srt1(arcd, clat, clon, [])
            c_items = [(b"ZENTRUM", b"ZENTRUM", len(stids) + 1, rpst_w, rpcn)]
        else:
            c_items = [(*street, stids[street], *srt1_of[(c_idx, street)]) for street in sorted(st_dict)]

        rec_bytes, street_keys, c_max_w = _pack_street_records(c_items)
        extra_max_w = max(extra_max_w, c_max_w)
        trie_items = [(key, cur_extra_recs_w + off, stid) for key, off, stid in street_keys]
        trie_bytes, _, _ = _build_flat_or_1level_trie(
            trie_items,
            base_word_off=cur_extra_recs_w,
            threshold=40,
            trie_base_w=cur_extra_trie_w,
        )

        city_trie_offs_w.append(cur_extra_trie_w)
        city_trie_blocks.append(trie_bytes)
        city_street_blocks.append(rec_bytes)
        cur_extra_trie_w += len(trie_bytes) // 2
        cur_extra_recs_w += len(rec_bytes) // 2
        total_city_street_recs += len(street_keys)

    # Patch BFRL/NFRL across variable-length SRT1 records
    srt1_buf = bytearray()
    srt1_max_w = 0
    n_srt1 = len(raw_srt1_recs)
    for idx, rec in enumerate(raw_srt1_recs):
        w = len(rec) // 2
        if w > srt1_max_w:
            srt1_max_w = w
        bfrl = (len(raw_srt1_recs[idx - 1]) // 2) if idx > 0 else 0
        nfrl = w if idx < n_srt1 - 1 else 0
        patched = bytearray(rec)
        patched[0] = bfrl
        patched[1] = nfrl
        srt1_buf.extend(patched)
    srt1_count = n_srt1

    # City lists of the streets that exist in too many cities
    list_groups: list[list[tuple[bytes, object, bytes]]] = []
    list_stids: list[int] = []
    by_idx = {c[0]: c for c in cities}
    for street, stid in stids.items():
        if len(street_cities[street]) <= MAX_INLINE_CITIES:
            continue
        list_stids.append(stid)
        group = []
        for c_idx in street_cities[street]:
            _i, c_key, c_disp, clat, clon, arcd = by_idx[c_idx]
            target = struct.pack(">IBII", stid, 0x51, *srt1_of[(c_idx, street)])
            for key, fgfz, _name in name_variants(c_key, c_disp):
                body = bytes([fgfz]) + _encode_s24_rlxy(clat, clon) + struct.pack(">I", arcd)
                body += bytes([len(key)]) + key + bytes([len(c_disp)]) + c_disp + target
                group.append((key, c_idx, body))
        list_groups.append(group)
    city_lists: dict[int, tuple[int, int]] = {}
    if list_groups:
        list_section, list_roots = name_section(b"SRAL", "STREET ADDRESS", list_groups, _city_list_desc())
        city_lists = {
            stid: (root[0], len({entry for _k, entry, _b in group}))
            for stid, root, group in zip(list_stids, list_roots, list_groups)
        }

    # Pack SRMX (global streets)
    srmx_recs, srmx_keys, srmx_max_w = _pack_street_records(global_items, city_lists)
    srmx_trie, srmx_root_w, srmx_root_seln = _build_flat_or_1level_trie(
        srmx_keys,
        base_word_off=0,
        threshold=40,
    )

    # Pack SRHA (cities)
    srha_rows = sorted(
        (key, c[0], body) for c in cities for key, body in city_records(c, b"\x41", [city_trie_offs_w[c[0]]])
    )
    srha_recs, srha_offs_w, srha_max_w = pack_linked_records([body for _k, _c, body in srha_rows])
    srha_trie, srha_root_w, srha_root_seln = _build_flat_or_1level_trie(
        [(key, off, c_idx) for (key, c_idx, _b), off in zip(srha_rows, srha_offs_w)],
        base_word_off=0,
        threshold=40,
    )

    # Schemas (exact byte lengths matching SADSR030.IDX)
    trie_desc = _trie_schema_desc()
    srmx_desc = _fix_vrbl_cmch(_srmx_data_desc())
    srha_desc = _srha_data_desc()
    srt1_desc = _srt1_data_desc()

    # Measure exact header sizes (independent of offset values)
    fn = _path_block(rel_path)
    srmx_hdr_len = len(
        _build_srmx_header(
            b"SRMX",
            "STREET ADDRESS",
            rel_path,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            (0x3F, 0x4A, 0x55, 0x60, 0x5D, 0x6B),
        )
    )
    srha_hdr_len = len(
        _build_srmx_header(
            b"SRHA",
            "CITY",
            rel_path,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            (0x3A, 0x45, 0x50, 0x5B, 0x82, 0x66),
        )
    )
    # DFSR(cnt=2) stores fixed-stride elements; align each element to 4 bytes so 2*stride + 16 is 8-byte aligned
    top_stride = max(srmx_hdr_len, srha_hdr_len)
    top_stride += (-top_stride) % 4
    top_total = 16 + 2 * top_stride

    # 2. SRMX section
    srmx_trie_desc_off = top_total
    srmx_data_desc_off = srmx_trie_desc_off + len(trie_desc)
    srmx_trie_off = srmx_data_desc_off + len(srmx_desc)
    srmx_recs_off = srmx_trie_off + len(srmx_trie)

    # 3. SRHA section
    srha_trie_desc_off = srmx_recs_off + len(srmx_recs)
    srha_data_desc_off = srha_trie_desc_off + len(trie_desc)
    srha_trie_off = srha_data_desc_off + len(srha_desc)
    srha_recs_off = srha_trie_off + len(srha_trie)

    # 4. SRHA_extra section (STREET ADDRESS / CITY)
    extra_dfsr_off = srha_recs_off + len(srha_recs)
    extra_hdr_len = len(
        _build_srmx_header(
            b"SRMX",
            "STREET ADDRESS / CITY",
            rel_path,
            0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0,
            (0x43, 0x4E, 0x59, 0x64, 0x5D, 0x6F),
        )
    )
    extra_top_end = 16 + extra_hdr_len
    extra_top_pad = 0
    extra_trie_desc_off = extra_dfsr_off + extra_top_end + extra_top_pad
    extra_data_desc_off = extra_trie_desc_off + len(trie_desc)
    extra_trie_off = extra_data_desc_off + len(srmx_desc)
    extra_recs_off = extra_trie_off + cur_extra_trie_w * 2

    # 5. SRT1 section (ADDRESS RANGE)
    srt1_dfsr_off = extra_recs_off + cur_extra_recs_w * 2
    srt1_sr_template = (
        b"SRT1"
        + struct.pack(">IIIIII", 0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0, 0xFFFFFFFF)
        + b"KBST"
        + struct.pack(">IIII", 0, 0, 0, 0)
        + struct.pack(">I", 0xFFFFFFFF)
        + b"KBST"
        + struct.pack(">IIIIIIII", len(srt1_desc) // 2, 0x3F, len(srt1_buf) // 2, 0x4A, srt1_max_w, srt1_count, 0, 0)
        + struct.pack(">I", 0xFFFFFFFF)
        + _title_block("ADDRESS RANGE")
    )
    srt1_sr_len = len(srt1_sr_template) + 2 * (4 + len(fn))
    srt1_desc_off = srt1_dfsr_off + 16 + srt1_sr_len
    srt1_recs_off = srt1_desc_off + len(srt1_desc)

    lists_w = (srt1_recs_off + len(srt1_buf)) // 2
    srmx_recs, _keys, _max_w = _pack_street_records(global_items, city_lists, lists_w)  # same length, now with the offset

    # Build top DFSR + SRMX + SRHA
    srmx_hdr = _build_srmx_header(
        b"SRMX",
        "STREET ADDRESS",
        rel_path,
        srmx_trie_desc_off // 2,
        srmx_trie_off // 2,
        srmx_data_desc_off // 2,
        srmx_recs_off // 2,
        srt1_dfsr_off // 2,
        len(srmx_trie) // 2,
        srmx_root_w,
        len(srmx_desc) // 2,
        len(srmx_recs) // 2,
        srmx_max_w,
        len(srmx_keys),
        (0x3F, 0x4A, 0x55, 0x60, 0x5D, 0x6B),
        root_seln=srmx_root_seln,
    ).ljust(top_stride, b"\x00")
    srha_hdr = _build_srmx_header(
        b"SRHA",
        "CITY",
        rel_path,
        srha_trie_desc_off // 2,
        srha_trie_off // 2,
        srha_data_desc_off // 2,
        srha_recs_off // 2,
        extra_dfsr_off // 2,
        len(srha_trie) // 2,
        srha_root_w,
        len(srha_desc) // 2,
        len(srha_recs) // 2,
        srha_max_w,
        len(srha_rows),
        (0x3A, 0x45, 0x50, 0x5B, 0x82, 0x66),
        root_seln=srha_root_seln,
    ).ljust(top_stride, b"\x00")

    out = bytearray(b"DFSR" + struct.pack(">III", 2, top_stride // 2, 8))
    out.extend(srmx_hdr)
    out.extend(srha_hdr)
    assert len(out) == srmx_trie_desc_off

    out.extend(trie_desc)
    out.extend(srmx_desc)
    out.extend(srmx_trie)
    out.extend(srmx_recs)
    assert len(out) == srha_trie_desc_off

    out.extend(trie_desc)
    out.extend(srha_desc)
    out.extend(srha_trie)
    out.extend(srha_recs)
    assert len(out) == extra_dfsr_off

    extra_hdr = _build_srmx_header(
        b"SRMX",
        "STREET ADDRESS / CITY",
        rel_path,
        extra_trie_desc_off // 2,
        extra_trie_off // 2,
        extra_data_desc_off // 2,
        extra_recs_off // 2,
        srt1_dfsr_off // 2,
        cur_extra_trie_w,
        7,
        len(srmx_desc) // 2,
        cur_extra_recs_w,
        extra_max_w,
        total_city_street_recs,
        (0x43, 0x4E, 0x59, 0x64, 0x5D, 0x6F),
    )
    out.extend(b"DFSR" + struct.pack(">III", 1, len(extra_hdr) // 2, 8))
    out.extend(extra_hdr)
    out.extend(bytes(extra_top_pad))
    assert len(out) == extra_trie_desc_off

    out.extend(trie_desc)
    out.extend(srmx_desc)
    for tb in city_trie_blocks:
        out.extend(tb)
    assert len(out) == extra_recs_off
    for sb in city_street_blocks:
        out.extend(sb)
    assert len(out) == srt1_dfsr_off

    fn = _path_block(rel_path)
    srt1_sr = bytearray(
        b"SRT1"
        + struct.pack(">IIIIII", 0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0, 0xFFFFFFFF)
        + b"KBST"
        + struct.pack(">IIII", 0, 0, 0, 0)
        + struct.pack(">I", 0xFFFFFFFF)
        + b"KBST"
        + struct.pack(">IIIIIIII", len(srt1_desc) // 2, 0x3F, len(srt1_buf) // 2, 0x4A, srt1_max_w, srt1_count, 0, 0)
        + struct.pack(">I", 0xFFFFFFFF)
        + _title_block("ADDRESS RANGE")
        + struct.pack(">I", srt1_desc_off // 2)
        + fn
        + struct.pack(">I", srt1_recs_off // 2)
        + fn
    )
    out.extend(b"DFSR" + struct.pack(">III", 1, len(srt1_sr) // 2, 8))
    out.extend(srt1_sr)
    assert len(out) == srt1_desc_off
    out.extend(srt1_desc)
    assert len(out) == srt1_recs_off
    out.extend(srt1_buf)
    if list_groups:
        out.extend(build_dfsr([list_section], lists_w, rel_path, [(srt1_dfsr_off // 2, (16 + srt1_sr_len) // 2)]))

    return bytes(out), len(cities), len(global_items), total_city_street_recs, hn_range_count, [c[2] for c in cities]


@dataclass(slots=True)
class IndexSection:
    """One search section of a DFSR file: header words around its description/key/record blobs."""

    tag: bytes
    title: str
    kind: bytes  # KBA2 (name trie), KBGN (category tree) or SRBT's untagged block
    key_desc: bytes
    key: bytes
    root: tuple[int, ...]  # words after the first kind tag
    rec_desc: bytes = b""
    recs: bytes = b""
    max_rec_w: int = 0
    total: int = 0
    poig: int = 0  # 1-based position of the PINR entry in INDEXDAT.KWI whose file the records point into

    def blobs(self) -> list[bytes]:
        return [self.key_desc, self.rec_desc, self.key, self.recs] if self.recs else [self.key_desc, self.key]


def _u32s(*vals: int) -> bytes:
    return struct.pack(f">{len(vals)}I", *vals)


def build_dfsr(sections: list[IndexSection], base_w: int, own: str, ext: list[tuple[int, int] | None]) -> bytes:
    """Serialize a DFSR block that starts at file word ``base_w``.

    ``ext[i]`` names the DFSR block section i points into: (file word offset, its header length in words).
    """
    fn = _path_block(own)
    step = 2 + len(fn) // 2

    def header(sec: IndexSection, blob_w: list[int], link: tuple[int, int] | None) -> bytes:
        tagged = sec.kind != b"SRBT"
        ti = _title_block(sec.title)
        ptrs = blob_w + ([link[0]] if link else [])
        first = 2 * (7 + 1 + len(sec.root) + (1 if tagged else 0) + 9) + len(ti) // 2
        p = [first + i * step for i in range(len(ptrs))]
        out = sec.tag + _u32s(0, 0xFFFFFFFF, len(sec.key_desc) // 2, p[0], len(sec.key) // 2, p[1])
        out += (sec.kind if tagged else bytes(4)) + _u32s(*sec.root) + (sec.kind if tagged else b"")
        if sec.recs:
            out += _u32s(len(sec.rec_desc) // 2, p[2], len(sec.recs) // 2, p[3], sec.max_rec_w, sec.total, sec.poig)
        else:
            out += _u32s(0, 0xFFFFFFFF, 0, 0xFFFFFFFF, 0, 0, 0)
        out += _u32s(link[1], p[-1]) if link else _u32s(0, 0xFFFFFFFF)
        out += ti
        assert len(out) == 2 * p[0]
        return out + b"".join(_u32s(w) + fn for w in ptrs)

    sizes = [[0] * (4 if s.recs else 2) for s in sections]
    stride_w = max(len(header(s, z, x)) for s, z, x in zip(sections, sizes, ext)) // 2
    at = base_w + 8 + stride_w * len(sections)
    heads, data = b"", b""
    for sec, link in zip(sections, ext):
        words = []
        for blob in sec.blobs():
            assert len(blob) % 2 == 0
            words.append(at)
            at += len(blob) // 2
            data += blob
        if sec.recs:
            words = [words[0], words[2], words[1], words[3]]
        heads += header(sec, words, link).ljust(stride_w * 2, b"\x00")
    return b"DFSR" + _u32s(len(sections), stride_w, 8) + heads + data


def dfsr_header_words(sections: list[IndexSection], own: str, ext: list[tuple[int, int] | None]) -> int:
    """Length of a DFSR block's header part, the value parent sections store next to its offset."""
    return (len(build_dfsr(sections, 0, own, ext)) - sum(len(b) for s in sections for b in s.blobs())) // 2


def pack_linked_records(bodies: list[bytes]) -> tuple[bytes, list[int], int]:
    """Prefix each body with u8 previous/own length in words (0 at the ends); returns (bytes, word offsets, longest)."""
    lengths = [(len(b) + 3) // 2 for b in bodies]
    if lengths and max(lengths) > 0xFF:
        raise ValueError("index record exceeds 255 words")
    out = bytearray()
    offs: list[int] = []
    for i, body in enumerate(bodies):
        offs.append(len(out) // 2)
        out += bytes([lengths[i - 1] if i else 0, lengths[i] if i < len(bodies) - 1 else 0]) + body
        out += b"\x00" * (len(out) % 2)
    return bytes(out), offs, max(lengths, default=0)


def city_records(city, kinds: bytes, offsets: list[int]) -> list[tuple[bytes, bytes]]:
    """SRHA entries of one city as (search key, record body); ``kinds``/``offsets`` are its pointers, if any."""
    _idx, kych, disp, lat, lon, arcd = city
    out = []
    for key, fgfz, name in name_variants(kych, disp):
        body = b"ARCD" + struct.pack(">IB", arcd, fgfz) + bytes([len(key)]) + key
        body += bytes([0x20 | (0x10 if name else 0) | (0x07 if kinds else 0), 0])
        out.append((key, body + kinds + _u32s(*offsets) + name + _encode_s24_rlxy(lat, lon)))
    return out


def pack_name_groups(groups: list[list[tuple[bytes, object, bytes]]]) -> tuple[bytes, bytes, list[tuple[int, int, int]], int]:
    """Pack groups of (search key, entry, record body) into one trie and one record blob.

    Returns (trie, records, per-group (trie word offset, root words, SELN), longest record).
    """
    tries, recs = bytearray(), bytearray()
    roots: list[tuple[int, int, int]] = []
    longest = 0
    for grp in groups:
        grp = sorted(grp)
        data, offs, max_w = pack_linked_records([body for _k, _e, body in grp])
        base, trie_w = len(recs) // 2, len(tries) // 2
        trie, root_w, seln = _build_flat_or_1level_trie(
            [(k, base + o, e) for (k, e, _b), o in zip(grp, offs)], base_word_off=base, trie_base_w=trie_w
        )
        roots.append((trie_w, root_w, seln))
        tries += trie
        recs += data
        longest = max(longest, max_w)
    return bytes(tries), bytes(recs), roots, longest


def name_section(tag: bytes, title: str, groups: list[list[tuple[bytes, object, bytes]]], rec_desc: bytes, poig: int = 0):
    """KBA2 section over name groups; returns (section, per-group (trie word offset, root words, SELN))."""
    trie, recs, roots, longest = pack_name_groups(groups)
    root = (7, 4, roots[0][1], roots[0][2], 0)
    total = sum(len(g) for g in groups)
    return IndexSection(tag, title, b"KBA2", _trie_schema_desc(), trie, root, rec_desc, recs, longest, total, poig), roots


def _street_key_table(first_rec_w: dict[int, int]) -> tuple[bytes, int, int]:
    """SRBT key table STID -> first record; one page, or a root page plus leaves of 0x1999 keys."""

    def page(entries: list[tuple[int, int, int]]) -> bytes:
        return struct.pack(">I", len(entries)) + b"".join(struct.pack(">IBIB", k, kind, w, 0) for k, kind, w in entries)

    keys = [(stid, 0x20, w) for stid, w in sorted(first_rec_w.items())]
    if len(keys) <= 0x1999:
        return page(keys), 2 + 5 * len(keys), len(keys)
    blocks = [keys[i : i + 0x1999] for i in range(0, len(keys), 0x1999)]
    root, leaves = [], b""
    for blk in blocks:
        root.append((blk[-1][0], 0x10, 2 + 5 * len(blocks) + len(leaves) // 2))
        leaves += page(blk)
    return page(root) + leaves, 0x7FFF, len(blocks)


def _merge_close_points(pts: set[tuple[float, float]], radius_m: float = 40.0) -> list[tuple[float, float]]:
    """Collapse the 2-4 nodes where dual carriageways cross into one intersection."""
    kept: list[tuple[float, float]] = []
    for lat, lon in sorted(pts):
        cos = math.cos(math.radians(lat))
        if all(math.hypot(lat - a, (lon - o) * cos) * 111_320.0 > radius_m for a, o in kept):
            kept.append((lat, lon))
    return kept


@functools.lru_cache(maxsize=1 << 16)  # every house number asks for its street again
def _street_name_key(name: str | None) -> tuple[bytes, bytes] | None:
    if not name:
        return None
    kych = _to_search_key(name, max_len=48)
    return (kych, _to_latin1_upper(name, max_len=48)) if kych else None


def find_intersections(links) -> dict[tuple[tuple[bytes, bytes], tuple[bytes, bytes]], set[tuple[float, float]]]:
    """(street, cross street) -> {(lat, lon)} for all junctions where differently named links end."""
    at_node: dict[tuple[int, int], set[tuple[bytes, bytes]]] = collections.defaultdict(set)
    for lnk in links:
        street = _street_name_key(lnk.name)
        if street and len(lnk.points) >= 2:
            at_node[lnk.points[0]].add(street)
            at_node[lnk.points[-1]].add(street)
    pairs: dict[tuple[tuple[bytes, bytes], tuple[bytes, bytes]], set[tuple[float, float]]] = collections.defaultdict(set)
    for node, streets in at_node.items():
        if len(streets) < 2:
            continue
        lon, lat = _l0_global_to_lonlat(node)
        for a in streets:
            for b in streets:
                if a[0] != b[0]:
                    pairs[(a, b)].add((lat, lon))
    return pairs


def build_intersection_files(
    links, finder: CityFinder, city_streets, stids, itssr_path: str, itsdt_path: str
) -> tuple[bytes, bytes, int] | None:
    """Build IDX/ITSSRnnn.IDX (street -> cross streets) and IDX/ITSDTnnn.IDX (points).

    ITSDT is the first PINR entry of INDEXDAT.KWI (POIG 1).
    Returns (itssr, itsdt, number of street records), or None when no two named streets meet.
    """
    # (STID, ARCD) -> cross street -> points; an intersection belongs to the same cities as a street there
    table: dict[tuple[int, int], dict[tuple[bytes, bytes], set[tuple[float, float]]]] = {}
    near: dict[tuple[float, float], list] = {}
    for (street, cross), pts in find_intersections(links).items():
        for lat, lon in pts:
            if (lat, lon) not in near:
                near[(lat, lon)] = finder.at(lat, lon)
            for c in near[(lat, lon)]:
                if street in city_streets[c[0]] and street in stids:
                    table.setdefault((stids[street], c[5]), {}).setdefault(cross, set()).add((lat, lon))
    if not table:
        return None

    points: dict[tuple[float, float], int] = {}  # point -> row in ITSDT
    order = sorted(table)
    groups: list[list[tuple[bytes, object, bytes]]] = []
    for key in order:
        grp = []
        for (kych, disp), pts in sorted(table[key].items()):
            # One record per point: the firmware ignores a selection whose POIC is not 1
            for pt in _merge_close_points(pts):
                row = points.setdefault(pt, len(points))
                for name_key, fgfz, name in name_variants(kych, disp):
                    body = bytes([0x3B if name else 0x33, fgfz, len(name_key)]) + name_key + name
                    grp.append((name_key, (disp, row), body + struct.pack(">IH", 5 * row, 1)))
        groups.append(grp)

    ulub = [("BFRL", "FDRLUB", 1), ("NFRL", "FDRLUB", 1)]
    name_desc = _fix_vrbl_cmch(
        _dcsf_fields(
            b"DCTF",
            ulub
            + [
                ("STFG", "NORMUB", 1),
                ("FGFZ", "NORMUB", 1),
                ("KYCH", "VRBLCHUB", None),
                ("LGNO", "NORMUB", 1),
                ("NAME", "VRBLCHUB", None),
                ("POIO", "OFSTLG", 1),
                ("POIC", "NORMUW", 1),
            ],
        )
    )
    names, roots = name_section(b"SRAL", "CROSS STREET", groups, name_desc, poig=1)

    recs = bytearray()
    first_rec_w: dict[int, int] = {}
    for i, ((stid, arcd), (trie_w, _root_w, _seln)) in enumerate(zip(order, roots)):
        first_rec_w.setdefault(stid, len(recs) // 2)
        recs += struct.pack(">BIIBI", (7 if i else 0) << 4 | (7 if i < len(order) - 1 else 0), stid, trie_w, 1, arcd)
    key, root_len_w, root_cnt = _street_key_table(first_rec_w)
    streets = IndexSection(
        b"SRBT",
        "INTERSECTION",
        b"SRBT",
        _dcsf_fields(b"DCTF", [("SELN", "NORMUL", 1)], header_count=6)
        + _dcsf_fields(
            b"DCSF", [("STID", "NORMUL", 1), ("NXKD", "NORMUH", 1), ("NXFN", "NORMUH", 1), ("NXST", "OFSTLG", 1)]
        ),
        key,
        (2, 5, root_len_w, root_cnt, 0, 0),
        _dcsf_fields(
            b"DCTF",
            [
                ("BFRL", "FDRLUH", 1),
                ("NFRL", "FDRLUH", 1),
                ("STID", "NORMUL", 1),
                ("NCST", "OFSTLG", 1),
                ("STFG", "NORMUB", 1),
                ("ARCD", "NORMUL", 1),
            ],
        ),
        bytes(recs),
        7,
        len(order),
    )
    ext_hdr_w = dfsr_header_words([names], itssr_path, [None])
    head_len_w = len(build_dfsr([streets], 0, itssr_path, [(0, ext_hdr_w)])) // 2
    itssr = build_dfsr([streets], 0, itssr_path, [(head_len_w, ext_hdr_w)]) + build_dfsr(
        [names], head_len_w, itssr_path, [None]
    )

    rows = b"".join(
        bytes([5 if i else 0, 5 if i < len(points) - 1 else 0]) + _encode_s24_rlxy(lat, lon) + b"\x00\x00"
        for i, (lat, lon) in enumerate(points)
    )
    text = [(f, "VRBLCHUB", None) for f in ("ZIPN", "SPFX", "SSFX", "STYP", "SPF2", "SSF2", "STY2")]
    pt_desc = _fix_vrbl_cmch(
        _dcsf_fields(b"DCTF", ulub + [("RLXY", "NORMP6", 1), ("STFG", "NORMUB", 1), ("ARCD", "NORMUL", 1)] + text)
    )
    fn = _path_block(itsdt_path)
    hdr = b"DPOI" + _u32s(0, 0xFFFFFFFF, len(pt_desc) // 2, 0x12, len(rows) // 2, 0x1D, 5, len(points))
    hdr += _u32s(0x30) + fn + _u32s(0x30 + len(pt_desc) // 2) + fn
    assert len(hdr) // 2 == 0x28
    return itssr, b"PINR" + _u32s(1, 0x28, 8) + hdr + pt_desc + rows, len(order)


def _country_part(dataset: OsmDataset, links, iso: str) -> tuple[OsmDataset, list]:
    """Return the places, roads, addresses and links that lie in one country."""

    def here(lon: float, lat: float) -> bool:
        return country_at(lon, lat) == iso

    part = replace(
        dataset,
        places=[p for p in dataset.places if here(p.lon, p.lat)],
        roads=[r for r in dataset.roads if here(*r.coords[0])],
        addresses=[a for a in dataset.addresses if here(a.lon, a.lat)],
    )
    return part, [lnk for lnk in links if here(*_l0_global_to_lonlat(lnk.points[0]))]


def build_address_index_files(
    dataset: OsmDataset,
    countries: tuple[str, ...],
    links=(),
) -> tuple[dict[str, bytes], AddressIndexStats]:
    """Build ZNSADSRC.IDX, ZNPOISRC.IDX, ZNITSSRC.IDX, FMCDT001.IDX, and SADSR/ITSSR/ITSDTnnn.IDX per country."""
    stats = AddressIndexStats(zones=len(countries), sadsr_bytes={}, szcd=COUNTRIES[countries[0]].zone)
    files: dict[str, bytes] = {}
    # All countries share FMCDT001.IDX, and an ARCD is an offset in it: number the cities of the whole map once.
    all_cities = _collect_sorted_cities(dataset)
    sadsr_zones: list[tuple[int, str]] = []
    itssr_zones: list[tuple[int, str]] = []
    for iso in countries:
        zone, code = COUNTRIES[iso].zone, COUNTRIES[iso].code
        part, part_links = _country_part(dataset, links, iso) if len(countries) > 1 else (dataset, links)
        cities = [c for c in all_cities if len(countries) == 1 or country_at(c[4], c[3]) == iso]
        cities = [(i, *c[1:]) for i, c in enumerate(cities)]
        finder = CityFinder(cities, major_cities_of(part, cities))
        streets = collect_streets(part, finder)
        sadsr_path = f"IDX\\SADSR{zone:03d}.IDX"
        sadsr_bytes, n_cities, n_streets, n_links, n_hn_ranges, _names = build_sadsr_idx(
            part, rel_path=sadsr_path, country_code=code, links=part_links, cities=cities, streets=streets
        )
        files[f"IDX/SADSR{zone:03d}.IDX"] = sadsr_bytes
        sadsr_zones.append((zone, sadsr_path))
        stats.cities += n_cities
        stats.streets += n_streets
        stats.city_street_links += n_links
        stats.housenumber_ranges += n_hn_ranges
        stats.sadsr_bytes[f"IDX/SADSR{zone:03d}.IDX"] = len(sadsr_bytes)

        stats.city_coords_arcd += tuple((c[3], c[4], c[5]) for c in cities)
        itssr_path = f"IDX\\ITSSR{zone:03d}.IDX"
        its = build_intersection_files(
            part_links,
            finder,
            streets[1],
            {street: i for i, street in enumerate(sorted(streets[0]), 1)},
            itssr_path,
            f"IDX\\ITSDT{zone:03d}.IDX",
        )
        if its is not None:
            itssr_zones.append((zone, itssr_path))
            files[f"IDX/ITSSR{zone:03d}.IDX"], files[f"IDX/ITSDT{zone:03d}.IDX"] = its[:2]
            stats.intersection_streets += its[2]

    files["IDX/ZNSADSRC.IDX"] = build_znsadsrc_idx(sorted(sadsr_zones))
    files["IDX/ZNPOISRC.IDX"] = build_znsadsrc_idx(sorted(sadsr_zones), own_path="IDX\\ZNPOISRC.IDX")
    files["IDX/FMCDT001.IDX"] = build_fmcdt_idx([c[2] for c in all_cities])
    if itssr_zones:
        files["IDX/ZNITSSRC.IDX"] = build_znsadsrc_idx(sorted(itssr_zones), own_path="IDX\\ZNITSSRC.IDX")
    return files, stats


def build_indexdat_kwi(
    bbox: tuple[float, float, float, float],
    include_sec2: bool = False,
    include_fsad: bool = False,
) -> bytes:
    """Build synthetic /INDEXDAT.KWI with DCTR magic, FSLZ (id 25), and optional FSAD (id 29).

    bbox is (min_lon, min_lat, max_lon, max_lat) in WGS84 degrees.
    """
    min_lon, min_lat, max_lon, max_lat = bbox
    ti = _title_block("POI SEARCH")
    first = (0x5C + len(ti)) // 2
    coords = b"".join(_encode_s24_geonum(v) for v in (min_lat, min_lon, max_lat, max_lon))

    entries: list[tuple[bytes, str]] = [(b"FSLZ", "IDX\\ZONESEL.IDX")]
    if include_fsad:
        entries.append((b"FSAD", "IDX\\ZNSADSRC.IDX"))
        entries.append((b"FPOI", "IDX\\ZNPOISRC.IDX"))

    recs = bytearray()
    for tag, rel_path in entries:
        fn = _path_block(rel_path)
        rec = (
            b"DSRC"
            + tag
            + b"FNME"
            + struct.pack(">II", 0, 0xFFFFFFFF)
            + b"NORM"
            + coords
            + struct.pack(">II", 0x5C, 0x27)
            + _title_block("POI_SEARCH")
            + struct.pack(">I", 0)
            + fn
        ).ljust(100, b"\x00")
        recs.extend(rec)

    end = first + 50 * len(entries)
    hdr = bytearray(b"DCTR OSM2RNSE".ljust(0x38, b"\x00") + b"\xff" * 4)
    hdr.extend(
        struct.pack(
            ">IIIIIIII",
            0x1E,
            end if include_sec2 or include_fsad else 0xFFFFFFFF,
            len(entries),
            50,
            first,
            0,
            50,
            end,
        )
    )

    out = bytearray(bytes(hdr) + ti + bytes(recs))
    if include_fsad:
        out.extend(build_area_chain(end, "IDX\\FMCDT001.IDX", FMCDT_HDR_WORDS))
    elif include_sec2:
        out.extend(b"DFDA" + bytes(96))
    pad = (-len(out)) % SECTOR_SIZE
    if pad:
        out.extend(bytes(pad))
    return bytes(out)
