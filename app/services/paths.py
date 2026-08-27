"""Destination path validation: must resolve to within the storage root.

Prevents path traversal that would write outside the configured storage area.
"""
from __future__ import annotations

import os

from app.domain.errors import PathValidationError


def normalize_dest(dest_path: str, mount_root: str) -> str:
    """Return an absolute, normalized dest path, ensuring it stays under root.

    Relative dest paths are interpreted relative to mount_root.
    """
    if not dest_path or not dest_path.strip():
        raise PathValidationError("empty destination path")
    root = os.path.abspath(mount_root)
    candidate = dest_path.strip()
    if not os.path.isabs(candidate):
        candidate = os.path.join(root, candidate)
    candidate = os.path.abspath(candidate)

    # Ensure candidate is root itself or strictly under root.
    if candidate != root and not candidate.startswith(root + os.sep):
        raise PathValidationError(
            f"destination {candidate!r} escapes mount root {root!r}"
        )
    return candidate


def repository_dest(mount_root: str, repo_type: str, repo_id: str) -> str:
    """Build the fixed destination for a validated Hugging Face repository."""
    if repo_type == "model":
        category = "hf_models"
    elif repo_type == "dataset":
        category = "hf_datasets"
    else:
        raise PathValidationError(f"unsupported repository type: {repo_type!r}")

    parts = repo_id.split("/")
    if len(parts) != 2 or any(part in ("", ".", "..") for part in parts):
        raise PathValidationError(f"invalid Hugging Face repository id: {repo_id!r}")
    return normalize_dest(os.path.join(category, *parts), mount_root)
