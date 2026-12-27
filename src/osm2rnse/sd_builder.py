"""Pure-Python SD card image builder with FAT16/FAT32 Partition 1 and 0x96 KIWI Partition 2."""

from __future__ import annotations

import struct
import sys
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, get_args

SECTOR_SIZE = 512
ISO_SECTOR_SIZE = 2048
FAT_START_LBA = 2048  # 1 MiB alignment
ROOT_ENTRIES = 512
ROOT_SECTORS = ROOT_ENTRIES * 32 // SECTOR_SIZE
IMAGE_ALIGN_SECTORS = 1024  # 512 KiB alignment (compatible with rnse fat.rs)
COPY_CHUNK_BYTES = 4 * 1024 * 1024

FsType = Literal["auto", "fat16", "fat32"]
MIN_FAT_MB = 16
MAX_FAT_MB = 30000
FAT32_MIN_MB = 64  # below this there are fewer than the 65525 clusters FAT32 requires
FAT32_AUTO_MB = 512
CARD_GB_CHOICES = (4, 8, 16, 32)
CARD_MARGIN = 0.02  # real cards of one nominal size differ in capacity
FAT32_RESERVED_SECTORS = 32
DISK_SIGNATURE_OFFSET = 0x1B8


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


def check_sd_options(fat_mb: int, fs: str = "auto", card_gb: int | None = None) -> None:
    """Raise ValueError for an impossible size/filesystem choice (call before a long build)."""
    if fs not in get_args(FsType):
        raise ValueError(f"SD filesystem must be auto, fat16 or fat32, got {fs!r}")
    if card_gb is not None:
        if card_gb not in CARD_GB_CHOICES:
            raise ValueError(f"SD card size must be one of {CARD_GB_CHOICES} GB, got {card_gb}")
        if fs == "fat16":
            raise ValueError("A card size preset needs FAT32 (FAT16 stops at 2000 MiB)")
        return
    if not (MIN_FAT_MB <= fat_mb <= MAX_FAT_MB):
        raise ValueError(f"SD FAT partition size must be between {MIN_FAT_MB} and {MAX_FAT_MB} MiB, got {fat_mb}")
    if fs == "fat16":
        _fat16_sectors_per_cluster(fat_mb)
    elif fs == "fat32" and fat_mb < FAT32_MIN_MB:
        raise ValueError(f"FAT32 needs at least {FAT32_MIN_MB} MiB, got {fat_mb}")


def card_fat_mb(card_gb: int, iso_bytes: int) -> int:
    """Partition 1 size in MiB so that the whole image fits a real card of the nominal (decimal) size."""
    usable_mib = card_gb * 10**9 * (1 - CARD_MARGIN) / 2**20
    # 2 MiB covers the 1 MiB start offset and the end alignment
    fat_mb = min(MAX_FAT_MB, int(usable_mib - iso_bytes / 2**20 - 2))
    if fat_mb < FAT32_MIN_MB:
        raise ValueError(f"The map ({iso_bytes:,} B) does not fit on a {card_gb} GB card")
    return fat_mb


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
    """Build a 512-byte MBR containing Partition 1 (FAT) and Partition 2 (0x96)."""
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


def _write_fat32(dst: BinaryIO, fat_mb: int, label: str) -> int:
    """Write a FAT32 volume at FAT_START_LBA, leaving all zero areas as holes. Return its sector count."""
    sectors = fat_mb * 2048
    per_cluster = 1 if fat_mb <= 260 else 8 if fat_mb <= 8192 else 16 if fat_mb <= 16384 else 32
    est_clusters = (sectors - FAT32_RESERVED_SECTORS) // per_cluster
    fat_sectors = ((est_clusters + 2) * 4 + SECTOR_SIZE - 1) // SECTOR_SIZE
    clusters = (sectors - FAT32_RESERVED_SECTORS - 2 * fat_sectors) // per_cluster

    vol_label = label.strip().upper().encode("ascii", "replace")[:11].ljust(11, b" ")

    boot = bytearray(SECTOR_SIZE)
    boot[0:3] = b"\xeb\x58\x90"
    boot[3:11] = b"MSDOS5.0"
    struct.pack_into("<HBHBHHBHHHII", boot, 11,
        SECTOR_SIZE, per_cluster, FAT32_RESERVED_SECTORS,
        2,  # number of FATs
        0, 0,  # no fixed root directory, no 16-bit sector count
        0xF8,
        0,  # no 16-bit FAT size
        63, 255, FAT_START_LBA, sectors,
    )
    # FAT size, flags, version, root cluster, FSInfo sector, backup boot sector
    struct.pack_into("<IHHIHH", boot, 36, fat_sectors, 0, 0, 2, 1, 6)
    boot[64] = 0x80
    boot[66] = 0x29
    boot[67:71] = b"RNSE"
    boot[71:82] = vol_label
    boot[82:90] = b"FAT32   "
    boot[510:512] = b"\x55\xaa"

    fsinfo = bytearray(SECTOR_SIZE)
    struct.pack_into("<I", fsinfo, 0, 0x41615252)
    struct.pack_into("<III", fsinfo, 484, 0x61417272, clusters - 1, 3)  # free clusters, next free
    struct.pack_into("<I", fsinfo, 508, 0xAA550000)

    base = FAT_START_LBA * SECTOR_SIZE
    for sector, data in ((0, boot), (1, fsinfo), (6, boot), (7, fsinfo)):
        dst.seek(base + sector * SECTOR_SIZE)
        dst.write(data)
    for copy in range(2):
        dst.seek(base + (FAT32_RESERVED_SECTORS + copy * fat_sectors) * SECTOR_SIZE)
        dst.write(struct.pack("<III", 0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF))  # media, EOC, root dir
    if vol_label.strip():
        dst.seek(base + (FAT32_RESERVED_SECTORS + 2 * fat_sectors) * SECTOR_SIZE)  # cluster 2
        dst.write(vol_label + b"\x08")
    return sectors


def _mark_sparse(f: BinaryIO) -> None:
    """NTFS zero-fills skipped areas unless the file is flagged sparse; other filesystems need nothing."""
    if sys.platform != "win32":
        return
    import ctypes
    import msvcrt

    try:
        kernel32 = ctypes.windll.kernel32
        fn = kernel32.DeviceIoControl
        fn.argtypes = [
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong),
            ctypes.c_void_p,
        ]
        fn.restype = ctypes.c_int
        returned = ctypes.c_ulong()
        handle = ctypes.c_void_p(msvcrt.get_osfhandle(f.fileno()))
        # FSCTL_SET_SPARSE; a failure (FAT32/exFAT target) only costs speed
        fn(handle, 0x900C4, None, 0, None, 0, ctypes.byref(returned), None)
    except (OSError, AttributeError):
        return


def build_sd_image(
    iso_path: Path,
    out_img: Path,
    fat_mb: int = 16,
    label: str = "RNSE_MEDIA",
    fs: FsType = "auto",
    card_gb: int | None = None,
) -> SdImageStats:
    """Create a bootable RNS-E 193 SD card image (FAT16/FAT32 Partition 1 + raw ISO Partition 2 0x96).

    card_gb (4/8/16/32) overrides fat_mb so that the image fills a real card of that size.
    """
    if not iso_path.is_file():
        raise FileNotFoundError(f"ISO image not found: {iso_path}")
    iso_bytes = iso_path.stat().st_size
    if iso_bytes < 17 * ISO_SECTOR_SIZE:
        raise ValueError(f"ISO image too small ({iso_bytes} B) to contain a valid PVD")

    check_sd_options(fat_mb, fs, card_gb)
    if card_gb is not None:
        fat_mb = card_fat_mb(card_gb, iso_bytes)
    fat32 = fs == "fat32" or (fs == "auto" and fat_mb >= FAT32_AUTO_MB)
    fat_sectors = fat_mb * 2048
    fat_type = 0x0C if fat32 else 0x06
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
        _mark_sparse(dst)
        dst.write(mbr)
        if fat32:
            _write_fat32(dst, fat_mb, label)
        else:
            boot, fat_table, root_dir, _ = build_fat16_metadata(fat_mb=fat_mb, label=label)
            dst.seek(FAT_START_LBA * SECTOR_SIZE)
            dst.write(boot)
            dst.write(fat_table)
            dst.write(fat_table)
            dst.write(root_dir)

        dst.seek(part2_start_lba * SECTOR_SIZE)
        signature = zlib.crc32(mbr)
        with iso_path.open("rb") as src:
            while chunk := src.read(COPY_CHUNK_BYTES):
                signature = zlib.crc32(chunk, signature)
                dst.write(chunk)

        # Windows takes two cards with the same signature for one disk; 0 means that there is none
        dst.seek(DISK_SIGNATURE_OFFSET)
        dst.write(struct.pack("<I", signature or 1))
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
