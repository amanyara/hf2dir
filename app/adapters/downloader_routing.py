"""RoutingDownloader: pick aria2 or hfhub per repo from its file profile.

aria2 (multi-file parallel, C implementation) is the fast default and wins on
normal or large files. But its per-file connection setup collapses through a
forward proxy when a repo is thousands of tiny files: each small file needs a
fresh CONNECT, connections go half-open (open but no bytes), and throughput
dies -- the Fable-5-traces dataset (thousands of ~12KB files) stalled this way.

huggingface_hub reuses a single HTTP session across files, so it stays fast for
that pathological case, and it is safe at any size on a write-sequential
destination (it streams append-only writes -- verified empirically). This router
therefore keeps aria2 as the default and routes to hfhub in two cases: the
many-tiny-files case (a file-count floor AND an average-size ceiling, so ordinary
repos always take the faster aria2 path), and repos with so many files that
aria2's per-file connection churn cannot cope at all regardless of their size --
huiwon/robocasa_mg_gr00t_1000 (96k files averaging 1.3MB) burned eight attempts
without writing a single byte before that ceiling existed.

resolve/verify are engine-agnostic (both sub-engines share HfHubDownloader's
implementation), so they simply delegate; only the transfer step is routed.
"""
from __future__ import annotations

import logging
from typing import Callable

from app.ports.downloader import Downloader, RepoAccess, RepoManifest

_log = logging.getLogger("hf2dir.downloader.routing")


class RoutingDownloader(Downloader):
    """Route each download to aria2 (default) or hfhub (too many files)."""

    def __init__(
        self,
        aria2: Downloader,
        hfhub: Downloader,
        *,
        count_min: int,
        avg_max_bytes: int,
        count_max: int,
    ):
        """Store the two engines and the routing thresholds."""
        self._aria2 = aria2
        self._hfhub = hfhub
        self._count_min = count_min
        self._avg_max_bytes = avg_max_bytes
        self._count_max = count_max
        self._last_manifest: RepoManifest | None = None

    def resolve(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        token: str | None = None,
    ) -> RepoManifest:
        """Resolve via hfhub and cache the manifest to drive engine selection."""
        manifest = self._hfhub.resolve(repo_id, repo_type, revision, token=token)
        self._last_manifest = manifest
        return manifest

    def check_access(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        token: str | None = None,
    ) -> RepoAccess:
        """Probe download access via hfhub (engine-agnostic, like resolve)."""
        return self._hfhub.check_access(repo_id, repo_type, revision, token=token)

    def _pick(self, manifest: RepoManifest) -> Downloader:
        """Choose hfhub when aria2 cannot cope, else aria2 (the default)."""
        count = manifest.file_count
        avg = manifest.total_bytes / count if count else 0
        many_tiny = count >= self._count_min and avg <= self._avg_max_bytes
        too_many = bool(self._count_max) and count >= self._count_max
        use_hfhub = many_tiny or too_many
        engine = "hfhub" if use_hfhub else "aria2"
        reason = "too_many_files" if too_many else ("many_tiny" if many_tiny else "default")
        _log.info(
            "engine route repo=%s files=%s avg_bytes=%.0f -> %s (%s) "
            "(count_min=%s avg_max=%s count_max=%s)",
            manifest.repo_id, count, avg, engine, reason,
            self._count_min, self._avg_max_bytes, self._count_max,
        )
        return self._hfhub if use_hfhub else self._aria2

    def _manifest_for(
        self, repo_id: str, repo_type: str, revision: str, token: str | None = None
    ) -> RepoManifest:
        """Return the cached manifest if it matches, otherwise resolve fresh."""
        cached = self._last_manifest
        if cached is not None and cached.repo_id == repo_id and (
            revision in (cached.revision, cached.commit_sha)
        ):
            return cached
        return self.resolve(repo_id, repo_type, revision, token=token)

    def download(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        dest_path: str,
        cancel_check: Callable[[], bool] | None = None,
        token: str | None = None,
    ) -> None:
        """Select the engine from the repo's file profile, then delegate."""
        manifest = self._manifest_for(repo_id, repo_type, revision, token=token)
        engine = self._pick(manifest)
        engine.download(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            dest_path=dest_path,
            cancel_check=cancel_check,
            token=token,
        )

    def verify(self, manifest: RepoManifest, dest_path: str) -> tuple[bool, str]:
        """Verify local content against the manifest (engine-agnostic)."""
        return self._hfhub.verify(manifest, dest_path)
