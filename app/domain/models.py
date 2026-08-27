"""Core domain models: Task, TaskStatus, TaskEvent.

These are storage-agnostic. The SQLite adapter maps to/from these dataclasses.
"""
from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone


class TaskStatus(str, enum.Enum):
    QUEUED = "QUEUED"
    RESOLVING = "RESOLVING"
    DOWNLOADING = "DOWNLOADING"
    VERIFYING = "VERIFYING"
    COMPLETED = "COMPLETED"
    STALLED = "STALLED"
    RETRYING = "RETRYING"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"

    @property
    def is_terminal(self) -> bool:
        return self in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED)

    @property
    def is_active(self) -> bool:
        return self in (
            TaskStatus.RESOLVING,
            TaskStatus.DOWNLOADING,
            TaskStatus.VERIFYING,
            TaskStatus.RETRYING,
            TaskStatus.STALLED,
        )


class TaskEvent(str, enum.Enum):
    """Lifecycle events that may trigger notifications."""

    QUEUED = "QUEUED"
    STARTED = "STARTED"
    STALLED = "STALLED"
    RETRYING = "RETRYING"
    VERIFY_FAILED = "VERIFY_FAILED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    WATCH_FOUND = "WATCH_FOUND"


class RepoType(str, enum.Enum):
    MODEL = "model"
    DATASET = "dataset"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Task:
    # Identity / request
    hf_url: str
    dest_path: str
    repo_id: str = ""
    repo_type: str = RepoType.MODEL.value
    revision: str = "main"
    commit_sha: str | None = None
    subpath: str | None = None
    allow_patterns: list[str] | None = None
    # Per-task HuggingFace token, supplied once at submission to authorize a
    # gated repo. Stored only to drive this task's download; masked in logs and
    # never returned in API responses.
    hf_token: str | None = None

    # State
    id: str = field(default_factory=new_id)
    status: str = TaskStatus.QUEUED.value

    # Progress
    total_bytes: int = 0
    downloaded_bytes: int = 0
    file_count: int = 0
    downloaded_file_count: int = 0
    progress_pct: float = 0.0
    speed_bps: float = 0.0
    eta_sec: int | None = None

    # Retry / stall
    attempts: int = 0
    max_attempts: int = 8

    # Notifications / audit
    notify_usernames: list[str] = field(default_factory=list)
    created_by: str = ""

    # Timestamps
    created_at: datetime = field(default_factory=_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    updated_at: datetime = field(default_factory=_now)
    last_progress_at: datetime | None = None

    # Diagnostics
    error_message: str | None = None
    log_path: str | None = None

    # Read-only mirror of the stored cancel flag, so callers can tell "cancel
    # requested but the worker is still winding down" from a plain running task.
    # It is hydrated when a task is loaded and deliberately never written back:
    # cancellation is set through the repository's request_cancel(), and letting
    # an in-flight task object save this field would let a stale copy erase a
    # cancel that arrived while it was working.
    cancel_requested: bool = False
