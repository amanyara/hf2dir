"""Downloader port: abstract download engine (DIP boundary).

Implementations wrap a concrete engine (huggingface_hub today; hfd/aria2 later).
The progress tracking is intentionally NOT part of this port -- it is measured
externally by polling the destination directory, so it stays engine-agnostic.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Callable


@dataclass
class RepoManifest:
    """Result of resolving a repo: what we expect to download."""

    repo_id: str
    repo_type: str
    revision: str
    commit_sha: str | None
    total_bytes: int
    file_count: int
    # relative path -> size in bytes (for optional per-file verification)
    files: dict[str, int]


@dataclass
class RepoAccess:
    """Outcome of probing whether a repo's files can actually be downloaded.

    The hub lists a gated repo's file tree publicly, so a successful resolve
    does not guarantee the bytes are servable. This captures the result of an
    explicit access probe so the API can reject restricted repos up front
    instead of queueing a task that would stall at 0%.
    """

    repo_id: str
    repo_type: str
    accessible: bool
    gated: bool
    reason: str
    request_url: str | None


class Downloader(abc.ABC):
    @abc.abstractmethod
    def resolve(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        token: str | None = None,
    ) -> RepoManifest:
        """Query the hub for the complete file list, sizes and resolved commit sha.

        token, if provided, overrides the engine's configured token for this
        call (used to authorize gated repos with a caller-supplied HF token).
        """

    @abc.abstractmethod
    def download(
        self,
        repo_id: str,
        repo_type: str,
        revision: str,
        dest_path: str,
        cancel_check: Callable[[], bool] | None = None,
        token: str | None = None,
    ) -> None:
        """Download the repo into dest_path (resumable). Raise on failure.

        cancel_check, if provided, may be polled to abort early. token, if
        provided, overrides the engine's configured token for this call.
        """

    @abc.abstractmethod
    def verify(self, manifest: RepoManifest, dest_path: str) -> tuple[bool, str]:
        """Verify local content against the manifest. Return (ok, detail)."""
