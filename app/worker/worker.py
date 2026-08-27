"""Worker: polls QUEUED tasks, claims atomically, runs DownloadService.

Concurrency is bounded by MAX_CONCURRENCY using a thread pool. On startup any
tasks stuck in an in-flight state (from a crash) are requeued and resumed. A
resident watchdog periodically requeues tasks that remain active in the DB but
have made no progress for a long time, so a hung/dead task recovers without
restarting the process.

No task is claimed while the storage root is unavailable: with it gone every
task fails identically within seconds, so the queue is simply held until it is
back (a dead FUSE daemon once turned one outage into a dozen failed tasks and a
log full of the same ENOTCONN line).

When the watch section is configured, a side thread also polls the whitelisted
hub owners on their own schedule and queues newly released models. It runs off
the main loop because resolving a large repo takes minutes and must never delay
claiming the next download.
"""
from __future__ import annotations

import logging
import signal
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone

from app.container import get_container
from app.services.storage_mount import storage_available

_log = logging.getLogger("hf2dir.worker")

_stop = False

# Wake up at least this often while waiting for the next scan slot, so shutdown
# is not held hostage by a multi-hour interval.
_WATCH_SLEEP_SLICE = 30.0
# Do not repeat the "mount is gone" warning on every poll.
_MOUNT_WARN_INTERVAL = 60.0


def _handle_signal(signum, _frame):
    global _stop
    _stop = True
    _log.info("worker received signal %s, shutting down", signum)


def _run_task(container, task) -> None:
    service = container.build_download_service()
    try:
        service.run(task)
    except Exception:  # pragma: no cover - service already handles most
        _log.exception("worker: task %s crashed", task.id)


def _watch_loop(watcher) -> None:
    """Scan the whitelisted owners at every scheduled slot until shutdown.

    The schedule is re-read on every tick because admins edit the watch settings
    from the web UI while this runs: switching watching on, changing the interval
    or adding an owner must take effect without a worker restart. A failing round
    is logged and the schedule continues.
    """
    pending = None
    while not _stop:
        now = datetime.now(timezone.utc)
        if pending is not None and now >= pending:
            pending = None
            try:
                round_result = watcher.run_once(now)
            except Exception:
                _log.exception("watch: scan round failed")
                continue
            _log.info(
                "watch round done: scanned=%s candidates=%s queued=%s reported=%s "
                "deferred=%s errors=%s",
                round_result.scanned, round_result.candidates,
                len(round_result.queued), len(round_result.reported),
                len(round_result.deferred), len(round_result.errors),
            )
            continue
        due = watcher.next_run_at(now)
        if due != pending:
            pending = due
            _log.info("watch: next scan at %s", due.isoformat() if due else "(disabled)")
        wait = _WATCH_SLEEP_SLICE
        if due is not None:
            wait = min(wait, max(0.5, (due - now).total_seconds()))
        time.sleep(wait)


def main() -> None:
    container = get_container()
    s = container.settings
    repo = container.repository

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    requeued = repo.requeue_stuck()
    if requeued:
        _log.info("requeued %s stuck task(s) on startup", requeued)

    watcher = container.build_hub_watcher()
    threading.Thread(
        target=_watch_loop, args=(watcher,), name="hub-watch", daemon=True
    ).start()

    poll_idle = max(2, s.progress_poll_interval)
    _log.info(
        "worker started: max_concurrency=%s watchdog_interval=%s stuck_requeue_after=%s",
        s.max_concurrency, s.watchdog_interval, s.stuck_requeue_after,
    )

    with ThreadPoolExecutor(max_workers=s.max_concurrency) as pool:
        in_flight: dict[Future, str] = {}
        last_watchdog = 0.0
        last_mount_warning = 0.0
        while not _stop:
            # reap finished
            for fut in [f for f in in_flight if f.done()]:
                in_flight.pop(fut, None)

            # Claiming while the storage is down only converts the whole queue
            # into identical failures, so hold off until it is back.
            mount_ok = storage_available(s.storage_root)
            if not mount_ok and time.time() - last_mount_warning >= _MOUNT_WARN_INTERVAL:
                last_mount_warning = time.time()
                _log.error(
                    "storage root %s unavailable: not claiming tasks until it is back",
                    s.storage_root,
                )
            while mount_ok and len(in_flight) < s.max_concurrency:
                task = repo.claim_next_queued()
                if task is None:
                    break
                _log.info("claimed task %s (%s)", task.id, task.repo_id)
                fut = pool.submit(_run_task, container, task)
                in_flight[fut] = task.id

            now = time.time()
            if now - last_watchdog >= s.watchdog_interval:
                last_watchdog = now
                recovered = repo.requeue_stalled(
                    s.stuck_requeue_after, exclude_ids=set(in_flight.values())
                )
                if recovered:
                    _log.warning(
                        "watchdog requeued %s stalled task(s) (no progress > %ss)",
                        recovered, s.stuck_requeue_after,
                    )

            time.sleep(poll_idle)

    _log.info("worker stopped")


if __name__ == "__main__":
    main()
