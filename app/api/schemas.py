"""Pydantic request/response schemas for the API."""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field

from app.domain.models import Task


class CreateTasksRequest(BaseModel):
    """Request body for creating one or more download tasks.

    The creator identity is taken from the authenticated session (the SSO/JWT
    gateway), not from the request body.
    """

    urls: list[str] = Field(..., min_length=1, description="One or more huggingface.co repository URLs")
    # Optional one-time HF token to authorize gated repos for this submission
    # only. Never persisted as global config; masked in logs; never echoed back.
    token: str | None = Field(default=None, description="Optional HF access token for gated repos")


class TaskResponse(BaseModel):
    """Serialized view of a Task returned by the API."""

    id: str
    hf_url: str
    repo_id: str
    repo_type: str
    revision: str
    commit_sha: str | None
    subpath: str | None
    dest_path: str
    status: str
    total_bytes: int
    downloaded_bytes: int
    file_count: int
    downloaded_file_count: int
    progress_pct: float
    speed_bps: float
    eta_sec: int | None
    attempts: int
    max_attempts: int
    notify_usernames: list[str]
    created_by: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    updated_at: datetime
    error_message: str | None
    cancel_requested: bool

    @classmethod
    def from_task(cls, t: Task) -> "TaskResponse":
        """Build a TaskResponse from a domain Task instance."""
        return cls(
            id=t.id,
            hf_url=t.hf_url,
            repo_id=t.repo_id,
            repo_type=t.repo_type,
            revision=t.revision,
            commit_sha=t.commit_sha,
            subpath=t.subpath,
            dest_path=t.dest_path,
            status=t.status,
            total_bytes=t.total_bytes,
            downloaded_bytes=t.downloaded_bytes,
            file_count=t.file_count,
            downloaded_file_count=t.downloaded_file_count,
            progress_pct=t.progress_pct,
            speed_bps=t.speed_bps,
            eta_sec=t.eta_sec,
            attempts=t.attempts,
            max_attempts=t.max_attempts,
            notify_usernames=t.notify_usernames,
            created_by=t.created_by,
            created_at=t.created_at,
            started_at=t.started_at,
            finished_at=t.finished_at,
            updated_at=t.updated_at,
            error_message=t.error_message,
            cancel_requested=bool(t.cancel_requested),
        )


class CreateTasksResponse(BaseModel):
    """Result of a create-tasks request: created, skipped, and failed URLs.

    skipped is deliberately separate from errors: a URL whose repo already has an
    unfinished task is not a failure, and the UI must not paint it red.
    """

    created: list[TaskResponse]
    errors: list[dict]
    skipped: list[dict] = Field(default_factory=list)


class PreflightRequest(BaseModel):
    """Request body for the pre-submit download-access check."""

    urls: list[str] = Field(..., min_length=1, description="URLs to probe for download access")
    # Optional HF token used only to probe gated repos; not stored server-side.
    token: str | None = Field(default=None, description="Optional HF access token for the probe")


class PreflightItem(BaseModel):
    """Per-URL access-check outcome returned to the web UI."""

    url: str
    repo_id: str | None = None
    repo_type: str | None = None
    accessible: bool
    gated: bool = False
    reason: str = ""
    request_url: str | None = None


class PreflightResponse(BaseModel):
    """Aggregate access-check result for a batch of URLs."""

    items: list[PreflightItem]


class MeResponse(BaseModel):
    """The authenticated caller's identity for the web UI."""

    username: str
    display_name: str
    # canonical id matching TaskResponse.created_by, so the UI can decide which
    # tasks the caller owns; is_admin callers may manage every task.
    caller_id: str
    is_admin: bool = False


class LogsResponse(BaseModel):
    """Tail of a task's log output."""

    id: str
    lines: list[str]


class ActionResponse(BaseModel):
    """Generic acknowledgement for cancel/retry style actions."""

    ok: bool
    detail: str = ""


class WatchConfigPayload(BaseModel):
    """The release watcher's editable settings, as shown in the web UI."""

    enabled: bool = False
    owners: list[str] = Field(default_factory=list, description="Hub owner whitelist")
    # local wall-clock time in the server timezone, e.g. "2026-08-01 12:00"
    start_at: str | None = None
    interval_hours: float = 2.0
    auto_download: bool = True
    max_new_per_round: int = 3
    scan_limit: int = 50
    min_bytes: int = 0
    # above this the download still runs, the notification just flags the size
    warn_bytes: int = 0
    quiet_minutes: float = 30.0
    include_patterns: list[str] = Field(default_factory=list)
    exclude_patterns: list[str] = Field(default_factory=list)
    notify_users: list[str] = Field(default_factory=list)


class WatchConfigResponse(BaseModel):
    """Current watcher settings plus who may edit them and what happens next."""

    config: WatchConfigPayload
    # false for non-admins: everybody may look, only admins may change
    editable: bool = False
    next_run_at: datetime | None = None
    updated_by: str = ""
    updated_at: datetime | None = None
    timezone: str = "UTC"
