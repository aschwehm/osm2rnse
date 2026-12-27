"""Update of the 0x96 partition: partition 1 stays bit-identical, unsafe targets are refused."""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_gui_bbox import _get, _post, base_url  # noqa: F401 - fixture
from test_osm2rnse import _make_synthetic_pbf

from osm2rnse import sd_updater as sd
from osm2rnse.cli import main
from osm2rnse.sd_builder import build_sd_image

P1 = 2048 * 512
CARD_BYTES = 80 * 2**20
SONGS = {"TRACK01": b"ID3\x03" + bytes(range(256)) * 700, "TRACK02": b"\xff\xfb\x90\x00" + b"mp3 frame " * 9000}
JSON = {"Content-Type": "application/json"}


def _iso(path: Path, sectors: int, fill: int) -> Path:
    data = bytearray(bytes([fill, 255 - fill, sectors & 0xFF, 7]) * (sectors * 512))
    data[: 16 * 2048] = bytes(16 * 2048)
    pvd = b"\x01CD001\x01\x00" + b" " * 32 + f"MAP{fill}".encode().ljust(32)
    data[16 * 2048 : 17 * 2048] = pvd.ljust(2048, b"\0")
    path.write_bytes(data)
    return path


def _add_songs(img: Path) -> dict[str, tuple[int, int]]:
    """Put the MP3s into the empty FAT volume by hand; return their absolute (offset, size) in the image."""
    with img.open("r+b") as f:
        f.seek(P1)
        boot = f.read(512)
        spc, reserved, nfats, root_entries = struct.unpack_from("<BHBH", boot, 13)
        fat32 = root_entries == 0
        fat_size = struct.unpack_from("<I", boot, 36)[0] if fat32 else struct.unpack_from("<H", boot, 22)[0]
        root = P1 + (reserved + nfats * fat_size) * 512
        data = root + root_entries * 32  # cluster 2
        cluster_bytes = spc * 512
        entry_format, end = ("<I", 0x0FFFFFFF) if fat32 else ("<H", 0xFFFF)
        entry_size = struct.calcsize(entry_format)

        cluster, where, slots = 3 if fat32 else 2, {}, b""
        for name, content in SONGS.items():
            count = -(-len(content) // cluster_bytes)
            offset = data + (cluster - 2) * cluster_bytes
            f.seek(offset)
            f.write(content)
            chain = b"".join(
                struct.pack(entry_format, end if i == count - 1 else cluster + i + 1) for i in range(count)
            )
            for copy in range(nfats):
                f.seek(P1 + (reserved + copy * fat_size) * 512 + cluster * entry_size)
                f.write(chain)
            slots += struct.pack(
                "<8s3sBBBHHHHHHHI", name.ljust(8).encode(), b"MP3", 0x20, 0, 0, 0, 0x5D9B, 0x5D9B,
                cluster >> 16, 0, 0x5D9B, cluster & 0xFFFF, len(content),
            )
            where[name] = (offset, len(content))
            cluster += count
        f.seek(root + 32)  # behind the volume label
        f.write(slots)
        if fat32:
            for sector in (1, 7):
                f.seek(P1 + sector * 512 + 488)
                clusters = (struct.unpack_from("<I", boot, 32)[0] - reserved - nfats * fat_size) // spc
                f.write(struct.pack("<II", clusters + 2 - cluster, cluster))
    return where


def _sha(path: Path, start: int, end: int) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        f.seek(start)
        while start < end:
            chunk = f.read(min(1 << 20, end - start))
            digest.update(chunk)
            start += len(chunk)
    return digest.hexdigest()


def _read(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as f:
        f.seek(offset)
        return f.read(size)


def _fsck(img: Path, sectors: int, tmp_path: Path) -> None:
    tool = shutil.which("fsck.fat")
    if not tool:
        return
    volume = tmp_path / "p1.fat"
    with img.open("rb") as src, volume.open("wb") as dst:
        src.seek(P1)
        remaining = sectors * 512
        while remaining:
            chunk = src.read(min(1 << 20, remaining))
            dst.write(chunk)
            remaining -= len(chunk)
    result = subprocess.run([tool, "-n", str(volume)], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 files" in result.stdout or "2 files" in result.stdout, result.stdout  # the MP3s (and the label)


@pytest.fixture(params=[("fat16", 16), ("fat32", 64)], ids=["fat16", "fat32"])
def card(request, tmp_path: Path) -> Path:
    """A card larger than its partitions, with songs in partition 1 and a 400-sector map in partition 2."""
    fs, fat_mb = request.param
    img = tmp_path / "card.img"
    build_sd_image(_iso(tmp_path / "old.iso", 400, 1), img, fat_mb=fat_mb, fs=fs)
    with img.open("r+b") as f:
        f.truncate(CARD_BYTES)
    return img


# ── The promise: music stays ──


def test_music_partition_is_bit_identical(card: Path, tmp_path: Path) -> None:
    songs = _add_songs(card)
    before = sd.inspect_sd_target(card)
    p2 = before.part2_start_lba * 512
    assert before.has_iso and before.iso_volume_id == "MAP1" and not before.is_device
    assert before.max_part2_sectors == CARD_BYTES // 512 - before.part2_start_lba
    _fsck(card, before.part1_sectors, tmp_path)
    low, head, mbr = _sha(card, 0x200, p2), _sha(card, 0, 462), _read(card, 0, 512)

    for sectors, fill in ((150, 2), (150, 3), (2000, 4), (400, 5)):  # smaller, same size, larger, back
        iso = _iso(tmp_path / f"new{fill}.iso", sectors, fill)
        progress: list[tuple[int, int]] = []
        result = sd.update_sd_partition2(card, iso, progress_cb=lambda *p: progress.append(p))
        assert result.bytes_written == iso.stat().st_size and progress[-1] == (result.iso_bytes, result.iso_bytes)

        assert _sha(card, 0x200, p2) == low
        assert _sha(card, 0, 462) == head
        now = _read(card, 0, 512)
        assert now[446:462] == mbr[446:462] and now[478:] == mbr[478:]
        assert now[462] == mbr[462] and now[466] == 0x96
        assert struct.unpack_from("<II", now, 470) == (before.part2_start_lba, sectors * 4)
        assert _read(card, p2, iso.stat().st_size) == iso.read_bytes()
        assert _read(card, p2 + 0x8001, 5) == b"CD001"
        assert card.stat().st_size == CARD_BYTES
        for name, (offset, size) in songs.items():
            assert _read(card, offset, size) == SONGS[name]
        _fsck(card, before.part1_sectors, tmp_path)
    assert _read(card, 0, 512) == mbr  # original size again, so the whole MBR is the original one


def test_every_write_is_inside_partition_2(card: Path, tmp_path: Path, monkeypatch) -> None:
    writes: list[tuple[int, int]] = []
    real = sd._write_at

    def spy(fd: int, offset: int, data: bytes) -> None:
        writes.append((offset, len(data)))
        real(fd, offset, data)

    monkeypatch.setattr(sd, "_write_at", spy)
    p2 = sd.inspect_sd_target(card).part2_start_lba * 512
    sd.update_sd_partition2(card, _iso(tmp_path / "same.iso", 400, 9))
    assert writes == [(p2, 400 * 2048)]  # same size: the MBR is not written at all
    writes.clear()
    sd.update_sd_partition2(card, _iso(tmp_path / "less.iso", 100, 9))
    assert writes == [(p2, 100 * 2048), (462, 16)]


def test_dry_run_writes_nothing(card: Path, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sd, "_write_at", lambda *_a: pytest.fail("dry run wrote"))
    before, mtime = _sha(card, 0, CARD_BYTES), card.stat().st_mtime_ns
    result = sd.update_sd_partition2(card, _iso(tmp_path / "n.iso", 900, 2), dry_run=True)
    assert result.dry_run and result.bytes_written == 0 and result.new_part2_sectors == 3600
    assert _sha(card, 0, CARD_BYTES) == before and card.stat().st_mtime_ns == mtime


def test_bad_readback_is_an_error(card: Path, tmp_path: Path, monkeypatch) -> None:
    real = sd._write_at
    monkeypatch.setattr(sd, "_write_at", lambda fd, off, data: real(fd, off, data[:-1] + b"\x99"))
    with pytest.raises(sd.SdUpdateError, match="verification failed"):
        sd.update_sd_partition2(card, _iso(tmp_path / "same.iso", 400, 9))


# ── Refusals ──


def _patch(img: Path, offset: int, data: bytes) -> None:
    with img.open("r+b") as f:
        f.seek(offset)
        f.write(data)


@pytest.mark.parametrize(
    ("offset", "data", "message"),
    [
        (510, b"\0\0", "MBR signature"),
        (450, b"\x07", "not FAT16/FAT32"),
        (450, b"\xee", "not FAT16/FAT32"),
        (466, b"\x83", "not an RNS-E map partition"),
        (466, b"\x00", "not an RNS-E map partition"),
        (470, struct.pack("<I", 4096), "overlaps partition 1"),
        (470, struct.pack("<I", 0), "overlaps partition 1"),
        (470, struct.pack("<I", 0x7FFFFFFF), "behind the end"),
        (482, b"\x83" + bytes(3) + struct.pack("<II", 2048, 0x7000000), "another partition overlaps"),
    ],
)
def test_unsafe_layouts_are_refused(card: Path, tmp_path: Path, offset: int, data: bytes, message: str) -> None:
    _patch(card, offset, data)
    before = _sha(card, 0, CARD_BYTES)
    iso = _iso(tmp_path / "n.iso", 100, 2)
    with pytest.raises(sd.SdUpdateError, match=message):
        sd.inspect_sd_target(card)
    with pytest.raises(sd.SdUpdateError, match=message):
        sd.update_sd_partition2(card, iso)
    assert _sha(card, 0, CARD_BYTES) == before


def test_oversized_iso_is_refused(card: Path, tmp_path: Path) -> None:
    info = sd.inspect_sd_target(card)
    before = _sha(card, 0, CARD_BYTES)
    fits = info.max_part2_sectors // 4
    with pytest.raises(sd.SdUpdateError, match="does not fit"):
        sd.update_sd_partition2(card, _iso(tmp_path / "big.iso", fits + 1, 2))
    assert _sha(card, 0, CARD_BYTES) == before
    # A third partition behind the map limits the space as well
    _patch(card, 482, b"\x83" + bytes(3) + struct.pack("<II", info.part2_start_lba + 1600, 100))
    with pytest.raises(sd.SdUpdateError, match="does not fit"):
        sd.update_sd_partition2(card, _iso(tmp_path / "mid.iso", 401, 2))
    sd.update_sd_partition2(card, _iso(tmp_path / "ok.iso", 400, 2))


def test_bad_iso_is_refused(card: Path, tmp_path: Path) -> None:
    junk = tmp_path / "junk.iso"
    junk.write_bytes(bytes(100 * 2048))
    odd = _iso(tmp_path / "odd.iso", 100, 2)
    with odd.open("ab") as f:
        f.write(b"x")
    for path, message in ((junk, "not a valid ISO"), (odd, "not a valid ISO"), (tmp_path / "no.iso", "not found"),
                          (card, "same file")):
        with pytest.raises(sd.SdUpdateError, match=message):
            sd.update_sd_partition2(card, path)


# ── Devices ──


def _fake_device(card: Path, monkeypatch, **changes) -> sd.SdDevice:
    """Let the image pass as a device node: stat() says "not a regular file", the device list decides."""
    device = sd.SdDevice(os.path.realpath(card), "Card", CARD_BYTES, True, [], None)
    for key, value in changes.items():
        setattr(device, key, value)
    monkeypatch.setattr(sd, "stat", SimpleNamespace(S_ISREG=lambda _mode: False))
    monkeypatch.setattr(sd, "list_sd_devices", lambda: [device])
    return device


def test_device_must_be_listed_as_removable(card: Path, tmp_path: Path, monkeypatch) -> None:
    iso = _iso(tmp_path / "n.iso", 100, 2)
    before = _sha(card, 0, CARD_BYTES)
    with monkeypatch.context() as m:
        _fake_device(card, m)
        m.setattr(sd, "list_sd_devices", lambda: [])  # a fixed disk is never in the list
        for call in (lambda: sd.inspect_sd_target(card), lambda: sd.update_sd_partition2(card, iso)):
            with pytest.raises(sd.SdUpdateError, match="not a removable SD card"):
                call()
    assert _sha(card, 0, CARD_BYTES) == before


@pytest.mark.skipif(sys.platform == "win32", reason="Windows can write behind a mounted volume")
def test_mounted_device_is_refused_but_can_be_checked(card: Path, tmp_path: Path, monkeypatch) -> None:
    iso = _iso(tmp_path / "n.iso", 100, 2)
    with monkeypatch.context() as m:
        _fake_device(card, m, mountpoints=["/media/MUSIC BOX"])
        assert sd.update_sd_partition2(card, iso, dry_run=True).info.mountpoints == ["/media/MUSIC BOX"]
        with pytest.raises(sd.SdUpdateError, match="mounted"):
            sd.update_sd_partition2(card, iso)


@pytest.mark.parametrize(
    ("platform", "needle"), [("linux", "sudo"), ("darwin", "diskutil unmountDisk"), ("win32", "administrator")]
)
def test_denied_access_explains_what_to_do(card: Path, tmp_path: Path, monkeypatch, platform: str, needle: str) -> None:
    def denied(*_args) -> int:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(sd.os, "open", denied)
    monkeypatch.setattr(sd.sys, "platform", platform)
    with pytest.raises(sd.SdPermissionError, match=needle):
        with sd._open_target(str(card), write=True):
            pass


def _sysfs(root: Path, name: str, *, removable: str, kind: str = "", size: int = 1000, part: bool = True) -> None:
    disk = root / name
    (disk / "device").mkdir(parents=True)
    (disk / "removable").write_text(removable)
    (disk / "size").write_text(str(size))
    (disk / "dev").write_text("250:0")
    (disk / "device/model").write_text("Reader")
    if kind:
        (disk / "device/type").write_text(kind)
    if part:
        node = disk / (f"{name}p1" if name[-1].isdigit() else f"{name}1")
        (node / "holders").mkdir(parents=True)
        (node / "partition").write_text("1")
        (node / "dev").write_text("250:1")


@pytest.mark.skipif(sys.platform != "linux", reason="sysfs")
def test_linux_lists_only_safe_removable_disks(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "block"
    for name, options in {
        "sda": {"removable": "0"},  # fixed disk
        "sdb": {"removable": "1"},  # card reader
        "sdc": {"removable": "1", "size": 0},  # empty slot
        "sdd": {"removable": "1"},  # holds /boot
        "sde": {"removable": "1"},  # LUKS on top
        "sdf": {"removable": "1"},  # swap
        "mmcblk0": {"removable": "0", "kind": "SD"},  # built-in SD slot
        "mmcblk1": {"removable": "0", "kind": "MMC"},  # soldered eMMC
        "nvme0n1": {"removable": "0"},
    }.items():
        _sysfs(root, name, **options)
    (root / "sde/sde1/holders/dm-0").mkdir()
    mounts, swaps = tmp_path / "mounts", tmp_path / "swaps"
    mounts.write_text(
        "/dev/sda1 / ext4 rw 0 0\n/dev/sdd1 /boot vfat rw 0 0\n"
        "/dev/sdb1 /media/MY\\040MUSIC vfat rw 0 0\nproc /proc proc rw 0 0\n"
    )
    swaps.write_text("Filename Type Size Used Priority\n/dev/sdf1 partition 1 0 -2\n")
    monkeypatch.setattr(sd, "_SYS_BLOCK", root)
    monkeypatch.setattr(sd, "_PROC_MOUNTS", mounts)
    monkeypatch.setattr(sd, "_PROC_SWAPS", swaps)
    found = sd._linux_devices()
    assert [(d.path, d.mountpoints) for d in found] == [("/dev/mmcblk0", []), ("/dev/sdb", ["/media/MY MUSIC"])]
    assert all(d.removable and d.size_bytes == 512_000 for d in found)

    # The root device counts as well when /proc/mounts does not name it
    monkeypatch.setattr(sd, "_linux_system_devnums", lambda: {"250:1"})
    assert sd._linux_devices() == []


def test_macos_lists_only_safe_removable_disks(monkeypatch) -> None:
    disks = {
        "disk0": {"RemovableMedia": False, "TotalSize": 5},
        "disk4": {"RemovableMedia": True, "TotalSize": 32_000, "MediaName": "SD Card"},
        "disk5": {"RemovableMedia": False, "TotalSize": 7},  # USB SSD
        "disk6": {"RemovableMedia": True, "TotalSize": 7},  # macOS runs from it
        "/": {"ParentWholeDisk": "disk9", "APFSPhysicalStores": [{"APFSPhysicalStore": "disk6s2"}]},
    }

    def run(cmd: list[str]) -> bytes:
        if cmd[1] == "info":
            return plistlib.dumps(disks[cmd[-1]])
        parts = [{"DeviceIdentifier": "disk4", "Partitions": [{"MountPoint": "/Volumes/MUSIC"}, {}]}]
        return plistlib.dumps({"WholeDisks": [d for d in disks if d != "/"], "AllDisksAndPartitions": parts})

    monkeypatch.setattr(sd, "_run", run)
    assert sd._macos_devices() == [sd.SdDevice("/dev/disk4", "SD Card", 32_000, True, ["/Volumes/MUSIC"], None)]


def test_windows_lists_only_safe_removable_disks(monkeypatch) -> None:
    good = {
        "DeviceID": "\\\\.\\PHYSICALDRIVE2", "Model": "SD Reader", "Size": 32_000, "MediaType": "Removable Media",
        "InterfaceType": "USB", "BusType": "USB", "IsBoot": False, "IsSystem": False, "Mounts": ["E:\\"],
    }
    disks = [
        good,
        {**good, "MediaType": "Fixed hard disk media", "InterfaceType": "SCSI", "BusType": "NVMe"},
        {**good, "MediaType": "External hard disk media"},
        {**good, "MediaType": None},
        {**good, "InterfaceType": "IDE", "BusType": "SATA"},
        {**good, "IsBoot": True},
        {**good, "IsSystem": None},  # unknown is not good enough
        {**good, "Size": None},
    ]
    monkeypatch.setattr(sd, "_run", lambda _cmd: json.dumps(disks).encode())
    assert sd._windows_devices() == [sd.SdDevice(good["DeviceID"], "SD Reader", 32_000, True, ["E:\\"], None)]


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_windows_script_syntax() -> None:
    parser = "[Management.Automation.Language.Parser]"
    check = f"$e=$null;[void]{parser}::ParseInput($env:SCRIPT,[ref]$null,[ref]$e);exit $e.Count"
    env = {**os.environ, "SCRIPT": sd._WINDOWS_DISKS}
    subprocess.run(["pwsh", "-NoProfile", "-Command", check], check=True, env=env)


# ── CLI ──


def test_cli_needs_yes_without_a_terminal(card: Path, tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO())
    iso = _iso(tmp_path / "n.iso", 100, 2)
    before = _sha(card, 0, CARD_BYTES)
    args = ["--update-sd", str(card), "--iso", str(iso)]
    assert main(args) == 1
    assert "--yes" in capsys.readouterr().err
    assert main([*args, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "UNTOUCHED" in out and "Nothing was written" in out
    assert _sha(card, 0, CARD_BYTES) == before
    assert main([*args, "--yes"]) == 0
    assert "Wrote and verified" in capsys.readouterr().out
    assert sd.inspect_sd_target(card).iso_volume_id == "MAP2"


@pytest.mark.parametrize(("answer", "code"), [("yes", 0), ("y", 1), ("", 1)])
def test_cli_asks_in_a_terminal(card: Path, tmp_path: Path, monkeypatch, answer: str, code: int) -> None:
    monkeypatch.setattr("sys.stdin.isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda _prompt: answer)
    assert main(["--update-sd", str(card), "--iso", str(_iso(tmp_path / "n.iso", 100, 2))]) == code
    assert sd.inspect_sd_target(card).iso_volume_id == ("MAP1" if code else "MAP2")


def test_cli_build_and_update(card: Path, tmp_path: Path, capsys) -> None:
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    p2 = sd.inspect_sd_target(card).part2_start_lba * 512
    low = _sha(card, 0x200, p2)
    common = [str(pbf), "--update-sd", str(card), "--sd-fit-data", "--iso-backend", "pure", "--workers", "1", "--yes"]
    assert main(common) == 0
    info = sd.inspect_sd_target(card)
    assert info.iso_volume_id != "MAP1" and _sha(card, 0x200, p2) == low
    assert not list(tmp_path.glob(".osm2rnse_tmp"))

    out = tmp_path / "keep.iso"
    assert main([*common, "-o", str(out)]) == 0
    assert out.stat().st_size > 450_000 * 2048  # the DVD file keeps its padding, the card gets the compact map
    assert sd.inspect_sd_target(card).part2_sectors == info.part2_sectors


def test_cli_checks_the_card_before_the_build(tmp_path: Path, capsys, monkeypatch) -> None:
    monkeypatch.setattr("osm2rnse.cli.read_osm", lambda *_a, **_k: pytest.fail("built first"))
    pbf = tmp_path / "mini.osm.pbf"
    _make_synthetic_pbf(pbf)
    assert main([str(pbf), "--update-sd", str(tmp_path / "missing.img"), "--yes"]) == 1
    assert "not found" in capsys.readouterr().err


@pytest.mark.parametrize(
    "args",
    [
        ["--iso", "x.iso"],
        ["--dry-run", "a.pbf", "-o", "x.iso"],
        ["a.pbf", "--update-sd", "c.img", "--iso", "x.iso"],
        ["a.pbf", "--update-sd", "c.img", "-o", "x.img"],
        ["--update-sd", "c.img"],
    ],
)
def test_cli_rejects_unclear_combinations(args: list[str]) -> None:
    with pytest.raises(SystemExit) as err:
        main(args)
    assert err.value.code == 2


def test_cli_list_devices(monkeypatch, capsys) -> None:
    monkeypatch.setattr(sd, "list_sd_devices", lambda: [sd.SdDevice("/dev/sdx", "Reader", 32 * 10**9, True, [], None)])
    assert main(["--list-sd-devices"]) == 0
    assert "/dev/sdx  32.0 GB  Reader  [needs administrator rights]  not mounted" in capsys.readouterr().out


# ── GUI ──


def test_gui_inspect_and_update(base_url: str, card: Path, tmp_path: Path, monkeypatch) -> None:  # noqa: F811
    monkeypatch.setattr(sd, "list_sd_devices", lambda: [])
    assert json.loads(_get(f"{base_url}/api/sd/devices")) == {"devices": [], "last_iso": ""}
    body = {"target": str(card), "iso_path": str(_iso(tmp_path / "n.iso", 100, 2))}

    def post(path: str, data: dict, headers: dict[str, str] = JSON) -> dict:
        return _post(f"{base_url}/api/sd/{path}", json.dumps(data).encode(), headers)

    p2 = sd.inspect_sd_target(card).part2_start_lba * 512
    low, everything = _sha(card, 0x200, p2), _sha(card, 0, CARD_BYTES)
    assert post("inspect", {"target": str(card)})["info"]["has_iso"]
    plan = post("inspect", body)
    assert plan["dry_run"] and plan["new_part2_sectors"] == 400 and plan["info"]["part2_sectors"] == 1600
    for data, headers, code in ((body, JSON, 400), ({**body, "confirm": True}, {"Content-Type": "text/plain"}, 415)):
        with pytest.raises(urllib.error.HTTPError) as err:
            post("update", data, headers)
        assert err.value.code == code
    assert _sha(card, 0, CARD_BYTES) == everything

    job = post("update", {**body, "confirm": True})
    snap = json.loads(_get(f"{base_url}/api/events/{job['job_id']}").decode().strip().split("data: ")[-1])
    assert (snap["status"], snap["progress_pct"], snap["kind"]) == ("completed", 100, "sd"), snap["error"]
    assert _sha(card, 0x200, p2) == low and sd.inspect_sd_target(card).iso_volume_id == "MAP2"


def test_gui_reports_missing_rights(base_url: str, card: Path, monkeypatch) -> None:  # noqa: F811
    def denied(_target) -> None:
        raise sd.SdPermissionError("use sudo")

    monkeypatch.setattr(sd, "inspect_sd_target", denied)
    with pytest.raises(urllib.error.HTTPError) as err:
        _post(f"{base_url}/api/sd/inspect", json.dumps({"target": str(card)}).encode(), JSON)
    assert err.value.code == 403
    assert json.loads(err.value.read()) == {"error": "use sudo", "needs_elevation": True}
