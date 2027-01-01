"""Clean-room custom POI loader (CSV, GPX, GeoJSON) and pure-Python PNG/BMP icon decoder."""

from __future__ import annotations

import base64
import csv
import io
import json
import math
import struct
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from osm2rnse.osm_reader import OsmDataset

# Dedicated RNS-E main category group for user custom POIs (0x8000..0x8FFF)
CUSTOM_GROUP_CODE = 0x8000
CUSTOM_GROUP_NAMES: tuple[str, ...] = (
    "Custom",
    "Eigene Ziele",
    "Personnalisé",
    "Personalizados",
    "Personalizzati",
    "Eigen doelen",
    "Custom",
    "Personalizados",
)
MAX_CUSTOM_CATEGORIES = 16


def custom_category_code(index: int) -> int:
    """Return RNS-E leaf category code for the i-th custom POI set (0x8080, 0x8100, ..., 0x8800)."""
    if not (0 <= index < MAX_CUSTOM_CATEGORIES):
        raise ValueError(f"Custom POI category index must be in 0..{MAX_CUSTOM_CATEGORIES - 1}, got {index}")
    return CUSTOM_GROUP_CODE + 0x80 * (index + 1)


# Default cycling presets when a user does not specify an icon
DEFAULT_ICON_CYCLE: tuple[str, ...] = (
    "purple-circle",
    "blue-circle",
    "yellow-circle",
    "red-circle",
    "green-circle",
    "orange-circle",
    "cyan-circle",
    "pink-circle",
    "pin",
    "star",
    "camera",
    "charger",
    "flag",
    "warning",
)

# Coloured circle presets: name -> (label, RGB 0xRRGGBB)
CIRCLE_PRESETS: dict[str, tuple[str, int]] = {
    "purple-circle": ("Purple circle", 0x8A2BE2),
    "blue-circle": ("Blue circle", 0x0A50C8),
    "yellow-circle": ("Yellow circle", 0xFFD800),
    "red-circle": ("Red circle", 0xD81E1E),
    "green-circle": ("Green circle", 0x0A8C3C),
    "orange-circle": ("Orange circle", 0xF57C00),
    "cyan-circle": ("Cyan circle", 0x00ACC1),
    "pink-circle": ("Pink circle", 0xE91E63),
}

# Clean-room 13x13 1-bit glyph presets: name -> (label, fill_rgb, ink_rgb, rows)
GLYPH_PRESETS: dict[str, tuple[str, int, int, tuple[str, ...]]] = {
    "pin": (
        "Map pin",
        0xFFFFFF,
        0xD81E1E,
        (
            ".............",
            "....#####....",
            "...#######...",
            "..###...###..",
            "..##.....##..",
            "..###...###..",
            "...#######...",
            "....#####....",
            ".....###.....",
            ".....###.....",
            "......#......",
            "......#......",
            ".............",
        ),
    ),
    "star": (
        "Star",
        0x0A50C8,
        0xFFD800,
        (
            ".............",
            "......#......",
            ".....###.....",
            ".....###.....",
            ".###########.",
            "..#########..",
            "...#######...",
            "...#######...",
            "..####.####..",
            "..###...###..",
            ".##.......##.",
            ".............",
            ".............",
        ),
    ),
    "camera": (
        "Camera",
        0xFFD800,
        0x111111,
        (
            ".............",
            ".............",
            "....#####....",
            ".###########.",
            ".###########.",
            ".###.....###.",
            ".##..###..##.",
            ".##..###..##.",
            ".###.....###.",
            ".###########.",
            ".###########.",
            ".............",
            ".............",
        ),
    ),
    "charger": (
        "EV charger",
        0xFFFFFF,
        0x0A8C3C,
        (
            ".............",
            ".......##....",
            "......###....",
            ".....###.....",
            "....###......",
            "...#######...",
            "..########...",
            "......###....",
            ".....###.....",
            "....###......",
            "...###.......",
            "...##........",
            ".............",
        ),
    ),
    "flag": (
        "Flag",
        0xFFFFFF,
        0x0A50C8,
        (
            ".............",
            "..##.........",
            "..#########..",
            "..########...",
            "..#######....",
            "..########...",
            "..#########..",
            "..##.........",
            "..##.........",
            "..##.........",
            "..##.........",
            ".####........",
            ".............",
        ),
    ),
    "warning": (
        "Warning",
        0xFFD800,
        0x111111,
        (
            ".............",
            "......#......",
            ".....###.....",
            "....##.##....",
            "....##.##....",
            "...###.###...",
            "...##...##...",
            "..###.#.###..",
            "..###.#.###..",
            ".#####.#####.",
            ".###########.",
            ".............",
            ".............",
        ),
    ),
}

ALL_ICON_PRESETS: tuple[str, ...] = (*CIRCLE_PRESETS.keys(), *GLYPH_PRESETS.keys())


@dataclass(slots=True)
class RgbaImage:
    """Uncompressed 8-bit-per-channel RGBA image buffer (row-major)."""

    width: int
    height: int
    pixels: bytes  # len == width * height * 4

    def __post_init__(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"Invalid image dimensions: {self.width}x{self.height}")
        if len(self.pixels) != self.width * self.height * 4:
            raise ValueError(
                f"RGBA buffer length mismatch: {len(self.pixels)} != {self.width * self.height * 4}"
            )


@dataclass(slots=True)
class CustomPoiEntry:
    """One user-supplied custom POI."""

    name: str
    lat: float
    lon: float
    address: str | None = None
    phone: str | None = None
    category: str | None = None


@dataclass
class CustomPoiSet:
    """A named collection of custom POIs mapped to one RNS-E category code and icon."""

    name: str
    pois: list[CustomPoiEntry] = field(default_factory=list)
    ctgy: int = CUSTOM_GROUP_CODE + 0x80
    icon: str | RgbaImage = "purple-circle"
    source_path: str | None = None


# ---------------------------------------------------------------------------
# Pure-Python PNG decoder & encoder + BMP decoder + RGBA resizer
# ---------------------------------------------------------------------------


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _unfilter_scanlines(raw: bytes, width: int, height: int, bpp_bits: int) -> bytes:
    """Undo PNG scanline filters for a single pass of (width x height) pixels."""
    row_bytes = (width * bpp_bits + 7) // 8
    stride = max(1, (bpp_bits + 7) // 8)
    expected = height * (1 + row_bytes)
    if len(raw) < expected:
        raise ValueError(f"Truncated PNG image data: {len(raw)} < {expected}")
    out = bytearray(height * row_bytes)
    prev = bytes(row_bytes)
    pos = 0
    for y in range(height):
        flt = raw[pos]
        pos += 1
        line = raw[pos : pos + row_bytes]
        pos += row_bytes
        cur = bytearray(row_bytes)
        if flt == 0:
            cur[:] = line
        elif flt == 1:
            for i in range(row_bytes):
                left = cur[i - stride] if i >= stride else 0
                cur[i] = (line[i] + left) & 0xFF
        elif flt == 2:
            for i in range(row_bytes):
                cur[i] = (line[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(row_bytes):
                left = cur[i - stride] if i >= stride else 0
                cur[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(row_bytes):
                left = cur[i - stride] if i >= stride else 0
                up = prev[i]
                up_left = prev[i - stride] if i >= stride else 0
                cur[i] = (line[i] + _paeth(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"Unsupported PNG filter type: {flt}")
        out[y * row_bytes : (y + 1) * row_bytes] = cur
        prev = bytes(cur)
    return bytes(out)


def _unpack_samples(row: bytes, width: int, bit_depth: int, channels: int) -> list[int]:
    """Unpack a scanline into 8-bit integer channel samples."""
    total = width * channels
    if bit_depth == 8:
        return list(row[:total])
    if bit_depth == 16:
        return [row[2 * i] for i in range(total)]
    mask = (1 << bit_depth) - 1
    out: list[int] = []
    per_byte = 8 // bit_depth
    for b in row:
        for shift in range(8 - bit_depth, -1, -bit_depth):
            out.append((b >> shift) & mask)
            if len(out) == total:
                return out
        if len(out) == total:
            break
    return out[:total]


def _pass_to_rgba(
    unfiltered: bytes,
    width: int,
    height: int,
    bit_depth: int,
    color_type: int,
    palette: list[tuple[int, int, int]],
    trns: bytes | None,
) -> bytearray:
    """Convert one unfiltered PNG pass into RGBA bytes."""
    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    row_bytes = (width * bit_depth * channels + 7) // 8
    max_val = (1 << bit_depth) - 1 if bit_depth < 8 else 255
    rgba = bytearray(width * height * 4)

    trns_gray: int | None = None
    trns_rgb: tuple[int, int, int] | None = None
    if trns is not None:
        if color_type == 0 and len(trns) >= 2:
            v = struct.unpack_from(">H", trns, 0)[0]
            trns_gray = (v >> 8) if bit_depth == 16 else v
        elif color_type == 2 and len(trns) >= 6:
            r, g, b = struct.unpack_from(">HHH", trns, 0)
            trns_rgb = (r >> 8, g >> 8, b >> 8) if bit_depth == 16 else (r, g, b)

    dst = 0
    for y in range(height):
        row = unfiltered[y * row_bytes : (y + 1) * row_bytes]
        samples = _unpack_samples(row, width, bit_depth, channels)
        if color_type == 6:  # RGBA
            for i in range(0, width * 4, 4):
                rgba[dst : dst + 4] = bytes(samples[i : i + 4])
                dst += 4
        elif color_type == 2:  # RGB
            for i in range(0, width * 3, 3):
                r, g, b = samples[i], samples[i + 1], samples[i + 2]
                a = 0 if (trns_rgb is not None and (r, g, b) == trns_rgb) else 255
                rgba[dst] = r
                rgba[dst + 1] = g
                rgba[dst + 2] = b
                rgba[dst + 3] = a
                dst += 4
        elif color_type == 3:  # Indexed
            for idx in samples:
                if idx >= len(palette):
                    raise ValueError(f"PNG palette index out of range: {idx} >= {len(palette)}")
                r, g, b = palette[idx]
                a = trns[idx] if (trns is not None and idx < len(trns)) else 255
                rgba[dst] = r
                rgba[dst + 1] = g
                rgba[dst + 2] = b
                rgba[dst + 3] = a
                dst += 4
        elif color_type == 0:  # Grayscale
            for g in samples:
                a = 0 if (trns_gray is not None and g == trns_gray) else 255
                v = g * 255 // max_val if bit_depth < 8 else g
                rgba[dst] = v
                rgba[dst + 1] = v
                rgba[dst + 2] = v
                rgba[dst + 3] = a
                dst += 4
        elif color_type == 4:  # Grayscale + Alpha
            for i in range(0, width * 2, 2):
                v = samples[i]
                a = samples[i + 1]
                rgba[dst] = v
                rgba[dst + 1] = v
                rgba[dst + 2] = v
                rgba[dst + 3] = a
                dst += 4
    return rgba


def decode_png(data: bytes) -> RgbaImage:
    """Decode a PNG image (RGB, RGBA, Indexed, Grayscale; non-interlaced or Adam7) to RgbaImage."""
    if len(data) < 33 or data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("Not a valid PNG file")

    pos = 8
    width = height = bit_depth = color_type = interlace = 0
    saw_ihdr = False
    palette: list[tuple[int, int, int]] = []
    trns: bytes | None = None
    idat_parts: list[bytes] = []

    while pos + 12 <= len(data):
        length, ctype = struct.unpack_from(">I4s", data, pos)
        pos += 8
        if pos + length + 4 > len(data):
            raise ValueError(f"Truncated PNG chunk {ctype!r}")
        chunk = data[pos : pos + length]
        pos += length + 4  # skip CRC
        if ctype == b"IHDR":
            if length != 13:
                raise ValueError("Invalid PNG IHDR length")
            width, height, bit_depth, color_type, comp, flt, interlace = struct.unpack(">IIBBBBB", chunk)
            if comp != 0 or flt != 0 or interlace not in (0, 1):
                raise ValueError(f"Unsupported PNG header parameters (comp={comp}, flt={flt}, interlace={interlace})")
            valid_depths = {0: (1, 2, 4, 8, 16), 2: (8, 16), 3: (1, 2, 4, 8), 4: (8, 16), 6: (8, 16)}
            if color_type not in valid_depths:
                raise ValueError(f"Unsupported PNG color type: {color_type}")
            if bit_depth not in valid_depths[color_type]:
                raise ValueError(f"Invalid PNG bit depth {bit_depth} for color type {color_type}")
            if width <= 0 or height <= 0 or width > 2048 or height > 2048 or width * height > 2_000_000:
                raise ValueError(f"Unsupported PNG dimensions: {width}x{height}")
            saw_ihdr = True
        elif ctype == b"PLTE":
            if length % 3 != 0:
                raise ValueError("Invalid PNG PLTE length")
            palette = [(chunk[i], chunk[i + 1], chunk[i + 2]) for i in range(0, length, 3)]
        elif ctype == b"tRNS":
            trns = chunk
        elif ctype == b"IDAT":
            idat_parts.append(chunk)
        elif ctype == b"IEND":
            break

    if not saw_ihdr or not idat_parts:
        raise ValueError("PNG missing IHDR or IDAT chunks")
    if color_type == 3 and not palette:
        raise ValueError("Indexed PNG missing PLTE chunk")

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    bpp_bits = bit_depth * channels
    passes = (
        (0, 0, 8, 8),
        (4, 0, 8, 8),
        (0, 4, 4, 8),
        (2, 0, 4, 4),
        (0, 2, 2, 4),
        (1, 0, 2, 2),
        (0, 1, 1, 2),
    )
    if interlace == 0:
        expected_raw = height * (1 + (width * bpp_bits + 7) // 8)
    else:
        expected_raw = 0
        for x0, y0, dx, dy in passes:
            pw = (width - x0 + dx - 1) // dx if x0 < width else 0
            ph = (height - y0 + dy - 1) // dy if y0 < height else 0
            if pw > 0 and ph > 0:
                expected_raw += ph * (1 + (pw * bpp_bits + 7) // 8)

    try:
        decomp = zlib.decompressobj()
        raw = decomp.decompress(b"".join(idat_parts), expected_raw + 1)
        if len(raw) > expected_raw or decomp.unconsumed_tail:
            raise ValueError("PNG decompressed image data exceeds declared dimensions")
        tail = decomp.flush(1)
        if tail:
            raise ValueError("PNG decompressed image data exceeds declared dimensions")
    except zlib.error as exc:
        raise ValueError(f"Corrupt PNG zlib stream: {exc}") from exc

    if interlace == 0:
        unfiltered = _unfilter_scanlines(raw, width, height, bpp_bits)
        rgba = _pass_to_rgba(unfiltered, width, height, bit_depth, color_type, palette, trns)
        return RgbaImage(width, height, bytes(rgba))

    # Adam7 interlacing (7 passes)
    rgba = bytearray(width * height * 4)
    offset = 0
    for x0, y0, dx, dy in passes:
        pw = (width - x0 + dx - 1) // dx if x0 < width else 0
        ph = (height - y0 + dy - 1) // dy if y0 < height else 0
        if pw <= 0 or ph <= 0:
            continue
        row_bytes = (pw * bpp_bits + 7) // 8
        pass_len = ph * (1 + row_bytes)
        unfiltered = _unfilter_scanlines(raw[offset : offset + pass_len], pw, ph, bpp_bits)
        offset += pass_len
        pass_rgba = _pass_to_rgba(unfiltered, pw, ph, bit_depth, color_type, palette, trns)
        for py in range(ph):
            dy_pos = y0 + py * dy
            for px in range(pw):
                dx_pos = x0 + px * dx
                src = (py * pw + px) * 4
                dst = (dy_pos * width + dx_pos) * 4
                rgba[dst : dst + 4] = pass_rgba[src : src + 4]
    return RgbaImage(width, height, bytes(rgba))


def decode_bmp(data: bytes) -> RgbaImage:
    """Decode an uncompressed 24-bit or 32-bit BMP image to RgbaImage."""
    if len(data) < 54 or data[:2] != b"BM":
        raise ValueError("Not a valid BMP file")
    pixel_offset = struct.unpack_from("<I", data, 10)[0]
    dib_size = struct.unpack_from("<I", data, 14)[0]
    if dib_size < 40 or 14 + dib_size > len(data):
        raise ValueError(f"Unsupported BMP DIB header size: {dib_size}")
    if pixel_offset < 14 + dib_size or pixel_offset > len(data):
        raise ValueError(f"Invalid BMP pixel offset: {pixel_offset}")
    width, raw_height, planes, bpp, compression = struct.unpack_from("<iiHHI", data, 18)
    top_down = raw_height < 0
    height = abs(raw_height)
    if planes != 1 or width <= 0 or height <= 0 or width > 2048 or height > 2048 or width * height > 2_000_000:
        raise ValueError(f"Unsupported BMP geometry: {width}x{height} planes={planes}")
    if bpp not in (24, 32):
        raise ValueError(f"Unsupported BMP bit depth {bpp} (only 24-bit and 32-bit BMP are supported)")
    if compression not in (0, 3):  # BI_RGB or BI_BITFIELDS
        raise ValueError(f"Unsupported BMP compression: {compression}")

    r_mask, g_mask, b_mask, a_mask = 0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000
    if compression == 3 and bpp == 32:
        if dib_size >= 56:
            r_mask, g_mask, b_mask, a_mask = struct.unpack_from("<IIII", data, 54)
        elif len(data) >= 66:
            r_mask, g_mask, b_mask = struct.unpack_from("<III", data, 54)
            a_mask = 0

    def _shift_of(mask: int) -> int:
        if mask == 0:
            return 0
        s = 0
        while (mask & 1) == 0:
            mask >>= 1
            s += 1
        return s

    r_sh, g_sh, b_sh, a_sh = _shift_of(r_mask), _shift_of(g_mask), _shift_of(b_mask), _shift_of(a_mask)
    row_stride = ((width * bpp + 31) // 32) * 4
    if pixel_offset + row_stride * height > len(data):
        raise ValueError("Truncated BMP pixel data")

    rgba = bytearray(width * height * 4)
    has_nonzero_alpha = False
    for y in range(height):
        src_y = y if top_down else (height - 1 - y)
        row_start = pixel_offset + src_y * row_stride
        dst = y * width * 4
        if bpp == 24:
            for x in range(width):
                p = row_start + x * 3
                rgba[dst] = data[p + 2]
                rgba[dst + 1] = data[p + 1]
                rgba[dst + 2] = data[p]
                rgba[dst + 3] = 255
                dst += 4
        else:
            for x in range(width):
                val = struct.unpack_from("<I", data, row_start + x * 4)[0]
                r = ((val & r_mask) >> r_sh) & 0xFF if r_mask else 0
                g = ((val & g_mask) >> g_sh) & 0xFF if g_mask else 0
                b = ((val & b_mask) >> b_sh) & 0xFF if b_mask else 0
                a = ((val & a_mask) >> a_sh) & 0xFF if a_mask else 255
                if a:
                    has_nonzero_alpha = True
                rgba[dst] = r
                rgba[dst + 1] = g
                rgba[dst + 2] = b
                rgba[dst + 3] = a
                dst += 4

    # Many 32-bit BI_RGB BMPs leave the alpha byte 0x00 for all opaque pixels
    if bpp == 32 and not has_nonzero_alpha:
        for i in range(3, len(rgba), 4):
            rgba[i] = 255

    return RgbaImage(width, height, bytes(rgba))


def decode_icon_bytes(data: bytes) -> RgbaImage:
    """Decode a PNG or BMP icon from raw bytes."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return decode_png(data)
    if data[:2] == b"BM":
        return decode_bmp(data)
    raise ValueError("Unsupported icon format (expected .png or 24/32-bit .bmp)")


def decode_icon_file(path: str | Path) -> RgbaImage:
    """Load and decode a PNG or BMP icon file."""
    return decode_icon_bytes(Path(path).read_bytes())


def encode_png_rgba(img: RgbaImage) -> bytes:
    """Encode an RgbaImage as a standard 8-bit RGBA PNG (pure stdlib)."""

    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    raw = bytearray()
    row_len = img.width * 4
    for y in range(img.height):
        raw.append(0)  # Filter None
        raw.extend(img.pixels[y * row_len : (y + 1) * row_len])
    ihdr = struct.pack(">IIBBBBB", img.width, img.height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(bytes(raw), 6)) + _chunk(b"IEND", b"")


def resize_rgba(img: RgbaImage, dst_w: int, dst_h: int) -> RgbaImage:
    """Resize an RgbaImage with premultiplied-alpha box/bilinear filtering (pure stdlib)."""
    if img.width == dst_w and img.height == dst_h:
        return img
    sw, sh = img.width, img.height
    src = img.pixels
    out = bytearray(dst_w * dst_h * 4)

    scale_x = sw / dst_w
    scale_y = sh / dst_h
    down = scale_x >= 1.0 and scale_y >= 1.0

    if down:
        for dy in range(dst_h):
            y0 = dy * scale_y
            y1 = (dy + 1) * scale_y
            iy0 = int(math.floor(y0))
            iy1 = min(sh - 1, int(math.ceil(y1)) - 1)
            for dx in range(dst_w):
                x0 = dx * scale_x
                x1 = (dx + 1) * scale_x
                ix0 = int(math.floor(x0))
                ix1 = min(sw - 1, int(math.ceil(x1)) - 1)
                wr = wg = wb = wa = wtot = 0.0
                for sy in range(iy0, iy1 + 1):
                    wy = min(sy + 1.0, y1) - max(float(sy), y0)
                    if wy <= 0.0:
                        continue
                    row_off = sy * sw * 4
                    for sx in range(ix0, ix1 + 1):
                        wx = min(sx + 1.0, x1) - max(float(sx), x0)
                        if wx <= 0.0:
                            continue
                        w = wx * wy
                        p = row_off + sx * 4
                        a = src[p + 3] / 255.0
                        wr += src[p] * a * w
                        wg += src[p + 1] * a * w
                        wb += src[p + 2] * a * w
                        wa += a * w
                        wtot += w
                idx = (dy * dst_w + dx) * 4
                if wtot > 0.0 and wa > 1e-6:
                    out[idx] = min(255, max(0, round(wr / wa)))
                    out[idx + 1] = min(255, max(0, round(wg / wa)))
                    out[idx + 2] = min(255, max(0, round(wb / wa)))
                    out[idx + 3] = min(255, max(0, round(255.0 * wa / wtot)))
    else:
        for dy in range(dst_h):
            fy = (dy + 0.5) * scale_y - 0.5
            y0 = max(0, min(sh - 1, int(math.floor(fy))))
            y1 = max(0, min(sh - 1, y0 + 1))
            ty = max(0.0, min(1.0, fy - y0))
            for dx in range(dst_w):
                fx = (dx + 0.5) * scale_x - 0.5
                x0 = max(0, min(sw - 1, int(math.floor(fx))))
                x1 = max(0, min(sw - 1, x0 + 1))
                tx = max(0.0, min(1.0, fx - x0))
                w00 = (1.0 - tx) * (1.0 - ty)
                w10 = tx * (1.0 - ty)
                w01 = (1.0 - tx) * ty
                w11 = tx * ty
                p00 = (y0 * sw + x0) * 4
                p10 = (y0 * sw + x1) * 4
                p01 = (y1 * sw + x0) * 4
                p11 = (y1 * sw + x1) * 4
                wr = wg = wb = wa = 0.0
                for p, w in ((p00, w00), (p10, w10), (p01, w01), (p11, w11)):
                    a = src[p + 3] / 255.0
                    wr += src[p] * a * w
                    wg += src[p + 1] * a * w
                    wb += src[p + 2] * a * w
                    wa += a * w
                idx = (dy * dst_w + dx) * 4
                if wa > 1e-6:
                    out[idx] = min(255, max(0, round(wr / wa)))
                    out[idx + 1] = min(255, max(0, round(wg / wa)))
                    out[idx + 2] = min(255, max(0, round(wb / wa)))
                    out[idx + 3] = min(255, max(0, round(255.0 * wa)))
    return RgbaImage(dst_w, dst_h, bytes(out))


# ---------------------------------------------------------------------------
# Icon specification parsing & validation
# ---------------------------------------------------------------------------


def parse_hex_color(raw: str) -> int:
    """Parse '#RRGGBB' or 'RRGGBB' into a 24-bit int 0xRRGGBB."""
    s = raw.strip().lstrip("#")
    if len(s) != 6 or any(ch not in "0123456789abcdefABCDEF" for ch in s):
        raise ValueError(f"Invalid hex color {raw!r} (expected #RRGGBB)")
    return int(s, 16)


def resolve_icon_spec(icon: str | RgbaImage | Path | None, fallback_index: int = 0) -> str | RgbaImage:
    """Normalize and validate an icon spec (preset name, 'preset:...', 'circle:#RRGGBB', or PNG/BMP path)."""
    if isinstance(icon, RgbaImage):
        return icon
    if icon is None or (isinstance(icon, str) and not icon.strip()):
        return DEFAULT_ICON_CYCLE[fallback_index % len(DEFAULT_ICON_CYCLE)]
    if isinstance(icon, Path):
        return decode_icon_file(icon)
    raw = icon.strip()
    lower = raw.lower()
    if lower.startswith("preset:"):
        key = lower[len("preset:") :].strip()
        if key in CIRCLE_PRESETS or key in GLYPH_PRESETS:
            return key
        if key.startswith("circle:"):
            parse_hex_color(key[len("circle:") :])
            return f"circle:#{parse_hex_color(key[len('circle:') :]):06x}"
        raise ValueError(f"Unknown icon preset: {key!r} (known: {', '.join(ALL_ICON_PRESETS)})")
    if lower in CIRCLE_PRESETS or lower in GLYPH_PRESETS:
        return lower
    if lower.startswith("circle:"):
        col = parse_hex_color(raw[len("circle:") :])
        return f"circle:#{col:06x}"
    p = Path(raw)
    if p.is_file():
        return decode_icon_file(p)
    raise ValueError(
        f"Unknown icon preset or missing file: {raw!r} "
        f"(use one of {', '.join(ALL_ICON_PRESETS)}, circle:#RRGGBB, or a .png/.bmp path)"
    )


# ---------------------------------------------------------------------------
# Custom POI loaders: CSV, GPX, GeoJSON
# ---------------------------------------------------------------------------


def _parse_float(val: str) -> float | None:
    s = val.strip().replace(",", ".") if (val.count(",") == 1 and "." not in val) else val.strip()
    try:
        v = float(s)
    except ValueError:
        return None
    return v if math.isfinite(v) else None


def _validate_coord(lat: float, lon: float) -> bool:
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _decode_text(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


_CSV_NAME_COLS = ("name", "title", "label", "bezeichnung", "poi", "description", "desc")
_CSV_LAT_COLS = ("lat", "latitude", "breitengrad", "breite", "y")
_CSV_LON_COLS = ("lon", "lng", "long", "longitude", "laengengrad", "längengrad", "laenge", "länge", "x")
_CSV_CAT_COLS = ("category", "cat", "group", "kategorie", "gruppe", "type")
_CSV_PHONE_COLS = ("phone", "tel", "telephone", "telefon", "nummer")
_CSV_ADDR_COLS = ("street", "address", "addr", "adresse", "strasse", "straße")


def _parse_csv_pois(data: bytes) -> list[CustomPoiEntry]:
    text = _decode_text(data)
    lines = [ln for ln in text.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    if not lines:
        return []
    first = lines[0]
    counts = {",": first.count(","), ";": first.count(";"), "\t": first.count("\t")}
    delim = max(counts, key=lambda k: counts[k])
    if counts[delim] == 0:
        delim = ","

    reader = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    if not reader:
        return []

    header = [c.strip().lower() for c in reader[0]]

    def _find_col(candidates: tuple[str, ...]) -> int | None:
        for cand in candidates:
            if cand in header:
                return header.index(cand)
        return None

    lat_idx = _find_col(_CSV_LAT_COLS)
    lon_idx = _find_col(_CSV_LON_COLS)
    name_idx = _find_col(_CSV_NAME_COLS)
    cat_idx = _find_col(_CSV_CAT_COLS)
    phone_idx = _find_col(_CSV_PHONE_COLS)
    addr_idx = _find_col(_CSV_ADDR_COLS)

    start_row = 1
    if lat_idx is None or lon_idx is None:
        # Check headerless format: name,lat,lon or lon,lat,name
        row0 = reader[0]
        if len(row0) >= 3:
            f0, f1, f2 = _parse_float(row0[0]), _parse_float(row0[1]), _parse_float(row0[2])
            if f0 is None and f1 is not None and f2 is not None and _validate_coord(f1, f2):
                name_idx, lat_idx, lon_idx = 0, 1, 2
                start_row = 0
            elif f0 is not None and f1 is not None and f2 is None and _validate_coord(f1, f0):
                lon_idx, lat_idx, name_idx = 0, 1, 2
                start_row = 0
            elif f0 is not None and f1 is not None and f2 is None and _validate_coord(f0, f1):
                lat_idx, lon_idx, name_idx = 0, 1, 2
                start_row = 0
        if lat_idx is None or lon_idx is None:
            raise ValueError(
                "CSV must have lat/lon columns (e.g. name,lat,lon[,category][,phone][,street])"
            )

    entries: list[CustomPoiEntry] = []
    for row_num, row in enumerate(reader[start_row:], start=start_row + 1):
        if not row or max(lat_idx, lon_idx) >= len(row):
            continue
        lat = _parse_float(row[lat_idx])
        lon = _parse_float(row[lon_idx])
        if lat is None or lon is None or not _validate_coord(lat, lon):
            continue
        name = row[name_idx].strip() if (name_idx is not None and name_idx < len(row)) else ""
        if not name:
            name = f"POI {row_num}"
        addr = row[addr_idx].strip() if (addr_idx is not None and addr_idx < len(row)) else None
        phone = row[phone_idx].strip() if (phone_idx is not None and phone_idx < len(row)) else None
        cat = row[cat_idx].strip() if (cat_idx is not None and cat_idx < len(row)) else None
        entries.append(
            CustomPoiEntry(
                name=name,
                lat=lat,
                lon=lon,
                address=addr or None,
                phone=phone or None,
                category=cat or None,
            )
        )
    return entries


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower() if "}" in tag else tag.lower()


def _parse_gpx_pois(data: bytes) -> list[CustomPoiEntry]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError as exc:
        raise ValueError(f"Invalid GPX XML: {exc}") from exc

    entries: list[CustomPoiEntry] = []
    idx = 0
    for elem in root.iter():
        if _local_tag(elem.tag) != "wpt":
            continue
        idx += 1
        lat_s = elem.attrib.get("lat")
        lon_s = elem.attrib.get("lon")
        if lat_s is None or lon_s is None:
            continue
        lat = _parse_float(lat_s)
        lon = _parse_float(lon_s)
        if lat is None or lon is None or not _validate_coord(lat, lon):
            continue
        name = ""
        addr: str | None = None
        phone: str | None = None
        cat: str | None = None
        for child in elem:
            ctag = _local_tag(child.tag)
            txt = (child.text or "").strip()
            if not txt:
                continue
            if ctag == "name" and not name:
                name = txt
            elif ctag in ("desc", "cmt") and addr is None:
                addr = txt[:60]
            elif ctag == "type" and cat is None:
                cat = txt
            elif ctag in ("phone", "tel") and phone is None:
                phone = txt
        entries.append(
            CustomPoiEntry(
                name=name or f"Waypoint {idx}",
                lat=lat,
                lon=lon,
                address=addr,
                phone=phone,
                category=cat,
            )
        )
    return entries


def _parse_geojson_pois(data: bytes) -> list[CustomPoiEntry]:
    try:
        obj = json.loads(_decode_text(data))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid GeoJSON: {exc}") from exc
    if not isinstance(obj, dict):
        raise ValueError("GeoJSON root must be an object")

    gtype = obj.get("type")
    if gtype == "FeatureCollection":
        raw_features = obj.get("features")
        if raw_features is None:
            features = []
        elif isinstance(raw_features, list):
            features = raw_features
        else:
            raise ValueError("GeoJSON features must be a list")
    elif gtype == "Feature":
        features = [obj]
    else:
        raise ValueError(f"Unsupported GeoJSON type: {gtype!r} (expected FeatureCollection or Feature)")

    entries: list[CustomPoiEntry] = []
    for idx, feat in enumerate(features, start=1):
        if not isinstance(feat, dict):
            continue
        geom = feat.get("geometry")
        if not isinstance(geom, dict) or geom.get("type") != "Point":
            continue
        coords = geom.get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            continue
        try:
            lon = float(coords[0])
            lat = float(coords[1])
        except (TypeError, ValueError):
            continue
        if not _validate_coord(lat, lon):
            continue
        props = feat.get("properties") if isinstance(feat.get("properties"), dict) else {}
        lower_props = {str(k).lower(): v for k, v in props.items() if v is not None}

        def _pick(keys: tuple[str, ...]) -> str | None:
            for k in keys:
                v = lower_props.get(k)
                if v is not None and str(v).strip():
                    return str(v).strip()
            return None

        name = _pick(_CSV_NAME_COLS) or f"POI {idx}"
        addr = _pick(_CSV_ADDR_COLS)
        phone = _pick(_CSV_PHONE_COLS)
        cat = _pick(_CSV_CAT_COLS)
        entries.append(
            CustomPoiEntry(
                name=name,
                lat=lat,
                lon=lon,
                address=addr,
                phone=phone,
                category=cat,
            )
        )
    return entries


def load_custom_pois_bytes(data: bytes, filename: str) -> list[CustomPoiEntry]:
    """Parse custom POIs from raw CSV, GPX, or GeoJSON bytes based on filename extension or content."""
    ext = Path(filename).suffix.lower()
    if ext == ".gpx":
        return _parse_gpx_pois(data)
    if ext in (".geojson", ".json"):
        return _parse_geojson_pois(data)
    if ext in (".csv", ".tsv", ".txt"):
        return _parse_csv_pois(data)
    # Content sniffing fallback
    head = data.lstrip()[:64]
    if head.startswith(b"{") or head.startswith(b"["):
        return _parse_geojson_pois(data)
    if head.startswith(b"<"):
        return _parse_gpx_pois(data)
    return _parse_csv_pois(data)


def load_custom_pois(path: str | Path) -> list[CustomPoiEntry]:
    """Load custom POIs from a .csv, .gpx, or .geojson file."""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(f"Custom POI file not found: {p}")
    return load_custom_pois_bytes(p.read_bytes(), p.name)


# ---------------------------------------------------------------------------
# CLI spec parsing & dataset merging
# ---------------------------------------------------------------------------


def _split_cli_spec(spec: str) -> tuple[str, str | None, str | None]:
    """Split 'PATH[:NAME[:ICON]]' while preserving Windows drive prefixes like 'C:\\...'."""
    # Protect Windows drive letter (e.g. C:\ or C:/) by scanning for colons outside index 1
    parts: list[str] = []
    cur: list[str] = []
    i = 0
    n = len(spec)
    while i < n:
        ch = spec[i]
        if ch == ":" and len(parts) < 2:
            # Keep Windows drive letter 'X:\' or 'X:/' intact in the first segment
            if not parts and i == 1 and spec[0].isalpha() and i + 1 < n and spec[i + 1] in ("\\", "/"):
                cur.append(ch)
            else:
                parts.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
        i += 1
    parts.append("".join(cur))
    path_s = parts[0].strip()
    name_s = parts[1].strip() if len(parts) >= 2 and parts[1].strip() else None
    icon_s = parts[2].strip() if len(parts) >= 3 and parts[2].strip() else None
    return path_s, name_s, icon_s


def load_custom_poi_set(
    path: str | Path,
    *,
    name: str | None = None,
    icon: str | RgbaImage | Path | None = None,
    index: int = 0,
) -> CustomPoiSet:
    """Load a single CustomPoiSet from a file path, validating its icon and assigning its category code."""
    p = Path(path)
    pois = load_custom_pois(p)
    if not pois:
        raise ValueError(f"No valid POIs found in {p}")
    cat_name = (name or p.stem.replace("_", " ").replace("-", " ").strip() or f"Custom {index + 1}")[:40]
    resolved_icon = resolve_icon_spec(icon, fallback_index=index)
    return CustomPoiSet(
        name=cat_name,
        pois=pois,
        ctgy=custom_category_code(index),
        icon=resolved_icon,
        source_path=str(p),
    )


def parse_custom_poi_cli_specs(
    specs: Sequence[str] = (),
    *,
    single_path: Path | None = None,
    single_name: str | None = None,
    single_icon: str | None = None,
) -> list[CustomPoiSet]:
    """Parse CLI --custom-poi and --custom-pois flags into validated CustomPoiSet objects."""
    raw_items: list[tuple[Path, str | None, str | None]] = []
    if single_path is not None:
        raw_items.append((single_path, single_name, single_icon))
    for spec in specs:
        path_s, name_s, icon_s = _split_cli_spec(spec)
        if not path_s:
            raise ValueError(f"Empty path in --custom-poi {spec!r}")
        raw_items.append((Path(path_s), name_s, icon_s))
    if len(raw_items) > MAX_CUSTOM_CATEGORIES:
        raise ValueError(f"At most {MAX_CUSTOM_CATEGORIES} custom POI sets are supported (got {len(raw_items)})")
    return [
        load_custom_poi_set(p, name=nm, icon=ic, index=i)
        for i, (p, nm, ic) in enumerate(raw_items)
    ]


def merge_custom_pois(dataset: OsmDataset, custom_sets: Sequence[CustomPoiSet]) -> list[CustomPoiSet]:
    """Assign category codes to custom POI sets, append PoiFeatures to dataset.pois, and attach metadata."""
    from osm2rnse.osm_reader import PoiFeature

    if len(custom_sets) > MAX_CUSTOM_CATEGORIES:
        raise ValueError(f"At most {MAX_CUSTOM_CATEGORIES} custom POI sets are supported (got {len(custom_sets)})")
    assigned: list[CustomPoiSet] = []
    for idx, cset in enumerate(custom_sets):
        ctgy = custom_category_code(idx)
        s = CustomPoiSet(
            name=cset.name[:40],
            pois=list(cset.pois),
            ctgy=ctgy,
            icon=cset.icon,
            source_path=cset.source_path,
        )
        assigned.append(s)
        for entry in s.pois:
            dataset.pois.append(
                PoiFeature(
                    lon=entry.lon,
                    lat=entry.lat,
                    name=entry.name,
                    ctgy=ctgy,
                    address=entry.address,
                    phone=entry.phone,
                )
            )
    dataset.custom_poi_sets = assigned  # type: ignore[attr-defined]
    return assigned


def icon_preview_data_url(png_bytes: bytes) -> str:
    """Wrap raw PNG bytes into a data:image/png;base64,... URL for inline HTML previews."""
    return "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
