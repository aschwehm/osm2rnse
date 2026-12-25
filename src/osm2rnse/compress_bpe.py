"""Pure-Python EXPBPE (Philip Gage BPE) compressor and 05.CMP / BCMP builder."""

from __future__ import annotations

import os
import struct
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from typing import Sequence

SECTOR_SIZE = 2048
BCMP_BLOCK_SIZE = 65536
DEFAULT_SUBCHUNK_SIZE = 2048
MAX_COMP_BLOCK_BYTES = 65535
MAX_STACK_DEPTH = 128  # APM 0x01c2eb28 stack buffer is 256 bytes


@dataclass(frozen=True)
class CompressedFileData:
    """Result of compressing (or passing through) a single KIWI/IDX file."""

    name: str
    compressed: bool
    data: bytes
    uncomp_bytes: int
    n_blocks: int
    last_block_bytes: int
    block_sector_offsets: tuple[int, ...]
    block_comp_sizes: tuple[int, ...]


def decode_expbpe(src: bytes, expected_len: int | None = None) -> bytes:
    """Decode an EXPBPE block matching RNS-E 193 APM 0x01c2eb28."""
    out = bytearray()
    pos = 0
    n = len(src)
    while pos < n:
        left = list(range(256))
        right = list(range(256))
        c = 0
        while c < 256:
            if pos >= n:
                raise ValueError("Truncated EXPBPE pair table")
            count = src[pos]
            pos += 1
            if count > 127:
                c += count - 127
                count = 0
            if c == 256:
                break
            if c > 256:
                raise ValueError(f"EXPBPE pair table overflow after skip: c={c}")
            for _ in range(count + 1):
                if c >= 256:
                    raise ValueError(f"EXPBPE pair table overflow inside run: c={c}")
                if pos >= n:
                    raise ValueError("Truncated EXPBPE pair entry")
                lc = src[pos]
                pos += 1
                left[c] = lc
                if lc != c:
                    if pos >= n:
                        raise ValueError("Truncated EXPBPE right entry")
                    right[c] = src[pos]
                    pos += 1
                c += 1
        if pos + 2 > n:
            raise ValueError("Truncated EXPBPE chunk length")
        chunk_len = (src[pos] << 8) | src[pos + 1]
        pos += 2
        if pos + chunk_len > n:
            raise ValueError(f"Truncated EXPBPE chunk data: need {chunk_len}, have {n - pos}")
        stack: list[int] = []
        for b in src[pos : pos + chunk_len]:
            stack.append(b)
            while stack:
                tok = stack.pop()
                lt = left[tok]
                if lt == tok:
                    out.append(tok)
                else:
                    stack.append(right[tok])
                    stack.append(lt)
        pos += chunk_len
        if expected_len is not None and len(out) >= expected_len:
            break
    return bytes(out)


def _encode_pair_table(left: list[int], right: list[int]) -> bytes:
    """Encode 256-entry pair table using RNS-E 193 EXPBPE skip/run coding."""
    tbl = bytearray()
    c = 0
    while c < 256:
        if left[c] == c:
            skip = 1
            while skip < 127 and c + skip < 256 and left[c + skip] == c + skip:
                skip += 1
            tbl.append(127 + skip)
            c += skip
            if c >= 256:
                break
            tbl.append(left[c])
            if left[c] != c:
                tbl.append(right[c])
            c += 1
        else:
            run = 0
            while run < 128 and c + run < 256 and left[c + run] != c + run:
                run += 1
            tbl.append(run - 1)
            for j in range(c, c + run):
                tbl.append(left[j])
                if left[j] != j:
                    tbl.append(right[j])
            c += run
    return bytes(tbl)


_LITERAL_PAIR_TABLE = b"\xfe\x7f\xfe\xff"


def _literal_subchunk(raw: bytes) -> bytes:
    if len(raw) > 65535:
        raise ValueError(f"Literal subchunk exceeds 65535 bytes: {len(raw)}")
    return _LITERAL_PAIR_TABLE + struct.pack(">H", len(raw)) + raw


def _compress_subchunk(raw: bytes, max_pairs: int = 128) -> bytes:
    """Compress a <=65535-byte subchunk with greedy batch BPE, falling back to literal run."""
    if not raw:
        return _literal_subchunk(raw)

    used = set(raw)
    unused = [c for c in range(256) if c not in used]
    if not unused:
        return _literal_subchunk(raw)

    buf = raw
    left = list(range(256))
    right = list(range(256))
    depth = [0] * 256
    u_idx = 0
    n_unused = len(unused)
    pairs_added = 0

    while u_idx < n_unused and pairs_added < max_pairs and len(buf) >= 4:
        counts = Counter(zip(buf, buf[1:]))
        batch: list[tuple[int, int]] = []
        busy: set[int] = set()
        for (a, b), cnt in counts.most_common(32):
            if cnt <= 3:
                break
            if a in busy or b in busy:
                continue
            if max(depth[a], depth[b]) + 1 > MAX_STACK_DEPTH:
                continue
            batch.append((a, b))
            busy.add(a)
            busy.add(b)
            if (
                len(batch) >= 8
                or u_idx + len(batch) >= n_unused
                or pairs_added + len(batch) >= max_pairs
            ):
                break
        if not batch:
            break

        any_replaced = False
        for a, b in batch:
            sym = unused[u_idx]
            new_buf = buf.replace(bytes((a, b)), bytes((sym,)))
            if len(buf) - len(new_buf) <= 3:
                continue
            buf = new_buf
            left[sym] = a
            right[sym] = b
            depth[sym] = max(depth[a], depth[b]) + 1
            u_idx += 1
            pairs_added += 1
            any_replaced = True
        if not any_replaced:
            break

    if pairs_added == 0:
        return _literal_subchunk(raw)

    tbl = _encode_pair_table(left, right)
    out = tbl + struct.pack(">H", len(buf)) + buf
    if len(out) >= 6 + len(raw):
        return _literal_subchunk(raw)
    return out


def compress_expbpe_block(block: bytes, subchunk_size: int = DEFAULT_SUBCHUNK_SIZE) -> bytes:
    """Compress a <=64 KiB block using EXPBPE subchunks."""
    if not block:
        return b""
    if len(block) > BCMP_BLOCK_SIZE:
        raise ValueError(f"Block exceeds {BCMP_BLOCK_SIZE} bytes: {len(block)}")

    out = bytearray()
    for off in range(0, len(block), subchunk_size):
        out.extend(_compress_subchunk(block[off : off + subchunk_size]))

    if len(out) <= MAX_COMP_BLOCK_BYTES:
        return bytes(out)

    # Fallback: try alternative subchunk sizes or single literal chunk when <= 65529 bytes
    if len(block) <= 65529:
        return _literal_subchunk(block)

    for alt_cs in (4096, 8192, 16384):
        if alt_cs == subchunk_size:
            continue
        alt = bytearray()
        for off in range(0, len(block), alt_cs):
            alt.extend(_compress_subchunk(block[off : off + alt_cs]))
        if len(alt) <= MAX_COMP_BLOCK_BYTES:
            return bytes(alt)

    # Still valid EXPBPE (two literal subchunks); compress_file_expbpe will fall back to uncompressed
    return _literal_subchunk(block[:32768]) + _literal_subchunk(block[32768:])


def _compress_block_worker(args: tuple[bytes, int]) -> bytes:
    block, subchunk_size = args
    return compress_expbpe_block(block, subchunk_size=subchunk_size)


def compress_file_expbpe(
    name: str,
    raw_data: bytes,
    subchunk_size: int = DEFAULT_SUBCHUNK_SIZE,
    workers: int | None = None,
    pad_if_64k_multiple: bool = True,
) -> CompressedFileData:
    """Compress a file into 2048-B sector-aligned 64-KiB EXPBPE blocks for 05.CMP/BCMP."""
    clean_name = name.lstrip("/")
    if not raw_data:
        return CompressedFileData(
            name=clean_name,
            compressed=False,
            data=raw_data,
            uncomp_bytes=0,
            n_blocks=0,
            last_block_bytes=0,
            block_sector_offsets=(),
            block_comp_sizes=(),
        )

    payload = raw_data
    if pad_if_64k_multiple and len(payload) % BCMP_BLOCK_SIZE == 0:
        payload = payload + (b"\x00" * SECTOR_SIZE)

    blocks = [
        payload[off : off + BCMP_BLOCK_SIZE]
        for off in range(0, len(payload), BCMP_BLOCK_SIZE)
    ]

    if workers is None:
        workers = min(len(blocks), os.cpu_count() or 1)

    comp_blocks: list[bytes]
    if len(blocks) >= 8 and workers > 1:
        try:
            with ProcessPoolExecutor(max_workers=workers) as pool:
                comp_blocks = list(
                    pool.map(_compress_block_worker, [(blk, subchunk_size) for blk in blocks])
                )
        except (OSError, PermissionError):
            comp_blocks = [compress_expbpe_block(blk, subchunk_size=subchunk_size) for blk in blocks]
    else:
        comp_blocks = [compress_expbpe_block(blk, subchunk_size=subchunk_size) for blk in blocks]

    # BCMP stores u16 compressed byte size per block; fall back to uncompressed if any exceeds 65535
    if any(len(cb) > MAX_COMP_BLOCK_BYTES or len(cb) == 0 for cb in comp_blocks):
        return CompressedFileData(
            name=clean_name,
            compressed=False,
            data=raw_data,
            uncomp_bytes=len(raw_data),
            n_blocks=0,
            last_block_bytes=0,
            block_sector_offsets=(),
            block_comp_sizes=(),
        )

    out_stream = bytearray()
    sec_offsets: list[int] = []
    comp_sizes: list[int] = []
    cur_sec = 0
    for cb in comp_blocks:
        sec_offsets.append(cur_sec)
        comp_sizes.append(len(cb))
        out_stream.extend(cb)
        rem = len(cb) % SECTOR_SIZE
        if rem:
            out_stream.extend(b"\x00" * (SECTOR_SIZE - rem))
        cur_sec += (len(cb) + SECTOR_SIZE - 1) // SECTOR_SIZE

    return CompressedFileData(
        name=clean_name,
        compressed=True,
        data=bytes(out_stream),
        uncomp_bytes=len(payload),
        n_blocks=len(blocks),
        last_block_bytes=len(blocks[-1]),
        block_sector_offsets=tuple(sec_offsets),
        block_comp_sizes=tuple(comp_sizes),
    )


def decompress_bcmp_stream(
    comp_data: bytes,
    n_blocks: int,
    last_block_bytes: int,
    block_sector_offsets: Sequence[int],
    block_comp_sizes: Sequence[int],
) -> bytes:
    """Decompress a full BCMP-compressed file stream using its block table."""
    out = bytearray()
    for i in range(n_blocks):
        off = block_sector_offsets[i] * SECTOR_SIZE
        sz = block_comp_sizes[i]
        dec = decode_expbpe(comp_data[off : off + sz])
        exp = last_block_bytes if i == n_blocks - 1 else BCMP_BLOCK_SIZE
        if len(dec) != exp:
            raise ValueError(f"Block {i} decoded {len(dec)} bytes, expected {exp}")
        out.extend(dec)
    return bytes(out)


def build_05_cmp(entries: Sequence[CompressedFileData]) -> bytes:
    """Build 05.CMP header + 4-byte-aligned BCMP chunks compatible with RNS-E 193 APM."""
    ordered = sorted(entries, key=lambda e: e.name)
    count = len(ordered)

    # Calculate header size (4-byte aligned before first BCMP chunk)
    hdr_len = 4
    encoded_names: list[bytes] = []
    for e in ordered:
        nm = e.name.encode("ascii")
        encoded_names.append(nm)
        hdr_len += 8 + len(nm) + (len(nm) % 2)
    bcmp_base = (hdr_len + 3) & ~3

    bcmp_body = bytearray()
    bcmp_offs: list[int] = []
    for e in ordered:
        if not e.compressed:
            bcmp_offs.append(0)
            continue
        while len(bcmp_body) % 4:
            bcmp_body.append(0)
        bcmp_offs.append(bcmp_base + len(bcmp_body))
        bcmp_body.extend(b"BCMP")
        bcmp_body.extend(struct.pack(">IHH", e.n_blocks, e.n_blocks - 1, e.last_block_bytes))
        bcmp_body.extend(struct.pack(f">{e.n_blocks}I", *e.block_sector_offsets))
        bcmp_body.extend(struct.pack(f">{e.n_blocks}H", *e.block_comp_sizes))

    header = bytearray()
    header.extend(struct.pack(">I", count))
    for e, nm, boff in zip(ordered, encoded_names, bcmp_offs):
        flag = 1 if e.compressed else 0
        header.extend(struct.pack(">IHH", boff, flag, len(nm)))
        header.extend(nm)
        if len(nm) % 2:
            header.append(0)
    while len(header) < bcmp_base:
        header.append(0)

    return bytes(header + bcmp_body)
