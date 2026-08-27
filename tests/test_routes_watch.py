"""Tests for the watch config endpoints: everyone reads, only admins write."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api import routes
from app.api.schemas import WatchConfigPayload
from app.services.hub_watcher import WatchConfig

_TZ = "Asia/Shanghai"


class _ConfigStore:
    """In-memory stand-in for the SQLite watch config store."""

    def __init__(self, config):
        """Hold the config currently in force."""
        self.config = config
        self.saved_by = None

    def current(self):
        """Return the config in force."""
        return self.config

    def save(self, config, updated_by):
        """Record the new config and its author."""
        config.updated_by = updated_by
        self.config = config
        self.saved_by = updated_by
        return config


def _container(admins=(), config=None):
    """Build a fake container exposing exactly what the watch routes touch."""
    cfg = config or WatchConfig.from_yaml({
        "enabled": True,
        "owners": ["moonshotai"],
        "start_at": "2026-08-01 12:00",
        "interval_hours": 2,
        "notify_users": ["carol"],
    }, _TZ)
    return SimpleNamespace(
        settings=SimpleNamespace(tz=_TZ, admin_ids=lambda: set(admins)),
        watch_config_store=_ConfigStore(cfg),
    )


def _payload(**overrides):
    """Build a valid update payload, with the given fields replaced."""
    body = {
        "enabled": True,
        "owners": ["moonshotai", "Qwen"],
        "start_at": "2026-08-01 12:00",
        "interval_hours": 2,
        "auto_download": True,
        "max_new_per_round": 3,
        "scan_limit": 50,
        "min_bytes": 104857600,
        "warn_bytes": 2199023255552,
        "quiet_minutes": 30,
        "include_patterns": [],
        "exclude_patterns": ["*-GGUF"],
        "notify_users": ["carol"],
    }
    body.update(overrides)
    return WatchConfigPayload(**body)


@pytest.fixture()
def container(monkeypatch):
    """Install a fake container and hand it to the test."""
    made = {}

    def _install(admins=()):
        """Build the container with the given admin list and inject it."""
        c = _container(admins=admins)
        monkeypatch.setattr(routes, "get_container", lambda: c)
        made["c"] = c
        return c

    return _install


def test_everyone_may_read_the_config(container):
    """A plain user gets the settings back, but without edit rights."""
    container(admins=["carol"])
    resp = routes.get_watch_config(username="bob")
    assert resp.editable is False
    assert resp.config.owners == ["moonshotai"]
    assert resp.config.start_at == "2026-08-01 12:00"
    assert resp.timezone == _TZ
    assert resp.next_run_at is not None


def test_admin_sees_the_config_as_editable(container):
    """An admin's read is flagged editable so the UI unlocks the form."""
    container(admins=["carol"])
    resp = routes.get_watch_config(username="carol")
    assert resp.editable is True


def test_non_admin_cannot_change_the_config(container):
    """A non-admin write is rejected and nothing is persisted."""
    c = container(admins=["carol"])
    with pytest.raises(HTTPException) as ei:
        routes.update_watch_config(_payload(), username="bob")
    assert ei.value.status_code == 403
    assert c.watch_config_store.saved_by is None
    assert c.watch_config_store.current().owners == ["moonshotai"]


def test_admin_update_persists_and_normalizes(container):
    """An admin's edit is stored, with logins turned into notify addresses."""
    c = container(admins=["carol"])
    resp = routes.update_watch_config(
        _payload(owners=["moonshotai", " ", "Qwen"]), username="carol"
    )
    assert resp.config.owners == ["moonshotai", "Qwen"]
    assert resp.config.notify_users == ["carol"]
    assert resp.config.exclude_patterns == ["*-GGUF"]
    assert resp.updated_by == "carol"
    assert c.watch_config_store.current().owners == ["moonshotai", "Qwen"]


def test_start_at_is_read_and_written_in_the_server_timezone(container):
    """The wall-clock time an admin types is the one that comes back."""
    container(admins=["carol"])
    resp = routes.update_watch_config(
        _payload(start_at="2026-09-01 09:30"), username="carol"
    )
    assert resp.config.start_at == "2026-09-01 09:30"


def test_unparseable_start_at_is_a_422(container):
    """A malformed time is refused with a message, not a 500."""
    container(admins=["carol"])
    with pytest.raises(HTTPException) as ei:
        routes.update_watch_config(_payload(start_at="tomorrow"), username="carol")
    assert ei.value.status_code == 422


def test_enabling_without_owners_is_refused(container):
    """Enabling with an empty whitelist would scan nothing; refuse it."""
    container(admins=["carol"])
    with pytest.raises(HTTPException) as ei:
        routes.update_watch_config(_payload(owners=[]), username="carol")
    assert ei.value.status_code == 422
    assert "at least one owner" in ei.value.detail


def test_out_of_range_numbers_are_refused(container):
    """Interval, per-round cap and scan limit all have to stay sane."""
    container(admins=["carol"])
    with pytest.raises(HTTPException) as ei:
        routes.update_watch_config(
            _payload(interval_hours=0, max_new_per_round=0, scan_limit=999),
            username="carol",
        )
    assert ei.value.status_code == 422
    assert "interval must be greater than 0" in ei.value.detail


def test_disabled_config_reports_no_next_run(container):
    """With watching off the UI shows no upcoming scan."""
    c = container(admins=["carol"])
    c.watch_config_store.config.enabled = False
    resp = routes.get_watch_config(username="carol")
    assert resp.next_run_at is None
    assert resp.config.enabled is False


def test_next_run_matches_the_configured_start(container):
    """Before the start time the first scan is the start time itself."""
    c = container(admins=[])
    future = datetime(2099, 1, 1, 4, 0, tzinfo=timezone.utc)
    c.watch_config_store.config.start_at = future
    resp = routes.get_watch_config(username="bob")
    assert resp.next_run_at == future
