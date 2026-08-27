"""SqliteTaskRepository: SQLAlchemy 2.0 + SQLite (WAL) persistence for tasks.

The DB file lives on the shared volume so it migrates with the deployment.
Atomic claim/requeue use UPDATE ... WHERE status=... to be multi-worker safe.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from sqlalchemy import (
    DateTime,
    Float,
    Integer,
    String,
    Text,
    create_engine,
    event,
    update,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from app.domain.models import Task, TaskStatus
from app.ports.repository import TaskRepository

_log = logging.getLogger("hf2dir.repository")

# Everything that is not finished: a task in one of these states still owns its
# destination directory, so a second task must not be pointed at the same one.
_ACTIVE_STATUSES = (
    TaskStatus.QUEUED.value,
    TaskStatus.RESOLVING.value,
    TaskStatus.DOWNLOADING.value,
    TaskStatus.VERIFYING.value,
    TaskStatus.STALLED.value,
    TaskStatus.RETRYING.value,
)


class Base(DeclarativeBase):
    pass


class TaskRow(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    hf_url: Mapped[str] = mapped_column(Text)
    repo_id: Mapped[str] = mapped_column(String(255), default="")
    repo_type: Mapped[str] = mapped_column(String(16), default="model")
    revision: Mapped[str] = mapped_column(String(128), default="main")
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    subpath: Mapped[str | None] = mapped_column(Text, nullable=True)
    allow_patterns: Mapped[str | None] = mapped_column(Text, nullable=True)  # json
    hf_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    dest_path: Mapped[str] = mapped_column(Text)

    status: Mapped[str] = mapped_column(String(16), index=True, default=TaskStatus.QUEUED.value)

    total_bytes: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_bytes: Mapped[int] = mapped_column(Integer, default=0)
    file_count: Mapped[int] = mapped_column(Integer, default=0)
    downloaded_file_count: Mapped[int] = mapped_column(Integer, default=0)
    progress_pct: Mapped[float] = mapped_column(Float, default=0.0)
    speed_bps: Mapped[float] = mapped_column(Float, default=0.0)
    eta_sec: Mapped[int | None] = mapped_column(Integer, nullable=True)

    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=8)

    notify_usernames: Mapped[str] = mapped_column(Text, default="[]")  # json
    created_by: Mapped[str] = mapped_column(String(128), default="")

    created_at: Mapped[datetime] = mapped_column(DateTime)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
    last_progress_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    log_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[int] = mapped_column(Integer, default=0)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _to_domain(row: TaskRow) -> Task:
    return Task(
        id=row.id,
        hf_url=row.hf_url,
        repo_id=row.repo_id,
        repo_type=row.repo_type,
        revision=row.revision,
        commit_sha=row.commit_sha,
        subpath=row.subpath,
        allow_patterns=json.loads(row.allow_patterns) if row.allow_patterns else None,
        hf_token=row.hf_token,
        dest_path=row.dest_path,
        status=row.status,
        total_bytes=row.total_bytes,
        downloaded_bytes=row.downloaded_bytes,
        file_count=row.file_count,
        downloaded_file_count=row.downloaded_file_count,
        progress_pct=row.progress_pct,
        speed_bps=row.speed_bps,
        eta_sec=row.eta_sec,
        attempts=row.attempts,
        max_attempts=row.max_attempts,
        notify_usernames=json.loads(row.notify_usernames or "[]"),
        created_by=row.created_by,
        created_at=row.created_at,
        started_at=row.started_at,
        finished_at=row.finished_at,
        updated_at=row.updated_at,
        last_progress_at=row.last_progress_at,
        error_message=row.error_message,
        log_path=row.log_path,
        cancel_requested=bool(row.cancel_requested),
    )


def _apply_domain(row: TaskRow, task: Task) -> None:
    # Note: row.cancel_requested is intentionally not written here. It is owned by
    # request_cancel()/clear_cancel() so that a worker saving progress from a task
    # object loaded before the cancel arrived cannot erase it.
    row.hf_url = task.hf_url
    row.repo_id = task.repo_id
    row.repo_type = task.repo_type
    row.revision = task.revision
    row.commit_sha = task.commit_sha
    row.subpath = task.subpath
    row.allow_patterns = json.dumps(task.allow_patterns) if task.allow_patterns else None
    row.hf_token = task.hf_token
    row.dest_path = task.dest_path
    row.status = task.status
    row.total_bytes = task.total_bytes
    row.downloaded_bytes = task.downloaded_bytes
    row.file_count = task.file_count
    row.downloaded_file_count = task.downloaded_file_count
    row.progress_pct = task.progress_pct
    row.speed_bps = task.speed_bps
    row.eta_sec = task.eta_sec
    row.attempts = task.attempts
    row.max_attempts = task.max_attempts
    row.notify_usernames = json.dumps(task.notify_usernames or [])
    row.created_by = task.created_by
    row.created_at = task.created_at
    row.started_at = task.started_at
    row.finished_at = task.finished_at
    row.updated_at = task.updated_at
    row.last_progress_at = task.last_progress_at
    row.error_message = task.error_message
    row.log_path = task.log_path


class SqliteTaskRepository(TaskRepository):
    def __init__(self, db_path: str, owner: str = "worker"):
        url = "sqlite:///:memory:" if db_path == ":memory:" else f"sqlite:///{db_path}"
        # check_same_thread False: repo is shared across worker threads.
        self._engine = create_engine(
            url,
            future=True,
            connect_args={"check_same_thread": False},
        )
        if db_path != ":memory:":
            @event.listens_for(self._engine, "connect")
            def _set_wal(dbapi_conn, _rec):  # pragma: no cover - trivial
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.close()
        Base.metadata.create_all(self._engine)
        self._migrate_columns()
        self._ensure_active_dest_unique()
        self._Session = sessionmaker(bind=self._engine, future=True)
        self._owner = owner
        self._lock = threading.Lock()

    def _migrate_columns(self) -> None:
        """Add columns introduced after the table was first created.

        create_all only creates missing tables, never alters existing ones, so
        a DB file from an older schema lacks newly-added columns. Add each one
        idempotently (SQLite ALTER TABLE ADD COLUMN is a cheap metadata change).
        """
        from sqlalchemy import inspect, text

        existing = {c["name"] for c in inspect(self._engine).get_columns("tasks")}
        additions = {"hf_token": "TEXT"}
        with self._engine.begin() as conn:
            for name, ddl_type in additions.items():
                if name not in existing:
                    conn.execute(text(f"ALTER TABLE tasks ADD COLUMN {name} {ddl_type}"))

    def _ensure_active_dest_unique(self) -> None:
        """Enforce at most one unfinished task per destination, in the storage.

        The API and the watcher both check before creating a task, but a partial
        unique index makes the rule true even for a caller that forgets to (or a
        race between two submissions): the destination directory cannot be shared
        without the two downloads duplicating requests and miscounting each
        other's bytes. Finished rows are excluded, so re-downloading a repo later
        is still allowed and the history is kept.

        A pre-existing database may already violate this. In that case the index
        cannot be built, which is logged and tolerated -- refusing to start would
        be a worse outcome than losing one safety net.
        """
        from sqlalchemy import text

        states = ", ".join(f"'{s}'" for s in _ACTIVE_STATUSES)
        ddl = (
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_tasks_active_dest "
            f"ON tasks (dest_path) WHERE status IN ({states})"
        )
        try:
            with self._engine.begin() as conn:
                conn.execute(text(ddl))
        except Exception as exc:  # pragma: no cover - legacy data only
            _log.warning(
                "could not create the active-destination unique index "
                "(existing duplicates?): %s", exc,
            )

    def _session(self) -> Session:
        return self._Session()

    def add(self, task: Task) -> Task:
        with self._session() as s:
            row = TaskRow(id=task.id)
            _apply_domain(row, task)
            s.add(row)
            s.commit()
        return task

    def get(self, task_id: str) -> Task | None:
        with self._session() as s:
            row = s.get(TaskRow, task_id)
            return _to_domain(row) if row else None

    def list(self, limit: int = 200) -> list[Task]:
        with self._session() as s:
            rows = (
                s.query(TaskRow)
                .order_by(TaskRow.created_at.desc())
                .limit(limit)
                .all()
            )
            return [_to_domain(r) for r in rows]

    def update(self, task: Task) -> Task:
        task.updated_at = _now()
        with self._lock, self._session() as s:
            row = s.get(TaskRow, task.id)
            if row is None:
                raise KeyError(task.id)
            _apply_domain(row, task)
            s.commit()
        return task

    def find_active_by_dest(self, dest_path: str) -> Task | None:
        """Return the oldest unfinished task writing to dest_path, if any."""
        with self._session() as s:
            row = (
                s.query(TaskRow)
                .filter(
                    TaskRow.dest_path == dest_path,
                    TaskRow.status.in_(_ACTIVE_STATUSES),
                )
                .order_by(TaskRow.created_at.asc())
                .first()
            )
            return _to_domain(row) if row is not None else None

    def claim_next_queued(self, owner: str | None = None) -> Task | None:
        owner = owner or self._owner
        with self._lock, self._session() as s:
            # find a candidate id, then atomically flip it
            row = (
                s.query(TaskRow)
                .filter(TaskRow.status == TaskStatus.QUEUED.value)
                .order_by(TaskRow.created_at.asc())
                .first()
            )
            if row is None:
                return None
            result = s.execute(
                update(TaskRow)
                .where(
                    TaskRow.id == row.id,
                    TaskRow.status == TaskStatus.QUEUED.value,
                )
                .values(status=TaskStatus.RESOLVING.value, updated_at=_now())
            )
            s.commit()
            if result.rowcount != 1:
                return None  # someone else grabbed it
            claimed = s.get(TaskRow, row.id)
            return _to_domain(claimed) if claimed else None

    def requeue_stuck(self) -> int:
        in_flight = [
            TaskStatus.RESOLVING.value,
            TaskStatus.DOWNLOADING.value,
            TaskStatus.VERIFYING.value,
            TaskStatus.STALLED.value,
            TaskStatus.RETRYING.value,
        ]
        with self._lock, self._session() as s:
            result = s.execute(
                update(TaskRow)
                .where(TaskRow.status.in_(in_flight))
                .values(status=TaskStatus.QUEUED.value, updated_at=_now())
            )
            s.commit()
            return result.rowcount

    def requeue_stalled(self, older_than_seconds: float, exclude_ids: set[str] | None = None) -> int:
        """Requeue active tasks not updated within the cutoff, skipping in-flight ids."""
        exclude_ids = exclude_ids or set()
        in_flight = [
            TaskStatus.RESOLVING.value,
            TaskStatus.DOWNLOADING.value,
            TaskStatus.VERIFYING.value,
            TaskStatus.STALLED.value,
            TaskStatus.RETRYING.value,
        ]
        cutoff = _now() - timedelta(seconds=older_than_seconds)
        with self._lock, self._session() as s:
            stmt = update(TaskRow).where(
                TaskRow.status.in_(in_flight),
                TaskRow.updated_at < cutoff,
            )
            if exclude_ids:
                stmt = stmt.where(TaskRow.id.notin_(exclude_ids))
            result = s.execute(
                stmt.values(status=TaskStatus.QUEUED.value, updated_at=_now())
            )
            s.commit()
            return result.rowcount

    def request_cancel(self, task_id: str) -> bool:
        with self._lock, self._session() as s:
            row = s.get(TaskRow, task_id)
            if row is None:
                return False
            if row.status in (
                TaskStatus.COMPLETED.value,
                TaskStatus.FAILED.value,
                TaskStatus.CANCELLED.value,
            ):
                return False
            row.cancel_requested = 1
            if row.status == TaskStatus.QUEUED.value:
                # not yet claimed: cancel immediately
                row.status = TaskStatus.CANCELLED.value
                row.finished_at = _now()
                row.error_message = "cancelled before start"
            row.updated_at = _now()
            s.commit()
            return True

    def is_cancel_requested(self, task_id: str) -> bool:
        with self._session() as s:
            row = s.get(TaskRow, task_id)
            return bool(row and row.cancel_requested)

    def clear_cancel(self, task_id: str) -> None:
        with self._lock, self._session() as s:
            row = s.get(TaskRow, task_id)
            if row is not None:
                row.cancel_requested = 0
                s.commit()
