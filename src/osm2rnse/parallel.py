"""Worker processes for the CPU-bound build stages, and the compact point lists they exchange."""

from __future__ import annotations

import multiprocessing
import os
import shutil
import sys
from array import array
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from multiprocessing.shared_memory import SharedMemory
from typing import Any

AUTO_WORKER_CAP = 16  # more processes cost memory (about 50 MB each) and hardly save time
MAX_WORKERS = 61  # Windows cannot wait for more process handles
SMALL_INPUT_BYTES = 4_000_000  # starting processes takes longer than reading such a file


class PointArray(Sequence):
    """Immutable list of (x, y) integer pairs in 8 bytes per point instead of about 120."""

    __slots__ = ("raw",)

    def __init__(self, raw: bytes) -> None:
        self.raw = raw

    @classmethod
    def of(cls, points: Iterable[tuple[int, int]]) -> PointArray:
        return cls(array("i", [v for p in points for v in p]).tobytes())

    def __len__(self) -> int:
        return len(self.raw) >> 3

    def __iter__(self) -> Iterator[tuple[Any, Any]]:
        vals = iter(memoryview(self.raw).cast("i"))
        return zip(vals, vals)

    def __getitem__(self, idx: Any) -> Any:
        if isinstance(idx, slice):
            return list(self)[idx]
        n = len(self)
        if idx < 0:
            idx += n
        if not 0 <= idx < n:
            raise IndexError("point index out of range")
        vals = memoryview(self.raw).cast("i")
        return vals[2 * idx], vals[2 * idx + 1]

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Sequence) and list(self) == list(other)

    __hash__ = None  # type: ignore[assignment]

    def __repr__(self) -> str:
        return f"{type(self).__name__}({list(self)!r})"


class LonLatArray(PointArray):
    """Point list stored in 1e-7 degree units, read as (lon, lat) floats in degrees."""

    __slots__ = ()

    def __iter__(self) -> Iterator[tuple[float, float]]:
        vals = iter([v * 100 * 1e-9 for v in memoryview(self.raw).cast("i")])
        return zip(vals, vals)

    def __getitem__(self, idx: Any) -> Any:
        got = super().__getitem__(idx)
        return got if isinstance(idx, slice) else (got[0] * 100 * 1e-9, got[1] * 100 * 1e-9)


_attached: dict[str, tuple[SharedMemory, memoryview]] = {}


def _detach(name: str) -> None:
    shm, view = _attached.pop(name)
    view.release()
    shm.close()


def shared_view(handle: Any) -> Any:
    """Return the array behind a handle from WorkerPool.share()."""
    if not isinstance(handle, tuple):
        return handle
    name, code, size = handle
    if name not in _attached:
        if len(_attached) >= 4:  # no task uses more arrays at once; older ones belong to a finished step
            _detach(next(iter(_attached)))
        shm = SharedMemory(name)
        _attached[name] = shm, shm.buf[:size].cast(code)
    return _attached[name][1]


class WorkerPool:
    """Ordered map over worker processes. With one worker everything runs in the calling process."""

    def __init__(self, workers: int | None = None, input_bytes: int | None = None) -> None:
        if workers is None:
            small = input_bytes is not None and input_bytes < SMALL_INPUT_BYTES
            workers = 1 if small else min(os.cpu_count() or 1, AUTO_WORKER_CAP)
        self.workers = max(1, min(workers, MAX_WORKERS))
        self._executor: ProcessPoolExecutor | None = None
        self._shared: list[SharedMemory] = []

    def __enter__(self) -> WorkerPool:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _start(self) -> ProcessPoolExecutor | None:
        if self.workers > 1 and self._executor is None:
            # Never fork: the GUI runs builds in a thread, and a forked copy of its locks can hang.
            # Frozen bundles (AppImage, macOS .app, Windows .exe) and macOS use spawn so freeze_support() works reliably.
            use_forkserver = (
                "forkserver" in multiprocessing.get_all_start_methods()
                and sys.platform != "darwin"
                and not getattr(sys, "frozen", False)
            )
            method = "forkserver" if use_forkserver else "spawn"
            ctx = multiprocessing.get_context(method)
            if method == "forkserver":
                ctx.set_forkserver_preload(["osm2rnse.kiwi_writer"])
            try:
                self._executor = ProcessPoolExecutor(self.workers, mp_context=ctx)
            except OSError:
                self.workers = 1
        return self._executor

    def map(self, fn: Callable[[Any], Any], tasks: Iterable[Any]) -> Iterator[Any]:
        """Yield fn(task) in task order. Only a few tasks per worker are in flight, so results do not pile up."""
        executor = self._start()
        if executor is None:
            yield from map(fn, tasks)
            return
        pending: deque[tuple[Any, Any]] = deque()

        def result() -> Any:
            task, future = pending.popleft()
            try:
                return future.result()
            except (BrokenProcessPool, OSError):
                if self.workers > 1:
                    print("osm2rnse: worker processes stopped, continuing with one process")
                self.workers = 1
                return fn(task)

        for task in tasks:
            if self.workers == 1:
                while pending:
                    yield result()
                yield fn(task)
                continue
            try:
                pending.append((task, executor.submit(fn, task)))
            except (BrokenProcessPool, OSError):
                self.workers = 1
                while pending:
                    yield result()
                yield fn(task)
                continue
            if len(pending) >= 3 * self.workers:
                yield result()
        while pending:
            yield result()

    def share(self, data: array) -> Any:
        """Return a handle that gives every worker the array without copying it (see shared_view)."""
        size = len(data) * data.itemsize
        if self.workers == 1 or not size:
            return data
        if os.path.isdir("/dev/shm") and shutil.disk_usage("/dev/shm").free < size:
            raise MemoryError("Not enough shared memory (/dev/shm) for parallel reading, use --workers 1")
        shm = SharedMemory(create=True, size=size)
        shm.buf[:size] = memoryview(data).cast("B")
        self._shared.append(shm)
        return shm.name, data.typecode, size

    def free_shared(self) -> None:
        """Release all arrays given to share()."""
        for shm in self._shared:
            if shm.name in _attached:
                _detach(shm.name)
            shm.close()
            shm.unlink()
        self._shared.clear()

    def close(self) -> None:
        self.free_shared()
        if self._executor is not None:
            self._executor.shutdown(cancel_futures=True)
            self._executor = None


def chunked(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    """Split a list into consecutive parts of at most ``size`` items."""
    return (items[i : i + size] for i in range(0, len(items), size))
