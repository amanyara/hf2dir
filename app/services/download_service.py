"""DownloadService: orchestrates a single task end-to-end.

Flow: RESOLVING -> disk precheck -> DOWNLOADING (retry loop + stall detection)
-> VERIFYING -> COMPLETED, with FAILED / CANCELLED / STALLED branches. If the
destination already satisfies the resolved manifest, the download is skipped
and the task is marked COMPLETED immediately.

Cancellation has to be honoured during the long directory scans, not only during
the transfer: on a 100k-file destination over a network filesystem the
already-present check, the
partial-file cleanup and the progress baseline each take 10-30 minutes, and a
cancel that lands in that window used to sit unanswered for the best part of an
hour (measured on IPEC-COMMUNITY/droid_lerobot). Those scans therefore either
poll the cancel flag as they go, or run in a thread this service stops waiting on.

Depends only on ports (Downloader, Notifier, TaskRepository) + ProgressTracker.
"""
from __future__ import annotations

import logging
import os
import shutil
import threading
import time
from datetime import datetime, timezone

from app.domain.errors import (
    CancelledError,
    DownloadError,
    InsufficientDiskError,
    StorageUnavailableError,
    ResolveError,
    StalledError,
    VerificationError,
)
from app.domain.models import Task, TaskEvent, TaskStatus
from app.ports.downloader import Downloader, RepoManifest
from app.ports.notifier import Notifier
from app.ports.repository import TaskRepository
from app.services.storage_mount import is_disconnected
from app.services.progress_tracker import ProgressSnapshot, ProgressTracker

# How often a long scan is asked whether the task has been cancelled.
_CANCEL_POLL_INTERVAL = 1.0
# How many files to process between cancel checks inside our own scan loops.
_CANCEL_CHECK_EVERY = 500
# An attempt that transferred at least this much did real work, so a failure
# afterwards does not count against the retry budget.
_PRODUCTIVE_BYTES = 256 * 1024 * 1024
# Shown on a task that could not run because the destination was unreachable.
_STORAGE_GONE_MESSAGE = (
    "storage unreachable (Transport endpoint is not connected); "
    "requeued, it will resume once the destination is back"
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _human_bytes(n: int) -> str:
    """Render a byte count as a human-readable size string (B/KB/MB/GB/TB)."""
    value = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if abs(value) < 1024.0:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} TB"


class DownloadService:
    """Runs one task from resolve to verify, honouring cancels throughout."""

    def __init__(
        self,
        downloader: Downloader,
        notifier: Notifier,
        repository: TaskRepository,
        *,
        stall_timeout: float,
        max_attempts: int,
        backoff_base: float,
        backoff_max: float,
        progress_poll_interval: float,
        disk_safety_factor: float,
        task_logger_factory=None,
        storage_root: str = "",
    ):
        """Wire the downloader, notifier, repository, and tuning parameters."""
        self._downloader = downloader
        self._notifier = notifier
        self._repo = repository
        self._stall_timeout = stall_timeout
        self._default_max_attempts = max_attempts
        self._backoff_base = backoff_base
        self._backoff_max = backoff_max
        self._poll_interval = progress_poll_interval
        self._disk_safety_factor = disk_safety_factor
        self._task_logger_factory = task_logger_factory
        self._storage_root = storage_root
        self._log = logging.getLogger("hf2dir.download")

    # ------------------------------------------------------------------ helpers
    def _logger_for(self, task: Task) -> logging.Logger:
        if self._task_logger_factory is not None:
            return self._task_logger_factory(task)
        return self._log

    def _save(self, task: Task) -> None:
        task.updated_at = _now()
        self._repo.update(task)

    def _cancelled(self, task: Task) -> bool:
        return self._repo.is_cancel_requested(task.id)

    def _run_interruptibly(self, task: Task, work, what: str, tlog: logging.Logger):
        """Run a long uninterruptible scan without ignoring a cancel request.

        A directory walk cannot be aborted mid-call, so it runs in a daemon
        thread and we stop waiting for it as soon as the task is cancelled. The
        abandoned scan only reads (or, for the cleanup pass, deletes files the
        next attempt would re-fetch anyway), so letting it finish in the
        background is harmless -- and far better than leaving the user staring at
        a cancel that appears to do nothing for half an hour.
        """
        outcome: dict = {}

        def runner() -> None:
            """Run the work, keeping its result or exception for the caller."""
            try:
                outcome["value"] = work()
            except BaseException as exc:  # noqa: BLE001 - re-raised below
                outcome["error"] = exc

        thread = threading.Thread(target=runner, name=f"scan-{task.id}", daemon=True)
        thread.start()
        while thread.is_alive():
            if self._cancelled(task):
                tlog.warning("%s abandoned: task cancelled", what)
                raise CancelledError()
            thread.join(_CANCEL_POLL_INTERVAL)
        if "error" in outcome:
            raise outcome["error"]
        return outcome.get("value")

    def _notify(self, event: TaskEvent, task: Task, detail: str = "") -> None:
        try:
            self._notifier.notify(event, task, detail)
        except Exception:  # notifier composite already isolates, belt & braces
            self._log.exception("notifier raised for task %s event %s", task.id, event)

    def _backoff(self, attempt: int) -> float:
        delay = self._backoff_base * (2 ** max(0, attempt - 1))
        return min(delay, self._backoff_max)

    # --------------------------------------------------------------------- run
    def run(self, task: Task) -> Task:
        """Take one task through the whole flow and return its final state."""
        tlog = self._logger_for(task)
        tlog.info(
            "task start: creator=%s notify=%s repo_url=%s dest=%s mode=full",
            task.created_by,
            task.notify_usernames,
            task.hf_url,
            task.dest_path,
        )
        task.started_at = _now()
        # a fresh run owns no error yet; whatever ended the previous attempt
        # (a mount outage, a stall) must not stay on screen while this one runs
        task.error_message = None
        if not task.max_attempts:
            task.max_attempts = self._default_max_attempts

        try:
            manifest = self._resolve(task, tlog)
            if self._already_present(task, manifest, tlog):
                task.downloaded_bytes = manifest.total_bytes
                task.downloaded_file_count = manifest.file_count
                return self._mark_completed(task, tlog, skipped=True)
            self._disk_precheck(task, manifest, tlog)
            self._cleanup_orphan_partials(task, manifest, tlog)
            self._download_with_retries(task, manifest, tlog)
            self._verify(task, manifest, tlog)
        except CancelledError:
            task.status = TaskStatus.CANCELLED.value
            task.finished_at = _now()
            task.error_message = "cancelled by user"
            self._save(task)
            tlog.warning("task cancelled")
            return task
        except StorageUnavailableError as exc:
            return self._requeue_for_mount(task, tlog, exc)
        except (ResolveError, InsufficientDiskError, VerificationError, DownloadError) as exc:
            if is_disconnected(exc):
                return self._requeue_for_mount(task, tlog, exc)
            task.status = TaskStatus.FAILED.value
            task.finished_at = _now()
            task.error_message = str(exc)
            self._save(task)
            tlog.error("task failed: %s", exc)
            self._notify(TaskEvent.FAILED, task, str(exc))
            return task
        except Exception as exc:  # unexpected
            if is_disconnected(exc):
                return self._requeue_for_mount(task, tlog, exc)
            task.status = TaskStatus.FAILED.value
            task.finished_at = _now()
            task.error_message = f"unexpected: {exc}"
            self._save(task)
            tlog.exception("task failed unexpectedly")
            self._notify(TaskEvent.FAILED, task, str(exc))
            return task

        return self._mark_completed(task, tlog, skipped=False)

    def _requeue_for_mount(
        self, task: Task, tlog: logging.Logger, exc: BaseException
    ) -> Task:
        """Put a task back in the queue because the destination went away.

        Failing it would be wrong twice over: nothing is wrong with the task,
        and every other queued task would fail identically within seconds. The
        worker stops claiming while the storage is down, so a requeued task simply
        starts again once it is back. Attempts are reset because the ones spent
        against a dead destination say nothing about the download.
        """
        task.status = TaskStatus.QUEUED.value
        task.attempts = 0
        task.started_at = None
        task.finished_at = None
        task.error_message = _STORAGE_GONE_MESSAGE
        self._save(task)
        tlog.error("storage unavailable, task requeued: %s", exc)
        return task

    def _mark_completed(self, task: Task, tlog: logging.Logger, *, skipped: bool) -> Task:
        """Finalise a task as COMPLETED, snapping progress/speed to the end state."""
        task.status = TaskStatus.COMPLETED.value
        task.finished_at = _now()
        task.progress_pct = 100.0
        # Snap progress to the resolved total: the last poll may have sampled a
        # partial size (fast downloads finish between polls), and speed/eta are
        # meaningless once done. Verification already confirmed completeness.
        if task.total_bytes > 0:
            task.downloaded_bytes = task.total_bytes
        task.speed_bps = 0.0
        task.eta_sec = 0
        task.error_message = None
        self._save(task)
        note = " (already present, skipped download)" if skipped else ""
        tlog.info(
            "task completed%s: %s bytes across %s files",
            note, task.total_bytes, task.file_count,
        )
        detail = self._summary(task)
        if skipped:
            detail = f"{detail} [already present, download skipped]"
        self._notify(TaskEvent.COMPLETED, task, detail)
        return task

    # ------------------------------------------------------ skip-if-present
    def _already_present(self, task: Task, manifest: RepoManifest, tlog: logging.Logger) -> bool:
        """Return True if dest_path already satisfies the manifest (skip download)."""
        if self._cancelled(task):
            raise CancelledError()
        if manifest.file_count == 0 or not os.path.isdir(task.dest_path):
            return False
        tlog.info("checking %s existing file(s) against the manifest", manifest.file_count)
        ok, detail = self._run_interruptibly(
            task,
            lambda: self._downloader.verify(manifest, task.dest_path),
            "already-present check",
            tlog,
        )
        if ok:
            tlog.info("destination already complete, skipping download: %s", detail)
        return ok

    # --------------------------------------------------------------- 1. resolve
    def _resolve(self, task: Task, tlog: logging.Logger) -> RepoManifest:
        """Resolve the repo manifest, pinning the commit for the task's lifetime.

        A task normally tracks a moving ref such as 'main', which is re-resolved
        on every run (worker restart, retry, resubmit). If upstream re-uploaded
        the repo in between, the new head is a different snapshot: filenames and
        sizes change, the bytes already on disk belong to the superseded commit
        and can never be completed (the old LFS blobs stop being served). Left
        unchecked the task would silently mix two snapshots in one directory and
        report inflated progress. So the first resolve pins commit_sha and any
        later drift fails the task explicitly instead of overwriting it.
        """
        task.status = TaskStatus.RESOLVING.value
        self._save(task)
        self._notify(TaskEvent.STARTED, task)
        tlog.info("resolving repo_id=%s type=%s revision=%s",
                  task.repo_id, task.repo_type, task.revision)
        if self._cancelled(task):
            raise CancelledError()

        task.allow_patterns = None
        try:
            manifest = self._downloader.resolve(
                task.repo_id, task.repo_type, task.revision, token=task.hf_token
            )
        except Exception as exc:
            raise ResolveError(f"resolve failed: {exc}") from exc

        pinned = task.commit_sha
        if pinned and manifest.commit_sha and manifest.commit_sha != pinned:
            raise ResolveError(
                f"the upstream repository moved on ({task.revision} went from "
                f"{pinned[:12]} to {manifest.commit_sha[:12]}): what is on disk "
                "belongs to the older snapshot and cannot be resumed. Create a new "
                "task for the current revision and clean up the old directory."
            )

        task.commit_sha = manifest.commit_sha
        task.total_bytes = manifest.total_bytes
        task.file_count = manifest.file_count
        self._save(task)
        tlog.info("resolved commit=%s total_bytes=%s files=%s",
                  manifest.commit_sha, manifest.total_bytes, manifest.file_count)
        return manifest

    # ---------------------------------------------------------- 2. disk precheck
    def _disk_precheck(self, task: Task, manifest: RepoManifest, tlog: logging.Logger) -> None:
        """Fail early if the target filesystem lacks room for the manifest.

        Measures free space on the destination filesystem and compares it to
        the resolved repo size scaled by disk_safety_factor. On shortfall it
        raises InsufficientDiskError with a human-readable message stating the
        current free space, the estimated requirement, and the deficit.
        """
        parent = task.dest_path
        # walk up to an existing directory to measure the target filesystem
        while parent and not os.path.isdir(parent):
            parent = os.path.dirname(parent)
        if not parent:
            parent = "/"
        os.makedirs(task.dest_path, exist_ok=True)
        usage = shutil.disk_usage(parent)
        required = int(manifest.total_bytes * self._disk_safety_factor)
        tlog.info("disk precheck: free=%s required=%s (factor=%s)",
                  usage.free, required, self._disk_safety_factor)
        if usage.free < required:
            raise InsufficientDiskError(
                f"not enough free space: the destination has "
                f"{_human_bytes(usage.free)} left and this download needs about "
                f"{_human_bytes(required)} (repository size "
                f"{_human_bytes(manifest.total_bytes)} x safety factor "
                f"{self._disk_safety_factor}), short by "
                f"{_human_bytes(required - usage.free)}"
            )

    # ------------------------------------------------- 2b. orphan-partial sweep
    def _cleanup_orphan_partials(
        self, task: Task, manifest: RepoManifest, tlog: logging.Logger
    ) -> int:
        """Delete size-mismatched leftovers that no engine will resume.

        Switching engines between runs (aria2 -> hfhub) can strand a file at
        its final name but truncated. aria2 writes the final path directly and
        tracks progress in a sibling '<file>.aria2'; while that control file
        exists the file is a live resume target and is kept. hfhub streams into
        a '.cache/.../*.incomplete' temp and only renames on completion, so a
        wrong-size final-name file is never a live hfhub resume. A mismatched
        final-name file WITHOUT a '.aria2' sibling is therefore an orphan (e.g.
        left by a crashed aria2 attempt that already cleared its control file);
        hfhub trusts such a file and skips it, so the shortfall would otherwise
        survive to verify and fail the task. Remove only those orphans -- files
        whose size already matches (completed) and live aria2 resumes (.aria2
        present) are left intact so resume/skip still work.
        """
        removed = 0
        checked = 0
        tlog.info("sweeping %s manifest entry/entries for orphan partials",
                  len(manifest.files))
        for rel, expected in manifest.files.items():
            checked += 1
            if checked % _CANCEL_CHECK_EVERY == 0 and self._cancelled(task):
                # this sweep walks 100k files; a cancel must not wait it out
                tlog.warning("orphan sweep stopped after %s file(s): task cancelled",
                             checked)
                raise CancelledError()
            if expected <= 0:
                continue  # hub gave no size for this file; cannot judge safely
            fp = os.path.join(task.dest_path, rel)
            if not os.path.isfile(fp):
                continue
            actual = os.path.getsize(fp)
            if actual == expected:
                continue  # complete file, keep it
            if os.path.exists(fp + ".aria2"):
                continue  # live aria2 resume target, keep it
            try:
                os.remove(fp)
                removed += 1
                tlog.warning(
                    "removed orphan partial (%d/%d bytes): %s", actual, expected, rel
                )
            except OSError as exc:
                tlog.warning("could not remove orphan partial %s: %s", rel, exc)
        if removed:
            tlog.info("pre-download cleanup removed %d orphan partial file(s)", removed)
        return removed

    # ------------------------------------------------------- 3. download + retry
    def _download_with_retries(self, task: Task, manifest: RepoManifest, tlog: logging.Logger) -> None:
        """Retry the transfer until it succeeds or the retry budget is spent.

        The budget counts *unproductive* attempts, not total ones: a multi-TB
        download runs for days and will meet transient mirror/proxy errors on the
        way, and failing it for those would waste terabytes of correct work. An
        attempt that moved a meaningful amount of data therefore clears the
        counter, while attempts that achieve nothing (stalls, instant errors)
        still bound the loop.
        """
        last_exc: Exception | None = None
        unproductive = 0
        while unproductive < task.max_attempts:
            if self._cancelled(task):
                raise CancelledError()
            task.attempts += 1
            attempt = task.attempts
            bytes_before = task.downloaded_bytes
            tlog.info(
                "download attempt %s (unproductive %s/%s)",
                attempt, unproductive + 1, task.max_attempts,
            )
            try:
                self._download_once(task, manifest, tlog)
                return  # success
            except CancelledError:
                raise
            except StalledError as exc:
                last_exc = exc
                task.status = TaskStatus.STALLED.value
                task.error_message = str(exc)
                self._save(task)
                tlog.warning("stalled on attempt %s: %s", attempt, exc)
                self._notify(TaskEvent.STALLED, task, str(exc))
            except Exception as exc:
                if is_disconnected(exc):
                    # nothing to retry against: the destination itself is gone
                    raise StorageUnavailableError(str(exc)) from exc
                last_exc = exc
                tlog.warning("download attempt %s failed: %s", attempt, exc)

            gained = task.downloaded_bytes - bytes_before
            if gained >= _PRODUCTIVE_BYTES:
                unproductive = 0
                tlog.info(
                    "attempt %s still moved %s, retry budget reset",
                    attempt, _human_bytes(gained),
                )
            else:
                unproductive += 1
            if unproductive >= task.max_attempts:
                break
            delay = self._backoff(unproductive)
            task.status = TaskStatus.RETRYING.value
            task.error_message = str(last_exc) if last_exc else None
            self._save(task)
            self._notify(TaskEvent.RETRYING, task,
                         f"attempt {attempt}, retrying in {delay:.0f}s")
            tlog.info("retrying in %.0fs", delay)
            self._interruptible_sleep(task, delay)

        raise DownloadError(
            f"download failed after {task.max_attempts} unproductive "
            f"attempt(s) (total {task.attempts}): {last_exc}"
        )

    def _interruptible_sleep(self, task: Task, seconds: float) -> None:
        deadline = time.time() + seconds
        while time.time() < deadline:
            if self._cancelled(task):
                raise CancelledError()
            time.sleep(min(1.0, deadline - time.time()))

    def _download_once(self, task: Task, manifest: RepoManifest, tlog: logging.Logger) -> None:
        task.status = TaskStatus.DOWNLOADING.value
        task.last_progress_at = _now()
        self._save(task)

        stall_flag = threading.Event()

        def on_update(snap: ProgressSnapshot) -> None:
            task.downloaded_bytes = snap.downloaded_bytes
            task.progress_pct = snap.progress_pct
            task.speed_bps = snap.speed_bps
            task.eta_sec = snap.eta_sec
            task.last_progress_at = datetime.fromtimestamp(snap.last_progress_at, tz=timezone.utc)
            self._save(task)
            if snap.stalled:
                stall_flag.set()

        # the constructor measures what is already on disk, which on a resumed
        # 100k-file destination is a walk of tens of minutes -- cancellable
        tlog.info("measuring bytes already on disk under %s", task.dest_path)
        tracker = self._run_interruptibly(
            task,
            lambda: ProgressTracker(
                dest_path=task.dest_path,
                total_bytes=manifest.total_bytes,
                stall_timeout=self._stall_timeout,
                on_update=on_update,
                poll_interval=self._poll_interval,
            ),
            "progress baseline scan",
            tlog,
        )

        def cancel_check() -> bool:
            return self._cancelled(task) or stall_flag.is_set()

        tracker.start()
        try:
            self._downloader.download(
                repo_id=task.repo_id,
                repo_type=task.repo_type,
                revision=task.commit_sha or task.revision,
                dest_path=task.dest_path,
                cancel_check=cancel_check,
                token=task.hf_token,
            )
        finally:
            tracker.stop()

        if self._cancelled(task):
            raise CancelledError()
        if stall_flag.is_set():
            raise StalledError(
                f"no progress for > {self._stall_timeout}s (downloaded "
                f"{task.downloaded_bytes}/{manifest.total_bytes} bytes)"
            )

    # --------------------------------------------------------------- 4. verify
    def _verify(self, task: Task, manifest: RepoManifest, tlog: logging.Logger) -> None:
        task.status = TaskStatus.VERIFYING.value
        self._save(task)
        tlog.info("verifying against manifest (%s files)", manifest.file_count)
        ok, detail = self._downloader.verify(manifest, task.dest_path)
        if not ok:
            task.error_message = detail
            self._save(task)
            self._notify(TaskEvent.VERIFY_FAILED, task, detail)
            tlog.error("verification failed: %s", detail)
            raise VerificationError(detail)
        task.downloaded_file_count = manifest.file_count
        self._save(task)
        tlog.info("verification ok: %s", detail)

    # --------------------------------------------------------------- summary
    def _summary(self, task: Task) -> str:
        """Build a one-line task summary of the finished transfer."""
        elapsed = ""
        if task.started_at and task.finished_at:
            secs = (task.finished_at - task.started_at).total_seconds()
            elapsed = f"{secs:.0f}s"
        gb = task.total_bytes / (1024 ** 3)
        return (
            f"repo={task.repo_id} size={gb:.2f}GiB files={task.file_count} "
            f"dest={task.dest_path} elapsed={elapsed}"
        )
