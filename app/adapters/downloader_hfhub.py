"""HfHubDownloader: Downloader implementation backed by huggingface_hub.

Uses HfApi to resolve the file manifest + commit sha, and snapshot_download
(resumable) to fetch into a local dir. Progress is tracked externally by the
service, so nothing here reports bytes.

snapshot_download offers no way to abort it, so when the caller supplies a
cancel_check it runs in a child process that can be terminated. Without that a
cancel (or a stall) is only noticed after the whole snapshot finishes, which for
a repo of 100k small files means hours of "cancelling" that keeps downloading.
Being stopped is not an error here: like the aria2 engine we just return, and
the service decides whether that was a cancel or a stall to retry.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
from typing import Callable
from urllib.parse import quote

from app.ports.downloader import Downloader, RepoAccess, RepoManifest

_log = logging.getLogger("hf2dir.downloader.hfhub")

# repo_type -> URL path prefix on the hub endpoint (models sit at the root).
_TYPE_PREFIX = {"model": "", "dataset": "datasets/", "space": "spaces/"}

# How often the supervisor asks whether it should stop the child.
_CANCEL_POLL_INTERVAL = 1.0
# How long the child gets to die politely before it is killed.
_TERMINATE_GRACE = 20.0
# How much of the child's stderr to quote when it fails.
_ERROR_TAIL_CHARS = 2000


class HfHubDownloader(Downloader):
    """Download engine backed by huggingface_hub's own resolve + snapshot code."""

    def __init__(
        self,
        endpoint: str,
        token: str | None,
        proxies: dict[str, str] | None,
        verify_per_file: bool = False,
        max_workers: int = 8,
    ):
        """Store the endpoint/token/proxies and make the hub library honour them."""
        self._endpoint = endpoint
        self._token = token or None
        self._proxies = proxies
        self._verify_per_file = verify_per_file
        self._max_workers = max(1, max_workers)
        # Ensure hub library + underlying requests honour the endpoint/proxies.
        if endpoint:
            os.environ.setdefault("HF_ENDPOINT", endpoint)
        if proxies:
            if proxies.get("http"):
                os.environ.setdefault("HTTP_PROXY", proxies["http"])
            if proxies.get("https"):
                os.environ.setdefault("HTTPS_PROXY", proxies["https"])

    def _api(self, token: str | None = None):
        """Build an HfApi client, preferring the given token over the configured one."""
        from huggingface_hub import HfApi

        return HfApi(endpoint=self._endpoint or None, token=token or self._token)

    # ------------------------------------------------------------- resolve
    def resolve(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        token: str | None = None,
    ) -> RepoManifest:
        """Query the hub for the full file list, sizes and resolved commit sha."""
        _log.info(
            "manifest resolve start repo=%s type=%s revision=%s mode=full",
            repo_id,
            repo_type,
            revision,
        )
        api = self._api(token)
        info = api.repo_info(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            files_metadata=True,
        )
        commit_sha = getattr(info, "sha", None)
        files: dict[str, int] = {}
        for sibling in (getattr(info, "siblings", None) or []):
            rpath = sibling.rfilename
            size = getattr(sibling, "size", None)
            if size is None:
                size = 0
            files[rpath] = int(size)
        total = sum(files.values())
        _log.info(
            "manifest resolve done repo=%s commit=%s files=%s total_bytes=%s",
            repo_id,
            commit_sha,
            len(files),
            total,
        )
        return RepoManifest(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            commit_sha=commit_sha,
            total_bytes=total,
            file_count=len(files),
            files=files,
        )

    # -------------------------------------------------------- access probe
    def check_access(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        token: str | None = None,
    ) -> RepoAccess:
        """Probe whether a token may actually fetch this repo.

        The hub serves a gated repo's file tree publicly, so resolve() succeeds
        even when the bytes are restricted; a task would then queue and stall at
        0%. This issues a 1-byte ranged GET against a real file's resolve URL
        and reads the outcome: a 200/206/redirect means the content is servable,
        while a 401/403 (with a GatedRepo error code on the mirror) means access
        is denied. A probe that errors for any other reason is treated as
        accessible so a transient outage never blocks a legitimate download --
        the worker's own error handling remains the backstop. token, if given,
        overrides the configured token so a caller can validate gated access
        with their own HF token.
        """
        import requests

        eff_token = token or self._token
        prefix = _TYPE_PREFIX.get(repo_type, "")
        request_url = f"https://huggingface.co/{prefix}{repo_id}"
        manifest = self.resolve(repo_id, repo_type, revision, token=token)
        if manifest.file_count == 0:
            return RepoAccess(repo_id, repo_type, True, False, "empty repository, no access needed", None)

        rel = next(iter(manifest.files))
        base = (self._endpoint or "https://huggingface.co").rstrip("/")
        rev = manifest.commit_sha or revision
        url = f"{base}/{prefix}{repo_id}/resolve/{rev}/{quote(rel, safe='/')}"
        headers = {"Range": "bytes=0-0"}
        if eff_token:
            headers["Authorization"] = f"Bearer {eff_token}"
        try:
            resp = requests.get(
                url,
                headers=headers,
                proxies=self._proxies,
                allow_redirects=True,
                stream=True,
                timeout=(10, 30),
            )
            code = resp.status_code
            err_code = (resp.headers.get("x-error-code") or "").lower()
            resp.close()
        except requests.RequestException as exc:
            _log.warning("access probe failed repo=%s: %s", repo_id, exc)
            return RepoAccess(
                repo_id, repo_type, True, False,
                f"access probe failed, leaving it to the download stage: {exc}", None,
            )

        _log.info("access probe repo=%s http=%s err_code=%s", repo_id, code, err_code or "-")
        if code in (200, 206, 302, 307):
            return RepoAccess(repo_id, repo_type, True, False, "accessible", None)
        if code in (401, 403):
            gated = "gated" in err_code or code == 403
            reason = (
                "this repository is gated and the configured token has no download access"
                if gated
                else "access denied: valid credentials or authorization are required"
            )
            return RepoAccess(repo_id, repo_type, False, gated, reason, request_url)
        if code == 404:
            return RepoAccess(repo_id, repo_type, False, False, "repository or file does not exist", request_url)
        return RepoAccess(
            repo_id, repo_type, True, False,
            f"probe returned HTTP {code}, leaving it to the download stage", None,
        )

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
        """Download the repo snapshot into dest_path, abortable via cancel_check."""
        from huggingface_hub import snapshot_download

        os.makedirs(dest_path, exist_ok=True)
        kwargs = dict(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            local_dir=dest_path,
            token=token or self._token,
            endpoint=self._endpoint or None,
            proxies=self._proxies,
            max_workers=self._max_workers,
        )
        # resume_download was deprecated in newer hub versions (resume is now
        # the default). Only pass it if the installed version accepts it.
        if _accepts_resume_download(snapshot_download):
            kwargs["resume_download"] = True

        if cancel_check is None:
            _log.info("snapshot_download start repo=%s rev=%s dest=%s",
                      repo_id, revision, dest_path)
            _snapshot_download(kwargs)
            _log.info("snapshot_download done repo=%s", repo_id)
            return

        proc, errors = _start_snapshot_process(kwargs)
        _log.info("snapshot_download start repo=%s rev=%s dest=%s pid=%s",
                  repo_id, revision, dest_path, proc.pid)
        try:
            if _supervise(proc, cancel_check):
                # cancelled or stalled: the caller knows which, and the resume
                # state on disk (hub's *.incomplete files) survives the kill
                _log.warning("snapshot_download stopped on request repo=%s", repo_id)
                return
            code = proc.poll()
            if code != 0:
                raise RuntimeError(
                    f"snapshot_download exited with code {code}: {_tail(errors)}"
                )
        finally:
            _close_quietly(errors)
        _log.info("snapshot_download done repo=%s", repo_id)

    # --------------------------------------------------------------- verify
    def verify(self, manifest: RepoManifest, dest_path: str) -> tuple[bool, str]:
        """Check the local directory against the manifest and report the verdict."""
        missing: list[str] = []
        size_mismatch: list[str] = []
        local_total = 0
        local_count = 0
        for rel, expected in manifest.files.items():
            fp = os.path.join(dest_path, rel)
            if not os.path.isfile(fp):
                missing.append(rel)
                continue
            local_count += 1
            actual = os.path.getsize(fp)
            local_total += actual
            if self._verify_per_file and expected and actual != expected:
                size_mismatch.append(f"{rel}(exp={expected},got={actual})")

        if missing:
            return False, f"missing {len(missing)} file(s): {missing[:5]}"
        if size_mismatch:
            return False, f"size mismatch: {size_mismatch[:5]}"
        # total-bytes sanity check (when hub provided sizes)
        if manifest.total_bytes > 0 and local_total < manifest.total_bytes:
            return (
                False,
                f"total bytes short: local={local_total} expected={manifest.total_bytes}",
            )
        return True, f"verified {local_count} files, {local_total} bytes"


def _accepts_resume_download(func) -> bool:
    import inspect

    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    return "resume_download" in sig.parameters


def _snapshot_download(kwargs: dict) -> None:
    """Call the hub's snapshot_download with the prepared keyword arguments."""
    from huggingface_hub import snapshot_download

    snapshot_download(**kwargs)


def _start_snapshot_process(kwargs: dict):
    """Launch the snapshot child, returning the process and its stderr file.

    The child's stderr goes to a temp file rather than a pipe on purpose: a pipe
    nobody drains deadlocks the writer once the 64 KiB buffer fills, and this
    child can run for hours.
    """
    errors = tempfile.TemporaryFile(mode="w+", encoding="utf-8", errors="replace")
    env = dict(os.environ)
    env["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.adapters.hfhub_snapshot"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=errors,
        env=env,
    )
    proc.stdin.write(json.dumps(kwargs).encode("utf-8"))
    proc.stdin.close()
    return proc, errors


def _supervise(
    proc,
    cancel_check: Callable[[], bool],
    poll_interval: float = _CANCEL_POLL_INTERVAL,
    grace: float = _TERMINATE_GRACE,
) -> bool:
    """Wait for the child, stopping it as soon as cancel_check turns true.

    Returns True when the child was stopped on request, False when it ran to
    completion on its own.
    """
    while proc.poll() is None:
        if cancel_check():
            _stop_process(proc, grace)
            return True
        try:
            proc.wait(timeout=poll_interval)
        except subprocess.TimeoutExpired:
            continue
    return False


def _stop_process(proc, grace: float) -> None:
    """Terminate the child, escalating to a kill if it does not go away."""
    proc.terminate()
    try:
        proc.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        _log.warning("snapshot child pid=%s ignored terminate, killing it", proc.pid)
    proc.kill()
    try:
        proc.wait(timeout=grace)
    except subprocess.TimeoutExpired:  # pragma: no cover - unkillable child
        _log.error("snapshot child pid=%s survived kill", proc.pid)


def _tail(errors) -> str:
    """Return the last chunk of the child's stderr for the failure message."""
    try:
        errors.flush()
        errors.seek(0)
        text = errors.read()
    except (OSError, ValueError):  # pragma: no cover - defensive
        return "(stderr unavailable)"
    text = text.strip()
    if len(text) > _ERROR_TAIL_CHARS:
        return "..." + text[-_ERROR_TAIL_CHARS:]
    return text or "(no stderr output)"


def _close_quietly(errors) -> None:
    """Drop the stderr temp file, ignoring an already-closed handle."""
    try:
        errors.close()
    except (OSError, ValueError):  # pragma: no cover - defensive
        pass
