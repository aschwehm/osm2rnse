#!/usr/bin/env python3
"""Parse ISO-9660 + 05.CMP tables and map RNS-E 193 CDREAD log entries to files and offsets."""

from __future__ import annotations

import argparse
import bisect
import json
import re
import struct
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SECTOR_SIZE = 2048
BCMP_BLOCK_SIZE = 65536
BCMP_SECTORS_PER_BLOCK = BCMP_BLOCK_SIZE // SECTOR_SIZE

CDREAD_RE = re.compile(
    r"CDREAD:([0-9a-fA-F]+)\(([0-9a-fA-F]+)\)\s+([0-9a-fA-F]+)\s+([0-9a-fA-F]+)"
)
PACKET28_RE = re.compile(r"packet \[28,\s*([0-9a-fA-F,\s]+)\]")
TIMESTAMP_RE = re.compile(r"at\s+(\d+)\s+ms")


@dataclass(frozen=True)
class IsoFile:
    path: str
    is_dir: bool
    lba: int
    size: int

    @property
    def sectors(self) -> int:
        return (self.size + SECTOR_SIZE - 1) // SECTOR_SIZE


@dataclass(frozen=True)
class BcmpEntry:
    name: str
    compressed: bool
    bcmp_offset: int
    n_blocks: int
    last_block_bytes: int
    block_sector_offsets: tuple[int, ...]
    block_comp_sizes: tuple[int, ...]

    @property
    def uncomp_bytes(self) -> int:
        if not self.compressed:
            return 0
        return (self.n_blocks - 1) * BCMP_BLOCK_SIZE + self.last_block_bytes

    @property
    def uncomp_sectors(self) -> int:
        return (self.uncomp_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE


@dataclass(frozen=True)
class VirtualSpan:
    virt_start: int
    virt_end: int
    phys_start: int
    phys_end: int
    path: str
    compressed: bool
    file_size: int
    uncomp_size: int


def parse_iso9660(
    f: BinaryIO,
) -> tuple[str, list[IsoFile], dict[str, dict[int, list[str]]], dict[str, dict[int, str]]]:
    """Parse PVD and recursively traverse ISO-9660 directory tree."""
    f.seek(16 * SECTOR_SIZE)
    pvd = f.read(SECTOR_SIZE)
    if pvd[0:6] != b"\x01CD001":
        raise ValueError("Invalid ISO-9660 PVD signature at LBA 16")

    vol_id = pvd[40:72].decode("ascii", "replace").strip()
    root_rec = pvd[156:190]
    root_lba = struct.unpack("<I", root_rec[2:6])[0]
    root_sz = struct.unpack("<I", root_rec[10:14])[0]

    entries: list[IsoFile] = []
    dir_sec_files: dict[str, dict[int, list[str]]] = {}
    dir_first_names: dict[str, dict[int, str]] = {}

    def walk(lba: int, size: int, prefix: str) -> None:
        f.seek(lba * SECTOR_SIZE)
        data = f.read(size)
        pos = 0
        sec_files: dict[int, list[str]] = defaultdict(list)
        first_names: dict[int, str] = {}
        while pos < size:
            rec_len = data[pos]
            if rec_len == 0:
                pos = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
                continue
            sec_idx = pos // SECTOR_SIZE
            rec = data[pos : pos + rec_len]
            pos += rec_len
            c_lba = struct.unpack("<I", rec[2:6])[0]
            c_sz = struct.unpack("<I", rec[10:14])[0]
            flags = rec[25]
            name_len = rec[32]
            name = rec[33 : 33 + name_len].decode("ascii", "replace").split(";", 1)[0]
            if name in ("\x00", "\x01"):
                continue
            full = f"{prefix}/{name}" if prefix else f"/{name}"
            is_dir = bool(flags & 2)
            entries.append(IsoFile(full, is_dir, c_lba, c_sz))
            if is_dir:
                walk(c_lba, c_sz, full)
            else:
                if sec_idx not in first_names:
                    first_names[sec_idx] = name
                sec_files[sec_idx].append(full)
        dir_sec_files[prefix or "/"] = dict(sec_files)
        dir_first_names[prefix or "/"] = first_names

    walk(root_lba, root_sz, "")
    return vol_id, entries, dir_sec_files, dir_first_names


def parse_05_cmp(data: bytes) -> dict[str, BcmpEntry]:
    """Parse 05.CMP file header and all BCMP block tables."""
    count = struct.unpack(">I", data[:4])[0]
    pos = 4
    result: dict[str, BcmpEntry] = {}
    for _ in range(count):
        bcmp_off, flag, namelen = struct.unpack(">IHH", data[pos : pos + 8])
        pos += 8
        name = "/" + data[pos : pos + namelen].decode("ascii")
        pos += namelen
        if namelen % 2 == 1:
            pos += 1
        if flag == 1:
            magic = data[bcmp_off : bcmp_off + 4]
            if magic != b"BCMP":
                raise ValueError(f"Expected BCMP at 0x{bcmp_off:x} for {name}, got {magic!r}")
            n_ent, w1, w2 = struct.unpack(">IHH", data[bcmp_off + 4 : bcmp_off + 12])
            if w1 != n_ent - 1:
                raise ValueError(f"{name}: w1={w1} != n_ent-1={n_ent-1}")
            offs_start = bcmp_off + 12
            szs_start = offs_start + 4 * n_ent
            sec_offs = struct.unpack(f">{n_ent}I", data[offs_start:szs_start])
            comp_szs = struct.unpack(f">{n_ent}H", data[szs_start : szs_start + 2 * n_ent])
            result[name] = BcmpEntry(
                name=name,
                compressed=True,
                bcmp_offset=bcmp_off,
                n_blocks=n_ent,
                last_block_bytes=w2,
                block_sector_offsets=sec_offs,
                block_comp_sizes=comp_szs,
            )
        else:
            result[name] = BcmpEntry(
                name=name,
                compressed=False,
                bcmp_offset=bcmp_off,
                n_blocks=0,
                last_block_bytes=0,
                block_sector_offsets=(),
                block_comp_sizes=(),
            )
    return result


def build_virtual_spans(
    iso_files: list[IsoFile],
    cmp_entries: dict[str, BcmpEntry],
    dir_sec_blocks: dict[str, dict[int, int]] | None = None,
    dir_first_names: dict[str, dict[int, str]] | None = None,
) -> list[VirtualSpan]:
    """Build virtual-LBA spans matching APM's exp_headcreate_05 address space.

    Virtual space starts at /05.CMP's physical LBA (replacing /05.CMP), then assigns
    uncompressed sector spans to all subsequent files in physical LBA order.
    Note: On 2012 EU DVD2, the firmware's directory scanner double-counts one
    sector in each /SDS/*/PROMPT/ directory (the sector starting at CD0000*,
    totalling +1135 sectors across DE_DE/EN_UK/ES_ES/FR_FR/IT_IT). We account for
    those doubled sectors using the ISO directory sector metadata so virtual LBAs
    match APM's CDREAD log without offset drift.
    """
    files_only = sorted((x for x in iso_files if not x.is_dir), key=lambda x: x.lba)
    cmp_file = next((x for x in files_only if x.path == "/05.CMP"), None)
    if cmp_file is None:
        return [
            VirtualSpan(x.lba, x.lba + x.sectors, x.lba, x.lba + x.sectors, x.path, False, x.size, x.size)
            for x in files_only
        ]

    # Identify files belonging to the doubled /SDS/*/PROMPT/ directory sector (the
    # sector whose first entry begins with "CD0000" when > 4096 bytes).
    doubled_files: set[str] = set()
    if dir_first_names:
        for dpath, sec_map in dir_first_names.items():
            if dpath.startswith("/SDS/") and dpath.endswith("/PROMPT"):
                for sec_idx, first_name in sec_map.items():
                    if first_name.startswith("CD0000"):
                        # Mark all files in this directory sector
                        doubled_files.update(dir_sec_blocks[dpath].get(sec_idx, ()))  # type: ignore[arg-type]

    spans: list[VirtualSpan] = []
    for x in files_only:
        if x.lba < cmp_file.lba:
            spans.append(
                VirtualSpan(x.lba, x.lba + x.sectors, x.lba, x.lba + x.sectors, x.path, False, x.size, x.size)
            )

    vc = cmp_file.lba
    for x in files_only:
        if x.lba <= cmp_file.lba:
            continue
        ce = cmp_entries.get(x.path)
        if ce and ce.compressed:
            v_blks = ce.uncomp_sectors
            u_sz = ce.uncomp_bytes
            comp = True
        else:
            v_blks = x.sectors * (2 if x.path in doubled_files else 1)
            u_sz = x.size
            comp = False
        spans.append(
            VirtualSpan(vc, vc + v_blks, x.lba, x.lba + x.sectors, x.path, comp, x.size, u_sz)
        )
        vc += v_blks

    return spans


def find_span_by_phys(spans: list[VirtualSpan], phys_starts: list[int], plba: int) -> VirtualSpan | None:
    idx = bisect.bisect_right(phys_starts, plba) - 1
    if idx >= 0:
        sp = spans[idx]
        if sp.phys_start <= plba < sp.phys_end:
            return sp
    return None


def find_span_by_virt(spans: list[VirtualSpan], virt_starts: list[int], vlba: int) -> VirtualSpan | None:
    idx = bisect.bisect_right(virt_starts, vlba) - 1
    if idx >= 0:
        sp = spans[idx]
        if sp.virt_start <= vlba < sp.virt_end:
            return sp
    return None


def map_cdreads(
    log_path: Path,
    spans: list[VirtualSpan],
    cmp_entries: dict[str, BcmpEntry],
    dir_entries: list[IsoFile],
) -> tuple[list[dict], list[dict]]:
    """Parse baseline/emulator log and map every CDREAD and boot ATAPI read."""
    lines = log_path.read_bytes().decode("latin1").splitlines()
    phys_starts = [s.phys_start for s in spans]
    virt_starts = [s.virt_start for s in spans]
    dir_by_lba = [(d.lba, d.lba + d.sectors, d.path) for d in dir_entries if d.is_dir]

    # Locate milestone line numbers
    discmap_line = None
    first_gps_line = None
    for idx, line in enumerate(lines):
        if discmap_line is None and "DISCTYPE:CDDISC_MAP" in line:
            discmap_line = idx
        if first_gps_line is None and "49." in line and "7." in line:
            first_gps_line = idx

    boot_atapi_reads: list[dict] = []
    for idx, line in enumerate(lines):
        pm = PACKET28_RE.search(line)
        if not pm:
            continue
        bs = [int(x, 16) for x in pm.group(1).split(",")]
        plba = (bs[1] << 24) | (bs[2] << 16) | (bs[3] << 8) | bs[4]
        cnt = (bs[6] << 8) | bs[7]
        ts_m = TIMESTAMP_RE.search(lines[idx + 1]) if idx + 1 < len(lines) else None
        ts_ms = int(ts_m.group(1)) if ts_m else None
        if discmap_line is not None and idx <= discmap_line + 10:
            sp = find_span_by_phys(spans, phys_starts, plba)
            if sp:
                target = sp.path
                off_b = (plba - sp.phys_start) * SECTOR_SIZE
            elif plba == 16:
                target = "<ISO9660 PVD>"
                off_b = 0
            else:
                d_hit = next((p for s, e, p in dir_by_lba if s <= plba < e), None)
                if d_hit:
                    target = f"<DIR {d_hit}>"
                    off_b = 0
                elif plba == 41750 or 41750 <= plba < 42100:
                    target = "/05.CMP"
                    off_b = (plba - 41750) * SECTOR_SIZE
                else:
                    target = f"<ISO LBA 0x{plba:x}>"
                    off_b = 0
            boot_atapi_reads.append(
                {
                    "line": idx + 1,
                    "ts_ms": ts_ms,
                    "phys_lba": plba,
                    "sectors": cnt,
                    "target": target,
                    "offset_bytes": off_b,
                }
            )

    cdread_records: list[dict] = []
    # Track empirical virt - phys shift per region when ATAPI READ(10) accompanies CDREAD
    for idx, line in enumerate(lines):
        m = CDREAD_RE.search(line)
        if not m:
            continue
        vlba = int(m.group(1), 16)
        vlba2 = int(m.group(2), 16)
        dst_addr = int(m.group(3), 16)
        length = int(m.group(4), 16)

        # Look ahead for matching ATAPI READ(10) packet & timestamp
        plba = None
        atapi_cnt = None
        ts_ms = None
        for j in range(idx + 1, min(idx + 10, len(lines))):
            if "CDREAD:" in lines[j]:
                break
            pm = PACKET28_RE.search(lines[j])
            if pm:
                bs = [int(x, 16) for x in pm.group(1).split(",")]
                plba = (bs[1] << 24) | (bs[2] << 16) | (bs[3] << 8) | bs[4]
                atapi_cnt = (bs[6] << 8) | bs[7]
                if j + 1 < len(lines):
                    ts_m = TIMESTAMP_RE.search(lines[j + 1])
                    if ts_m:
                        ts_ms = int(ts_m.group(1))
                break

        phase = "boot/auth" if (discmap_line is None or idx <= discmap_line + 15) else "map/nav"

        # Resolve file + uncompressed offset strictly from virtual LBA span table
        # (and cross-check against ATAPI READ(10) when present).
        sp_virt = find_span_by_virt(spans, virt_starts, vlba)
        if sp_virt is not None:
            path = sp_virt.path
            offset_in_file = (vlba - sp_virt.virt_start) * SECTOR_SIZE
        else:
            path = f"<UNMAPPED vlba=0x{vlba:x}>"
            offset_in_file = 0

        cdread_records.append(
            {
                "line": idx + 1,
                "ts_ms": ts_ms,
                "phase": phase,
                "vlba": vlba,
                "vlba2": vlba2,
                "dst_addr": dst_addr,
                "length_bytes": length,
                "phys_lba": plba,
                "atapi_sectors": atapi_cnt,
                "path": path,
                "offset_in_file": offset_in_file,
                "cache_hit": plba is None,
            }
        )

    return cdread_records, boot_atapi_reads


def main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--iso",
        type=Path,
        default=repo_root / "fixtures/reference-map/rnse_2012_eu_dvd2.iso",
        help="Path to RNS-E map DVD ISO",
    )
    ap.add_argument(
        "--log",
        type=Path,
        default=repo_root / "out/logs/baseline_bk.log",
        help="Path to emulator log with CDREAD lines",
    )
    ap.add_argument("--json", type=Path, default=None, help="Optional JSON output path")
    args = ap.parse_args()

    with args.iso.open("rb") as f:
        vol_id, iso_entries, dir_sec_files, dir_first_names = parse_iso9660(f)
        cmp_iso = next((e for e in iso_entries if e.path == "/05.CMP"), None)
        if cmp_iso is None:
            raise RuntimeError("/05.CMP not found in ISO")
        f.seek(cmp_iso.lba * SECTOR_SIZE)
        cmp_data = f.read(cmp_iso.size)

    cmp_entries = parse_05_cmp(cmp_data)
    spans = build_virtual_spans(iso_entries, cmp_entries, dir_sec_files, dir_first_names)
    cdreads, boot_atapi = map_cdreads(args.log, spans, cmp_entries, iso_entries)

    unmapped = [r for r in cdreads if r["path"].startswith("<UNMAPPED")]
    print(f"ISO Volume: {vol_id} ({len(iso_entries)} ISO entries, {len(cmp_entries)} 05.CMP entries)")
    print(f"Mapped CDREAD entries: {len(cdreads)} (unmapped: {len(unmapped)})")
    print()

    # Boot ATAPI summary
    print("=== Boot/Auth ATAPI READ(10) Summary (up to DISCTYPE:CDDISC_MAP) ===")
    boot_targets: dict[str, list[dict]] = defaultdict(list)
    for b in boot_atapi:
        boot_targets[b["target"]].append(b)
    for tgt, items in boot_targets.items():
        tot_sec = sum(x["sectors"] for x in items)
        print(f"  {tgt:<32} reads={len(items):3d}  sectors={tot_sec:4d}  first_off=0x{items[0]['offset_bytes']:x}")
    print()

    # CDREAD by phase and file
    for phase in ("boot/auth", "map/nav"):
        sub = [r for r in cdreads if r["phase"] == phase]
        by_file: dict[str, list[dict]] = defaultdict(list)
        for r in sub:
            by_file[r["path"]].append(r)
        print(f"=== CDREAD Phase: {phase} ({len(sub)} reads, {sum(r['length_bytes'] for r in sub):,} bytes) ===")
        for path, items in sorted(by_file.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            tot_b = sum(x["length_bytes"] for x in items)
            min_o = min(x["offset_in_file"] for x in items)
            max_o = max(x["offset_in_file"] + x["length_bytes"] for x in items)
            print(f"  {path:<34} reads={len(items):3d}  bytes={tot_b:9,d}  range=0x{min_o:08x}..0x{max_o:08x}")
        print()

    # Exact ALLDATA.KWI reads
    all_reads = [r for r in cdreads if r["path"] == "/ALLDATA.KWI"]
    print(f"=== ALLDATA.KWI Reads ({len(all_reads)} reads, {sum(r['length_bytes'] for r in all_reads):,} bytes) ===")
    for r in all_reads:
        off = r["offset_in_file"]
        blk = off // BCMP_BLOCK_SIZE
        ts_str = f"{r['ts_ms']:6d}ms" if r["ts_ms"] is not None else "    --  "
        print(
            f"  line {r['line']:5d} ({ts_str}): vlba=0x{r['vlba']:06x}  off=0x{off:08x} ({off:10d})"
            f"  len=0x{r['length_bytes']:05x} ({r['length_bytes']:6d} B)  blk={blk:5d}"
        )

    if args.json:
        payload = {
            "volume_id": vol_id,
            "iso_entries": len(iso_entries),
            "cmp_entries": len(cmp_entries),
            "boot_atapi_reads": boot_atapi,
            "cdreads": cdreads,
        }
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(payload, indent=2))
        print(f"\nWrote JSON report to {args.json}")

    return 1 if unmapped else 0


if __name__ == "__main__":
    sys.exit(main())
