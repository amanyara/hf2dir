"""SqliteWatchConfigStore: the watcher's live settings, editable from the web UI.

One row holds the admin's override as a json payload shaped exactly like the yaml
``watch`` section, so both paths go through the same parser. With no row stored
the yaml defaults apply, which keeps a fresh deployment behaving as configured.

Web and worker are separate processes sharing the SQLite file, so an edit made in
the UI reaches the worker on its next schedule check without a restart.
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone

from sqlalchemy import DateTime, Integer, String, Text, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from app.ports.watch_config_store import WatchConfigStore
from app.services.hub_watcher import WatchConfig

_log = logging.getLogger("hf2dir.watchconfig")

_ROW_ID = 1


class Base(DeclarativeBase):
    """Declarative base owning only the watch config table."""


class WatchConfigRow(Base):
    """The single row holding the current admin override."""

    __tablename__ = "watch_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    payload: Mapped[str] = mapped_column(Text)
    updated_by: Mapped[str] = mapped_column(String(128), default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime)


class SqliteWatchConfigStore(WatchConfigStore):
    """Store the watcher override in the shared SQLite file."""

    def __init__(self, db_path: str, defaults: WatchConfig, tz: str = "UTC"):
        """Open the table and remember the yaml defaults to fall back on."""
        self._defaults = defaults
        self._tz = tz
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

    def current(self) -> WatchConfig:
        """Return the stored override, or the yaml defaults when none is set."""
        with self._Session() as s:
            row = s.get(WatchConfigRow, _ROW_ID)
            if row is None:
                return self._defaults
            try:
                raw = json.loads(row.payload)
            except ValueError:  # pragma: no cover - defensive
                _log.warning("watch config payload is not valid json, using defaults")
                return self._defaults
            cfg = WatchConfig.from_yaml(raw, self._tz)
            cfg.updated_by = row.updated_by or ""
            cfg.updated_at = _aware(row.updated_at)
            return cfg

    def save(self, config: WatchConfig, updated_by: str) -> WatchConfig:
        """Replace the override with config and stamp who changed it."""
        payload = json.dumps(config.to_dict(), ensure_ascii=False)
        now = _utcnow_naive()
        with self._lock, self._Session() as s:
            row = s.get(WatchConfigRow, _ROW_ID)
            if row is None:
                row = WatchConfigRow(id=_ROW_ID)
                s.add(row)
            row.payload = payload
            row.updated_by = updated_by
            row.updated_at = now
            s.commit()
        _log.info(
            "watch config updated by=%s enabled=%s owners=%s interval_hours=%s",
            updated_by, config.enabled, config.owners, config.interval_hours,
        )
        return self.current()


def _utcnow_naive() -> datetime:
    """Current UTC time without tzinfo, matching the stored column form."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _aware(value: datetime | None) -> datetime | None:
    """Re-attach UTC to a tz-naive column value."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)
