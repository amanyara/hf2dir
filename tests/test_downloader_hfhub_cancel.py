"""Tests for the hfhub engine's cancellation path (child process supervision)."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time

import pytest

from app.adapters import downloader_hfhub as mod
from app.adapters.downloader_hfhub import HfHubDownloader


class FakeProc:
    """Stand-in for subprocess.Popen with scripted liveness."""

    def __init__(self, alive_polls=1, code=0, survives_terminate=False):
        """Configure how long it stays alive and how it reacts to signals."""
        self._alive_polls = alive_polls
        self._code = code
        self._survives_terminate = survives_terminate
        self.pid = 4242
        self.terminated = 0
        self.killed = 0
        self.waits = 0

    def poll(self):
        """Return None while alive, then the exit code."""
        return None if self._alive_polls > 0 else self._code

    def wait(self, timeout=None):
        """Consume one poll of liveness, timing out while still alive."""
        self.waits += 1
        if self._alive_polls > 0:
            self._alive_polls -= 1
        if self._alive_polls > 0:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return self._code

    def terminate(self):
        """Record the terminate; die unless configured to survive it."""
        self.terminated += 1
        if not self._survives_terminate:
            self._alive_polls = 0

    def kill(self):
        """Record the kill and die for good."""
        self.killed += 1
        self._alive_polls = 0
        self._survives_terminate = False


def _engine():
    """Build an engine pointed at the mirror endpoint."""
    return HfHubDownloader(endpoint="https://hf-mirror.com", token=None, proxies=None)


def _errfile(text=""):
    """Build a stderr temp file preloaded with the given text."""
    fh = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
    if text:
        fh.write(text)
    return fh


def _download(engine, tmp_path, **extra):
    """Call download() with the boilerplate arguments filled in."""
    engine.download(
        repo_id="org/repo",
        repo_type="dataset",
        revision="abc123",
        dest_path=str(tmp_path / "dest"),
        **extra,
    )


def test_supervise_returns_false_when_the_child_finishes_by_itself():
    """A snapshot that completes is not a cancellation."""
    proc = FakeProc(alive_polls=2)
    assert mod._supervise(proc, lambda: False, poll_interval=0) is False
    assert (proc.terminated, proc.killed) == (0, 0)


def test_supervise_terminates_the_child_when_asked_to_stop():
    """cancel_check turning true stops the child and reports the stop."""
    proc = FakeProc(alive_polls=5)
    assert mod._supervise(proc, lambda: True, poll_interval=0) is True
    assert (proc.terminated, proc.killed) == (1, 0)


def test_supervise_escalates_to_kill_when_terminate_is_ignored():
    """A child that survives SIGTERM is killed rather than waited on forever."""
    proc = FakeProc(alive_polls=5, survives_terminate=True)
    assert mod._supervise(proc, lambda: True, poll_interval=0, grace=0) is True
    assert (proc.terminated, proc.killed) == (1, 1)


def test_supervise_really_kills_a_live_child_process():
    """The loop works against a real process, not just a scripted fake."""
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    started = time.time()
    try:
        assert mod._supervise(proc, lambda: True, poll_interval=0.1, grace=10) is True
        assert proc.poll() is not None
        assert time.time() - started < 30
    finally:
        if proc.poll() is None:  # pragma: no cover - safety net
            proc.kill()
            proc.wait(5)


def test_the_child_entry_point_fails_loudly_on_bad_arguments():
    """The child module is a real entry point: bad kwargs exit non-zero."""
    proc = subprocess.run(
        [sys.executable, "-m", "app.adapters.hfhub_snapshot"],
        input=b'{"not_a_snapshot_arg": 1}',
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode != 0
    assert b"TypeError" in proc.stderr


def test_download_without_cancel_check_runs_in_process(monkeypatch, tmp_path):
    """With no cancel hook the engine keeps the simple in-process call."""
    seen = {}
    monkeypatch.setattr(mod, "_snapshot_download", seen.update)
    monkeypatch.setattr(mod, "_start_snapshot_process", _must_not_spawn)
    _download(_engine(), tmp_path)
    assert seen["repo_id"] == "org/repo"
    assert seen["repo_type"] == "dataset"
    assert seen["revision"] == "abc123"
    assert seen["local_dir"] == str(tmp_path / "dest")


def _must_not_spawn(_kwargs):
    """Fail loudly if the in-process path ever spawns a child."""
    raise AssertionError("must not spawn a child process")


def test_download_passes_the_configured_worker_count(monkeypatch, tmp_path):
    """The parallel-file setting reaches snapshot_download."""
    seen = {}
    monkeypatch.setattr(mod, "_snapshot_download", seen.update)
    monkeypatch.setattr(mod, "_start_snapshot_process", _must_not_spawn)
    engine = HfHubDownloader(
        endpoint="https://hf-mirror.com", token=None, proxies=None, max_workers=16
    )
    _download(engine, tmp_path)
    assert seen["max_workers"] == 16


def test_download_returns_quietly_when_the_child_is_stopped(monkeypatch, tmp_path):
    """A stopped snapshot is not an error: the service decides what it means."""
    proc = FakeProc(alive_polls=5)
    monkeypatch.setattr(mod, "_start_snapshot_process", lambda kw: (proc, _errfile()))
    _download(_engine(), tmp_path, cancel_check=lambda: True)
    assert proc.terminated == 1


def test_download_raises_with_the_child_stderr(monkeypatch, tmp_path):
    """A failing snapshot surfaces the child's output to the retry logic."""
    proc = FakeProc(alive_polls=1, code=1)
    errors = _errfile("Traceback ...\nHfHubHTTPError: 429 Too Many Requests\n")
    monkeypatch.setattr(mod, "_start_snapshot_process", lambda kw: (proc, errors))
    with pytest.raises(RuntimeError, match="429"):
        _download(_engine(), tmp_path, cancel_check=lambda: False)


def test_download_raises_on_a_silent_nonzero_exit(monkeypatch, tmp_path):
    """A child that dies without saying anything still fails the attempt."""
    proc = FakeProc(alive_polls=1, code=-9)
    monkeypatch.setattr(mod, "_start_snapshot_process", lambda kw: (proc, _errfile()))
    with pytest.raises(RuntimeError, match="-9"):
        _download(_engine(), tmp_path, cancel_check=lambda: False)


def test_download_succeeds_when_the_child_exits_cleanly(monkeypatch, tmp_path):
    """A clean child exit is a successful download."""
    proc = FakeProc(alive_polls=1, code=0)
    monkeypatch.setattr(mod, "_start_snapshot_process", lambda kw: (proc, _errfile()))
    _download(_engine(), tmp_path, cancel_check=lambda: False)
    assert (proc.terminated, proc.killed) == (0, 0)


def test_the_child_gets_a_chance_to_run_before_being_stopped(monkeypatch, tmp_path):
    """cancel_check is polled while the child works, not only once up front."""
    proc = FakeProc(alive_polls=5)
    monkeypatch.setattr(mod, "_start_snapshot_process", lambda kw: (proc, _errfile()))
    polls = []

    def cancel_check():
        """Ask for a stop only on the second poll."""
        polls.append(1)
        return len(polls) > 1

    _download(_engine(), tmp_path, cancel_check=cancel_check)
    assert len(polls) == 2
    assert proc.terminated == 1


def test_tail_reports_the_end_of_a_long_stderr():
    """Only the tail of a chatty child is quoted, with a marker."""
    text = "x" * (mod._ERROR_TAIL_CHARS + 500) + "LAST"
    detail = mod._tail(_errfile(text))
    assert detail.startswith("...")
    assert detail.endswith("LAST")
    assert len(detail) <= mod._ERROR_TAIL_CHARS + 3


def test_tail_of_an_empty_stderr_says_so():
    """An empty stderr still produces a readable message."""
    assert mod._tail(_errfile()) == "(no stderr output)"
