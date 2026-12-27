"""SD image builder (FAT16/FAT32 + 0x96), its CLI/GUI options and the pure ISO root directory."""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import urllib.error
from pathlib import Path

import pytest
from test_gui_bbox import _post, base_url  # noqa: F401 - fixture

from osm2rnse.cli import main
from osm2rnse.iso_builder import build_iso
from osm2rnse.iso_pure import build_pure_iso
from osm2rnse.sd_builder import CARD_GB_CHOICES, build_sd_image, card_fat_mb

ISO_BYTES = 40 * 2048
P1 = 2048 * 512


@pytest.fixture
def iso(tmp_path: Path) -> Path:
    data = bytearray(ISO_BYTES)
    data[16 * 2048 : 16 * 2048 + 6] = b"\x01CD001"
    path = tmp_path / "t.iso"
    path.write_bytes(data)
    return path


def _read(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(size)


def _partitions(img: Path) -> list[tuple[int, int, int]]:
    mbr = _read(img, 0, 512)
    assert mbr[510:] == b"\x55\xaa"
    return [(mbr[o + 4], *struct.unpack_from("<II", mbr, o + 8)) for o in (446, 462)]


def _check_fat32(img: Path, fat_mb: int) -> None:
    boot = _read(img, P1, 512)
    bps, spc, reserved, nfats, root_entries, total16 = struct.unpack_from("<HBHBHH", boot, 11)
    assert (bps, reserved, nfats, root_entries, total16) == (512, 32, 2, 0, 0)
    hidden, total = struct.unpack_from("<II", boot, 28)
    assert (hidden, total) == (2048, fat_mb * 2048)
    fat_sz, _flags, _ver, root_cluster, fsinfo_sec, backup = struct.unpack_from("<IHHIHH", boot, 36)
    assert (root_cluster, fsinfo_sec, backup) == (2, 1, 6)
    assert boot[82:90] == b"FAT32   " and boot[510:] == b"\x55\xaa"
    assert _read(img, P1 + 6 * 512, 512) == boot

    clusters = (total - reserved - nfats * fat_sz) // spc
    assert clusters >= 65525 and fat_sz * 128 >= clusters + 2
    fsinfo = _read(img, P1 + 512, 512)
    assert struct.unpack_from("<I", fsinfo, 0)[0] == 0x41615252
    assert struct.unpack_from("<III", fsinfo, 484) == (0x61417272, clusters - 1, 3)
    assert struct.unpack_from("<I", fsinfo, 508)[0] == 0xAA550000

    for copy in range(2):
        head = _read(img, P1 + (reserved + copy * fat_sz) * 512, 16)
        assert struct.unpack("<IIII", head) == (0x0FFFFFF8, 0x0FFFFFFF, 0x0FFFFFFF, 0)
    assert _read(img, P1 + (reserved + nfats * fat_sz) * 512, 12) == b"RNSE_MEDIA \x08"


def _fsck(img: Path, fat_mb: int, tmp_path: Path) -> None:
    fsck = shutil.which("fsck.vfat")
    if not fsck:
        return
    # Copy only the FAT32/FAT16 metadata + first cluster and sparse-truncate the zero data area
    boot = _read(img, P1, 512)
    spc, reserved, nfats, root_entries, _, fat16_sz = struct.unpack_from("<BHBHHxH", boot, 13)
    if fat16_sz:
        meta_sectors = reserved + nfats * fat16_sz + (root_entries * 32 + 511) // 512
    else:
        fat32_sz = struct.unpack_from("<I", boot, 36)[0]
        meta_sectors = reserved + nfats * fat32_sz + spc
    volume = tmp_path / "p1.fat"
    with img.open("rb") as src, volume.open("wb") as dst:
        src.seek(P1)
        remaining = meta_sectors * 512
        while remaining:
            chunk = src.read(min(remaining, 1 << 20))
            if any(chunk):
                dst.write(chunk)
            else:
                dst.seek(len(chunk), 1)
            remaining -= len(chunk)
        dst.truncate(fat_mb * 2048 * 512)
    result = subprocess.run([fsck, "-n", str(volume)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("fat_mb", "fs", "fat_type"),
    [(16, "auto", 0x06), (511, "auto", 0x06), (512, "auto", 0x0C), (512, "fat16", 0x06), (64, "fat32", 0x0C),
     (261, "fat32", 0x0C)],
)
def test_filesystem_choice_layout_and_fsck(iso: Path, tmp_path: Path, fat_mb: int, fs: str, fat_type: int) -> None:
    img = tmp_path / "sd.img"
    stats = build_sd_image(iso, img, fat_mb=fat_mb, fs=fs)
    p2_lba = 2048 + fat_mb * 2048
    assert stats.fat_type == fat_type
    assert _partitions(img) == [(fat_type, 2048, fat_mb * 2048), (0x96, p2_lba, ISO_BYTES // 512)]
    assert p2_lba % 2048 == 0 and img.stat().st_size == stats.image_bytes
    assert _read(img, p2_lba * 512, ISO_BYTES) == iso.read_bytes()
    if fat_type == 0x0C:
        _check_fat32(img, fat_mb)
    else:
        assert _read(img, P1 + 54, 8) == b"FAT16   "
    _fsck(img, fat_mb, tmp_path)


@pytest.mark.parametrize("card_gb", CARD_GB_CHOICES)
def test_card_size_image_fits_and_stays_sparse(iso: Path, tmp_path: Path, card_gb: int) -> None:
    img = tmp_path / "card.img"
    stats = build_sd_image(iso, img, card_gb=card_gb)
    fat_mb = stats.fat_sectors // 2048
    assert fat_mb == card_fat_mb(card_gb, ISO_BYTES)
    assert card_gb * 10**9 * 0.97 < stats.image_bytes <= card_gb * 10**9 * 0.98
    assert stats.part2_start_lba % 2048 == 0
    st = img.stat()
    if hasattr(st, "st_blocks"):
        # APFS allocates larger sparse extents (~16 MiB for a 32 GB image) than ext4; < 32 MiB proves sparsity (< 1%)
        assert st.st_blocks * 512 < 32_000_000
    _check_fat32(img, fat_mb)
    _fsck(img, fat_mb, tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [{"fat_mb": 15}, {"fat_mb": 30001}, {"fat_mb": 2001, "fs": "fat16"}, {"fat_mb": 63, "fs": "fat32"},
     {"fs": "ntfs"}, {"card_gb": 64}, {"card_gb": 8, "fs": "fat16"}],
)
def test_impossible_choices_are_rejected(iso: Path, tmp_path: Path, kwargs: dict) -> None:
    with pytest.raises(ValueError):
        build_sd_image(iso, tmp_path / "sd.img", **kwargs)


def test_card_too_small_for_map() -> None:
    with pytest.raises(ValueError, match="does not fit"):
        card_fat_mb(4, 4 * 10**9)


@pytest.mark.parametrize("flags", [["--sd-fat-mb", "30001"], ["--sd-card-gb", "8", "--sd-fs", "fat16"],
                                   ["--sd-card-gb", "64"]])
def test_cli_rejects_before_building(flags: list[str], capsys: pytest.CaptureFixture) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["missing.osm.pbf", "-o", "x.img", *flags])
    assert exc.value.code == 2 and "usage:" in capsys.readouterr().err


@pytest.mark.parametrize(
    "body",
    [{"sd_fat_mb": 30001}, {"sd_card_gb": 64}, {"sd_fs": "ntfs"}, {"sd_card_gb": 8, "sd_fs": "fat16"}],
)
def test_gui_rejects_bad_sd_options(base_url: str, tmp_path: Path, body: dict) -> None:  # noqa: F811
    source = tmp_path / "in.osm.pbf"
    source.write_bytes(b"x")
    payload = json.dumps({"input_path": str(source), "output_format": "sd", **body}).encode()
    with pytest.raises(urllib.error.HTTPError) as exc:
        _post(f"{base_url}/api/build", payload, {"Content-Type": "application/json"})
    error = json.loads(exc.value.read())["error"]
    assert "SD" in error or "FAT" in error


def test_pure_iso_root_directory_spanning_sectors(tmp_path: Path) -> None:
    # 43 files fill root sector 1 so far that only the generated PAD.BIN record opens sector 2
    for count in (1, 40, 41, 42, 43, 44, 45, 120):
        out = build_pure_iso({f"F{i:03}.BIN": b"x" for i in range(count)}, tmp_path / "d.iso", min_sectors=300)
        lba, size = (struct.unpack("<I", _read(out, 16 * 2048 + o, 4))[0] for o in (158, 166))
        records = _read(out, lba * 2048, size)
        assert records.count(b";1") == count + 1 and b"PAD.BIN;1" in records
        assert struct.unpack_from("<I", records, 10)[0] == size  # "." agrees with the PVD root record


@pytest.mark.parametrize("backend", ["pure", "xorriso"])
def test_sd_fit_data_omits_pad_bin_and_shrinks_part2(tmp_path: Path, backend: str) -> None:
    if backend == "xorriso" and not shutil.which("xorriso"):
        pytest.skip("xorriso not installed")
    alldata = b"\xAA" * (64 * 1024)
    region = b"\xBB" * (16 * 1024)
    compact_iso = build_iso(
        alldata,
        tmp_path / f"compact_{backend}.iso",
        extra_files={"REGION.KWI": region},
        backend=backend,
        min_sectors=0,
    )
    iso_sz = compact_iso.stat().st_size
    # Compact ISO has valid PVD, NO PAD.BIN, and is tiny (< 2 MiB instead of ~883 MiB)
    assert _read(compact_iso, 16 * 2048, 6) == b"\x01CD001"
    lba, size = (struct.unpack("<I", _read(compact_iso, 16 * 2048 + o, 4))[0] for o in (158, 166))
    root_recs = _read(compact_iso, lba * 2048, size)
    assert b"ALLDATA.KWI;1" in root_recs and b"REGION.KWI;1" in root_recs
    assert b"PAD.BIN" not in root_recs
    assert iso_sz < 2 * 1024 * 1024

    # Building a 32 GB SD image with compact ISO gives almost the full card to FAT32 Partition 1
    sd_img = tmp_path / f"sd_{backend}.img"
    stats = build_sd_image(compact_iso, sd_img, card_gb=32)
    assert stats.fat_type == 0x0C
    assert stats.part2_sectors == (iso_sz + 511) // 512
    assert stats.fat_sectors // 2048 > 29_500  # ~880 MiB saved over padded 883 MiB ISO
    assert _read(sd_img, stats.part2_start_lba * 512 + 16 * 2048, 6) == b"\x01CD001"
