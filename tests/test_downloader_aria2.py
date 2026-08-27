import os

from app.adapters.downloader_aria2 import Aria2Downloader
from app.ports.downloader import RepoManifest


def _dl(endpoint="https://hf-mirror.com", token=None, proxies=None, **kwargs):
    return Aria2Downloader(endpoint=endpoint, token=token, proxies=proxies, **kwargs)


def test_file_url_model():
    d = _dl()
    url = d._file_url("Qwen/Qwen3-Embedding-0.6B", "model", "main", "config.json")
    assert url == "https://hf-mirror.com/Qwen/Qwen3-Embedding-0.6B/resolve/main/config.json"


def test_file_url_dataset_and_subdir():
    d = _dl()
    url = d._file_url("org/ds", "dataset", "abc123", "data/train.parquet")
    assert url == "https://hf-mirror.com/datasets/org/ds/resolve/abc123/data/train.parquet"


def test_file_url_encodes_special_chars_keeps_slash():
    d = _dl()
    url = d._file_url("org/name", "model", "main", "sub dir/a b.bin")
    assert url == "https://hf-mirror.com/org/name/resolve/main/sub%20dir/a%20b.bin"


def test_build_input_file_lists_dir_and_out(tmp_path):
    d = _dl()
    dest = str(tmp_path / "out")
    files = {"config.json": 10, "sub/model.bin": 2048}
    body = d._build_input_file("org/name", "model", "main", dest, files)
    lines = body.splitlines()
    assert "https://hf-mirror.com/org/name/resolve/main/config.json" in lines
    assert f"  dir={dest}" in lines
    assert "  out=config.json" in lines
    # subdir entry keeps the file under its parent directory
    assert "https://hf-mirror.com/org/name/resolve/main/sub/model.bin" in lines
    assert f"  dir={os.path.join(dest, 'sub')}" in lines
    assert "  out=model.bin" in lines


def test_pending_files_skips_completed_and_keeps_the_rest(tmp_path):
    """Complete files drop out of the fetch list; everything else stays in."""
    dest = str(tmp_path)
    _write_partial(os.path.join(dest, "done.bin"), 100)          # size matches
    _write_partial(os.path.join(dest, "short.bin"), 40)          # truncated
    _write_partial(os.path.join(dest, "inflight.bin"), 900)      # matches, but
    _write_partial(os.path.join(dest, "inflight.bin.aria2"), 16)  # still in flight
    _write_partial(os.path.join(dest, "unsized.bin"), 7)         # hub gave no size

    files = {
        "done.bin": 100,
        "short.bin": 900,
        "inflight.bin": 900,
        "unsized.bin": 0,
        "absent.bin": 500,
    }
    pending = _dl()._pending_files(dest, files)

    assert "done.bin" not in pending
    assert set(pending) == {"short.bin", "inflight.bin", "unsized.bin", "absent.bin"}


def test_download_skips_aria2_when_everything_is_complete(tmp_path):
    """A fully satisfied destination must not spawn aria2c at all."""
    dest = str(tmp_path)
    files = {"a.bin": 10, "b.bin": 20}
    _write_partial(os.path.join(dest, "a.bin"), 10)
    _write_partial(os.path.join(dest, "b.bin"), 20)

    dl = _StubAria2(_manifest(files), run_effects=[])
    dl.download("org/repo", "model", "sha", dest)

    assert dl.run_calls == 0


def test_download_input_file_omits_completed_files(tmp_path):
    """Only the missing/short files reach aria2c's --input-file."""
    dest = str(tmp_path)
    files = {"done.bin": 100, "missing.bin": 500}
    _write_partial(os.path.join(dest, "done.bin"), 100)

    captured: dict[str, str] = {}

    class _Capture(_StubAria2):
        """Aria2 stub that records the rendered input-file body."""

        def _run(self, args, cancel_check):
            """Read back the --input-file argument, then succeed."""
            self.run_calls += 1
            path = args[args.index("--input-file") + 1]
            with open(path, encoding="utf-8") as fh:
                captured["body"] = fh.read()

    dl = _Capture(_manifest(files), run_effects=[])
    dl.download("org/repo", "model", "sha", dest)

    assert "missing.bin" in captured["body"]
    assert "done.bin" not in captured["body"]


def test_base_args_auth_and_proxy():
    d = _dl(token="secret", proxies={"https": "http://p:1"})
    args = d._base_args()
    assert "--continue=true" in args
    assert "--header=Authorization: Bearer secret" in args
    assert "--all-proxy=http://p:1" in args


def test_base_args_default_to_parallel_connections():
    """On an ordinary disk each file is fetched with several connections."""
    args = _dl()._base_args()
    assert "--split=8" in args
    assert "--max-connection-per-server=8" in args
    assert "--file-allocation=none" not in args
    assert "--disk-cache=0" not in args


def test_base_args_sequential_write_only_pins_one_connection():
    """A destination that refuses past-EOF writes gets append-only settings.

    Parallel connections write at their own offsets, which such filesystems
    reject with errNum=95, and aria2's disk cache flushes pieces out of order
    for the same reason -- so both are turned off together.
    """
    args = _dl(sequential_write_only=True)._base_args()
    assert "--split=1" in args
    assert "--max-connection-per-server=1" in args
    assert "--file-allocation=none" in args
    assert "--disk-cache=0" in args


def test_base_args_no_auth_when_no_token():
    d = _dl()
    args = d._base_args()
    assert not any(a.startswith("--header=Authorization") for a in args)
    assert not any(a.startswith("--all-proxy") for a in args)


def test_error_summary_prefers_real_error_over_status_legend():
    from app.adapters.downloader_aria2 import _error_summary

    output = (
        "07/20 [ERROR] errNum=95 errorCode=17 Failed to write into the file, "
        "cause: Operation not supported\n"
        "Download Results:\n"
        "gid |stat|avg speed|path/URI\n"
        "Status Legend:\n"
        "(ERR):error occurred.\n"
    )
    summary = _error_summary(output)
    assert "errNum=95" in summary
    assert "Status Legend" not in summary


def test_error_summary_falls_back_to_tail_when_no_error_lines():
    from app.adapters.downloader_aria2 import _error_summary

    assert _error_summary("") == "no output"
    assert _error_summary("just some line\n") == "just some line"


def _manifest(files):
    """Build a RepoManifest wrapping the given {rfilename: size} mapping."""
    return RepoManifest(
        repo_id="org/repo",
        repo_type="model",
        revision="main",
        commit_sha="sha",
        total_bytes=sum(files.values()),
        file_count=len(files),
        files=dict(files),
    )


class _StubAria2(Aria2Downloader):
    """Aria2Downloader whose resolve/_run are stubbed for offline testing."""

    def __init__(self, manifest, run_effects):
        """Record the manifest to serve and a per-call _run effect list."""
        super().__init__(endpoint="https://x", token=None, proxies=None)
        self._manifest = manifest
        # each effect: an Exception to raise, or a str standing in for the
        # aria2c output tail that the real _run returns
        self._effects = list(run_effects)
        self.run_calls = 0

    def resolve(self, repo_id, repo_type, revision, token=None):
        """Return the preset manifest instead of hitting the hub."""
        return self._manifest

    def _run(self, args, cancel_check):
        """Consume the next effect: raise it, or return it as aria2c output."""
        self.run_calls += 1
        effect = self._effects.pop(0)
        if isinstance(effect, BaseException):
            raise effect
        return effect or ""


def _write_partial(path, size):
    """Write `size` zero bytes to path, creating parent dirs."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\0" * size)


def test_errno95_clears_incomplete_and_restarts_fresh(tmp_path):
    """A resume that trips errNum=95 clears the .aria2 partial then reruns."""
    dest = str(tmp_path)
    files = {"done.bin": 100, "partial.bin": 900}
    # completed file (no control sibling) + interrupted file (control sibling)
    _write_partial(os.path.join(dest, "done.bin"), 100)
    _write_partial(os.path.join(dest, "partial.bin"), 400)
    _write_partial(os.path.join(dest, "partial.bin.aria2"), 16)

    err = RuntimeError("aria2c exited with code 17: errNum=95 Operation not supported")
    dl = _StubAria2(_manifest(files), run_effects=[err, None])

    dl.download("org/repo", "model", "sha", dest)

    assert dl.run_calls == 2  # first failed on errno95, second succeeded fresh
    # the interrupted file + its control file were removed for a fresh fetch
    assert not os.path.exists(os.path.join(dest, "partial.bin"))
    assert not os.path.exists(os.path.join(dest, "partial.bin.aria2"))
    # the completed file was left untouched
    assert os.path.getsize(os.path.join(dest, "done.bin")) == 100


def test_non_errno95_error_propagates_without_clearing(tmp_path):
    """A plain slow/network failure is re-raised; partials are kept intact."""
    dest = str(tmp_path)
    files = {"partial.bin": 900}
    _write_partial(os.path.join(dest, "partial.bin"), 400)
    _write_partial(os.path.join(dest, "partial.bin.aria2"), 16)

    err = RuntimeError("aria2c exited with code 5: too slow, host stalled")
    dl = _StubAria2(_manifest(files), run_effects=[err])

    try:
        dl.download("org/repo", "model", "sha", dest)
        raised = False
    except RuntimeError:
        raised = True

    assert raised
    assert dl.run_calls == 1  # no fresh restart for non-errno95 errors
    # the partial is preserved so the outer retry can resume it
    assert os.path.exists(os.path.join(dest, "partial.bin"))
    assert os.path.exists(os.path.join(dest, "partial.bin.aria2"))


def test_errno95_recovery_is_bounded(tmp_path):
    """Persistent errNum=95 stops after _MAX_FRESH_RESTARTS and re-raises."""
    dest = str(tmp_path)
    files = {"partial.bin": 900}
    err = RuntimeError("errNum=95 Operation not supported")

    # every run recreates the control file then fails, so there is always
    # something to clear -- forcing the bound (not the empty-clear exit) to stop
    class _AlwaysStub(_StubAria2):
        """Aria2 stub that always recreates the partial and fails errno95."""

        def _run(self, args, cancel_check):
            """Recreate the interrupted partial, then always fail with errno95."""
            _write_partial(os.path.join(dest, "partial.bin"), 400)
            _write_partial(os.path.join(dest, "partial.bin.aria2"), 16)
            self.run_calls += 1
            raise err

    dl = _AlwaysStub(_manifest(files), run_effects=[])

    try:
        dl.download("org/repo", "model", "sha", dest)
        raised = False
    except RuntimeError:
        raised = True

    assert raised
    # 1 initial run + _MAX_FRESH_RESTARTS reruns = 4 total
    assert dl.run_calls == 4


def test_stopped_run_with_errno95_output_clears_partials(tmp_path):
    """A terminated run that logged errNum=95 still clears its partials.

    When the service stops aria2c (stall watchdog / cancel), _run returns
    instead of raising, so the resume rejection would otherwise stay invisible
    and every later attempt would resume the same unresumable files.
    """
    dest = str(tmp_path)
    files = {"done.bin": 100, "partial.bin": 900}
    _write_partial(os.path.join(dest, "done.bin"), 100)
    _write_partial(os.path.join(dest, "partial.bin"), 400)
    _write_partial(os.path.join(dest, "partial.bin.aria2"), 16)

    output = (
        "07/29 [ERROR] [AbstractDiskWriter.cc:378] errNum=95 errorCode=17 "
        "Failed to write into the file, cause: Operation not supported\n"
    )
    dl = _StubAria2(_manifest(files), run_effects=[output])

    dl.download("org/repo", "model", "sha", dest)

    assert dl.run_calls == 1  # stopped runs are not rerun in-call
    assert not os.path.exists(os.path.join(dest, "partial.bin"))
    assert not os.path.exists(os.path.join(dest, "partial.bin.aria2"))
    assert os.path.getsize(os.path.join(dest, "done.bin")) == 100


def test_stopped_run_without_errno95_keeps_partials(tmp_path):
    """An ordinary stop leaves partials in place so the retry can resume."""
    dest = str(tmp_path)
    files = {"partial.bin": 900}
    _write_partial(os.path.join(dest, "partial.bin"), 400)
    _write_partial(os.path.join(dest, "partial.bin.aria2"), 16)

    dl = _StubAria2(_manifest(files), run_effects=["07/29 [NOTICE] Download aborted\n"])

    dl.download("org/repo", "model", "sha", dest)

    assert os.path.exists(os.path.join(dest, "partial.bin"))
    assert os.path.exists(os.path.join(dest, "partial.bin.aria2"))


def test_drain_output_consumes_stream_and_keeps_bounded_tail():
    """The reader empties aria2c's pipe and retains only the trailing lines."""
    from collections import deque

    from app.adapters.downloader_aria2 import _LOG_TAIL_LINES

    total = _LOG_TAIL_LINES + 50
    lines = [f"line {i}\n" for i in range(total)]

    class _Proc:
        """Stand-in for Popen exposing only the stdout stream."""

        def __init__(self, stream):
            """Hold the iterable that plays the role of stdout."""
            self.stdout = stream

    stream = iter(lines)
    sink: deque = deque(maxlen=_LOG_TAIL_LINES)
    _dl()._drain_output(_Proc(stream), sink)

    # the whole stream was consumed (nothing left to block the writer)
    assert next(stream, None) is None
    # only the tail is retained, so a long run cannot grow memory without bound
    assert len(sink) == _LOG_TAIL_LINES
    assert sink[-1] == f"line {total - 1}\n"


def test_drain_output_tolerates_missing_stream():
    """A process without a captured stdout must not raise in the reader."""
    class _Proc:
        """Stand-in for Popen whose stdout was not captured."""

        stdout = None

    from collections import deque

    _dl()._drain_output(_Proc(), deque())


def test_run_does_not_deadlock_on_a_chatty_process():
    """A child writing far more than the 64 KiB pipe buffer still completes.

    Without concurrent draining the child blocks in write() once the pipe is
    full and the run hangs until the stall watchdog kills it.
    """
    import sys

    d = _dl()
    d._poll_interval = 0.05
    args = [
        sys.executable, "-c",
        "import sys\n"
        "for i in range(3000):\n"
        "    sys.stdout.write('noisy line %05d %s\\n' % (i, 'x' * 40))\n",
    ]
    output = d._run(args, cancel_check=None)

    # tail only, but it must be the *end* of the stream -> the child ran to
    # completion instead of blocking partway through (3000 * ~60B >> 64 KiB)
    assert "noisy line 02999" in output


def test_run_raises_with_error_summary_on_nonzero_exit():
    """A failing child surfaces its meaningful error line, not a bare code."""
    import sys

    d = _dl()
    d._poll_interval = 0.05
    args = [
        sys.executable, "-c",
        "import sys\n"
        "sys.stdout.write('errNum=95 Operation not supported\\n')\n"
        "sys.exit(17)\n",
    ]
    try:
        d._run(args, cancel_check=None)
        message = ""
    except RuntimeError as exc:
        message = str(exc)

    assert "code 17" in message
    assert "errNum=95" in message

