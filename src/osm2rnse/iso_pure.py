"""Pure-Python plain ISO-9660 Level 1 writer (zero external dependencies, Linux + Windows)."""

from __future__ import annotations

import datetime as _dt
import shutil
import struct
from dataclasses import dataclass, field
from pathlib import Path

SECTOR_SIZE = 2048
MIN_DVD_SECTORS = 452_000


@dataclass
class _DirNode:
    name: str  # uppercase ISO name ("" for root)
    index: int = 1
    parent_index: int = 1
    lba: int = 0
    size: int = SECTOR_SIZE
    files: list[tuple[str, bytes]] = field(default_factory=list)
    subdirs: dict[str, _DirNode] = field(default_factory=dict)


def _both_u16(val: int) -> bytes:
    return struct.pack("<HH", val, ((val & 0xFF) << 8) | ((val >> 8) & 0xFF))


def _both_u32(val: int) -> bytes:
    be = struct.pack(">I", val)
    return struct.pack("<I", val) + be


def _dir_timestamp(now: _dt.datetime) -> bytes:
    return struct.pack(
        "BBBBBBb",
        max(0, min(255, now.year - 1900)),
        now.month,
        now.day,
        now.hour,
        now.minute,
        now.second,
        0,
    )


def _pvd_timestamp(now: _dt.datetime) -> bytes:
    return f"{now.year:04d}{now.month:02d}{now.day:02d}{now.hour:02d}{now.minute:02d}{now.second:02d}00".encode(
        "ascii"
    ) + b"\x00"


def _make_dir_record(
    ident: bytes,
    lba: int,
    size: int,
    is_dir: bool,
    ts7: bytes,
) -> bytes:
    rec_len = 33 + len(ident)
    if rec_len % 2:
        rec_len += 1
    rec = bytearray(rec_len)
    rec[0] = rec_len
    rec[1] = 0
    rec[2:10] = _both_u32(lba)
    rec[10:18] = _both_u32(size)
    rec[18:25] = ts7
    rec[25] = 0x02 if is_dir else 0x00
    rec[26] = 0
    rec[27] = 0
    rec[28:32] = _both_u16(1)
    rec[32] = len(ident)
    rec[33 : 33 + len(ident)] = ident
    return bytes(rec)


def _pack_dir_records(records: list[bytes]) -> bytes:
    buf = bytearray()
    sec_pos = 0
    for rec in records:
        if sec_pos + len(rec) > SECTOR_SIZE:
            buf.extend(b"\x00" * (SECTOR_SIZE - sec_pos))
            sec_pos = 0
        buf.extend(rec)
        sec_pos += len(rec)
    if sec_pos > 0:
        buf.extend(b"\x00" * (SECTOR_SIZE - sec_pos))
    if not buf:
        buf.extend(b"\x00" * SECTOR_SIZE)
    return bytes(buf)


def _normalize_iso_name(name: str, is_dir: bool) -> str:
    clean = name.strip().upper()
    if is_dir:
        return clean[:31]
    return clean


def build_pure_iso(
    files: dict[str, bytes],
    out_iso: str | Path,
    volume_id: str = "86271_V574D1",
    min_sectors: int = MIN_DVD_SECTORS,
    keep_dir: str | Path | None = None,
) -> Path:
    """Write a plain ISO-9660 Level 1 image (no Rock Ridge/Joliet) directly in pure Python.

    Ensures 05.CMP (if present) is placed at the lowest file LBA and PAD.BIN is placed last
    so total volume sectors >= min_sectors.
    """
    out_path = Path(out_iso)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    vol = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in volume_id.upper())[:32] or "86271_V574D1"

    # Build directory tree
    root = _DirNode(name="")
    file_entries: list[tuple[str, bytes]] = []
    for raw_path, data in files.items():
        norm = raw_path.lstrip("/").replace("\\", "/")
        parts = [p for p in norm.split("/") if p]
        if not parts:
            continue
        cur = root
        for dpart in parts[:-1]:
            dname = _normalize_iso_name(dpart, is_dir=True)
            if dname not in cur.subdirs:
                cur.subdirs[dname] = _DirNode(name=dname)
            cur = cur.subdirs[dname]
        fname = _normalize_iso_name(parts[-1], is_dir=False)
        cur.files.append((fname, data))
        full_norm = "/".join([*(p.upper() for p in parts[:-1]), fname])
        file_entries.append((full_norm, data))

    # Order physical file LBAs: 05.CMP first, normal files alphabetically, PAD.BIN last
    def _file_sort_key(item: tuple[str, bytes]) -> tuple[int, str]:
        p = item[0]
        if p == "05.CMP":
            return (0, p)
        if p == "PAD.BIN":
            return (2, p)
        return (1, p)

    ordered_files = sorted(file_entries, key=_file_sort_key)

    # Calculate data sectors + PAD.BIN sectors
    non_pad_secs = sum((len(data) + SECTOR_SIZE - 1) // SECTOR_SIZE for p, data in ordered_files if p != "PAD.BIN")
    pad_bytes_explicit = next((len(data) for p, data in ordered_files if p == "PAD.BIN"), None)

    # Breadth-first directory traversal for ECMA-119 Path Tables
    dirs_bfs: list[_DirNode] = []
    queue: list[_DirNode] = [root]
    while queue:
        node = queue.pop(0)
        node.index = len(dirs_bfs) + 1
        dirs_bfs.append(node)
        for sd_name in sorted(node.subdirs):
            sd = node.subdirs[sd_name]
            sd.parent_index = node.index
            queue.append(sd)

    now = _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
    ts7 = _dir_timestamp(now)
    ts17 = _pvd_timestamp(now)

    # An auto-generated PAD.BIN needs its root record counted in the directory size
    auto_pad = pad_bytes_explicit is None and min_sectors > 0
    if auto_pad:
        root.files.append(("PAD.BIN", b""))

    # Compute each directory's byte size using dummy LBA 0 first (record sizes don't depend on LBA)
    for d in dirs_bfs:
        dummy_recs = [
            _make_dir_record(b"\x00", 0, SECTOR_SIZE, True, ts7),
            _make_dir_record(b"\x01", 0, SECTOR_SIZE, True, ts7),
        ]
        items: list[tuple[str, bool, int]] = []
        for sd_name in sorted(d.subdirs):
            items.append((sd_name, True, SECTOR_SIZE))
        for fname, fdata in sorted(d.files, key=lambda x: x[0]):
            items.append((fname, False, len(fdata)))
        # Sort mixed entries by ISO identifier (ECMA-119 directory order)
        for name, is_dir, sz in sorted(items, key=lambda it: it[0]):
            ident = name.encode("ascii") if is_dir else f"{name};1".encode("ascii")
            dummy_recs.append(_make_dir_record(ident, 0, sz, is_dir, ts7))
        d.size = len(_pack_dir_records(dummy_recs))

    # Layout sectors:
    # 0..15: System area (zeros)
    # 16: PVD
    # 17: Volume Descriptor Set Terminator
    # 18..: Directories (in BFS order)
    cur_lba = 18
    for d in dirs_bfs:
        d.lba = cur_lba
        cur_lba += d.size // SECTOR_SIZE

    # Build Type-L and Type-M Path Tables
    pt_l = bytearray()
    pt_m = bytearray()
    for d in dirs_bfs:
        ident = b"\x00" if d is root else d.name.encode("ascii")
        pad = b"\x00" if (len(ident) % 2 == 1) else b""
        pt_l.extend(struct.pack("<BBIH", len(ident), 0, d.lba, d.parent_index) + ident + pad)
        pt_m.extend(struct.pack(">BBIH", len(ident), 0, d.lba, d.parent_index) + ident + pad)
    pt_size = len(pt_l)
    pt_sectors = max(1, (pt_size + SECTOR_SIZE - 1) // SECTOR_SIZE)
    pt_l_padded = bytes(pt_l).ljust(pt_sectors * SECTOR_SIZE, b"\x00")
    pt_m_padded = bytes(pt_m).ljust(pt_sectors * SECTOR_SIZE, b"\x00")

    l_path_lba = cur_lba
    cur_lba += pt_sectors
    m_path_lba = cur_lba
    cur_lba += pt_sectors

    # Assign file LBAs starting right after Path Tables
    files_start_lba = cur_lba
    if auto_pad:
        pad_secs = max(1, min_sectors - (files_start_lba + non_pad_secs))
        pad_size = pad_secs * SECTOR_SIZE
        has_pad = False
        ordered_with_pad = [(p, d) for p, d in ordered_files if p != "PAD.BIN"] + [("PAD.BIN", b"")]
    elif pad_bytes_explicit is None:
        pad_secs = 0
        pad_size = 0
        has_pad = True
        ordered_with_pad = ordered_files
    else:
        pad_secs = (pad_bytes_explicit + SECTOR_SIZE - 1) // SECTOR_SIZE
        pad_size = pad_bytes_explicit
        has_pad = True
        ordered_with_pad = ordered_files

    file_lba_map: dict[str, tuple[int, int]] = {}
    for path_key, data in ordered_with_pad:
        if path_key == "PAD.BIN":
            sz = pad_size
            secs = pad_secs
        else:
            sz = len(data)
            secs = max(1, (sz + SECTOR_SIZE - 1) // SECTOR_SIZE) if sz > 0 else 0
        file_lba_map[path_key] = (cur_lba, sz)
        cur_lba += secs

    total_sectors = max(cur_lba, min_sectors if not has_pad else cur_lba)

    # Map directory index -> node for ".." records and path reconstruction
    dir_by_index = {d.index: d for d in dirs_bfs}

    # Serialize directories with real LBAs
    dir_blobs: list[bytes] = []
    for d in dirs_bfs:
        parent = dir_by_index[d.parent_index]
        recs = [
            _make_dir_record(b"\x00", d.lba, d.size, True, ts7),
            _make_dir_record(b"\x01", parent.lba, parent.size, True, ts7),
        ]
        # Compute prefix path to resolve file LBAs
        prefix_parts: list[str] = []
        if d is not root:
            cur_d = d
            rev: list[str] = []
            while cur_d is not root:
                rev.append(cur_d.name)
                cur_d = dir_by_index[cur_d.parent_index]
            prefix_parts = list(reversed(rev))

        entries_meta: list[tuple[str, bool, int, int]] = []
        for sd_name in sorted(d.subdirs):
            sd = d.subdirs[sd_name]
            entries_meta.append((sd_name, True, sd.lba, sd.size))
        for fname, _fdata in d.files:
            full_key = "/".join([*prefix_parts, fname])
            flba, fsz = file_lba_map[full_key]
            entries_meta.append((fname, False, flba, fsz))

        for name, is_dir, elba, esz in sorted(entries_meta, key=lambda it: it[0]):
            ident = name.encode("ascii") if is_dir else f"{name};1".encode("ascii")
            recs.append(_make_dir_record(ident, elba, esz, is_dir, ts7))
        packed = _pack_dir_records(recs)
        assert len(packed) == d.size
        dir_blobs.append(packed)

    # Build Primary Volume Descriptor (LBA 16) and Terminator (LBA 17)
    pvd = bytearray(SECTOR_SIZE)
    pvd[0] = 1
    pvd[1:6] = b"CD001"
    pvd[6] = 1
    pvd[8:40] = b"OSM2RNSE".ljust(32, b" ")
    pvd[40:72] = vol.encode("ascii").ljust(32, b" ")
    pvd[80:88] = _both_u32(total_sectors)
    pvd[120:124] = _both_u16(1)
    pvd[124:128] = _both_u16(1)
    pvd[128:132] = _both_u16(SECTOR_SIZE)
    pvd[132:140] = _both_u32(pt_size)
    struct.pack_into("<II", pvd, 140, l_path_lba, 0)
    struct.pack_into(">II", pvd, 148, m_path_lba, 0)
    pvd[156:190] = _make_dir_record(b"\x00", root.lba, root.size, True, ts7)
    pvd[190:318] = b" ".ljust(128, b" ")
    pvd[318:446] = b" ".ljust(128, b" ")
    pvd[446:574] = b"OSM2RNSE".ljust(128, b" ")
    pvd[574:702] = b"OSM2RNSE".ljust(128, b" ")
    pvd[702:813] = b" ".ljust(111, b" ")
    pvd[813:830] = ts17
    pvd[830:847] = ts17
    pvd[847:864] = b"0000000000000000\x00"
    pvd[864:881] = ts17
    pvd[881] = 1

    vdst = bytearray(SECTOR_SIZE)
    vdst[0:7] = b"\xffCD001\x01"

    # Optionally populate keep_dir for inspection
    if keep_dir is not None:
        kd = Path(keep_dir)
        if kd.exists():
            shutil.rmtree(kd)
        kd.mkdir(parents=True, exist_ok=True)
        for path_key, data in ordered_with_pad:
            if path_key == "PAD.BIN" and not has_pad:
                with (kd / "PAD.BIN").open("wb") as pf:
                    pf.truncate(pad_size)
            else:
                dst = kd / path_key
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)

    # Stream ISO image directly to disk (sparse/zero-padded PAD.BIN at the end)
    with out_path.open("wb") as out_f:
        out_f.write(b"\x00" * (16 * SECTOR_SIZE))
        out_f.write(pvd)
        out_f.write(vdst)
        for db in dir_blobs:
            out_f.write(db)
        out_f.write(pt_l_padded)
        out_f.write(pt_m_padded)
        for path_key, data in ordered_with_pad:
            if path_key == "PAD.BIN" and not has_pad:
                continue
            if not data:
                continue
            out_f.write(data)
            rem = len(data) % SECTOR_SIZE
            if rem:
                out_f.write(b"\x00" * (SECTOR_SIZE - rem))
        out_f.truncate(total_sectors * SECTOR_SIZE)

    return out_path
