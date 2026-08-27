"""Tests for the SQLite-backed watch config store (yaml defaults + overrides)."""
from __future__ import annotations

from datetime import datetime, timezone

from app.adapters.watch_config_store_sqlite import SqliteWatchConfigStore
from app.services.hub_watcher import WatchConfig

_TZ = "Asia/Shanghai"
_TIB = 1024 ** 4


def _defaults():
    """Build the yaml-derived defaults a fresh deployment starts from."""
    return WatchConfig.from_yaml({
        "enabled": True,
        "owners": ["moonshotai"],
        "start_at": "2026-08-01 12:00",
        "interval_hours": 2,
        "notify_users": ["carol"],
    }, _TZ)


def _store(tmp_path):
    """Open a store over a throwaway database file."""
    return SqliteWatchConfigStore(
        str(tmp_path / "watch.db"), defaults=_defaults(), tz=_TZ
    )


def test_defaults_apply_until_an_admin_saves_something(tmp_path):
    """With no stored row the yaml section is what takes effect."""
    cfg = _store(tmp_path).current()
    assert cfg.owners == ["moonshotai"]
    assert cfg.start_at == datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)
    assert cfg.updated_by == ""


def test_saved_override_replaces_the_defaults(tmp_path):
    """A saved config is what later reads return, stamped with its author."""
    store = _store(tmp_path)
    edited = store.current()
    edited.owners = ["moonshotai", "Qwen", "deepseek-ai"]
    edited.interval_hours = 1.0
    edited.warn_bytes = 3 * _TIB
    saved = store.save(edited, "carol")
    assert saved.owners == ["moonshotai", "Qwen", "deepseek-ai"]
    assert saved.updated_by == "carol"
    assert saved.updated_at is not None
    reloaded = store.current()
    assert reloaded.owners == ["moonshotai", "Qwen", "deepseek-ai"]
    assert reloaded.interval_hours == 1.0
    assert reloaded.warn_bytes == 3 * _TIB
    assert reloaded.start_at == edited.start_at


def test_override_survives_a_reopen(tmp_path):
    """The worker process reads what the web process wrote, via the shared file."""
    store = _store(tmp_path)
    edited = store.current()
    edited.enabled = False
    store.save(edited, "carol")
    other = SqliteWatchConfigStore(
        str(tmp_path / "watch.db"), defaults=_defaults(), tz=_TZ
    )
    assert other.current().enabled is False
    assert other.current().updated_by == "carol"
