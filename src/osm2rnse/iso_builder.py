"""ISO-9660 DVD builder for RNS-E 193 using xorriso or pure-Python ISO-9660 fallback."""

from __future__ import annotations

import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from osm2rnse.compress_bpe import (
    CompressedFileData,
    build_05_cmp,
    compress_file_expbpe,
)
from osm2rnse.iso_pure import build_pure_iso
from osm2rnse.parallel import WorkerPool
from osm2rnse.voice_writer import link_voicedat
from osm2rnse.workdir import clean_subprocess_env, work_dir

IsoBackend = Literal["auto", "xorriso", "pure"]

SECTOR_SIZE = 2048
MIN_DVD_SECTORS = 452_000  # > 450,000 sectors required by RNS-E atapi is_dvd()


@dataclass(frozen=True)
class CompressionFileStat:
    name: str
    before_bytes: int
    after_bytes: int
    compressed: bool
    n_blocks: int


@dataclass(frozen=True)
class CompressionStats:
    files: tuple[CompressionFileStat, ...]
    cmp_table_bytes: int
    total_before_bytes: int
    total_after_data_bytes: int

    @property
    def total_after_with_cmp_bytes(self) -> int:
        return self.total_after_data_bytes + self.cmp_table_bytes

    @property
    def ratio(self) -> float:
        if self.total_before_bytes <= 0:
            return 1.0
        return self.total_after_with_cmp_bytes / self.total_before_bytes


def _is_compressible_kiwi_file(rel_path: str) -> bool:
    norm = rel_path.lstrip("/").upper()
    if norm in ("ALLDATA.KWI", "REGION.KWI", "INDEXDAT.KWI", "VOICEDAT.KWI"):
        return True
    return norm.startswith("IDX/") and norm.endswith(".IDX")


def _add_voicedat(
    alldata_bytes: bytes, extra_files: dict[str, bytes] | None, voicedat_bytes: bytes
) -> tuple[bytes, dict[str, bytes]]:
    if extra_files and "05.CMP" in extra_files:
        raise ValueError("ALLDATA.KWI is already compressed: give voicedat_bytes to compress_disc_files")
    return link_voicedat(alldata_bytes, voicedat_bytes), {**(extra_files or {}), "VOICEDAT.KWI": voicedat_bytes}


def compress_disc_files(
    alldata_bytes: bytes,
    extra_files: dict[str, bytes] | None = None,
    pool: WorkerPool | None = None,
    voicedat_bytes: bytes | None = None,
) -> tuple[bytes, dict[str, bytes], CompressionStats]:
    """Compress ALLDATA, REGION, INDEXDAT, VOICEDAT.KWI, and IDX/*.IDX with EXPBPE + 05.CMP."""
    if voicedat_bytes is not None:
        alldata_bytes, extra_files = _add_voicedat(alldata_bytes, extra_files, voicedat_bytes)
    cmp_entries: list[CompressedFileData] = []
    file_stats: list[CompressionFileStat] = []

    ad_res = compress_file_expbpe("ALLDATA.KWI", alldata_bytes, pool=pool)
    cmp_entries.append(ad_res)
    file_stats.append(
        CompressionFileStat(
            name="ALLDATA.KWI",
            before_bytes=len(alldata_bytes),
            after_bytes=len(ad_res.data),
            compressed=ad_res.compressed,
            n_blocks=ad_res.n_blocks,
        )
    )

    out_extra: dict[str, bytes] = {}
    if extra_files:
        for rel_path, raw in sorted(extra_files.items()):
            clean = rel_path.lstrip("/")
            if _is_compressible_kiwi_file(clean):
                res = compress_file_expbpe(clean, raw, pool=pool)
                cmp_entries.append(res)
                out_extra[clean] = res.data
                file_stats.append(
                    CompressionFileStat(
                        name=clean,
                        before_bytes=len(raw),
                        after_bytes=len(res.data),
                        compressed=res.compressed,
                        n_blocks=res.n_blocks,
                    )
                )
            else:
                out_extra[clean] = raw

    cmp_bytes = build_05_cmp(cmp_entries)
    out_extra["05.CMP"] = cmp_bytes

    total_before = sum(s.before_bytes for s in file_stats)
    total_after = sum(s.after_bytes for s in file_stats)
    stats = CompressionStats(
        files=tuple(file_stats),
        cmp_table_bytes=len(cmp_bytes),
        total_before_bytes=total_before,
        total_after_data_bytes=total_after,
    )
    return ad_res.data, out_extra, stats


def resolve_iso_backend(backend: IsoBackend = "auto") -> Literal["xorriso", "pure"]:
    if backend == "auto":
        return "xorriso" if shutil.which("xorriso") else "pure"
    if backend in ("xorriso", "pure"):
        return backend
    raise ValueError(f"Unsupported ISO backend: {backend!r}")


def build_iso(
    alldata_bytes: bytes,
    out_iso: str | Path,
    volume_id: str = "86271_V574D1",
    keep_dir: str | Path | None = None,
    extra_files: dict[str, bytes] | None = None,
    compress: bool = False,
    backend: IsoBackend = "auto",
    voicedat_bytes: bytes | None = None,
    min_sectors: int = MIN_DVD_SECTORS,
) -> Path:
    """Write ALLDATA.KWI (+ optional routing/index/voice/05.CMP files) + optional PAD.BIN and build plain ISO-9660."""
    out_path = Path(out_iso)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if voicedat_bytes is not None:
        alldata_bytes, extra_files = _add_voicedat(alldata_bytes, extra_files, voicedat_bytes)

    if compress and (not extra_files or "05.CMP" not in extra_files):
        alldata_bytes, extra_files, _ = compress_disc_files(alldata_bytes, extra_files)

    chosen = resolve_iso_backend(backend)
    if chosen == "pure":
        files: dict[str, bytes] = {"ALLDATA.KWI": alldata_bytes}
        if extra_files:
            for rel_path, data in extra_files.items():
                files[rel_path.lstrip("/")] = data
        return build_pure_iso(
            files,
            out_path,
            volume_id=volume_id,
            min_sectors=min_sectors,
            keep_dir=keep_dir,
        )

    # ISO-9660 Level 1 volume IDs must be uppercase ASCII <= 32 chars
    vol = "".join(ch if (ch.isalnum() or ch == "_") else "_" for ch in volume_id.upper())[:32] or "86271_V574D1"

    total_secs = (len(alldata_bytes) + SECTOR_SIZE - 1) // SECTOR_SIZE
    if extra_files:
        for data in extra_files.values():
            total_secs += (len(data) + SECTOR_SIZE - 1) // SECTOR_SIZE
    pad_secs = max(1, min_sectors - total_secs) if min_sectors > 0 else 0

    def _populate_and_run(work_dir: Path) -> None:
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "ALLDATA.KWI").write_bytes(alldata_bytes)
        has_cmp = False
        if extra_files:
            for rel_path, data in extra_files.items():
                clean = rel_path.lstrip("/")
                if clean == "05.CMP":
                    has_cmp = True
                dst = work_dir / clean
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
        if pad_secs > 0:
            with (work_dir / "PAD.BIN").open("wb") as pf:
                pf.truncate(pad_secs * SECTOR_SIZE)

        cmd = [
            "xorriso",
            "-as",
            "mkisofs",
            "--norock",
            "-iso-level",
            "1",
            "-V",
            vol,
        ]
        if has_cmp:
            # APM exp_headcreate_05 requires 05.CMP at a lower LBA than compressed files
            cmd.extend(["--sort-weight", "1000", "/05.CMP"])
        if pad_secs > 0:
            cmd.extend(["--sort-weight", "-1000", "/PAD.BIN"])
        cmd.extend([
            "-o",
            str(out_path),
            str(work_dir),
        ])
        subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_subprocess_env())

    if keep_dir is not None:
        kd = Path(keep_dir)
        if kd.exists():
            shutil.rmtree(kd)
        _populate_and_run(kd)
    else:
        with work_dir(out_path.parent) as tmp:
            _populate_and_run(tmp)

    return out_path
