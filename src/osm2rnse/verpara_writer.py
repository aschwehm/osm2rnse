"""Clean-room KIWI VERPARA.KWI (road shields & POI icons) and PCT2MNG.KWI writers."""

from __future__ import annotations

import struct

MID_BYTES = bytes.fromhex("170af00004bc780000000722")
SECTOR_SIZE = 2048

# Palette indices used by all generated sprites
BLACK, WHITE, YELLOW, BLUE, RED, GREEN = range(6)
PALETTE_COLORS = [0x000000, 0xFFFFFF, 0xFFD800, 0x0A50C8, 0xD81E1E, 0x0A8C3C]
OPAQUE = 31  # Shadow & mask layers use indices 0 (transparent white) .. 31 (opaque black)

# Clean-room 13x13 1-bit glyphs for the 8 supported POI categories
GLYPHS: dict[str, tuple[str, ...]] = {
    "food": (
        ".............",
        "..#.#.#..##..",
        "..#.#.#..##..",
        "..#.#.#..##..",
        "..#####..##..",
        "...###...##..",
        "....#....##..",
        "....#....#...",
        "....#....#...",
        "....#....#...",
        "....#....#...",
        "....#....#...",
        ".............",
    ),
    "bed": (
        ".............",
        ".............",
        ".#...........",
        ".#...........",
        ".#.##........",
        ".#.##.######.",
        ".#.##.######.",
        ".###########.",
        ".###########.",
        ".#.........#.",
        ".#.........#.",
        ".............",
        ".............",
    ),
    "park": (
        ".............",
        "...######....",
        "...##...##...",
        "...##...##...",
        "...##...##...",
        "...##...##...",
        "...######....",
        "...##........",
        "...##........",
        "...##........",
        "...##........",
        "...##........",
        ".............",
    ),
    "fuel": (
        ".............",
        "..######.....",
        "..#....#.#...",
        "..#....#..#..",
        "..#....#..#..",
        "..######..#..",
        "..######.##..",
        "..########...",
        "..######.#...",
        "..######.....",
        "..######.....",
        ".########....",
        ".............",
    ),
    "rail": (
        ".............",
        "...#######...",
        "..#.......#..",
        "..#.......#..",
        "..#.......#..",
        "..#########..",
        "..#########..",
        "..##.###.##..",
        "..#########..",
        "...#######...",
        "...#.....#...",
        "..#.......#..",
        ".............",
    ),
    "cross": (
        ".............",
        ".....###.....",
        ".....###.....",
        ".....###.....",
        ".....###.....",
        ".###########.",
        ".###########.",
        ".###########.",
        ".....###.....",
        ".....###.....",
        ".....###.....",
        ".....###.....",
        ".............",
    ),
    "cart": (
        ".............",
        ".##..........",
        "...#.........",
        "...#########.",
        "...#.......#.",
        "...#.#.#.#.#.",
        "...#.#.#.#.#.",
        "....#######..",
        "....#........",
        "....########.",
        ".....##..##..",
        ".....##..##..",
        ".............",
    ),
}

# Category start code -> (glyph_key, fill_color, ink_color)
DEFAULT_POI_ICONS: dict[int, tuple[str, int, int]] = {
    0x1080: ("food", WHITE, BLACK),
    0x2080: ("bed", WHITE, BLUE),
    0x3100: ("park", BLUE, WHITE),
    0x3200: ("fuel", WHITE, BLACK),
    0x4200: ("rail", WHITE, BLUE),
    0x7200: ("cross", WHITE, RED),
    0x7480: ("cart", WHITE, GREEN),
    0x7500: ("cross", WHITE, GREEN),
}


def shield_code(ref: str | None) -> int | None:
    """Return RNS-E VERPARA road-shield sprite code for German A/B roads, or None.

    2112..2115 = yellow B-road shields (2..5 chars, e.g. B6 -> 2112, B41 -> 2113, B420 -> 2114).
    2132..2134 = blue A-road shields (2..4 chars, e.g. A7 -> 2132, A61 -> 2133, A620 -> 2134).
    """
    if not ref:
        return None
    primary = ref.split(";")[0].split("/")[0].strip().replace(" ", "").upper()
    if len(primary) < 2:
        return None
    if primary[0] == "A" and primary[1:].isdigit():
        return 2130 + min(len(primary), 4)
    if primary[0] == "B" and primary[1:].isdigit():
        return 2110 + min(len(primary), 5)
    return None


def _w16(*vals: int) -> bytes:
    return struct.pack(f">{len(vals)}H", *vals)


def _build_palettes() -> bytes:
    """Build 10 x 256 ARGB palettes: color palettes (0..2, 6) & 32-step grey ramps (3..5, 7..9)."""
    col = PALETTE_COLORS + [0xFFFFFF] * (256 - len(PALETTE_COLORS))
    grey = [(255 - n * 255 // OPAQUE) * 0x010101 for n in range(OPAQUE + 1)] + [0xFFFFFF] * (256 - (OPAQUE + 1))
    return b"".join(struct.pack(">256I", *(grey if n in (3, 4, 5, 7, 8, 9) else col)) for n in range(10))


def _round_rect(w: int, h: int, x0: int, y0: int, x1: int, y1: int, r: int) -> list[list[bool]]:
    def inside(x: int, y: int) -> bool:
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return x0 <= x <= x1 and y0 <= y <= y1 and (x - cx) ** 2 + (y - cy) ** 2 <= r * r + r // 2

    return [[inside(x, y) for x in range(w)] for y in range(h)]


def _make_layers(w: int, h: int, body: bytes | bytearray, mask: list[list[bool]]) -> list[bytes]:
    """Produce the 4 VERPARA layers: [color, 2D shadow, 3D shadow, alpha mask]."""
    shadow = bytearray(w * h)
    idx = 0
    for y in range(h):
        y_lo = max(0, y - 5)
        for x in range(w):
            x_lo = max(0, x - 5)
            cnt = 0
            for yy in range(y_lo, y + 1):
                row = mask[yy]
                for xx in range(x_lo, x + 1):
                    if row[xx]:
                        cnt += 1
            shadow[idx] = (cnt * 20) // 36
            idx += 1
    alpha_mask = bytes(OPAQUE if mask[y][x] else 0 for y in range(h) for x in range(w))
    sb = bytes(shadow)
    return [bytes(body), sb, sb, alpha_mask]


def _render_shield(w: int, h: int, fill: int, edge: int) -> list[bytes]:
    outer = _round_rect(w, h, 12, 8, w - 15, 39, 3)
    line = _round_rect(w, h, 13, 9, w - 16, 38, 2)
    inner = _round_rect(w, h, 14, 10, w - 17, 37, 2)
    body = bytes(
        fill if inner[y][x] else edge if line[y][x] else fill if outer[y][x] else WHITE
        for y in range(h)
        for x in range(w)
    )
    return _make_layers(w, h, body, outer)


def _render_icon(glyph_key: str, fill: int, ink: int) -> list[bytes]:
    w, h = 52, 54
    rows = GLYPHS[glyph_key]
    outer = _round_rect(w, h, 2, 2, 45, 45, 6)
    inner = _round_rect(w, h, 4, 4, 43, 43, 5)
    body = bytearray(w * h)
    idx = 0
    for y in range(h):
        gy = (y - 4) // 3
        row_g = rows[gy] if (y >= 4 and 0 <= gy < 13) else ""
        o_row = outer[y]
        i_row = inner[y]
        for x in range(w):
            gx = (x - 4) // 3
            on = x >= 4 and 0 <= gx < 13 and bool(row_g) and row_g[gx] == "#"
            if i_row[x]:
                body[idx] = ink if on else fill
            elif o_row[x]:
                body[idx] = BLACK
            else:
                body[idx] = WHITE
            idx += 1
    return _make_layers(w, h, body, outer)


def _serialize_sprite_table(
    groups: list[tuple[int, int, int, tuple[int, ...], list[bytes], tuple[int, int, int, int, int] | None]],
    marker: int,
) -> bytes:
    """Serialize VERPARA sprite directory + uncompressed 8-bit pixel blobs."""
    sizes = [(15 + len(g[3]) + 1) if g[5] is not None else (9 + len(g[3]) + 1) for g in groups]
    hdr_w = 3 + sum(sizes) + 4
    cur_off_w = hdr_w
    head = bytearray(_w16(hdr_w, 0, len(groups)))
    data = bytearray()
    for (w, h, pal, codes, px_list, text), size_w in zip(groups, sizes):
        blob = b"".join(px_list)
        if len(blob) != w * h * len(codes):
            raise ValueError(f"Sprite blob length mismatch: {len(blob)} != {w * h * len(codes)}")
        if len(blob) & 1:
            blob += b"\x00"
        entry = bytearray(_w16(size_w, 0x1003, (w << 8) | h, (pal << 8) | pal))
        if text is not None:
            entry.extend(_w16(text[0], 0xFFFF, *text[1:]))
        entry.extend(struct.pack(">2I", cur_off_w, len(blob) // 2))
        entry.extend(_w16(len(codes), *codes, marker))
        assert len(entry) == 2 * size_w
        head.extend(entry)
        data.extend(blob)
        cur_off_w += len(blob) // 2
    head.extend(_w16(4, 0, 0xFFFF, 0xFFFF))
    assert len(head) == 2 * hdr_w
    return bytes(head) + bytes(data)


def _build_shields_table() -> bytes:
    kinds = [
        (84, (14, 11, 52, 24), YELLOW, BLACK, BLACK, (2112, 2113)),
        (112, (14, 11, 80, 24), YELLOW, BLACK, BLACK, (2114, 2115)),
        (84, (14, 11, 52, 24), BLUE, WHITE, WHITE, (2132, 2133)),
        (112, (14, 11, 80, 24), BLUE, WHITE, WHITE, (2134,)),
    ]
    groups = []
    for layer in range(4):
        for w, box, fill, edge, ink, codes in kinds:
            px = _render_shield(w, 48, fill, edge)[layer]
            groups.append((w, 48, 6 + layer, codes, [px] * len(codes), (ink if layer == 0 else OPAQUE,) + box))
    return _serialize_sprite_table(groups, marker=3)


def _build_icons_table(spec: dict[int, tuple[str, int, int]]) -> bytes:
    codes = tuple(sorted(spec))
    artwork = [_render_icon(*spec[c]) for c in codes]
    groups = [(52, 54, 2 + layer, codes, [art[layer] for art in artwork], None) for layer in range(4)]
    return _serialize_sprite_table(groups, marker=2)


def build_verpara_kwi(icon_spec: dict[int, tuple[str, int, int]] | None = None) -> bytes:
    """Build clean-room VERPARA.KWI containing POI category icons and A/B road shields."""
    spec = DEFAULT_POI_ICONS if icon_spec is None else icon_spec
    pal = _build_palettes()
    ic_tbl = _build_icons_table(spec)
    sh_tbl = _build_shields_table()

    s1_len_w = 14 + len(pal) // 2 + len(ic_tbl) // 2
    s1 = (
        _w16(14, 0, 14, 256, 10, 0xFFFF, 0, 0, 0xFFFF, 0)
        + struct.pack(">2I", 14 + len(pal) // 2, len(ic_tbl) // 2)
        + pal
        + ic_tbl
    )
    assert len(s1) == 2 * s1_len_w

    s2 = _w16(6, 0) + struct.pack(">2I", 6, len(sh_tbl) // 2) + sh_tbl
    s2_len_w = len(s2) // 2

    head = (
        _w16(0x20, 2)
        + MID_BYTES
        + _w16(0x12, 0x400, 0x16, 6)
        + MID_BYTES
        + _w16(0x12, 0x600, 0x1C, 4)
        + struct.pack(">5I", 0x20, s1_len_w, 0, 0x20 + s1_len_w, s2_len_w)
    )
    assert len(head) == 0x40
    raw = head + s1 + s2
    pad = (-len(raw)) % SECTOR_SIZE
    return raw + b"\x00" * pad


def build_pct2mng_kwi() -> bytes:
    """Build PCT2MNG.KWI referencing VERPARA.KWI (sector-free 80-byte management table)."""
    return _w16(3, 12, 1, 0, 10, 1) + b"\x00\x00\x00\x00\x00\x02VERPARA.KWI".ljust(68, b"\x00")
