import errno
import os
import threading
import time

import pytest

from app.adapters.repository_sqlite import SqliteTaskRepository
from app.domain.errors import CancelledError
from app.domain.models import Task, TaskEvent, TaskStatus
from app.ports.downloader import Downloader, RepoManifest
from app.ports.notifier import Notifier
from app.services import download_service
from app.services.download_service import DownloadService


class FakeNotifier(Notifier):
    def __init__(self):
        self.events = []

    def notify(self, event, task, detail=""):
        self.events.append(event)


class FakeDownloader(Downloader):
    """Writes the manifest files into dest so verify passes."""

    def __init__(self, files):
        self._files = files  # {rel: size}
        self.resolved = None
        self.downloaded = None

    def resolve(self, repo_id, repo_type, revision, token=None):
        self.resolved = (repo_id, repo_type, revision)
        total = sum(self._files.values())
        return RepoManifest(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            commit_sha="deadbeef",
            total_bytes=total,
            file_count=len(self._files),
            files=dict(self._files),
        )

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        self.downloaded = (repo_id, repo_type, revision, dest_path)
        for rel, size in self._files.items():
            fp = os.path.join(dest_path, rel)
            os.makedirs(os.path.dirname(fp) or dest_path, exist_ok=True)
            with open(fp, "wb") as fh:
                fh.write(b"\0" * size)

    def verify(self, manifest, dest_path):
        for rel in manifest.files:
            if not os.path.isfile(os.path.join(dest_path, rel)):
                return False, f"missing {rel}"
        return True, "ok"


class FailingThenOkDownloader(FakeDownloader):
    def __init__(self, files, fail_times):
        super().__init__(files)
        self._fail_times = fail_times
        self.attempts = 0

    def download(self, *a, **kw):
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise RuntimeError("simulated network error")
        return super().download(*a, **kw)


def _service(downloader, notifier, repo, **overrides):
    kwargs = dict(
        stall_timeout=999,
        max_attempts=5,
        backoff_base=0,  # no real sleep in tests
        backoff_max=0,
        progress_poll_interval=0.05,
        disk_safety_factor=0.0,  # skip disk pressure in tmp
    )
    kwargs.update(overrides)
    return DownloadService(downloader, notifier, repo, **kwargs)


def test_full_flow_completed(tmp_path):
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"config.json": 10, "model.bin": 2048, "sub/a.txt": 5}
    dl = FakeDownloader(files)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert result.total_bytes == sum(files.values())
    assert result.file_count == 3
    assert result.progress_pct == 100.0
    # completion snaps progress to the full total (no stale partial size) and
    # zeroes out speed/eta
    assert result.downloaded_bytes == sum(files.values())
    assert result.speed_bps == 0.0
    assert result.eta_sec == 0
    assert dl.resolved == ("org/name", "model", "main")
    assert dl.downloaded == ("org/name", "model", "deadbeef", dest)
    assert result.allow_patterns is None
    assert TaskEvent.COMPLETED in notifier.events
    # files actually written
    assert os.path.isfile(os.path.join(dest, "model.bin"))


def test_skip_when_already_present(tmp_path):
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"config.json": 10, "model.bin": 2048, "sub/a.txt": 5}
    dl = FakeDownloader(files)
    svc = _service(dl, notifier, repo)

    # pre-populate the destination so the manifest is already satisfied
    dest = str(tmp_path / "out")
    for rel, size in files.items():
        fp = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(fp) or dest, exist_ok=True)
        with open(fp, "wb") as fh:
            fh.write(b"\0" * size)

    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert result.progress_pct == 100.0
    assert result.downloaded_bytes == sum(files.values())
    assert result.downloaded_file_count == 3
    # download() must not have been invoked
    assert dl.downloaded is None
    assert TaskEvent.COMPLETED in notifier.events


def test_retry_then_success(tmp_path):
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"f.bin": 100}
    dl = FailingThenOkDownloader(files, fail_times=2)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert result.attempts == 3  # 2 failures + 1 success
    assert TaskEvent.RETRYING in notifier.events


def test_fail_after_max_attempts(tmp_path):
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"f.bin": 100}
    dl = FailingThenOkDownloader(files, fail_times=99)
    svc = _service(dl, notifier, repo, max_attempts=3)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name", max_attempts=3)
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.FAILED.value
    assert result.attempts == 3
    assert TaskEvent.FAILED in notifier.events


class _DiskUsage:
    """Minimal stand-in for shutil.disk_usage's namedtuple result."""

    def __init__(self, free):
        """Record the faked free-byte count the precheck reads."""
        self.total = free * 8
        self.used = self.total - free
        self.free = free


def test_disk_precheck_reports_shortfall(tmp_path, monkeypatch):
    """Insufficient free space fails the task with a human-readable shortfall."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"model.bin": 4 * 1024 * 1024 * 1024}  # 4 GiB manifest
    dl = FakeDownloader(files)
    # keep the safety factor so required exceeds the faked free space
    svc = _service(dl, notifier, repo, disk_safety_factor=1.05)

    # pretend the destination filesystem has only 1 GiB free
    monkeypatch.setattr(
        "app.services.download_service.shutil.disk_usage",
        lambda _p: _DiskUsage(free=1024 * 1024 * 1024),
    )

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.FAILED.value
    assert "not enough free space" in result.error_message
    assert "1.00 GB left" in result.error_message
    assert "short by" in result.error_message
    assert TaskEvent.FAILED in notifier.events


def test_commit_drift_fails_instead_of_switching_snapshots(tmp_path):
    """A retry whose upstream head moved must fail, not repin to the new commit."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    dl = FakeDownloader({"f.bin": 100})
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    # commit_sha survives a retry; FakeDownloader resolves to "deadbeef"
    task = Task(
        hf_url="org/name", dest_path=dest, repo_id="org/name", commit_sha="cafebabe"
    )
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.FAILED.value
    assert "upstream repository moved on" in result.error_message
    assert result.commit_sha == "cafebabe"  # the pin is not overwritten
    assert dl.downloaded is None
    assert TaskEvent.FAILED in notifier.events


def test_first_resolve_pins_commit(tmp_path):
    """With no pin yet, the resolved head is recorded and the download proceeds."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    dl = FakeDownloader({"f.bin": 100})
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert result.commit_sha == "deadbeef"


def test_unchanged_commit_resumes_normally(tmp_path):
    """Re-resolving the same commit is a genuine resume and must be allowed."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    dl = FakeDownloader({"f.bin": 100})
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(
        hf_url="org/name", dest_path=dest, repo_id="org/name", commit_sha="deadbeef"
    )
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert dl.downloaded is not None


def _write(path, size):
    """Write `size` zero bytes to path, creating parent dirs."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\0" * size)


def test_orphan_partial_removed_before_download(tmp_path):
    """A truncated final-name file with no .aria2 sibling is swept, then refetched."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"config.json": 10, "big.bin": 2048}
    dl = FakeDownloader(files)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    # simulate an aria2-left orphan: final name, truncated, no control file
    _write(os.path.join(dest, "big.bin"), 512)
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    # the orphan was refetched to full size by the (fake) downloader
    assert os.path.getsize(os.path.join(dest, "big.bin")) == 2048
    # download() was actually invoked (not skipped as already-present)
    assert dl.downloaded is not None


def test_live_aria2_resume_is_kept(tmp_path):
    """A truncated file WITH a .aria2 sibling is a live resume and must be kept."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"big.bin": 2048}
    dl = FakeDownloader(files)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    _write(os.path.join(dest, "big.bin"), 512)
    _write(os.path.join(dest, "big.bin.aria2"), 16)  # control file present

    removed = svc._cleanup_orphan_partials(
        Task(hf_url="org/name", dest_path=dest, repo_id="org/name"),
        dl.resolve("org/name", "model", "main"),
        svc._log,
    )
    assert removed == 0
    assert os.path.getsize(os.path.join(dest, "big.bin")) == 512


def test_complete_and_unsized_files_are_kept(tmp_path):
    """Size-matching files and files with no manifest size are never swept."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    files = {"done.bin": 100, "unsized.bin": 0}
    dl = FakeDownloader(files)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    _write(os.path.join(dest, "done.bin"), 100)  # complete
    _write(os.path.join(dest, "unsized.bin"), 7)  # any size; manifest size is 0

    removed = svc._cleanup_orphan_partials(
        Task(hf_url="org/name", dest_path=dest, repo_id="org/name"),
        dl.resolve("org/name", "model", "main"),
        svc._log,
    )
    assert removed == 0
    assert os.path.isfile(os.path.join(dest, "done.bin"))
    assert os.path.isfile(os.path.join(dest, "unsized.bin"))


class CancelDuringDownloader(FakeDownloader):
    """Engine whose download is cancelled while it runs, and which obeys."""

    def __init__(self, files, repo, task_id):
        """Remember where to raise the cancel flag mid-download."""
        super().__init__(files)
        self._repo = repo
        self._task_id = task_id
        self.observed = False

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        """Simulate the user cancelling mid-transfer, then stop like the real engines."""
        self._repo.request_cancel(self._task_id)
        self.observed = bool(cancel_check and cancel_check())
        # returning without finishing is how aria2/hfhub report "I was stopped"
        return


def test_cancel_during_download_ends_as_cancelled(tmp_path):
    """An engine that returns early because it was stopped yields CANCELLED.

    The engines never raise on cancellation, they just stop and return, so the
    service is the one that has to notice and finalise the task.
    """
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)
    dl = CancelDuringDownloader({"model.bin": 2048}, repo, task.id)
    svc = _service(dl, notifier, repo)

    result = svc.run(task)
    assert dl.observed is True
    assert result.status == TaskStatus.CANCELLED.value
    assert result.error_message == "cancelled by user"
    assert result.attempts == 1
    assert TaskEvent.COMPLETED not in notifier.events


class SlowVerifyDownloader(FakeDownloader):
    """Engine whose verify blocks, standing in for a huge directory walk."""

    def __init__(self, files, seconds=30.0):
        """Remember how long the fake scan should pretend to take."""
        super().__init__(files)
        self._seconds = seconds
        self.verify_started = threading.Event()

    def verify(self, manifest, dest_path):
        """Block long enough that a cancel must not sit and wait for the scan."""
        self.verify_started.set()
        time.sleep(self._seconds)
        return True, "ok"


def test_cancel_during_the_already_present_scan_is_not_waited_out(tmp_path):
    """A cancel is honoured while the manifest scan runs, not after it finishes.

    The scan itself cannot be interrupted, so the service stops waiting for it;
    what matters is that the task reaches CANCELLED promptly.
    """
    repo = SqliteTaskRepository(str(tmp_path / "tasks.db"))  # shared across threads
    notifier = FakeNotifier()
    dest = str(tmp_path / "out")
    _write(os.path.join(dest, "model.bin"), 2048)
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)
    dl = SlowVerifyDownloader({"model.bin": 2048}, seconds=30.0)
    svc = _service(dl, notifier, repo)

    def cancel_once_scanning():
        """Ask for cancellation as soon as the fake scan has started."""
        dl.verify_started.wait(10)
        repo.request_cancel(task.id)

    threading.Thread(target=cancel_once_scanning, daemon=True).start()
    started = time.time()
    result = svc.run(task)
    elapsed = time.time() - started

    assert result.status == TaskStatus.CANCELLED.value
    assert elapsed < 15  # nowhere near the 30s the scan would have taken
    assert dl.downloaded is None


def test_cancel_during_the_orphan_sweep_stops_it(tmp_path):
    """The sweep polls the cancel flag instead of walking every file first."""
    repo = SqliteTaskRepository(":memory:")
    files = {f"f{i}.bin": 10 for i in range(1200)}
    dl = FakeDownloader(files)
    svc = _service(dl, FakeNotifier(), repo)
    task = Task(hf_url="org/name", dest_path=str(tmp_path / "out"), repo_id="org/name")
    repo.add(task)
    repo.request_cancel(task.id)

    with pytest.raises(CancelledError):
        svc._cleanup_orphan_partials(
            task, dl.resolve("org/name", "model", "main"), svc._log
        )


def test_run_interruptibly_returns_the_scan_result(tmp_path):
    """Without a cancel the helper is transparent: it returns what work returned."""
    repo = SqliteTaskRepository(":memory:")
    svc = _service(FakeDownloader({}), FakeNotifier(), repo)
    task = Task(hf_url="org/name", dest_path=str(tmp_path), repo_id="org/name")
    repo.add(task)
    assert svc._run_interruptibly(task, lambda: "done", "scan", svc._log) == "done"


def test_run_interruptibly_propagates_the_scan_error(tmp_path):
    """A failing scan still surfaces its exception to the caller."""
    repo = SqliteTaskRepository(":memory:")
    svc = _service(FakeDownloader({}), FakeNotifier(), repo)
    task = Task(hf_url="org/name", dest_path=str(tmp_path), repo_id="org/name")
    repo.add(task)

    def boom():
        """Fail the way a broken mount would."""
        raise OSError("mount gone")

    with pytest.raises(OSError, match="mount gone"):
        svc._run_interruptibly(task, boom, "scan", svc._log)


class ProductiveThenFailingDownloader(FakeDownloader):
    """Engine that keeps moving data but keeps hitting transient errors."""

    def __init__(self, files, gain_bytes, fail_times):
        """Move gain_bytes per attempt and fail the first fail_times attempts."""
        super().__init__(files)
        self._gain = gain_bytes
        self._fail_times = fail_times
        self.attempts = 0

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        """Write another chunk, then fail the way a flaky proxy does."""
        self.attempts += 1
        if self.attempts > self._fail_times:
            return super().download(repo_id, repo_type, revision, dest_path)
        os.makedirs(dest_path, exist_ok=True)
        with open(os.path.join(dest_path, f"part{self.attempts}.bin"), "wb") as fh:
            fh.write(b"\0" * self._gain)
        raise RuntimeError("ProxyError: Tunnel connection failed: 500")


def test_attempts_that_moved_data_do_not_spend_the_retry_budget(tmp_path, monkeypatch):
    """A multi-TB download must survive more transient errors than max_attempts.

    Four attempts of a 12TB dataset were once burned in 74 seconds by proxy 500s
    while the transfer itself was healthy, so the budget counts only attempts
    that achieved nothing.
    """
    monkeypatch.setattr(download_service, "_PRODUCTIVE_BYTES", 1024)
    repo = SqliteTaskRepository(str(tmp_path / "tasks.db"))
    notifier = FakeNotifier()
    files = {"model.bin": 2048}
    # fails 6 times (more than max_attempts=5) but every failure moved data
    dl = ProductiveThenFailingDownloader(files, 4096, fail_times=6)
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.COMPLETED.value
    assert dl.attempts == 7  # 6 productive failures + the successful one
    assert result.attempts == 7


def test_unproductive_attempts_still_end_the_task(tmp_path, monkeypatch):
    """Attempts that achieve nothing must still bound the loop."""
    monkeypatch.setattr(download_service, "_PRODUCTIVE_BYTES", 1024)
    repo = SqliteTaskRepository(str(tmp_path / "tasks.db"))
    # gains nothing per attempt and never succeeds
    dl = ProductiveThenFailingDownloader({"model.bin": 2048}, 0, fail_times=99)
    svc = _service(dl, FakeNotifier(), repo)

    task = Task(hf_url="org/name", dest_path=str(tmp_path / "out"), repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.FAILED.value
    assert "unproductive" in result.error_message
    assert dl.attempts == 8  # Task.max_attempts, which wins over the service default


class MountGoneDownloader(FakeDownloader):

    """Engine that fails the way a dead network mount does."""

    def __init__(self, files):
        """Count how many attempts actually reached the engine."""
        super().__init__(files)
        self.attempts = 0

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        """Raise the kernel's error for a FUSE mount whose daemon died."""
        self.attempts += 1
        raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")


def test_a_dead_mount_requeues_the_task_without_burning_retries(tmp_path):
    """The destination is gone, so retrying it eight times proves nothing."""
    repo = SqliteTaskRepository(":memory:")
    notifier = FakeNotifier()
    dl = MountGoneDownloader({"model.bin": 2048})
    svc = _service(dl, notifier, repo)

    dest = str(tmp_path / "out")
    task = Task(hf_url="org/name", dest_path=dest, repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert dl.attempts == 1  # not max_attempts
    assert result.status == TaskStatus.QUEUED.value
    assert "storage unreachable" in result.error_message
    assert result.attempts == 0  # a fresh start once the mount is back
    assert result.finished_at is None
    assert TaskEvent.FAILED not in notifier.events


class MountGoneMidFlightDownloader(FakeDownloader):
    """Engine whose failure only mentions the disconnect as text, like aria2."""

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        """Fail with aria2c's own wording for a vanished mount."""
        raise RuntimeError(
            "aria2c exited with code 1: errNum=107 errorCode=17 Failed to write "
            "into the file /storage/x, cause: Transport endpoint is not connected"
        )


def test_the_aria2_wording_for_a_dead_mount_is_also_recognised(tmp_path):
    """The engines report it as text; the task must still be requeued."""
    repo = SqliteTaskRepository(":memory:")
    dl = MountGoneMidFlightDownloader({"model.bin": 2048})
    svc = _service(dl, FakeNotifier(), repo)
    task = Task(hf_url="org/name", dest_path=str(tmp_path / "out"), repo_id="org/name")
    repo.add(task)

    result = svc.run(task)
    assert result.status == TaskStatus.QUEUED.value
    assert "storage unreachable" in result.error_message
