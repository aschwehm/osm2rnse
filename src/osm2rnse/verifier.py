"""Pre-flash quality verification for generated Audi RNS-E 193 ISO and SD images.

Checks container layout (ISO-9660 / MBR FAT + 0x96 SD image), ALLDATA.KWI headers and
metadata, PDMDH/PARMAN parcel sizing and the REGION R -> ALLDATA R+2 (L8 -> L10)
coverage invariant, routing/search/SDS/TMC/Highway/voice integrity — pure Python,
zero external dependencies.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

from osm2rnse.compress_bpe import BCMP_BLOCK_SIZE, decode_expbpe
from osm2rnse.kiwi_geo import ALL_LEVEL_SPECS
from osm2rnse.kiwi_writer import MAX_PARCEL_BYTES, SECTOR_SIZE

NONE32 = 0xFFFFFFFF


@dataclass(frozen=True)
class VerifyCheck:
    name: str
    status: str  # "ok" | "warn" | "fail"
    detail: str


@dataclass
class VerifyReport:
    path: str
    container: str  # "iso" | "sd"
    checks: list[VerifyCheck] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    @property
    def failures(self) -> int:
        return sum(1 for c in self.checks if c.status == "fail")

    @property
    def warnings(self) -> int:
        return sum(1 for c in self.checks if c.status == "warn")

    @property
    def ok(self) -> bool:
        return self.failures == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "container": self.container,
            "ok": self.ok,
            "failures": self.failures,
            "warnings": self.warnings,
            "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in self.checks],
            "summary": dict(self.summary),
        }

    def format_text(self) -> str:
        badge = "PASS" if self.ok else "FAIL"
        lines = [f"[verify] {badge}: {self.path} ({self.container.upper()}, {len(self.checks)} checks, {self.warnings} warn, {self.failures} fail)"]
        for c in self.checks:
            mark = {"ok": "OK  ", "warn": "WARN", "fail": "FAIL"}[c.status]
            lines.append(f"  [{mark}] {c.name}: {c.detail}")
        return "\n".join(lines)


MAX_ISO_DIR_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap against corrupt directory sizes
MAX_ISO_DIR_DEPTH = 16
MAX_COMPRESSED_F3_PROBES = 256


def _read_iso_directory(
    fh: BinaryIO,
    base_off: int,
    lba: int,
    size: int,
    prefix: str = "",
    *,
    visited: set[int] | None = None,
    depth: int = 0,
) -> dict[str, tuple[int, int]]:
    """Recursively list ISO-9660 files as {UPPER/PATH: (lba, size_bytes)}."""
    if visited is None:
        visited = set()
    if depth > MAX_ISO_DIR_DEPTH or lba in visited:
        return {}
    if size <= 0 or size > MAX_ISO_DIR_BYTES:
        raise ValueError(f"ISO directory size out of bounds: {size} B")
    visited.add(lba)
    files: dict[str, tuple[int, int]] = {}
    fh.seek(base_off + lba * SECTOR_SIZE)
    data = fh.read(size)
    pos = 0
    while pos < len(data):
        rec_len = data[pos]
        if rec_len == 0:
            pos = ((pos // SECTOR_SIZE) + 1) * SECTOR_SIZE
            continue
        if pos + 33 > len(data):
            break
        ent_lba = struct.unpack_from("<I", data, pos + 2)[0]
        ent_sz = struct.unpack_from("<I", data, pos + 10)[0]
        flags = data[pos + 25]
        nlen = data[pos + 32]
        raw_name = data[pos + 33 : pos + 33 + nlen]
        pos += rec_len
        if raw_name in (b"\x00", b"\x01"):
            continue
        name = raw_name.decode("ascii", "replace").split(";")[0].rstrip(".").upper()
        full = f"{prefix}/{name}" if prefix else name
        if flags & 0x02:
            files.update(_read_iso_directory(fh, base_off, ent_lba, ent_sz, full, visited=visited, depth=depth + 1))
        else:
            files[full] = (ent_lba, ent_sz)
    return files


class _IsoReader:
    """Transparent reader for uncompressed or 05.CMP/BCMP-compressed files inside an ISO image."""

    def __init__(self, fh: BinaryIO, base_off: int, files: dict[str, tuple[int, int]]) -> None:
        self.fh = fh
        self.base_off = base_off
        self.files = files
        # UPPER/PATH -> (n_blocks, last_block_bytes, block_sec_offsets, block_comp_sizes)
        self.cmp_entries: dict[str, tuple[int, int, tuple[int, ...], tuple[int, ...]]] = {}
        self.compressed_paths: set[str] = set()
        self.cmp_valid: bool = True
        self.cmp_error: str = ""
        self._block_cache: dict[tuple[str, int], bytes] = {}
        if "05.CMP" in files:
            self._load_cmp()

    def _load_cmp(self) -> None:
        lba, sz = self.files["05.CMP"]
        self.fh.seek(self.base_off + lba * SECTOR_SIZE)
        raw = self.fh.read(sz)
        if len(raw) < 4:
            self.cmp_valid = False
            self.cmp_error = "05.CMP truncated (< 4 B)"
            return
        count = struct.unpack_from(">I", raw, 0)[0]
        pos = 4
        for _ in range(count):
            if pos + 8 > len(raw):
                self.cmp_valid = False
                self.cmp_error = "05.CMP directory entry truncated"
                return
            boff, flag, nlen = struct.unpack_from(">IHH", raw, pos)
            pos += 8
            if pos + nlen > len(raw):
                self.cmp_valid = False
                self.cmp_error = "05.CMP filename truncated"
                return
            name = raw[pos : pos + nlen].decode("ascii", "replace").lstrip("/").upper()
            pos += nlen + (nlen % 2)
            if flag != 1:
                continue
            if boff + 12 > len(raw) or raw[boff : boff + 4] != b"BCMP":
                self.cmp_valid = False
                self.cmp_error = f"05.CMP entry {name} missing BCMP header at 0x{boff:x}"
                return
            n_blocks, _last_idx, last_bytes = struct.unpack_from(">IHH", raw, boff + 4)
            tbl_end = boff + 12 + n_blocks * 6
            if tbl_end > len(raw):
                self.cmp_valid = False
                self.cmp_error = f"05.CMP BCMP table truncated for {name}"
                return
            sec_offs = struct.unpack_from(f">{n_blocks}I", raw, boff + 12)
            comp_szs = struct.unpack_from(f">{n_blocks}H", raw, boff + 12 + n_blocks * 4)
            self.compressed_paths.add(name)
            self.cmp_entries[name] = (n_blocks, last_bytes, sec_offs, comp_szs)

    def read_raw(self, path: str, offset: int = 0, length: int | None = None) -> bytes:
        key = path.lstrip("/").upper()
        lba, sz = self.files[key]
        if key not in self.compressed_paths:
            want = sz - offset if length is None else min(length, max(0, sz - offset))
            if want <= 0:
                return b""
            self.fh.seek(self.base_off + lba * SECTOR_SIZE + offset)
            return self.fh.read(want)
        n_blocks, last_bytes, sec_offs, comp_szs = self.cmp_entries[key]
        uncomp_sz = (n_blocks - 1) * BCMP_BLOCK_SIZE + last_bytes if n_blocks else 0
        want = uncomp_sz - offset if length is None else min(length, max(0, uncomp_sz - offset))
        if want <= 0:
            return b""
        start_blk = offset // BCMP_BLOCK_SIZE
        end_blk = (offset + want - 1) // BCMP_BLOCK_SIZE
        chunks = bytearray()
        for bi in range(start_blk, min(end_blk + 1, n_blocks)):
            ck = (key, bi)
            dec = self._block_cache.get(ck)
            if dec is None:
                self.fh.seek(self.base_off + (lba + sec_offs[bi]) * SECTOR_SIZE)
                enc = self.fh.read(comp_szs[bi])
                dec = decode_expbpe(enc) if comp_szs[bi] else b""
                if len(self._block_cache) > 64:
                    self._block_cache.clear()
                self._block_cache[ck] = dec
            chunks.extend(dec)
        rel = offset - start_blk * BCMP_BLOCK_SIZE
        return bytes(chunks[rel : rel + want])


def verify_disc(path: str | Path) -> VerifyReport:
    """Run pre-flash quality & invariant verification on an RNS-E .iso or SD .img file."""
    target = Path(path).expanduser()
    if not target.is_file():
        return VerifyReport(
            path=str(target),
            container="unknown",
            checks=[VerifyCheck("container_layout", "fail", f"File not found: {target}")],
        )

    size_bytes = target.stat().st_size
    is_sd = target.suffix.lower() == ".img"
    base_off = 0
    report = VerifyReport(path=str(target), container="sd" if is_sd else "iso", summary={"size_bytes": size_bytes})

    with target.open("rb") as fh:
        # 1. Container check (MBR for .img, ISO-9660 PVD at LBA 16)
        if is_sd:
            if size_bytes < 512:
                report.checks.append(VerifyCheck("container_layout", "fail", "Image smaller than 512-byte MBR"))
                return report
            mbr = fh.read(512)
            if mbr[510:512] != b"\x55\xaa":
                report.checks.append(VerifyCheck("container_layout", "fail", "Missing MBR 0x55AA signature"))
                return report
            p1_type = mbr[446 + 4]
            p1_lba, p1_cnt = struct.unpack_from("<II", mbr, 446 + 8)
            p2_type = mbr[462 + 4]
            p2_lba, p2_cnt = struct.unpack_from("<II", mbr, 462 + 8)
            if p2_type != 0x96 or p2_cnt == 0:
                report.checks.append(VerifyCheck("container_layout", "fail", f"Partition 2 is not 0x96 (type=0x{p2_type:02x})"))
                return report
            if p1_type not in (0x04, 0x06, 0x0B, 0x0C, 0x0E) or p1_cnt == 0:
                report.checks.append(VerifyCheck("container_layout", "fail", f"Partition 1 is not FAT16/FAT32 (type=0x{p1_type:02x})"))
                return report
            if p1_lba == 0:
                report.checks.append(VerifyCheck("container_layout", "fail", "Partition 1 starts at LBA 0 (overlaps MBR)"))
                return report
            if p1_lba + p1_cnt > p2_lba:
                report.checks.append(VerifyCheck("container_layout", "fail", "Partition 1 overlaps Partition 2"))
                return report
            if (p2_lba + p2_cnt) * 512 > size_bytes:
                report.checks.append(VerifyCheck("container_layout", "fail", "Partition 2 extends past end of image (truncated .img)"))
                return report
            base_off = p2_lba * 512
            if base_off + 17 * SECTOR_SIZE > size_bytes:
                report.checks.append(VerifyCheck("container_layout", "fail", "Partition 2 truncated before ISO PVD"))
                return report
            report.summary["sd_part1_mb"] = round(p1_cnt * 512 / (1024 * 1024), 1)
            report.summary["sd_part2_mb"] = round(p2_cnt * 512 / (1024 * 1024), 1)

        if base_off + 17 * SECTOR_SIZE > size_bytes:
            report.checks.append(VerifyCheck("container_layout", "fail", "ISO truncated before LBA 16 PVD"))
            return report
        fh.seek(base_off + 16 * SECTOR_SIZE)
        pvd = fh.read(SECTOR_SIZE)
        if len(pvd) < 190 or pvd[0] != 1 or pvd[1:6] != b"CD001":
            report.checks.append(VerifyCheck("container_layout", "fail", "Missing ISO-9660 CD001 PVD at LBA 16"))
            return report
        root_lba = struct.unpack_from("<I", pvd, 156 + 2)[0]
        root_sz = struct.unpack_from("<I", pvd, 156 + 10)[0]
        try:
            files = _read_iso_directory(fh, base_off, root_lba, root_sz)
        except ValueError as exc:
            report.checks.append(VerifyCheck("container_layout", "fail", str(exc)))
            return report
        report.summary["iso_files"] = len(files)
        report.summary["compressed"] = "05.CMP" in files

        missing_req = [f for f in ("ALLDATA.KWI", "VERPARA.KWI", "PCT2MNG.KWI") if f not in files]
        if missing_req:
            report.checks.append(VerifyCheck("container_layout", "fail", f"Missing required disc files: {', '.join(missing_req)}"))
            return report
        reader = _IsoReader(fh, base_off, files)
        if not reader.cmp_valid:
            report.checks.append(VerifyCheck("container_layout", "fail", reader.cmp_error))
            return report
        report.checks.append(
            VerifyCheck(
                "container_layout",
                "ok",
                f"{len(files)} ISO files, {'05.CMP compressed' if '05.CMP' in files else 'uncompressed'}",
            )
        )

        # 2. ALLDATA.KWI volume header, MHR & metadata (mhr[29])
        try:
            sec0 = reader.read_raw("ALLDATA.KWI", 0, SECTOR_SIZE)
            sec1 = reader.read_raw("ALLDATA.KWI", SECTOR_SIZE, SECTOR_SIZE)
            sec2 = reader.read_raw("ALLDATA.KWI", 2 * SECTOR_SIZE, SECTOR_SIZE)
        except ValueError as exc:
            report.checks.append(VerifyCheck("alldata_header", "fail", f"Failed to decode ALLDATA.KWI header: {exc}"))
            return report
        if len(sec0) < 0x1E0 or len(sec1) < 30 * 18:
            report.checks.append(VerifyCheck("alldata_header", "fail", f"ALLDATA.KWI header truncated (sec0={len(sec0)}B, sec1={len(sec1)}B)"))
            return report
        if b"AFEU:2.45,AGEU:2.45" not in sec0:
            report.checks.append(VerifyCheck("alldata_header", "fail", "Missing AFEU:2.45,AGEU:2.45 format string in DATAVOL"))
        elif b"DATA VERSION " not in sec0:
            report.checks.append(VerifyCheck("alldata_header", "warn", "Missing DATA VERSION tag in DATAVOL"))
        else:
            meta_countries = sec2[16] if len(sec2) > 20 else 0
            if meta_countries == 0:
                report.checks.append(VerifyCheck("alldata_header", "fail", "Empty mhr[29] country metadata table"))
            else:
                ver_idx = sec0.find(b"DATA VERSION ")
                dver = sec0[ver_idx : ver_idx + 24].split(b"\x00")[0].decode("ascii", "replace")
                report.summary["data_version"] = dver
                report.summary["metadata_countries"] = meta_countries
                report.checks.append(
                    VerifyCheck("alldata_header", "ok", f"{dver}, {meta_countries} metadata countries in mhr[29]")
                )

        # Peek TMC mhr[27] before scanning parcels so we only inspect Frame 3 headers when TMC is active
        tmc_dsa, tmc_sz32 = struct.unpack_from(">IH", sec1, 27 * 18)
        tmc_active = tmc_dsa != NONE32 and tmc_sz32 > 0
        is_compressed_alldata = "ALLDATA.KWI" in reader.compressed_paths

        # 3. PDMDH / PARMAN / Parcel size & L0 -> L2..L10 ancestor coverage invariant
        mhr0_dsa, mhr0_sz32 = struct.unpack_from(">IH", sec1, 0)
        pdmdh_off = (mhr0_dsa >> 8) * SECTOR_SIZE + (mhr0_dsa & 0xFF) * 32
        pdmdh_sz = mhr0_sz32 * 32
        try:
            pdmdh = reader.read_raw("ALLDATA.KWI", pdmdh_off, pdmdh_sz)
        except ValueError as exc:
            report.checks.append(VerifyCheck("parcel_coverage", "fail", f"Failed to decode PDMDH: {exc}"))
            return report
        if len(pdmdh) < 30 + 7 * 170:
            report.checks.append(VerifyCheck("parcel_coverage", "fail", f"PDMDH truncated ({len(pdmdh)} B)"))
            return report

        active_coords: dict[int, set[tuple[int, int]]] = {s.level: set() for s in ALL_LEVEL_SPECS}
        max_parcel_b = 0
        parman_errors: list[str] = []
        oversize_parcels = 0
        frame3_parcels = 0
        f3_probes = 0
        f3_sampled = False
        for spec in ALL_LEVEL_SPECS:
            for b_i in range(spec.bsmr_count):
                bsmr_off = 30 + 7 * 170 + (spec.bsmr_base + b_i) * 10
                if bsmr_off + 10 > len(pdmdh):
                    parman_errors.append(f"L{spec.level} BSMR {b_i} exceeds PDMDH ({len(pdmdh)} B)")
                    break
                _bh, boff_w, bsz_w = struct.unpack_from(">HII", pdmdh, bsmr_off)
                if boff_w == NONE32 or bsz_w == 0:
                    continue
                bset_gx = b_i % spec.nblocksets[0]
                bset_gy = b_i // spec.nblocksets[0]
                for blk_i in range(spec.blocks_per_bset):
                    blk_entry_off = boff_w * 2 + blk_i * 6
                    if blk_entry_off + 6 > len(pdmdh):
                        parman_errors.append(f"L{spec.level} block table entry {blk_i} exceeds PDMDH")
                        break
                    bdsa, bsz32 = struct.unpack_from(">IH", pdmdh, blk_entry_off)
                    if bdsa == NONE32 or bsz32 == 0:
                        continue
                    pm_off = (bdsa >> 8) * SECTOR_SIZE + (bdsa & 0xFF) * 32
                    pm_sz = bsz32 * 32
                    min_pm = 4 + spec.parcels_per_block * 6
                    if pm_sz < min_pm:
                        parman_errors.append(f"L{spec.level} parman {pm_sz}B < {min_pm}B")
                        continue
                    try:
                        pm = reader.read_raw("ALLDATA.KWI", pm_off, pm_sz)
                    except ValueError as exc:
                        parman_errors.append(f"L{spec.level} parman decode error: {exc}")
                        continue
                    if len(pm) < min_pm:
                        parman_errors.append(f"L{spec.level} parman truncated ({len(pm)}B < {min_pm}B)")
                        continue
                    blk_gx = bset_gx * spec.nblocks[0] + (blk_i % spec.nblocks[0])
                    blk_gy = bset_gy * spec.nblocks[1] + (blk_i // spec.nblocks[0])
                    for j in range(spec.parcels_per_block):
                        pdsa, psz32 = struct.unpack_from(">IH", pm, 4 + j * 6)
                        if pdsa == NONE32:
                            continue
                        gx = blk_gx * spec.nparcels[0] + (j % spec.nparcels[0])
                        gy = blk_gy * spec.nparcels[1] + (j // spec.nparcels[0])
                        active_coords[spec.level].add((gx, gy))
                        if psz32 == 0:
                            qoff = pdsa * 2
                            if qoff + 28 <= len(pm):
                                for q in range(4):
                                    qdsa, qsz32 = struct.unpack_from(">IH", pm, qoff + 4 + q * 6)
                                    if qdsa != NONE32 and qsz32:
                                        pb_len = qsz32 * 32
                                        max_parcel_b = max(max_parcel_b, pb_len)
                                        if pb_len > MAX_PARCEL_BYTES:
                                            oversize_parcels += 1
                            else:
                                parman_errors.append(f"L{spec.level} quad-split offset 0x{qoff:x} out of parman bounds")
                        else:
                            pb_len = psz32 * 32
                            max_parcel_b = max(max_parcel_b, pb_len)
                            if pb_len > MAX_PARCEL_BYTES:
                                oversize_parcels += 1
                            if tmc_active and spec.level in (0, 2, 4, 6):
                                if is_compressed_alldata and f3_probes >= MAX_COMPRESSED_F3_PROBES:
                                    f3_sampled = True
                                else:
                                    f3_probes += 1
                                    poff = (pdsa >> 8) * SECTOR_SIZE + (pdsa & 0xFF) * 32
                                    try:
                                        phdr = reader.read_raw("ALLDATA.KWI", poff, 128)
                                    except ValueError as exc:
                                        parman_errors.append(f"L{spec.level} parcel header decode error: {exc}")
                                        continue
                                    if len(phdr) >= 64:
                                        nreg = struct.unpack_from(">H", phdr, 34)[0]
                                        if 36 + 4 * nreg + 24 <= len(phdr):
                                            f3_o, f3_s = struct.unpack_from(">IH", phdr, 36 + 4 * nreg + 18)
                                            if f3_o != NONE32 and f3_s > 0:
                                                frame3_parcels += 1

        counts_by_lvl = {lvl: len(s) for lvl, s in sorted(active_coords.items()) if s}
        report.summary["parcels_by_level"] = counts_by_lvl
        report.summary["max_parcel_bytes"] = max_parcel_b
        report.summary["tmc_frame3_parcels"] = frame3_parcels

        l0_set = active_coords[0]
        missing_ancestors: list[str] = []
        if not l0_set:
            report.checks.append(VerifyCheck("parcel_coverage", "fail", "No L0 map parcels found in ALLDATA.KWI"))
        else:
            for upper in (2, 4, 6, 8, 10):
                need = {(gx >> upper, gy >> upper) for gx, gy in l0_set}
                miss = need - active_coords[upper]
                if miss:
                    missing_ancestors.append(f"L{upper} missing {len(miss)} ancestor(s)")
            if parman_errors or oversize_parcels or missing_ancestors:
                reasons = [*parman_errors[:2], *missing_ancestors]
                if oversize_parcels:
                    reasons.append(f"{oversize_parcels} parcel(s) > {MAX_PARCEL_BYTES:,} B")
                report.checks.append(VerifyCheck("parcel_coverage", "fail", "; ".join(reasons)))
            else:
                lvl_str = ", ".join(f"L{k}={v}" for k, v in counts_by_lvl.items())
                report.checks.append(
                    VerifyCheck("parcel_coverage", "ok", f"{lvl_str} (max {max_parcel_b:,} B, L0->L10 coverage complete)")
                )

        # 4. Routing graph (REGION.KWI + SPW.CFG)
        if "REGION.KWI" in files:
            try:
                reg_hdr = reader.read_raw("REGION.KWI", 0, 2048)
            except ValueError as exc:
                report.checks.append(VerifyCheck("routing_graph", "fail", f"REGION.KWI decode error: {exc}"))
                reg_hdr = b""
            else:
                spw_ok = "SPW.CFG" in files
                if len(reg_hdr) < 64:
                    report.checks.append(VerifyCheck("routing_graph", "fail", "REGION.KWI header truncated"))
                elif not active_coords[10]:
                    report.checks.append(VerifyCheck("routing_graph", "fail", "REGION.KWI present but ALLDATA L10 parcels missing (L8 guidance will drop)"))
                else:
                    spw_msg = "SPW.CFG present" if spw_ok else "SPW.CFG missing (no speed signs)"
                    report.checks.append(
                        VerifyCheck(
                            "routing_graph",
                            "ok" if spw_ok else "warn",
                            f"REGION.KWI ({files['REGION.KWI'][1]:,} B), {spw_msg}",
                        )
                    )
        else:
            report.checks.append(VerifyCheck("routing_graph", "warn", "Map-only disc (no REGION.KWI routing data)"))

        # 5. Search & POI indices
        if "INDEXDAT.KWI" in files:
            has_zsel = "IDX/ZONESEL.IDX" in files
            has_addr = any(f.startswith("IDX/ARSSR") for f in files)
            has_poi = any(f.startswith("IDX/POIDT") for f in files)
            if not has_zsel:
                report.checks.append(VerifyCheck("search_index", "fail", "INDEXDAT.KWI present but IDX/ZONESEL.IDX missing"))
            else:
                parts = ["ZONESEL"]
                if has_addr:
                    parts.append("address")
                if has_poi:
                    parts.append("POIs")
                report.checks.append(VerifyCheck("search_index", "ok", f"INDEXDAT.KWI + {', '.join(parts)}"))
        else:
            report.checks.append(VerifyCheck("search_index", "warn", "No INDEXDAT.KWI search index"))

        # 6. Clean-room SDS speech spelling lists (/SDS/SML/)
        if "SDS/SML/SMLFILE.CSV" in files:
            compressed_sds = [f for f in files if f.startswith("SDS/SML/") and f in reader.compressed_paths]
            if compressed_sds:
                report.checks.append(
                    VerifyCheck("sds_spelling", "fail", f"SDS/SML files must be uncompressed: {', '.join(compressed_sds[:3])}")
                )
            else:
                ct_files = [f for f in files if f.startswith("SDS/SML/CT_") and f.endswith(".SML")]
                st_files = [f for f in files if f.startswith("SDS/SML/ST_") and f.endswith(".SML")]
                if not ct_files:
                    report.checks.append(VerifyCheck("sds_spelling", "fail", "SMLFILE.CSV present but no CT_*.SML country list"))
                else:
                    report.checks.append(
                        VerifyCheck("sds_spelling", "ok", f"{len(ct_files)} country list(s), {len(st_files)} city street list(s)")
                    )
        else:
            report.checks.append(VerifyCheck("sds_spelling", "warn", "No /SDS/SML/ speech spelling lists"))

        # 7. TMC database (mhr[27] + Frame 3) & Highway Mode (mhr[18])
        hwy_dsa, hwy_sz32 = struct.unpack_from(">IH", sec1, 18 * 18)
        tmc_notes: list[str] = []
        tmc_status = "ok"
        if tmc_active:
            if tmc_sz32 * 32 >= 32768:
                tmc_status = "fail"
                tmc_notes.append(f"TMC window {tmc_sz32 * 32}B >= 32768B (signed 16-bit overflow)")
            else:
                tmc_off = (tmc_dsa >> 8) * SECTOR_SIZE + (tmc_dsa & 0xFF) * 32
                try:
                    tmc_hdr = reader.read_raw("ALLDATA.KWI", tmc_off, 32)
                except ValueError as exc:
                    tmc_status = "fail"
                    tmc_notes.append(f"TMC decode error: {exc}")
                else:
                    magic = struct.unpack_from(">I", tmc_hdr, 12)[0] if len(tmc_hdr) >= 16 else 0
                    if (magic & 0xFFF000FF) != 0xAF500000:
                        tmc_status = "fail"
                        tmc_notes.append(f"Invalid TMC magic 0x{magic:08x}")
                    else:
                        f3_suffix = "+" if f3_sampled else ""
                        tmc_notes.append(f"TMC ok ({frame3_parcels}{f3_suffix} Frame 3 parcel(s))")
        else:
            tmc_notes.append("TMC disabled/empty")
        if hwy_dsa != NONE32 and hwy_sz32:
            tmc_notes.append("Highway Mode mhr[18] active")
        report.checks.append(VerifyCheck("tmc_and_highway", tmc_status, "; ".join(tmc_notes)))

        # 8. Voice pack (optional VOICEDAT.KWI)
        if "VOICEDAT.KWI" in files:
            vsz = files["VOICEDAT.KWI"][1]
            try:
                vhdr = reader.read_raw("VOICEDAT.KWI", 0, 64)
            except ValueError as exc:
                report.checks.append(VerifyCheck("voice_pack", "fail", f"VOICEDAT.KWI decode error: {exc}"))
            else:
                if vsz < 2048 or len(vhdr) < 32:
                    report.checks.append(VerifyCheck("voice_pack", "fail", f"VOICEDAT.KWI truncated ({vsz} B)"))
                else:
                    report.checks.append(VerifyCheck("voice_pack", "ok", f"VOICEDAT.KWI present ({vsz:,} B)"))
        else:
            report.checks.append(VerifyCheck("voice_pack", "ok", "No VOICEDAT.KWI (map-only voice)"))

    return report
