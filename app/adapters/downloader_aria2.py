"""Aria2Downloader: download engine backed by the aria2c CLI.

Reuses HfHubDownloader for metadata resolution + verification (both are
engine-agnostic: resolve queries the hub API, verify checks local file sizes)
and replaces only the transfer step. aria2c fetches files directly into
local_dir, which avoids the symlink/hardlink and file-preallocation operations
that huggingface_hub performs -- those trip "[Errno 95] Operation not supported"
on some network filesystems.

Those same filesystems accept writes only at (or before) the current end of file;
any write past EOF would punch a sparse hole and is rejected with errNum=95. Pass
``sequential_write_only=True`` for such a destination and aria2 is pinned to a
single sequential connection per file with the in-memory disk cache disabled (see
_base_args for the full rationale); throughput then comes from downloading several
files concurrently rather than from splitting one file. On a local disk leave it
off and each file is fetched with parallel connections as usual.
"""
from __future__ import annotations

import logging
import os
import subprocess
import tempfile
import threading
import time
from collections import deque
from typing import Callable
from urllib.parse import quote

from app.adapters.downloader_hfhub import HfHubDownloader
from app.ports.downloader import RepoManifest

_log = logging.getLogger("hf2dir.downloader.aria2")

# repo_type -> URL path prefix on the hub endpoint.
_TYPE_PREFIX = {"model": "", "dataset": "datasets/", "space": "spaces/"}

# Substrings that identify aria2c's past-EOF resume rejection. A resume that
# lands past the current end of file punches a sparse hole, which some network
# filesystems refuse with errNum=95 ("Operation not supported").
_SPARSE_WRITE_MARKERS = ("errNum=95", "Operation not supported")

# How many times download() may clear interrupted files and rerun aria2 fresh
# within a single call when a resume is rejected. Bounds the in-call recovery;
# the service's own retry loop is the outer backstop.
_MAX_FRESH_RESTARTS = 3

# How many trailing aria2c output lines to keep for the error summary. The
# stream is drained continuously (see _drain_output), so it must not be
# accumulated without bound on a run that logs for hours.
_LOG_TAIL_LINES = 2000


def _is_sparse_write_error(message: str) -> bool:
    """Report whether an aria2c failure is the past-EOF resume rejection.

    Only that specific failure warrants clearing partials and restarting fresh;
    ordinary network/slow-speed errors are left to the normal retry path.
    """
    return any(marker in message for marker in _SPARSE_WRITE_MARKERS)


def _error_summary(output: str) -> str:
    """Pull the meaningful error out of aria2c's console output.

    aria2c ends with a "Status Legend" summary that says nothing about *why*
    it failed, so a naive tail is useless. Prefer lines that carry the real
    cause (errNum/errorCode/Exception/ERROR); fall back to the last non-blank
    lines only if none are found.
    """
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    hits = [
        ln for ln in lines
        if any(k in ln for k in ("errNum", "errorCode", "Exception", "ERROR"))
    ]
    picked = hits[-3:] if hits else lines[-3:]
    return " | ".join(picked) if picked else "no output"


class Aria2Downloader(HfHubDownloader):
    """Download engine that shells out to aria2c."""

    def __init__(
        self,
        endpoint: str,
        token: str | None,
        proxies: dict[str, str] | None,
        *,
        concurrent_files: int = 4,
        max_tries: int = 5,
        retry_wait: int = 3,
        aria2c_bin: str = "aria2c",
        verify_per_file: bool = False,
        poll_interval: float = 1.0,
        sequential_write_only: bool = False,
    ):
        """Configure the aria2c invocation (concurrency, retries, binary)."""
        super().__init__(endpoint, token, proxies, verify_per_file=verify_per_file)
        self._concurrent_files = max(1, concurrent_files)
        self._max_tries = max(1, max_tries)
        self._retry_wait = max(0, retry_wait)
        self._aria2c_bin = aria2c_bin
        self._poll_interval = poll_interval
        self._sequential_write_only = sequential_write_only
        self._manifest_cache: tuple[str, str, str] | None = None
        self._cached: RepoManifest | None = None

    def _cached_manifest(
        self, repo_id: str, repo_type: str, revision: str, token: str | None
    ) -> RepoManifest:
        """Resolve the manifest once per (repo, type, revision), then reuse it.

        download() is called again for every retry attempt, and the file list it
        needs comes from a hub metadata call. Re-resolving each time means a
        transient mirror/proxy error can fail an attempt before a single byte
        moves: four attempts of a 12TB dataset were burned in 74 seconds that way
        while the download itself was healthy.
        """
        key = (repo_id, repo_type, revision)
        if self._cached is not None and self._manifest_cache == key:
            return self._cached
        manifest = self.resolve(repo_id, repo_type, revision, token=token)
        self._manifest_cache = key
        self._cached = manifest
        return manifest

    # ------------------------------------------------------------- url helpers
    def _file_url(self, repo_id: str, repo_type: str, revision: str, rfilename: str) -> str:
        """Build the hub resolve URL for a single repo file."""
        prefix = _TYPE_PREFIX.get(repo_type, "")
        base = (self._endpoint or "https://huggingface.co").rstrip("/")
        # keep path separators, encode everything else in each segment
        path = quote(rfilename, safe="/")
        return f"{base}/{prefix}{repo_id}/resolve/{revision}/{path}"

    def _build_input_file(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        dest_path: str,
        files: dict[str, int],
    ) -> str:
        """Render an aria2c --input-file listing one entry per repo file.

        Each entry pins the output dir + relative path so subdirectories are
        recreated under dest_path. Returns the aria2 input-file body.
        """
        lines: list[str] = []
        for rfilename in files:
            url = self._file_url(repo_id, repo_type, revision, rfilename)
            rel_dir = os.path.dirname(rfilename)
            out_dir = os.path.join(dest_path, rel_dir) if rel_dir else dest_path
            out_name = os.path.basename(rfilename)
            lines.append(url)
            lines.append(f"  dir={out_dir}")
            lines.append(f"  out={out_name}")
        return "\n".join(lines) + "\n"

    def _pending_files(self, dest_path: str, files: dict[str, int]) -> dict[str, int]:
        """Drop manifest entries already complete on disk from the fetch list.

        aria2 would otherwise issue one request per already-downloaded file just
        to compare sizes and mark it OK. On a large repo resumed near the end
        that re-validation costs several minutes during which not a single new
        byte lands, so the service's stall detector kills the run before aria2
        reaches the first missing file -- every retry replays the same prefix and
        the task can never advance. Skipping complete files makes a resumed run
        start writing new data immediately.

        A file counts as complete only when its size matches the manifest and no
        '<file>.aria2' control sibling remains (a sibling means aria2 still
        considers the file in flight, so let it finish or fail on its own).
        Entries the hub reports without a size cannot be judged and are always
        fetched. The post-download verify still checks the full manifest, so
        nothing skipped here escapes validation.
        """
        pending: dict[str, int] = {}
        for rfilename, expected in files.items():
            if expected > 0:
                fp = os.path.join(dest_path, rfilename)
                try:
                    complete = os.path.getsize(fp) == expected
                except OSError:
                    complete = False
                if complete and not os.path.exists(fp + ".aria2"):
                    continue
            pending[rfilename] = expected
        return pending

    def _base_args(self, token: str | None = None) -> list[str]:
        """Assemble the shared aria2c flags.

        token, if provided, overrides the configured token for the
        Authorization header (used to fetch gated repos with a caller token).
        """
        args = [self._aria2c_bin]
        if self._sequential_write_only:
            args += [
                # Some network filesystems reject multi-connection writes:
                # parallel connections each write at their own file offset
                # (sparse, non-sequential writes), which fail with errNum=95
                # EOPNOTSUPP ("Operation not supported") on flush. Force a single
                # sequential connection per file. Throughput comes from
                # downloading several files at once
                # (--max-concurrent-downloads) -- each file is still written
                # linearly from offset 0, which those filesystems accept.
                "--max-connection-per-server=1",
                "--split=1",
            ]
        else:
            args += [
                "--max-connection-per-server=8",
                "--split=8",
            ]
        args += [
            f"--max-concurrent-downloads={self._concurrent_files}",
            "--continue=true",
            "--allow-overwrite=true",
            "--auto-file-renaming=false",
            "--conditional-get=true",
        ]
        if self._sequential_write_only:
            args += [
                # Such filesystems also reject fallocate + symlink ops (same
                # Errno 95); disable preallocation so aria2 just appends bytes
                # sequentially.
                "--file-allocation=none",
                # Disable aria2's in-memory disk cache. Under concurrent
                # downloads the cache flushes pieces out of order, issuing
                # pwrite() past the current EOF -> creates a sparse hole,
                # rejected with errNum=95 EOPNOTSUPP ("Write disk cache flush
                # failure"). With the cache off, bytes are written immediately in
                # arrival order, i.e. always at EOF.
                "--disk-cache=0",
            ]
        args += [
            f"--max-tries={self._max_tries}",
            f"--retry-wait={self._retry_wait}",
            # Recover half-open connections quickly instead of waiting for the
            # app-level 600s stall detector. Through a forward proxy a socket
            # can go silent (proxy returned CONNECT 200 but upstream never
            # delivers bytes and never errors); with many small files the
            # bottleneck is connection setup, so these stalls are common in the
            # tail. --connect-timeout caps the handshake and --timeout is a
            # per-read idle timeout that drops just that connection and lets
            # --max-tries resume the file (--continue=true), leaving the rest of
            # the batch alone.
            #
            # Deliberately no --lowest-speed-limit: it aborts the whole aria2c
            # process (exit code 5) when a single connection crawls, which is how
            # a 12TB dataset lost an attempt after two hours and 1TB -- one file
            # served by the Xet CDN briefly trickled below the threshold. A
            # genuinely dead socket is already caught by --timeout, and a batch
            # that trickles without dying is caught by the task-level stall
            # watchdog, which retries with everything downloaded so far intact.
            "--connect-timeout=60",
            "--timeout=60",
            "--console-log-level=warn",
            "--summary-interval=0",
            "--show-console-readout=false",
        ]
        if token or self._token:
            args.append(f"--header=Authorization: Bearer {token or self._token}")
        if self._proxies:
            proxy = self._proxies.get("https") or self._proxies.get("http")
            if proxy:
                args.append(f"--all-proxy={proxy}")
        return args

    # ------------------------------------------------------------- download
    def download(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        dest_path: str,
        cancel_check: Callable[[], bool] | None = None,
        token: str | None = None,
    ) -> None:
        """Fetch every file in the repo manifest into dest_path via aria2c."""
        # revision is the pinned commit sha, so a cached manifest stays correct
        manifest = self._cached_manifest(repo_id, repo_type, revision, token)
        os.makedirs(dest_path, exist_ok=True)
        if manifest.file_count == 0:
            _log.info("aria2 download: empty manifest for %s, nothing to fetch", repo_id)
            return

        pending = self._pending_files(dest_path, manifest.files)
        if not pending:
            _log.info(
                "aria2 download: all %d file(s) already complete for %s, nothing to fetch",
                manifest.file_count, repo_id,
            )
            return

        body = self._build_input_file(repo_id, repo_type, revision, dest_path, pending)
        with tempfile.NamedTemporaryFile(
            "w", suffix=".aria2.in", delete=False, encoding="utf-8"
        ) as fh:
            input_file = fh.name
            fh.write(body)

        args = self._base_args(token) + ["--input-file", input_file]
        _log.info(
            "aria2 download start repo=%s rev=%s files=%s (skipped %s already complete) dest=%s",
            repo_id, revision, len(pending),
            manifest.file_count - len(pending), dest_path,
        )
        try:
            self._run_with_resume_recovery(args, dest_path, manifest, cancel_check)
        finally:
            try:
                os.unlink(input_file)
            except OSError:
                pass
        _log.info("aria2 download done repo=%s", repo_id)

    def _clear_incomplete_partials(self, dest_path: str, manifest: RepoManifest) -> int:
        """Delete interrupted files so aria2 refetches them sequentially.

        aria2 records progress in a sibling '<file>.aria2' control file and
        resumes from it on the next run. On a filesystem that refuses past-EOF
        writes that resume fails with errNum=95, so drop every file that still
        carries a control sibling (the interrupted ones) together with the
        control file; a fresh download then writes linearly from offset 0.
        Completed files carry no control sibling and are left untouched.
        """
        removed = 0
        for rfilename in manifest.files:
            fp = os.path.join(dest_path, rfilename)
            ctrl = fp + ".aria2"
            if not os.path.exists(ctrl):
                continue
            for path in (fp, ctrl):
                try:
                    if os.path.exists(path):
                        os.remove(path)
                except OSError as exc:
                    _log.warning("could not remove %s: %s", path, exc)
            removed += 1
        if removed:
            _log.info("cleared %d interrupted aria2 file(s) for fresh restart", removed)
        return removed

    def _run_with_resume_recovery(
        self,
        args: list[str],
        dest_path: str,
        manifest: RepoManifest,
        cancel_check: Callable[[], bool] | None,
    ) -> None:
        """Run aria2c, recovering from resume rejections by refetching fresh.

        A normal run resumes interrupted files. If aria2c aborts with the
        past-EOF error (errNum=95), those files cannot be resumed on this
        destination, so clear them and rerun from scratch (a fresh run writes
        sequentially and cannot hit errNum=95). Bounded by _MAX_FRESH_RESTARTS;
        any other failure -- and the case where nothing is left to clear --
        propagates to the caller's retry loop unchanged.
        """
        restarts = 0
        while True:
            try:
                output = self._run(args, cancel_check)
            except RuntimeError as exc:
                if not _is_sparse_write_error(str(exc)) or restarts >= _MAX_FRESH_RESTARTS:
                    raise
                cleared = self._clear_incomplete_partials(dest_path, manifest)
                if cleared == 0:
                    raise
                restarts += 1
                _log.warning(
                    "aria2 resume rejected by the destination (errNum=95); cleared "
                    "%d file(s), fresh restart %d/%d",
                    cleared, restarts, _MAX_FRESH_RESTARTS,
                )
                continue
            # aria2c did not exit on its own: the service stopped it (stall
            # watchdog or user cancel), so its exit code is never inspected and
            # an errNum=95 resume rejection would stay invisible -- the next
            # attempt would resume the same files and be rejected identically,
            # forever. Clear those partials here so the retry restarts them from
            # zero.
            if _is_sparse_write_error(output or ""):
                cleared = self._clear_incomplete_partials(dest_path, manifest)
                _log.warning(
                    "aria2 stopped while resumes were being rejected (errNum=95); "
                    "cleared %d interrupted file(s) so the next attempt refetches "
                    "them from the start",
                    cleared,
                )
            return

    def _drain_output(self, proc: subprocess.Popen, sink: deque) -> None:
        """Consume aria2c's output as it is produced, logging each line.

        The pipe must be drained while aria2c runs. Left unread it fills after
        roughly 64 KiB -- one burst of per-file errors is enough -- and aria2c
        then blocks in write() forever: every download slot freezes, not a byte
        lands, and the service's stall watchdog kills a run that had only hit a
        recoverable error. Reading concurrently keeps the pipe empty; sink is
        bounded and holds the tail used for the error summary.
        """
        stream = proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                sink.append(line)
                text = line.rstrip()
                if text:
                    _log.info("aria2c: %s", text)
        except (OSError, ValueError):
            pass

    def _run(self, args: list[str], cancel_check: Callable[[], bool] | None) -> str:
        """Run aria2c, stream its log, honour cancellation, and raise on error.

        Returns the tail of aria2c's output so the caller can tell a resume
        rejection from an ordinary stop even when the process was terminated
        rather than left to exit on its own.
        """
        proc = subprocess.Popen(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        tail: deque = deque(maxlen=_LOG_TAIL_LINES)
        reader = threading.Thread(
            target=self._drain_output, args=(proc, tail), daemon=True
        )
        reader.start()
        cancelled = False
        while True:
            try:
                proc.wait(timeout=self._poll_interval)
                break
            except subprocess.TimeoutExpired:
                if cancel_check is not None and cancel_check():
                    cancelled = True
                    # Timed, because this is where a cancel spends its seconds:
                    # aria2c flushes a .aria2 control file per in-flight download
                    # to the destination before exiting, which is slow on a large repo.
                    _log.info("stopping aria2c (pid %s)", proc.pid)
                    stop_started = time.monotonic()
                    proc.terminate()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        _log.warning("aria2c ignored SIGTERM for 10s, killing it")
                        proc.kill()
                    _log.info("aria2c stopped after %.1fs", time.monotonic() - stop_started)
                    break

        reader.join(timeout=10)
        output = "".join(tail)

        if cancelled:
            # let the service detect cancel/stall and branch accordingly
            return output
        rc = proc.returncode
        if rc != 0:
            raise RuntimeError(f"aria2c exited with code {rc}: {_error_summary(output)}")
        return output
