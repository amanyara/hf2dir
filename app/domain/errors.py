"""Domain-level exceptions."""
from __future__ import annotations


class Hf2DirError(Exception):
    """Base class for all domain errors."""


class UrlParseError(Hf2DirError):
    """The provided Hugging Face URL could not be parsed."""


class PathValidationError(Hf2DirError):
    """Destination path is invalid or escapes the storage root."""


class InsufficientDiskError(Hf2DirError):
    """Not enough free space on the destination filesystem."""


class ResolveError(Hf2DirError):
    """Failed to resolve repo metadata (files/size/commit) from the hub."""


class DownloadError(Hf2DirError):
    """A download attempt failed."""


class StalledError(DownloadError):
    """Download made no progress within the stall timeout."""


class VerificationError(Hf2DirError):
    """Downloaded content did not match the remote manifest."""


class CancelledError(Hf2DirError):
    """Task was cancelled by the user."""


class StorageUnavailableError(Hf2DirError):
    """The destination filesystem is gone, so nothing can be written at all.

    Kept apart from DownloadError on purpose: retrying is pointless until the
    storage comes back, and every queued task would fail the same way.
    """
