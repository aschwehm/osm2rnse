"""Clean-room KIWI VERPARA.KWI (road shields & POI icons) and PCT2MNG.KWI writers."""

from __future__ import annotations

import struct
from collections.abc import Mapping, Sequence
from pathlib import Path

from osm2rnse.custom_pois import (
    CIRCLE_PRESETS,
    GLYPH_PRESETS,
    RgbaImage,
    encode_png_rgba,
    parse_hex_color,
    resize_rgba,
    resolve_icon_spec,
)

MID_BYTES = bytes.fromhex("170af00004bc780000000722")
SECTOR_SIZE = 2048

# Palette indices used by all generated sprites
BLACK, WHITE, YELLOW, BLUE, RED, GREEN = range(6)
PALETTE_COLORS = [0x000000, 0xFFFFFF, 0xFFD800, 0x0A50C8, 0xD81E1E, 0x0A8C3C]
OPAQUE = 31  # Shadow & mask layers use indices 0 (transparent white) .. 31 (opaque black)
MAX_PALETTE_ENTRIES = 256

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
    """Return RNS-E VERPARA road-shield sprite code for European motorway/national roads, or None.

    2112..2115 = yellow national/trunk shields (2..5 chars: B, N, SS, DK, E routes).
    2132..2134 = blue motorway shields (2..4 chars: A, M, S, AP routes).
    """
    if not ref:
        return None
    primary = ref.split(";")[0].split("/")[0].strip().replace(" ", "").replace("-", "").upper()
    if len(primary) < 2:
        return None
    for prefix in ("AP", "A", "M", "S"):
        if primary.startswith(prefix) and len(primary) > len(prefix) and primary[len(prefix) :].isdigit():
            return 2130 + min(len(primary), 4)
    for prefix in ("SS", "DK", "B", "N", "E"):
        if primary.startswith(prefix) and len(primary) > len(prefix) and primary[len(prefix) :].isdigit():
            return 2110 + min(len(primary), 5)
    return None


def _w16(*vals: int) -> bytes:
    return struct.pack(f">{len(vals)}H", *vals)


def _build_palettes(palette_colors: Sequence[int] | None = None) -> bytes:
    """Build 10 x 256 ARGB palettes: color palettes (0..2, 6) & 32-step grey ramps (3..5, 7..9)."""
    base = list(PALETTE_COLORS if palette_colors is None else palette_colors)
    if len(base) > MAX_PALETTE_ENTRIES:
        raise ValueError(f"Palette overflow: {len(base)} > {MAX_PALETTE_ENTRIES}")
    col = base + [0xFFFFFF] * (MAX_PALETTE_ENTRIES - len(base))
    grey = [(255 - n * 255 // OPAQUE) * 0x010101 for n in range(OPAQUE + 1)] + [0xFFFFFF] * (
        MAX_PALETTE_ENTRIES - (OPAQUE + 1)
    )
    return b"".join(struct.pack(">256I", *(grey if n in (3, 4, 5, 7, 8, 9) else col)) for n in range(10))


def _round_rect(w: int, h: int, x0: int, y0: int, x1: int, y1: int, r: int) -> list[list[bool]]:
    def inside(x: int, y: int) -> bool:
        cx = min(max(x, x0 + r), x1 - r)
        cy = min(max(y, y0 + r), y1 - r)
        return x0 <= x <= x1 and y0 <= y <= y1 and (x - cx) ** 2 + (y - cy) ** 2 <= r * r + r // 2

    return [[inside(x, y) for x in range(w)] for y in range(h)]


def _make_layers(
    w: int,
    h: int,
    body: bytes | bytearray,
    mask: list[list[bool]],
    alpha_override: bytes | bytearray | None = None,
) -> list[bytes]:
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
    if alpha_override is not None:
        alpha_mask = bytes(alpha_override)
    else:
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


def _render_glyph_rows(rows: tuple[str, ...], fill: int, ink: int) -> list[bytes]:
    w, h = 52, 54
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


def _render_icon(glyph_key: str, fill: int, ink: int) -> list[bytes]:
    return _render_glyph_rows(GLYPHS[glyph_key], fill, ink)


def _rgb_dist2(a: tuple[int, int, int], b: tuple[int, int, int]) -> int:
    dr = a[0] - b[0]
    dg = a[1] - b[1]
    db = a[2] - b[2]
    return dr * dr + dg * dg + db * db


def _median_cut_palette(samples: list[tuple[int, int, int]], max_colors: int) -> list[int]:
    """Quantize a list of RGB tuples into at most ``max_colors`` 0xRRGGBB colors via median-cut."""
    if not samples or max_colors <= 0:
        return []
    unique = list(dict.fromkeys(samples))
    if len(unique) <= max_colors:
        return [(r << 16) | (g << 8) | b for r, g, b in unique]

    buckets: list[list[tuple[int, int, int]]] = [samples]
    while len(buckets) < max_colors:
        best_idx = -1
        best_span = -1
        best_ch = 0
        for i, bkt in enumerate(buckets):
            if len(bkt) < 2:
                continue
            r0 = min(p[0] for p in bkt)
            r1 = max(p[0] for p in bkt)
            g0 = min(p[1] for p in bkt)
            g1 = max(p[1] for p in bkt)
            b0 = min(p[2] for p in bkt)
            b1 = max(p[2] for p in bkt)
            spans = (r1 - r0, g1 - g0, b1 - b0)
            span = max(spans)
            if span > best_span:
                best_span = span
                best_idx = i
                best_ch = spans.index(span)
        if best_idx < 0 or best_span == 0:
            break
        bkt = buckets.pop(best_idx)
        bkt.sort(key=lambda p: p[best_ch])
        mid = len(bkt) // 2
        buckets.append(bkt[:mid])
        buckets.append(bkt[mid:])

    out: list[int] = []
    for bkt in buckets:
        n = len(bkt)
        r = round(sum(p[0] for p in bkt) / n)
        g = round(sum(p[1] for p in bkt) / n)
        b = round(sum(p[2] for p in bkt) / n)
        out.append((r << 16) | (g << 8) | b)
    return list(dict.fromkeys(out))


class _PaletteAllocator:
    """Manages VERPARA 256-entry color palette (indices 0..5 fixed, 6..255 available for custom icons)."""

    def __init__(self) -> None:
        self.colors: list[int] = list(PALETTE_COLORS)
        self._index: dict[int, int] = {c: i for i, c in enumerate(self.colors)}
        self._rgb: list[tuple[int, int, int]] = [((c >> 16) & 0xFF, (c >> 8) & 0xFF, c & 0xFF) for c in self.colors]
        self._nearest_cache: dict[int, int] = dict(self._index)

    @property
    def free_slots(self) -> int:
        return MAX_PALETTE_ENTRIES - len(self.colors)

    def add_color(self, rgb24: int) -> int:
        rgb24 &= 0xFFFFFF
        existing = self._index.get(rgb24)
        if existing is not None:
            return existing
        if len(self.colors) < MAX_PALETTE_ENTRIES:
            idx = len(self.colors)
            self.colors.append(rgb24)
            self._index[rgb24] = idx
            self._rgb.append(((rgb24 >> 16) & 0xFF, (rgb24 >> 8) & 0xFF, rgb24 & 0xFF))
            self._nearest_cache.clear()
            self._nearest_cache.update(self._index)
            return idx
        return self.nearest_index((rgb24 >> 16) & 0xFF, (rgb24 >> 8) & 0xFF, rgb24 & 0xFF)

    def nearest_index(self, r: int, g: int, b: int) -> int:
        key = (r << 16) | (g << 8) | b
        cached = self._nearest_cache.get(key)
        if cached is not None:
            return cached
        target = (r, g, b)
        best_i = 0
        best_d = 1 << 30
        for i, cand in enumerate(self._rgb):
            d = _rgb_dist2(target, cand)
            if d < best_d:
                best_d = d
                best_i = i
                if d == 0:
                    break
        self._nearest_cache[key] = best_i
        return best_i


def _render_circle_icon(fill_idx: int) -> list[bytes]:
    """Render a crisp 52x54 circular POI marker (dark outline, white inner ring, coloured fill)."""
    w, h = 52, 54
    cx, cy = 23.5, 23.5
    r_outer2 = 21.0 * 21.0
    r_ring2 = 19.5 * 19.5
    r_inner2 = 16.5 * 16.5
    mask = [[False] * w for _ in range(h)]
    body = bytearray(w * h)
    idx = 0
    for y in range(h):
        dy2 = (y - cy) ** 2
        for x in range(w):
            d2 = (x - cx) ** 2 + dy2
            if d2 <= r_outer2:
                mask[y][x] = True
                if d2 <= r_inner2:
                    body[idx] = fill_idx
                elif d2 <= r_ring2:
                    body[idx] = WHITE
                else:
                    body[idx] = BLACK
            else:
                body[idx] = WHITE
            idx += 1
    return _make_layers(w, h, body, mask)


def _fit_rgba_to_sprite(img: RgbaImage, box: int = 44) -> tuple[RgbaImage, int, int]:
    """Resize ``img`` preserving aspect ratio to fit within ``box x box`` and return (resized, ox, oy)."""
    scale = min(box / img.width, box / img.height)
    dw = max(1, min(box, round(img.width * scale)))
    dh = max(1, min(box, round(img.height * scale)))
    resized = resize_rgba(img, dw, dh)
    ox = 2 + (box - dw) // 2
    oy = 2 + (box - dh) // 2
    return resized, ox, oy


def _render_rgba_icon(img: RgbaImage, palette: _PaletteAllocator, color_budget: int) -> list[bytes]:
    """Quantize an arbitrary RGBA image into a 52x54 4-layer VERPARA sprite with alpha mask & drop shadow."""
    w, h = 52, 54
    resized, ox, oy = _fit_rgba_to_sprite(img, box=44)
    src = resized.pixels
    opaque_samples: list[tuple[int, int, int]] = []
    for p in range(0, len(src), 4):
        if src[p + 3] >= 32:
            opaque_samples.append((src[p], src[p + 1], src[p + 2]))

    budget = min(color_budget, palette.free_slots)
    if budget > 0 and opaque_samples:
        for rgb24 in _median_cut_palette(opaque_samples, budget):
            palette.add_color(rgb24)

    mask = [[False] * w for _ in range(h)]
    body = bytearray([WHITE] * (w * h))
    alpha_layer = bytearray(w * h)
    rw, rh = resized.width, resized.height
    for sy in range(rh):
        dy = oy + sy
        for sx in range(rw):
            dx = ox + sx
            sp = (sy * rw + sx) * 4
            a = src[sp + 3]
            if a == 0:
                continue
            dp = dy * w + dx
            body[dp] = palette.nearest_index(src[sp], src[sp + 1], src[sp + 2])
            a5 = round(a * OPAQUE / 255)
            alpha_layer[dp] = a5
            if a >= 64:
                mask[dy][dx] = True
    return _make_layers(w, h, body, mask, alpha_override=alpha_layer)


def _render_custom_icon(
    icon: str | RgbaImage | Path,
    palette: _PaletteAllocator,
    color_budget: int,
) -> list[bytes]:
    resolved = resolve_icon_spec(icon)
    if isinstance(resolved, RgbaImage):
        return _render_rgba_icon(resolved, palette, color_budget)
    if resolved in CIRCLE_PRESETS:
        _, rgb24 = CIRCLE_PRESETS[resolved]
        return _render_circle_icon(palette.add_color(rgb24))
    if resolved.startswith("circle:"):
        rgb24 = parse_hex_color(resolved[len("circle:") :])
        return _render_circle_icon(palette.add_color(rgb24))
    if resolved in GLYPH_PRESETS:
        _, fill_rgb, ink_rgb, rows = GLYPH_PRESETS[resolved]
        return _render_glyph_rows(rows, palette.add_color(fill_rgb), palette.add_color(ink_rgb))
    raise ValueError(f"Unsupported custom icon specification: {icon!r}")


def render_custom_icon_preview_png(icon: str | RgbaImage | Path) -> bytes:
    """Render a 52x54 PNG preview of how a custom icon will look after VERPARA quantization."""
    palette = _PaletteAllocator()
    layers = _render_custom_icon(icon, palette, color_budget=min(64, palette.free_slots))
    color_layer, shadow_layer, _shadow3d, alpha_layer = layers
    w, h = 52, 54
    rgba = bytearray(w * h * 4)
    for i in range(w * h):
        a_fg = alpha_layer[i] / OPAQUE
        a_sh = (shadow_layer[i] / OPAQUE) * 0.55
        rgb = palette.colors[color_layer[i]]
        fr, fg, fb = (rgb >> 16) & 0xFF, (rgb >> 8) & 0xFF, rgb & 0xFF
        # Composite foreground over dark drop shadow on transparent background
        out_a = a_fg + a_sh * (1.0 - a_fg)
        if out_a > 1e-6:
            rgba[4 * i] = round((fr * a_fg) / out_a)
            rgba[4 * i + 1] = round((fg * a_fg) / out_a)
            rgba[4 * i + 2] = round((fb * a_fg) / out_a)
            rgba[4 * i + 3] = min(255, round(out_a * 255))
    return encode_png_rgba(RgbaImage(w, h, bytes(rgba)))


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


def _build_icons_table(
    spec: dict[int, tuple[str, int, int]],
    custom_artwork: Mapping[int, list[bytes]] | None = None,
) -> bytes:
    all_codes = sorted(set(spec) | set(custom_artwork or ()))
    artwork = [
        custom_artwork[c] if (custom_artwork and c in custom_artwork) else _render_icon(*spec[c])
        for c in all_codes
    ]
    codes = tuple(all_codes)
    groups = [(52, 54, 2 + layer, codes, [art[layer] for art in artwork], None) for layer in range(4)]
    return _serialize_sprite_table(groups, marker=2)


def build_verpara_kwi(
    icon_spec: dict[int, tuple[str, int, int]] | None = None,
    custom_icons: Mapping[int, str | RgbaImage | Path] | None = None,
) -> bytes:
    """Build clean-room VERPARA.KWI containing POI category icons, optional custom icons, and A/B road shields."""
    spec = DEFAULT_POI_ICONS if icon_spec is None else icon_spec
    palette = _PaletteAllocator()
    custom_art: dict[int, list[bytes]] = {}
    if custom_icons:
        resolved_items = [(code, resolve_icon_spec(ic)) for code, ic in sorted(custom_icons.items())]
        # Allocate preset colors first so small 1-2 color icons get exact colors, then split remaining slots for PNGs
        rgba_items = [(c, ic) for c, ic in resolved_items if isinstance(ic, RgbaImage)]
        preset_items = [(c, ic) for c, ic in resolved_items if not isinstance(ic, RgbaImage)]
        for code, ic in preset_items:
            custom_art[code] = _render_custom_icon(ic, palette, color_budget=4)
        if rgba_items:
            per_icon = max(1, palette.free_slots // len(rgba_items))
            for code, ic in rgba_items:
                custom_art[code] = _render_custom_icon(ic, palette, color_budget=per_icon)

    pal = _build_palettes(palette.colors if custom_icons else None)
    ic_tbl = _build_icons_table(spec, custom_art or None)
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
