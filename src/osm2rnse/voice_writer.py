"""VOICEDAT.KWI: spoken guidance prompts for the RNS-E, built from ordinary WAV files.

Codec: CD-ROM XA ADPCM, 4 bits, mono, 18.9 kHz ("level C") without the CD sector framing.
A sound group is 128 bytes (16 parameter bytes, 112 data bytes) and holds 8 units of 28
samples. Clips are padded to whole frames of 18 sound groups. See docs/formats/VOICEDAT_KWI.md.
"""

from __future__ import annotations

import io
import math
import struct
import wave
from array import array
from collections.abc import Mapping, Sequence
from pathlib import Path

SAMPLE_RATE = 18_900
GROUP_BYTES = 128
GROUP_SAMPLES = 224
FRAME_BYTES = 18 * GROUP_BYTES
FRAME_SAMPLES = 18 * GROUP_SAMPLES
MAX_CLIP_BYTES = 0xFFFF * 2 // FRAME_BYTES * FRAME_BYTES  # segment length is a u16 word count

LANG_ENGLISH = 1
LANG_GERMAN = 3

# Medium ID every ALLDATA.KWI of this project starts with; the unit compares the two.
DEFAULT_MID = bytes.fromhex("170af00004bc780000000722")

_UNIT_SAMPLES = 28
_FILTERS = ((0, 0), (60, 0), (115, -52), (98, -55))  # predictor weights / 64
_SECTOR = 2048
_LANG_GROUPS = 8


def _clamp16(v: int) -> int:
    return -32768 if v < -32768 else 32767 if v > 32767 else v


def _encode_unit(pcm: Sequence[int], p1: int, p2: int) -> tuple[int, list[int], int, int]:
    """Best (parameter byte, nibbles, last sample, sample before) for 28 samples."""
    best = None
    for f, (k0, k1) in enumerate(_FILTERS):
        a, b, peak = p1, p2, 0
        for s in pcm:
            peak = max(peak, abs(s - ((k0 * a + k1 * b + 32) >> 6)))
            a, b = s, a
        shift = 0
        while shift < 12 and peak > (7 << shift):
            shift += 1
        # The predictor runs on decoded samples, so the next finer step can win too.
        for sh in {shift, max(shift - 1, 0)}:
            a, b, err, nibbles = p1, p2, 0, []
            for s in pcm:
                pred = (k0 * a + k1 * b + 32) >> 6
                q = (s - pred + ((1 << sh) >> 1)) >> sh
                q = -8 if q < -8 else 7 if q > 7 else q
                a, b = _clamp16(pred + (q << sh)), a
                err += (s - a) ** 2
                nibbles.append(q & 15)
            if best is None or err < best[0]:
                best = (err, f << 4 | (12 - sh), nibbles, a, b)
    assert best is not None
    return best[1:]


def encode_adpcm(pcm: Sequence[int]) -> bytes:
    """Encode 16-bit mono samples at 18.9 kHz, padded with silence to whole frames."""
    n_frames = max(1, -(-len(pcm) // FRAME_SAMPLES))
    if n_frames * FRAME_BYTES > MAX_CLIP_BYTES:
        raise ValueError(f"Clip too long: {len(pcm) / SAMPLE_RATE:.1f} s, at most "
                         f"{MAX_CLIP_BYTES // GROUP_BYTES * GROUP_SAMPLES / SAMPLE_RATE:.1f} s")
    samples = [*pcm, *[0] * (n_frames * FRAME_SAMPLES - len(pcm))]
    out = bytearray(n_frames * FRAME_BYTES)
    p1 = p2 = 0
    for unit in range(len(samples) // _UNIT_SAMPLES):
        group, u = unit // 8 * GROUP_BYTES, unit % 8
        start = unit * _UNIT_SAMPLES
        param, nibbles, p1, p2 = _encode_unit(samples[start : start + _UNIT_SAMPLES], p1, p2)
        at = group + (4 if u < 4 else 8) + u % 4  # second copy of the parameters follows below
        out[at] = param
        out[at + (-4 if u < 4 else 4)] = param
        for i, q in enumerate(nibbles):
            out[group + 16 + 4 * i + (u >> 1)] |= q << 4 if u & 1 else q
    return bytes(out)


def decode_adpcm(data: bytes) -> array:
    """Decode sound groups to 16-bit mono samples at 18.9 kHz."""
    if len(data) % GROUP_BYTES:
        raise ValueError("ADPCM data must consist of 128-byte sound groups")
    out = array("h")
    p1 = p2 = 0
    for group in range(0, len(data), GROUP_BYTES):
        for u in range(8):
            param = data[group + 4 + u]
            k0, k1 = _FILTERS[param >> 4 & 3]
            shift = max(0, 12 - (param & 15))
            for i in range(group + 16 + (u >> 1), group + GROUP_BYTES, 4):
                q = data[i] >> 4 if u & 1 else data[i] & 15
                p1, p2 = _clamp16((((q ^ 8) - 8) << shift) + ((k0 * p1 + k1 * p2 + 32) >> 6)), p1
                out.append(p1)
    return out


def resample(pcm: Sequence[int], src_rate: int, dst_rate: int = SAMPLE_RATE) -> array:
    """Band-limited resampling (Hann-windowed sinc, 16 zero crossings)."""
    if src_rate <= 0 or dst_rate <= 0:
        raise ValueError("Sample rates must be positive")
    if src_rate == dst_rate:
        return array("h", pcm)
    cutoff = min(1.0, dst_rate / src_rate)
    half = 8 / cutoff
    out = array("h")
    for n in range(len(pcm) * dst_rate // src_rate):
        t = n * src_rate / dst_rate
        acc = norm = 0.0
        for i in range(max(0, math.ceil(t - half)), min(len(pcm), math.floor(t + half) + 1)):
            x = (t - i) * cutoff
            w = (math.sin(math.pi * x) / (math.pi * x) if x else 1.0) * (0.5 + 0.5 * math.cos(math.pi * x / 8))
            acc += w * pcm[i]
            norm += w
        out.append(_clamp16(round(acc / norm)))
    return out


def encode_wav(wav: str | Path | bytes) -> bytes:
    """Encode a 16-bit mono PCM WAV (path or file content) of any sample rate."""
    with wave.open(io.BytesIO(wav) if isinstance(wav, bytes) else str(wav), "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError("Voice clips must be 16-bit mono PCM WAV files")
        raw, rate = w.readframes(w.getnframes()), w.getframerate()
    return encode_adpcm(resample(struct.unpack(f"<{len(raw) // 2}h", raw), rate))


def build_voicedat_kwi(
    clips: Mapping[int, bytes],
    lang: int = LANG_GERMAN,
    mid: bytes = DEFAULT_MID,
) -> bytes:
    """Build a VOICEDAT.KWI with one language from {24-bit phrase ID: ADPCM clip}.

    The unit picks a language group by position, from its menu language, and does not look at
    the language code. All groups therefore share one directory: the clips are spoken whatever
    menu language is set. IDs left out are simply not spoken, so a sparse table is fine.
    """
    if not clips:
        raise ValueError("VOICEDAT.KWI needs at least one clip")
    if len(mid) != 12:
        raise ValueError("Medium ID must be 12 bytes")
    if not 0 < lang < 256:
        raise ValueError(f"Invalid language code {lang}")
    for key, data in clips.items():
        if not 0 < key < 1 << 24:
            raise ValueError(f"Phrase ID {key:#x} does not fit 24 bits")
        if not data or len(data) % FRAME_BYTES or len(data) > MAX_CLIP_BYTES:
            raise ValueError(f"Clip {key:#08x} is not 1..{MAX_CLIP_BYTES // FRAME_BYTES} whole ADPCM frames")
    if len(clips) > 0xFFFF:
        raise ValueError("Too many clips for one language")

    head = 6 + _LANG_GROUPS * (2 + 26)  # file header, then a record count and one record a group
    dir_bytes = head + 12 * len(clips)
    pos = -(-dir_bytes // 128) * 128
    group = struct.pack(">H12sHHHII", 1, mid, 0x10, 0x14, len(clips), head // 2, 6 * len(clips))
    directory = bytearray(struct.pack(">IH", dir_bytes // 2, _LANG_GROUPS) + _LANG_GROUPS * group)
    payload = bytearray()
    for key in sorted(clips):
        directory += struct.pack(">IHIH", lang << 24 | key, 1, pos // 2, len(clips[key]) // 2)
        payload += clips[key]
        pos += len(clips[key])
    out = directory.ljust(-(-dir_bytes // 128) * 128, b"\0") + payload
    # The unit reads whole sectors behind the last clip, too.
    return bytes(out.ljust(-(-len(out) // _SECTOR) * _SECTOR + _SECTOR, b"\0"))


def append_signpost_clips(
    voicedat: bytes,
    signpost_clips: Mapping[str, bytes],
) -> tuple[bytes, dict[str, tuple[int, int]]]:
    """Append ADPCM spoken signpost destination clips to ``VOICEDAT.KWI`` and return ``{name: (dsa, sz32)}``.

    The RNS-E addresses spoken signpost destination clips directly from ``ALLDATA.KWI`` Route Guidance
    (``RG``) frames using ``(DSA, size_32B)`` into ``VOICEDAT.KWI`` past the standard phrase section.
    """
    if not signpost_clips:
        return voicedat, {}
    out = bytearray(voicedat)
    # Strip trailing empty sector padding down to 128-byte boundary, keep at least 128-byte alignment
    pad = (-len(out)) % 128
    if pad:
        out.extend(b"\x00" * pad)
    voice_map: dict[str, tuple[int, int]] = {}
    for name in sorted(signpost_clips):
        data = signpost_clips[name]
        if not data or len(data) % FRAME_BYTES or len(data) > MAX_CLIP_BYTES:
            raise ValueError(f"Signpost clip {name!r} is not 1..{MAX_CLIP_BYTES // FRAME_BYTES} whole ADPCM frames")
        pos = len(out)
        dsa = ((pos // _SECTOR) << 8) | ((pos % _SECTOR) // 32)
        sz32 = len(data) // 32
        voice_map[name] = (dsa, sz32)
        out.extend(data)
    # Trailing zero sector so whole-sector reads at EOF never overrun
    out = out.ljust(-(-len(out) // _SECTOR) * _SECTOR + _SECTOR, b"\0")
    return bytes(out), voice_map


def link_voicedat(alldata: bytes, voicedat: bytes) -> bytes:
    """Enter VOICEDAT.KWI into the management table of ALLDATA.KWI; the unit finds it only there."""
    dir_bytes = 2 * struct.unpack_from(">I", voicedat)[0]
    entry = struct.pack(">IH12s", 0, -(-dir_bytes // 32), b"VOICEDAT.KWI")
    at = _SECTOR + 6 * len(entry)
    return alldata[:at] + entry + alldata[at + len(entry) :]
