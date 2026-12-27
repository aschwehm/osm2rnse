"""Replace only the 0x96 map partition of an RNS-E SD card (or .img) and leave the FAT music partition alone."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import plistlib
import re
import shlex
import stat
import struct
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

with suppress(ImportError):
    import fcntl  # POSIX only (used for macOS F_NOCACHE on read-back)

from osm2rnse.sd_builder import COPY_CHUNK_BYTES, ISO_SECTOR_SIZE, SECTOR_SIZE

FAT_BITS = {0x04: 16, 0x06: 16, 0x0E: 16, 0x0B: 32, 0x0C: 32}
KIWI_TYPE = 0x96
PART1_ENTRY = 446
PART2_ENTRY = 462
PVD_OFFSET = 16 * ISO_SECTOR_SIZE
PVD_MAGIC = b"\x01CD001"

_SYS_BLOCK = Path("/sys/block")
_PROC_MOUNTS = Path("/proc/mounts")
_PROC_SWAPS = Path("/proc/swaps")
_SYSTEM_DIRS = ("/", "/boot", "/efi", "/usr", "/var", "/home", "/opt", "/srv", "/etc", "/nix", "/root", "/sysroot")

ProgressCb = Callable[[int, int], None]


class SdUpdateError(ValueError):
    """The target or the ISO is not safe to use; the message is meant for the user."""


class SdPermissionError(SdUpdateError):
    """The operating system denies raw access to the card."""


@dataclass(slots=True)
class SdDevice:
    path: str
    model: str
    size_bytes: int
    removable: bool  # always True: anything else is never listed
    mountpoints: list[str]
    rnse_layout: bool | None  # FAT + 0x96; None if the card cannot be read without more rights

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SdTargetInfo:
    target: str
    is_device: bool
    size_bytes: int
    fat_type: int
    fat_bits: int
    part1_start_lba: int
    part1_sectors: int
    part2_start_lba: int
    part2_sectors: int
    max_part2_sectors: int
    has_iso: bool
    iso_volume_id: str
    mountpoints: list[str]
    mbr_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class SdUpdateResult:
    info: SdTargetInfo  # state before the update
    iso_bytes: int
    new_part2_sectors: int
    dry_run: bool
    bytes_written: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ── Removable devices ──


def list_sd_devices() -> list[SdDevice]:
    """Removable cards and sticks that hold no part of the running system."""
    if sys.platform == "win32":
        devices = _windows_devices()
    elif sys.platform == "darwin":
        devices = _macos_devices()
    else:
        devices = _linux_devices()
    for device in devices:
        try:
            with _open_target(device.path) as fd:
                _inspect_fd(fd, device.path, device)
            device.rnse_layout = True
        except SdPermissionError:
            device.rnse_layout = None
        except (SdUpdateError, OSError):
            device.rnse_layout = False
    return devices


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _is_system_mount(mountpoint: str) -> bool:
    return mountpoint == "/" or any(mountpoint == d or mountpoint.startswith(d + "/") for d in _SYSTEM_DIRS[1:])


def _linux_system_devnums() -> set[str]:
    # /proc/mounts may name the root device "/dev/root", its device number is always right
    numbers = set()
    for directory in _SYSTEM_DIRS:
        with suppress(OSError):
            dev = os.stat(directory).st_dev
            numbers.add(f"{os.major(dev)}:{os.minor(dev)}")
    return numbers


def _linux_devices() -> list[SdDevice]:
    mounts: dict[str, list[str]] = {}
    for line in _PROC_MOUNTS.read_text(encoding="utf-8", errors="replace").splitlines():
        source, mountpoint = line.split(" ")[:2]
        if source.startswith("/dev/"):
            mountpoint = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), mountpoint)
            mounts.setdefault(os.path.realpath(source), []).append(mountpoint)
    swaps = {line.split()[0] for line in _read_text(_PROC_SWAPS).splitlines()[1:] if line.strip()}
    system_devnums = _linux_system_devnums()

    devices = []
    for disk in sorted(_SYS_BLOCK.iterdir()):
        # Built-in SD slots report removable=0, but their type tells a card from soldered eMMC
        if _read_text(disk / "removable") != "1" and _read_text(disk / "device" / "type") != "SD":
            continue
        size = int(_read_text(disk / "size") or 0) * 512
        if not size:  # empty card reader slot
            continue
        nodes = [disk, *sorted(p for p in disk.iterdir() if (p / "partition").is_file())]
        paths = [f"/dev/{node.name}" for node in nodes]
        mountpoints = [m for path in paths for m in mounts.get(path, [])]
        if (
            any(_is_system_mount(m) for m in mountpoints)
            or swaps.intersection(paths)
            or any(_read_text(node / "dev") in system_devnums for node in nodes)
            or any(any(node.glob("holders/*")) for node in nodes)  # LUKS, LVM, RAID
        ):
            continue
        names = [_read_text(disk / "device" / key) for key in ("vendor", "model", "name")]
        devices.append(SdDevice(paths[0], " ".join(n for n in names if n), size, True, mountpoints, None))
    return devices


def _run(cmd: list[str]) -> bytes:
    try:
        return subprocess.run(cmd, capture_output=True, check=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise SdUpdateError(f"Cannot list the disks of this computer: {exc}") from exc


def _macos_devices() -> list[SdDevice]:
    root = plistlib.loads(_run(["diskutil", "info", "-plist", "/"]))
    stores = [s.get("APFSPhysicalStore", "") for s in root.get("APFSPhysicalStores", [])]
    system = {
        m[0] for name in (root.get("ParentWholeDisk"), root.get("DeviceIdentifier"), *stores)
        if (m := re.match(r"disk\d+", str(name or "")))
    }
    if not system:
        raise SdUpdateError("Cannot tell which disk macOS runs from")
    # Without "external": the built-in SD slot of a MacBook counts as internal
    listing = plistlib.loads(_run(["diskutil", "list", "-plist", "physical"]))
    parts = {d.get("DeviceIdentifier"): d.get("Partitions", []) for d in listing.get("AllDisksAndPartitions", [])}
    devices = []
    for name in listing.get("WholeDisks", []):
        info = plistlib.loads(_run(["diskutil", "info", "-plist", name]))
        mountpoints = [p["MountPoint"] for p in parts.get(name, []) if p.get("MountPoint")]
        if (
            info.get("RemovableMedia") is not True
            or name in system
            or any(m == "/" or m.startswith("/System") for m in mountpoints)
        ):
            continue
        size = int(info.get("TotalSize") or info.get("Size") or 0)
        devices.append(SdDevice(f"/dev/{name}", str(info.get("MediaName") or ""), size, True, mountpoints, None))
    return devices


_WINDOWS_DISKS = r"""
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
$out = foreach ($w in Get-CimInstance Win32_DiskDrive) {
  $d = Get-Disk -Number $w.Index
  $letters = @(Get-Partition -DiskNumber $w.Index | Where-Object DriveLetter | ForEach-Object { "$($_.DriveLetter):\" })
  [pscustomobject]@{ DeviceID = $w.DeviceID; Model = $w.Model; Size = $w.Size; MediaType = $w.MediaType
    InterfaceType = $w.InterfaceType; BusType = "$($d.BusType)"; IsBoot = $d.IsBoot; IsSystem = $d.IsSystem
    Mounts = $letters }
}
ConvertTo-Json -Depth 3 -Compress -InputObject @($out)
"""


def _windows_devices() -> list[SdDevice]:
    raw = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_DISKS])
    devices = []
    for disk in json.loads(raw.decode("utf-8-sig") or "[]"):
        buses = {str(disk.get("InterfaceType")).upper(), str(disk.get("BusType")).upper()}
        if (
            "removable" not in str(disk.get("MediaType")).lower()
            or not buses & {"USB", "SD", "MMC"}
            or disk.get("IsBoot") is not False  # None = unknown = refuse
            or disk.get("IsSystem") is not False
            or not disk.get("Size")
        ):
            continue
        model, mountpoints = str(disk.get("Model") or ""), disk.get("Mounts") or []
        devices.append(SdDevice(disk["DeviceID"], model, int(disk["Size"]), True, mountpoints, None))
    return devices


def _find_device(target: str) -> SdDevice | None:
    """None for a regular file, the listed device for a removable disk, SdUpdateError for everything else."""
    if sys.platform == "win32" and re.match(r"[\\/]{2}[.?][\\/]", target):
        wanted = target.replace("/", "\\").upper()
    else:
        try:
            mode = os.stat(target).st_mode
        except OSError as exc:
            raise SdUpdateError(f"Target not found: {target}") from exc
        if stat.S_ISREG(mode):
            return None
        wanted = re.sub(r"^/dev/rdisk", "/dev/disk", os.path.realpath(target)).upper()
    for device in list_sd_devices():
        if device.path.upper() == wanted:
            return device
    raise SdUpdateError(
        f"Refusing {target}: it is not an .img file and not a removable SD card or USB stick, "
        "or it belongs to the running system. Give the whole disk, not a partition (see --list-sd-devices)."
    )


# ── Reading and checking ──


def _access_hint(target: str) -> str:
    if sys.platform == "win32":
        return f"Windows denied access to {target}. Start osm2rnse with a right-click and 'Run as administrator'."
    if getattr(sys, "frozen", False):  # the apps have no command line, so the GUI itself needs the rights
        app = shlex.quote(os.environ.get("APPIMAGE") or sys.executable)
        command = f"sudo {app} --no-browser  (quit this window first, then open http://127.0.0.1:8765/)"
    else:
        command = f'sudo "$(command -v osm2rnse)" --update-sd {shlex.quote(target)} --iso <map.iso> --yes'
    if sys.platform == "darwin":
        return (
            f"macOS denied access to {target}. In Terminal run: "
            f"diskutil unmountDisk {shlex.quote(target)}  and then: {command}"
        )
    return (
        f"No permission for {target}. In a terminal run: {command}  "
        "(or add your user to the group that owns the device, usually 'disk', and log in again)."
    )


def _unmount_hint(target: str, mountpoints: list[str]) -> str:
    if sys.platform == "darwin":
        command = f"diskutil unmountDisk {shlex.quote(target)}"
    elif sys.platform == "win32":
        return f"{target} is in use. Close all windows and programs that use the card and try again."
    else:
        command = f"umount {shlex.join(mountpoints)}" if mountpoints else "umount <mount point>"
    return f"{target} is mounted or in use. Unmount it first, but leave the card in: {command}"


@contextmanager
def _open_target(target: str, *, write: bool = False, exclusive: bool = False) -> Iterator[int]:
    flags = (os.O_RDWR if write else os.O_RDONLY) | getattr(os, "O_BINARY", 0)
    if exclusive and sys.platform.startswith("linux"):
        flags |= os.O_EXCL  # the kernel refuses a disk that is mounted, swap, or part of LUKS/LVM/RAID
    try:
        fd = os.open(target, flags)
    except PermissionError as exc:
        raise SdPermissionError(_access_hint(target)) from exc
    except OSError as exc:
        if exc.errno == errno.EBUSY:
            raise SdUpdateError(_unmount_hint(target, [])) from exc
        raise SdUpdateError(f"Cannot open {target}: {exc.strerror or exc}") from exc
    try:
        yield fd
    finally:
        os.close(fd)


def _read_at(fd: int, offset: int, size: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    data = b""
    while len(data) < size and (chunk := os.read(fd, size - len(data))):
        data += chunk
    return data


def _write_at(fd: int, offset: int, data: bytes) -> None:
    os.lseek(fd, offset, os.SEEK_SET)
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view) :]


def _entry(mbr: bytes, offset: int) -> tuple[int, int, int]:
    return (mbr[offset + 4], *struct.unpack_from("<II", mbr, offset + 8))


def _inspect_fd(fd: int, target: str, device: SdDevice | None) -> tuple[SdTargetInfo, bytes]:
    st = os.fstat(fd)
    if device is None and not stat.S_ISREG(st.st_mode):
        raise SdUpdateError(f"Refusing {target}: opened target is not a regular file")
    size = device.size_bytes if device else st.st_size
    total = size // SECTOR_SIZE
    mbr = _read_at(fd, 0, SECTOR_SIZE)
    if len(mbr) != SECTOR_SIZE or mbr[510:] != b"\x55\xaa":
        raise SdUpdateError(f"{target} has no valid partition table (MBR signature 55 AA is missing)")
    fat_type, p1_start, p1_sectors = _entry(mbr, PART1_ENTRY)
    kiwi_type, p2_start, p2_sectors = _entry(mbr, PART2_ENTRY)
    if fat_type not in FAT_BITS or not p1_start or not p1_sectors:
        raise SdUpdateError(f"{target}: partition 1 is not FAT16/FAT32 (type 0x{fat_type:02x})")
    if kiwi_type != KIWI_TYPE:
        raise SdUpdateError(
            f"{target}: partition 2 is not an RNS-E map partition (type 0x{kiwi_type:02x} instead of 0x96)"
        )
    if p2_start < p1_start + p1_sectors:
        raise SdUpdateError(f"{target}: partition 2 overlaps partition 1, refusing to write")
    if p2_start >= total:
        raise SdUpdateError(f"{target}: partition 2 starts behind the end of the card")
    limit = total
    for offset in (478, 494):  # partitions 3 and 4 are not ours to overwrite either
        other_type, start, sectors = _entry(mbr, offset)
        if other_type and start + sectors > p2_start:
            if start < p2_start:
                raise SdUpdateError(f"{target}: another partition overlaps partition 2, refusing to write")
            limit = min(limit, start)

    pvd = _read_at(fd, p2_start * SECTOR_SIZE + PVD_OFFSET, ISO_SECTOR_SIZE)
    has_iso = pvd.startswith(PVD_MAGIC)
    info = SdTargetInfo(
        target=target,
        is_device=device is not None,
        size_bytes=size,
        fat_type=fat_type,
        fat_bits=FAT_BITS[fat_type],
        part1_start_lba=p1_start,
        part1_sectors=p1_sectors,
        part2_start_lba=p2_start,
        part2_sectors=p2_sectors,
        max_part2_sectors=limit - p2_start,
        has_iso=has_iso,
        iso_volume_id=pvd[40:72].decode("ascii", "replace").strip() if has_iso else "",
        mountpoints=device.mountpoints if device else [],
        mbr_fingerprint=hashlib.sha256(mbr[440:512]).hexdigest()[:16],
    )
    return info, mbr


def inspect_sd_target(target: str | Path) -> SdTargetInfo:
    """Partition layout of an .img file or a removable card; raises SdUpdateError if it is not an RNS-E card."""
    target = str(target)
    device = _find_device(target)
    target = device.path if device else target
    with _open_target(target) as fd:
        return _inspect_fd(fd, target, device)[0]


def _check_iso(iso_path: Path, target: str) -> int:
    if not iso_path.is_file():
        raise SdUpdateError(f"ISO file not found: {iso_path}")
    with suppress(OSError):
        if os.path.samefile(iso_path, target):
            raise SdUpdateError("The ISO and the target are the same file")
    size = iso_path.stat().st_size
    with iso_path.open("rb") as f:
        f.seek(PVD_OFFSET)
        if size <= PVD_OFFSET or size % ISO_SECTOR_SIZE or f.read(6) != PVD_MAGIC:
            raise SdUpdateError(f"{iso_path.name} is not a valid ISO-9660 image")
    return size


# ── Writing ──


def update_sd_partition2(
    target: str | Path,
    iso_path: str | Path,
    *,
    dry_run: bool = False,
    progress_cb: ProgressCb | None = None,
    expected_fingerprint: str | None = None,
) -> SdUpdateResult:
    """Write an ISO into partition 2 (0x96) of an .img file or a removable card.

    Nothing below partition 2 is written, except the MBR entry of partition 2 if its size changes.
    """
    target, iso_path = str(target), Path(iso_path)
    iso_bytes = _check_iso(iso_path, target)
    device = _find_device(target)
    target = device.path if device else target
    # Windows allows writes behind a mounted volume, the others need the whole disk
    if device and device.mountpoints and not dry_run and sys.platform != "win32":
        raise SdUpdateError(_unmount_hint(device.path, device.mountpoints))

    with _open_target(target, write=not dry_run, exclusive=device is not None and not dry_run) as fd:
        info, mbr = _inspect_fd(fd, target, device)
        if expected_fingerprint and info.mbr_fingerprint != expected_fingerprint:
            raise SdUpdateError(
                f"{target} changed since it was checked (different card or partition table). Re-check before writing."
            )
        new_sectors = iso_bytes // SECTOR_SIZE
        if new_sectors > info.max_part2_sectors:
            raise SdUpdateError(
                f"The ISO ({iso_bytes:,} B) does not fit: {info.max_part2_sectors * SECTOR_SIZE:,} B are available "
                "behind partition 1. Partition 1 is never made smaller."
            )
        result = SdUpdateResult(info, iso_bytes, new_sectors, dry_run, 0)
        if dry_run:
            return result
        try:
            _write_partition2(fd, info, mbr, iso_path, iso_bytes, progress_cb)
        except PermissionError as exc:
            raise SdPermissionError(_access_hint(target)) from exc
        except OSError as exc:
            raise SdUpdateError(
                f"Writing failed: {exc}. Partition 1 was not touched, but the map partition may be incomplete: "
                "run the update again."
            ) from exc
        result.bytes_written = iso_bytes
        return result


def _write_partition2(
    fd: int, info: SdTargetInfo, mbr: bytes, iso_path: Path, iso_bytes: int, progress_cb: ProgressCb | None
) -> None:
    start = info.part2_start_lba * SECTOR_SIZE
    new_mbr = bytearray(mbr)
    new_sectors = iso_bytes // SECTOR_SIZE
    if new_sectors != info.part2_sectors:
        new_mbr[PART2_ENTRY + 5 : PART2_ENTRY + 8] = b"\xfe\xff\xff"  # CHS end: "use LBA"
        struct.pack_into("<I", new_mbr, PART2_ENTRY + 12, new_sectors)

    with iso_path.open("rb") as src:
        wrote_hash = hashlib.sha256()
        done = 0
        while done < iso_bytes:
            chunk = src.read(min(COPY_CHUNK_BYTES, iso_bytes - done))
            if not chunk or len(chunk) % SECTOR_SIZE:
                raise OSError("the ISO file changed while it was read")
            wrote_hash.update(chunk)
            _write_at(fd, start + done, chunk)
            done += len(chunk)
            if progress_cb:
                progress_cb(done, iso_bytes)
        os.fsync(fd)

        # The table changes last, so it never describes data that is not there yet
        if new_mbr != mbr:
            if _read_at(fd, 0, SECTOR_SIZE) != mbr:
                raise OSError("the partition table changed during the update")
            if info.is_device and sys.platform == "win32":
                _write_at(fd, 0, bytes(new_mbr))  # raw disks take whole sectors only; the other bytes are the same
            else:
                _write_at(fd, PART2_ENTRY, bytes(new_mbr[PART2_ENTRY : PART2_ENTRY + 16]))
            os.fsync(fd)

        if hasattr(os, "posix_fadvise"):  # read back from the card, not from memory
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        elif sys.platform == "darwin" and "fcntl" in globals():
            with suppress(OSError):
                fcntl.fcntl(fd, 48, 1)  # F_NOCACHE on macOS
        if _read_at(fd, 0, SECTOR_SIZE) != new_mbr:
            raise OSError("verification failed: the partition table reads back differently")
        if not _read_at(fd, start + PVD_OFFSET, ISO_SECTOR_SIZE).startswith(PVD_MAGIC):
            raise OSError("verification failed: no ISO-9660 header (CD001) in partition 2")
        read_hash = hashlib.sha256()
        checked = 0
        while checked < iso_bytes:
            want = min(COPY_CHUNK_BYTES, iso_bytes - checked)
            block = _read_at(fd, start + checked, want)
            if len(block) != want:
                raise OSError("verification failed: short read from partition 2")
            read_hash.update(block)
            checked += want
        if read_hash.digest() != wrote_hash.digest():
            raise OSError("verification failed: the card returns other data than was written")
