"""SqliteWatchStore: WatchStore backed by its own table in the shared SQLite DB.

Kept out of the task repository on purpose: this is watcher bookkeeping, not task
state, and it lives in its own table so the two schemas evolve independently.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone

from sqlalchemy import DateTime, String, Text, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from app.ports.watch_store import SeenRepo, WatchStore


class Base(DeclarativeBase):
    """Declarative base owning only the watcher's table."""


class WatchSeenRow(Base):
    """One repository the watcher has already handled."""

    __tablename__ = "watch_seen"

    repo_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(16))
    task_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    hub_created_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    hub_last_modified: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime)


class SqliteWatchStore(WatchStore):
    """Persist handled repositories so a scan round is never repeated."""

    def __init__(self, db_path: str):
        """Open (and create) the watch table in the given SQLite file."""
        url = "sqlite:///:memory:" if db_path == ":memory:" else f"sqlite:///{db_path}"
        self._engine = create_engine(
            url,
            future=True,
            connect_args={"check_same_thread": False},
        )
        if db_path != ":memory:":
            @event.listens_for(self._engine, "connect")
            def _set_wal(dbapi_conn, _rec):  # pragma: no cover - trivial
                """Match the task repository's WAL/synchronous pragmas."""
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA synchronous=NORMAL")
                cur.close()
        Base.metadata.create_all(self._engine)
        self._Session = sessionmaker(bind=self._engine, future=True)
        self._lock = threading.Lock()

    def is_seen(self, repo_id: str) -> bool:
        """Return True if this repo was already acted on."""
        with self._Session() as s:
            return s.get(WatchSeenRow, repo_id) is not None

    def mark_seen(self, entry: SeenRepo) -> None:
        """Insert or update the record for a handled repo (idempotent)."""
        with self._lock, self._Session() as s:
            row = s.get(WatchSeenRow, entry.repo_id)
            if row is None:
                row = WatchSeenRow(repo_id=entry.repo_id)
                s.add(row)
            row.owner = entry.owner
            row.action = entry.action
            row.task_id = entry.task_id
            row.detail = entry.detail
            row.hub_created_at = _naive(entry.hub_created_at)
            row.hub_last_modified = _naive(entry.hub_last_modified)
            row.first_seen_at = _naive(entry.first_seen_at) or _utcnow_naive()
            s.commit()


def _utcnow_naive() -> datetime:
    """Current UTC time without tzinfo, matching the stored column form."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(value: datetime | None) -> datetime | None:
    """Drop the tzinfo for storage; SQLite DateTime columns are tz-naive UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)
