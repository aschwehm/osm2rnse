"""Temporary files next to the output instead of on the system drive, with cleanup after a crash."""

from __future__ import annotations

import os
import shutil
import sys
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import IO

WORK_DIR_NAME = ".osm2rnse_tmp"


def user_data_dir(app: str = "osm2rnse") -> Path:
    """Writable per-user data directory for frozen (.app / .exe / AppImage) builds."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA")
        return (Path(base) if base else Path.home() / "AppData" / "Local") / app
    xdg = os.environ.get("XDG_DATA_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / app


def clean_subprocess_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for external child tools without PyInstaller's bundled LD_LIBRARY_PATH."""
    env = dict(os.environ)
    if getattr(sys, "frozen", False):
        if "LD_LIBRARY_PATH_ORIG" in env:
            env["LD_LIBRARY_PATH"] = env["LD_LIBRARY_PATH_ORIG"]
        else:
            env.pop("LD_LIBRARY_PATH", None)
    if extra:
        env.update(extra)
    return env


def _lock(file: IO[bytes]) -> bool:
    """Try to lock an open file. The system releases the lock when the process ends, however it ends."""
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def remove_stale(out_dir: Path) -> None:
    """Delete the work directories below out_dir whose process is gone."""
    base = out_dir / WORK_DIR_NAME
    for lock_path in base.glob("work_*.lock"):
        with suppress(OSError):
            with lock_path.open("ab") as file:
                stale = _lock(file)
                if stale:
                    shutil.rmtree(lock_path.with_suffix(""), ignore_errors=True)
            if stale:
                lock_path.unlink()
    with suppress(OSError):  # missing, or still in use
        base.rmdir()


class WorkDir:
    """A directory below <out_dir>/.osm2rnse_tmp that belongs to this process until close()."""

    def __init__(self, out_dir: Path) -> None:
        remove_stale(out_dir)
        self._base = out_dir / WORK_DIR_NAME
        self._base.mkdir(parents=True, exist_ok=True)
        self.path = self._base / f"work_{uuid.uuid4().hex[:12]}"
        self._lock_path = self.path.with_suffix(".lock")
        self._lock_file = self._lock_path.open("ab")
        _lock(self._lock_file)
        self.path.mkdir()

    def close(self) -> None:
        shutil.rmtree(self.path, ignore_errors=True)
        self._lock_file.close()
        with suppress(OSError):
            self._lock_path.unlink()
        with suppress(OSError):  # another work directory is in use
            self._base.rmdir()


@contextmanager
def work_dir(out_dir: Path) -> Iterator[Path]:
    work = WorkDir(out_dir)
    try:
        yield work.path
    finally:
        work.close()
