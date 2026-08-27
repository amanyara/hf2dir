"""API routes: task preflight/create/list/get/logs/cancel/retry + me + watch."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException

from app.api.auth import current_username
from app.api.authz import caller_id, ensure_owner_or_admin, is_admin
from app.container import get_container
from app.domain.errors import PathValidationError, UrlParseError
from app.domain.models import Task, TaskStatus
from app.logging_conf import register_secrets, task_log_path
from app.services.hf_url import parse_hf_url
from app.services.hub_watcher import WatchConfig, next_run_at
from app.services.paths import repository_dest
from app.api.schemas import (
    ActionResponse,
    CreateTasksRequest,
    CreateTasksResponse,
    LogsResponse,
    MeResponse,
    PreflightItem,
    PreflightRequest,
    PreflightResponse,
    TaskResponse,
    WatchConfigPayload,
    WatchConfigResponse,
)

router = APIRouter(prefix="/api")
_log = logging.getLogger("hf2dir.api")


def _caller_id(c, username: str) -> str:
    """Normalize a gateway login to the identity stored in task.created_by."""
    return caller_id(c, username)


def _ensure_can_manage(c, task: Task, username: str) -> None:
    """Authorize cancel/retry: allow the task's creator or a configured admin.

    Everyone may view tasks, but only the owner (task.created_by) or an admin
    listed in settings.admin_users may mutate one. Others get HTTP 403.
    """
    ensure_owner_or_admin(c, task.created_by, username, what="task", ref=task.id)


def _is_admin(c, username: str) -> bool:
    """Return True when the caller is a configured admin."""
    return is_admin(c, username)


def _watch_response(c, username: str) -> WatchConfigResponse:
    """Render the watcher's current settings for the caller."""
    cfg = c.watch_config_store.current()
    watcher_tz = c.settings.tz
    return WatchConfigResponse(
        config=_to_payload(cfg, watcher_tz),
        editable=_is_admin(c, username),
        next_run_at=next_run_at(cfg, datetime.now(timezone.utc)),
        updated_by=cfg.updated_by,
        updated_at=cfg.updated_at,
        timezone=watcher_tz,
    )


def _to_payload(cfg: WatchConfig, tz: str) -> WatchConfigPayload:
    """Convert the domain config into its API shape (start_at in local time)."""
    start_at = None
    if cfg.start_at is not None:
        start_at = cfg.start_at.astimezone(ZoneInfo(tz)).strftime("%Y-%m-%d %H:%M")
    return WatchConfigPayload(
        enabled=cfg.enabled,
        owners=list(cfg.owners),
        start_at=start_at,
        interval_hours=cfg.interval_hours,
        auto_download=cfg.auto_download,
        max_new_per_round=cfg.max_new_per_round,
        scan_limit=cfg.scan_limit,
        min_bytes=cfg.min_bytes,
        warn_bytes=cfg.warn_bytes,
        quiet_minutes=cfg.quiet_minutes,
        include_patterns=list(cfg.include_patterns),
        exclude_patterns=list(cfg.exclude_patterns),
        notify_users=list(cfg.notify_users),
    )


@router.get("/watch", response_model=WatchConfigResponse)
def get_watch_config(username: Annotated[str, Depends(current_username)]):
    """Return the release watcher's settings; everyone may read them."""
    return _watch_response(get_container(), username)


@router.put("/watch", response_model=WatchConfigResponse)
def update_watch_config(
    payload: WatchConfigPayload,
    username: Annotated[str, Depends(current_username)],
):
    """Replace the watcher's settings; only a configured admin may do this."""
    c = get_container()
    if not _is_admin(c, username):
        _log.warning("watch config update denied: caller=%s", username)
        raise HTTPException(status_code=403, detail="only admins may change the watcher config")
    try:
        cfg = WatchConfig.from_yaml(payload.model_dump(), c.settings.tz)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _validate_watch_config(cfg)
    c.watch_config_store.save(cfg, _caller_id(c, username))
    return _watch_response(c, username)


def _validate_watch_config(cfg: WatchConfig) -> None:
    """Reject settings that would make the watcher useless or unbounded."""
    problems = []
    if cfg.interval_hours <= 0:
        problems.append("interval must be greater than 0 hours")
    if cfg.max_new_per_round < 1:
        problems.append("max new per round must be at least 1")
    if not 1 <= cfg.scan_limit <= 200:
        problems.append("scan limit per owner must be between 1 and 200")
    if cfg.quiet_minutes < 0:
        problems.append("quiet minutes cannot be negative")
    if cfg.min_bytes < 0 or cfg.warn_bytes < 0:
        problems.append("size thresholds cannot be negative")
    if cfg.enabled and not cfg.owners:
        problems.append("add at least one owner before enabling the watcher")
    if cfg.enabled and cfg.start_at is None:
        problems.append("set a start time before enabling the watcher")
    if problems:
        raise HTTPException(status_code=422, detail="; ".join(problems))


@router.get("/me", response_model=MeResponse)
def me(username: Annotated[str, Depends(current_username)]):
    """Return the authenticated caller's identity for the web UI."""
    c = get_container()
    caller_id = _caller_id(c, username)
    return MeResponse(
        username=username,
        display_name=username,
        caller_id=caller_id,
        is_admin=caller_id in c.settings.admin_ids(),
    )


@router.post("/tasks/preflight", response_model=PreflightResponse)
def preflight_tasks(
    req: PreflightRequest,
    username: Annotated[str, Depends(current_username)],
):
    """Probe each URL's download access before any task is created.

    Gated models/datasets expose their file tree publicly but refuse the actual
    file bytes, so a naively-created task would queue and stall at 0%. Checking
    here lets the web UI warn about and reject restricted repos up front, and
    only submit the ones the service account can actually fetch.
    """
    c = get_container()
    downloader = c.build_downloader()
    token = (req.token or "").strip() or None
    if token:
        # keep the one-time token out of every log line for this process
        register_secrets([token])
    items: list[PreflightItem] = []
    for raw in req.urls:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ref = parse_hf_url(raw)
        except (UrlParseError, PathValidationError) as exc:
            items.append(PreflightItem(url=raw, accessible=False, reason=str(exc)))
            continue
        try:
            access = downloader.check_access(
                ref.repo_id, ref.repo_type, ref.revision, token=token
            )
            items.append(PreflightItem(
                url=raw,
                repo_id=access.repo_id,
                repo_type=access.repo_type,
                accessible=access.accessible,
                gated=access.gated,
                reason=access.reason,
                request_url=access.request_url,
            ))
        except Exception as exc:  # pragma: no cover - defensive; never block on probe faults
            _log.warning("preflight probe error url=%s: %s", raw, exc)
            items.append(PreflightItem(
                url=raw,
                repo_id=ref.repo_id,
                repo_type=ref.repo_type,
                accessible=True,
                reason=f"access probe failed, leaving it to the download stage: {exc}",
            ))
    return PreflightResponse(items=items)


@router.post("/tasks", response_model=CreateTasksResponse)
def create_tasks(
    req: CreateTasksRequest,
    username: Annotated[str, Depends(current_username)],
):
    """Create download tasks for the authenticated gateway caller."""
    c = get_container()
    s = c.settings
    created: list[TaskResponse] = []
    errors: list[dict] = []
    skipped: list[dict] = []
    creator_id = _caller_id(c, username)
    if not creator_id:
        _log.warning("task submission rejected: empty creator identity")
        raise HTTPException(status_code=422, detail="invalid creator identity")

    # one-time token for this submission only: stored per-task to authorize
    # gated downloads, masked in logs, never returned in any response.
    token = (req.token or "").strip() or None
    if token:
        register_secrets([token])

    _log.info(
        "task submission received: creator=%s url_count=%s",
        creator_id,
        len(req.urls),
    )

    for raw in req.urls:
        raw = raw.strip()
        if not raw:
            continue
        try:
            ref = parse_hf_url(raw)
            dest = repository_dest(s.storage_root, ref.repo_type, ref.repo_id)

            busy = c.repository.find_active_by_dest(dest)
            if busy is not None:
                # a second task on the same directory duplicates every request
                # and both would measure each other's bytes as their own
                _log.info(
                    "task submission item skipped: repo=%s already active as task=%s (%s)",
                    ref.repo_id, busy.id, busy.status,
                )
                skipped.append({
                    "url": raw,
                    "repo_id": ref.repo_id,
                    "status": busy.status,
                    "task_id": busy.id,
                    "reason": f"this repository already has a task in flight "
                              f"({busy.status}); cancel it first to download again",
                })
                continue

            task = Task(
                hf_url=raw,
                dest_path=dest,
                repo_id=ref.repo_id,
                repo_type=ref.repo_type,
                revision=ref.revision,
                subpath=ref.subpath,
                allow_patterns=None,
                hf_token=token,
                notify_usernames=[creator_id],
                created_by=creator_id,
                max_attempts=s.max_attempts,
                status=TaskStatus.QUEUED.value,
            )
            task.log_path = task_log_path(s.log_dir, task.id)
            c.repository.add(task)
            _log.info(
                "task queued: task_id=%s creator=%s repo=%s type=%s "
                "revision=%s dest=%s",
                task.id,
                task.created_by,
                task.repo_id,
                task.repo_type,
                task.revision,
                task.dest_path,
            )
            created.append(TaskResponse.from_task(task))
        except (UrlParseError, PathValidationError) as exc:
            _log.warning(
                "task submission item rejected: creator=%s url=%s error=%s",
                creator_id,
                raw,
                exc,
            )
            errors.append({"url": raw, "error": str(exc)})
        except Exception as exc:  # pragma: no cover - defensive
            _log.exception(
                "task submission item failed unexpectedly: creator=%s url=%s",
                creator_id,
                raw,
            )
            errors.append({"url": raw, "error": f"unexpected: {exc}"})

    _log.info(
        "task submission finished: creator=%s created=%s skipped=%s errors=%s",
        creator_id,
        len(created),
        len(skipped),
        len(errors),
    )

    return CreateTasksResponse(created=created, errors=errors, skipped=skipped)


@router.get("/tasks", response_model=list[TaskResponse])
def list_tasks(limit: int = 200):
    """List recent tasks."""
    c = get_container()
    return [TaskResponse.from_task(t) for t in c.repository.list(limit=limit)]


@router.get("/tasks/{task_id}", response_model=TaskResponse)
def get_task(task_id: str):
    """Return a single task by id."""
    c = get_container()
    t = c.repository.get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="task not found")
    return TaskResponse.from_task(t)


@router.get("/tasks/{task_id}/logs", response_model=LogsResponse)
def get_task_logs(task_id: str, tail: int = 500):
    c = get_container()
    t = c.repository.get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="task not found")
    path = t.log_path or task_log_path(c.settings.log_dir, task_id)
    lines: list[str] = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()[-tail:]
    return LogsResponse(id=task_id, lines=[ln.rstrip("\n") for ln in lines])


@router.post("/tasks/{task_id}/cancel", response_model=ActionResponse)
def cancel_task(
    task_id: str,
    username: Annotated[str, Depends(current_username)],
):
    """Cancel a task; only its creator or an admin may do so."""
    c = get_container()
    repo = c.repository
    t = repo.get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="task not found")
    _ensure_can_manage(c, t, username)
    ok = repo.request_cancel(task_id)
    return ActionResponse(ok=ok, detail="cancel requested" if ok else "cannot cancel (terminal)")


@router.post("/tasks/{task_id}/retry", response_model=ActionResponse)
def retry_task(
    task_id: str,
    username: Annotated[str, Depends(current_username)],
):
    """Requeue a failed/cancelled task; only its creator or an admin may do so."""
    c = get_container()
    repo = c.repository
    t = repo.get(task_id)
    if t is None:
        raise HTTPException(status_code=404, detail="task not found")
    _ensure_can_manage(c, t, username)
    if t.status not in (
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED.value,
    ):
        return ActionResponse(ok=False, detail=f"cannot retry from status {t.status}")
    busy = repo.find_active_by_dest(t.dest_path)
    if busy is not None and busy.id != t.id:
        # requeueing would put two tasks on one directory, which the storage
        # now refuses outright; say so instead of failing with a 500
        return ActionResponse(
            ok=False,
            detail=f"this repository already has a task in flight ({busy.status}); "
                   f"cancel it before retrying",
        )
    t.status = TaskStatus.QUEUED.value
    t.attempts = 0
    t.error_message = None
    t.finished_at = None
    t.started_at = None
    t.progress_pct = 0.0
    t.downloaded_bytes = 0
    repo.update(t)
    if hasattr(repo, "clear_cancel"):
        repo.clear_cancel(task_id)
    return ActionResponse(ok=True, detail="requeued")
