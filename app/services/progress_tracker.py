"""Progress tracking by polling destination directory size.

Engine-agnostic: we measure downloaded bytes by summing file sizes under the
destination directory and compare against the remote total. Speed/ETA are
derived from a short sliding window. Stall detection is based on the last time
downloaded bytes increased.

The pure calculation helpers (compute_speed, compute_eta, is_stalled,
dir_size_bytes) are separated from the threaded poller so they can be unit
tested without any I/O or timers.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

# huggingface_hub resume bookkeeping: one of each per file, no payload bytes.
_BOOKKEEPING_SUFFIXES = (".metadata", ".lock")


def dir_size_bytes(path: str) -> int:
    """Sum sizes of all regular files under path. Missing path -> 0.

    Partial '*.incomplete' files count as progress on purpose -- that is exactly
    what stall detection needs. huggingface_hub's per-file bookkeeping does not:
    it writes a '.metadata' and a '.lock' next to every single file, so on a
    100k-file repo they triple the number of stat calls this walk has to make
    (which over a network filesystem is tens of minutes) while contributing no bytes worth
    counting. They are skipped by name for that reason.
    """
    total = 0
    if not os.path.isdir(path):
        return 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            if name.endswith(_BOOKKEEPING_SUFFIXES):
                continue
            fp = os.path.join(root, name)
            try:
                total += os.path.getsize(fp)
            except OSError:
                # file may vanish/rename mid-walk; ignore
                continue
    return total


def compute_speed(prev_bytes: int, curr_bytes: int, elapsed: float) -> float:
    """Bytes per second over an interval. Non-negative; 0 if no elapsed time."""
    if elapsed <= 0:
        return 0.0
    delta = curr_bytes - prev_bytes
    if delta < 0:
        delta = 0
    return delta / elapsed


def compute_eta(total_bytes: int, downloaded_bytes: int, speed_bps: float) -> int | None:
    """Seconds remaining, or None if unknown/complete."""
    if total_bytes <= 0 or speed_bps <= 0:
        return None
    remaining = total_bytes - downloaded_bytes
    if remaining <= 0:
        return 0
    return int(remaining / speed_bps)


def compute_pct(total_bytes: int, downloaded_bytes: int) -> float:
    """Progress as a 0-100 percentage, clamped and rounded for display."""
    if total_bytes <= 0:
        return 0.0
    pct = (downloaded_bytes / total_bytes) * 100.0
    return max(0.0, min(100.0, round(pct, 2)))


def is_stalled(now: float, last_progress_at: float, stall_timeout: float) -> bool:
    """Return True when no new bytes landed within the stall timeout."""
    return (now - last_progress_at) > stall_timeout


@dataclass
class ProgressSnapshot:
    """One measurement of a download's progress, speed and stall state."""

    downloaded_bytes: int = 0
    progress_pct: float = 0.0
    speed_bps: float = 0.0
    eta_sec: int | None = None
    last_progress_at: float = field(default_factory=time.time)
    stalled: bool = False


class ProgressTracker:
    """Background poller that measures download progress against a directory.

    Usage:
        tracker = ProgressTracker(dest, total_bytes, stall_timeout, on_update, interval)
        tracker.start()
        ... download ...
        tracker.stop()
    """

    def __init__(
        self,
        dest_path: str,
        total_bytes: int,
        stall_timeout: float,
        on_update: Callable[[ProgressSnapshot], None],
        poll_interval: float = 5.0,
        clock: Callable[[], float] = time.time,
        size_fn: Callable[[str], int] = dir_size_bytes,
    ):
        """Measure what is already on disk and prepare the polling state.

        The baseline scan happens here, so constructing a tracker for a large
        resumed destination is itself a long call -- the caller decides how to
        stay responsive while it runs.
        """
        self._dest = dest_path
        self._total = total_bytes
        self._stall_timeout = stall_timeout
        self._on_update = on_update
        self._interval = poll_interval
        self._clock = clock
        self._size_fn = size_fn

        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()

        # Baseline against bytes already on disk (resume / retry / already-present).
        # Starting from 0 would make the first interval report the whole
        # pre-existing size as "just downloaded", spiking speed into TB/s.
        baseline = self._size_fn(dest_path)
        # Stamp the stall clock *after* the baseline scan: on a large resumed
        # destination that walk takes minutes, and timing it before would charge
        # the scan against the stall budget before the engine has even started.
        now = self._clock()
        self._snapshot = ProgressSnapshot(
            downloaded_bytes=baseline,
            progress_pct=compute_pct(total_bytes, baseline),
            last_progress_at=now,
        )
        self._prev_bytes = baseline
        self._prev_time = now

    @property
    def snapshot(self) -> ProgressSnapshot:
        """Return a copy of the latest measurement."""
        with self._lock:
            return ProgressSnapshot(**self._snapshot.__dict__)

    def poll_once(self) -> ProgressSnapshot:
        """Perform a single measurement and update the snapshot. Testable."""
        now = self._clock()
        curr = self._size_fn(self._dest)
        elapsed = now - self._prev_time
        speed = compute_speed(self._prev_bytes, curr, elapsed) if elapsed > 0 else self._snapshot.speed_bps

        with self._lock:
            last_progress_at = self._snapshot.last_progress_at
            if curr > self._prev_bytes:
                last_progress_at = now
            stalled = is_stalled(now, last_progress_at, self._stall_timeout)
            self._snapshot = ProgressSnapshot(
                downloaded_bytes=curr,
                progress_pct=compute_pct(self._total, curr),
                speed_bps=speed,
                eta_sec=compute_eta(self._total, curr, speed),
                last_progress_at=last_progress_at,
                stalled=stalled,
            )
            snap = ProgressSnapshot(**self._snapshot.__dict__)

        self._prev_bytes = curr
        self._prev_time = now
        return snap

    def _run(self) -> None:
        while not self._stop.is_set():
            snap = self.poll_once()
            try:
                self._on_update(snap)
            except Exception:
                # progress reporting must never crash the download
                pass
            self._stop.wait(self._interval)

    def start(self) -> None:
        """Start the polling thread (idempotent)."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="progress-tracker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop the polling thread and wait briefly for it to finish."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self._interval + 2)
            self._thread = None
