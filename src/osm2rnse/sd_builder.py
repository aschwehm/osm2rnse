"""Pure-Python SD card image builder with FAT16 Partition 1 and 0x96 KIWI Partition 2."""

from __future__ import annotations

import shutil
import struct
from dataclasses import dataclass
from pathlib import Path

SECTOR_SIZE = 512
ISO_SECTOR_SIZE = 2048
FAT_START_LBA = 2048  # 1 MiB alignment
ROOT_ENTRIES = 512
ROOT_SECTORS = ROOT_ENTRIES * 32 // SECTOR_SIZE
IMAGE_ALIGN_SECTORS = 1024  # 512 KiB alignment (compatible with rnse fat.rs)
COPY_CHUNK_BYTES = 4 * 1024 * 1024


@dataclass(slots=True)
class SdImageStats:
    image_path: Path
    image_bytes: int
    fat_start_lba: int
    fat_sectors: int
    fat_type: int
    part2_start_lba: int
    part2_sectors: int
    part2_type: int
    iso_bytes: int


def _fat16_sectors_per_cluster(fat_mb: int) -> int:
    if fat_mb < 16 or fat_mb > 2000:
        raise ValueError(f"FAT16 volume size must be between 16 and 2000 MiB, got {fat_mb}")
    if fat_mb <= 127:
        return 4
    if fat_mb <= 255:
        return 8
    if fat_mb <= 511:
        return 16
    if fat_mb <= 1023:
        return 32
    return 64


def _mbr_entry(part_type: int, start_lba: int, num_sectors: int) -> bytes:
    # 0xFE 0xFF 0xFF is the standard LBA-mode CHS sentinel (1023, 254, 63)
    chs = b"\xfe\xff\xff"
    return struct.pack("<B3sB3sII", 0x00, chs, part_type, chs, start_lba, num_sectors)


def build_mbr(
    fat_start_lba: int,
    fat_sectors: int,
    part2_start_lba: int,
    part2_sectors: int,
    fat_type: int = 0x06,
    part2_type: int = 0x96,
) -> bytes:
    """Build a 512-byte MBR containing Partition 1 (FAT16) and Partition 2 (0x96)."""
    mbr = bytearray(SECTOR_SIZE)
    mbr[446:462] = _mbr_entry(fat_type, fat_start_lba, fat_sectors)
    mbr[462:478] = _mbr_entry(part2_type, part2_start_lba, part2_sectors)
    mbr[510] = 0x55
    mbr[511] = 0xAA
    return bytes(mbr)


def build_fat16_metadata(fat_mb: int = 16, label: str = "RNSE_MEDIA") -> tuple[bytes, bytes, bytes, int]:
    """Return (boot_sector, fat_table_bytes, root_dir_bytes, total_sectors) for a clean FAT16 volume."""
    per_cluster = _fat16_sectors_per_cluster(fat_mb)
    sectors = fat_mb * 2048
    est_clusters = (sectors - 1 - ROOT_SECTORS) // per_cluster
    fat_sectors = ((est_clusters + 2) * 2 + SECTOR_SIZE - 1) // SECTOR_SIZE

    vol_label = label.strip().upper().encode("ascii", "replace")[:11].ljust(11, b" ")

    boot = bytearray(SECTOR_SIZE)
    boot[0:3] = b"\xeb\x3c\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", boot, 11,
        SECTOR_SIZE,
        per_cluster,
        1,  # reserved sectors
        2,  # number of FATs
        ROOT_ENTRIES,
        sectors if sectors < 0x10000 else 0,
        0xF8,
        fat_sectors,
        63,
        255,
        FAT_START_LBA,
        0 if sectors < 0x10000 else sectors,
    )
    boot[36] = 0x80
    boot[38] = 0x29
    boot[39:43] = b"RNSE"
    boot[43:54] = vol_label
    boot[54:62] = b"FAT16   "
    boot[510] = 0x55
    boot[511] = 0xAA

    fat_table = bytearray(fat_sectors * SECTOR_SIZE)
    struct.pack_into("<HH", fat_table, 0, 0xFFF8, 0xFFFF)

    root_dir = bytearray(ROOT_SECTORS * SECTOR_SIZE)
    if vol_label.strip():
        root_dir[0:11] = vol_label
        root_dir[11] = 0x08  # Volume ID attribute

    return bytes(boot), bytes(fat_table), bytes(root_dir), sectors


def build_sd_image(
    iso_path: Path,
    out_img: Path,
    fat_mb: int = 16,
    label: str = "RNSE_MEDIA",
) -> SdImageStats:
    """Create a bootable RNS-E 193 SD card image (FAT16 Partition 1 + raw ISO Partition 2 0x96)."""
    if not iso_path.is_file():
        raise FileNotFoundError(f"ISO image not found: {iso_path}")
    iso_bytes = iso_path.stat().st_size
    if iso_bytes < 17 * ISO_SECTOR_SIZE:
        raise ValueError(f"ISO image too small ({iso_bytes} B) to contain a valid PVD")

    boot, fat_table, root_dir, fat_sectors = build_fat16_metadata(fat_mb=fat_mb, label=label)
    fat_type = 0x06
    part2_type = 0x96
    part2_start_lba = FAT_START_LBA + fat_sectors  # 1-MiB aligned => 2048-byte ISO sector aligned
    part2_sectors = (iso_bytes + SECTOR_SIZE - 1) // SECTOR_SIZE
    total_sectors = ((part2_start_lba + part2_sectors + IMAGE_ALIGN_SECTORS - 1) // IMAGE_ALIGN_SECTORS) * IMAGE_ALIGN_SECTORS
    image_bytes = total_sectors * SECTOR_SIZE

    mbr = build_mbr(
        fat_start_lba=FAT_START_LBA,
        fat_sectors=fat_sectors,
        part2_start_lba=part2_start_lba,
        part2_sectors=part2_sectors,
        fat_type=fat_type,
        part2_type=part2_type,
    )

    out_img.parent.mkdir(parents=True, exist_ok=True)
    with out_img.open("wb") as dst:
        dst.write(mbr)
        dst.seek(FAT_START_LBA * SECTOR_SIZE)
        dst.write(boot)
        dst.write(fat_table)
        dst.write(fat_table)
        dst.write(root_dir)

        dst.seek(part2_start_lba * SECTOR_SIZE)
        with iso_path.open("rb") as src:
            shutil.copyfileobj(src, dst, COPY_CHUNK_BYTES)

        dst.truncate(image_bytes)

    return SdImageStats(
        image_path=out_img,
        image_bytes=image_bytes,
        fat_start_lba=FAT_START_LBA,
        fat_sectors=fat_sectors,
        fat_type=fat_type,
        part2_start_lba=part2_start_lba,
        part2_sectors=part2_sectors,
        part2_type=part2_type,
        iso_bytes=iso_bytes,
    )
