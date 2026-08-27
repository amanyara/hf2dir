"""Tests for cancel/retry ownership authorization helpers in routes."""
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.routes import _caller_id, _ensure_can_manage


def _container(admin_ids):
    """Build a fake container exposing the settings the routes need."""
    return SimpleNamespace(
        settings=SimpleNamespace(admin_ids=lambda: set(admin_ids)),
    )


def _task(created_by):
    """Minimal task carrying just the owner id the check reads."""
    return SimpleNamespace(id="t1", created_by=created_by)


def test_caller_id_normalizes_login():
    """A login is lowercased into the form stored as task.created_by."""
    c = _container(admin_ids=set())
    assert _caller_id(c, "  Alice  ") == "alice"


def test_owner_may_manage_own_task():
    """The task's own creator passes the manage check."""
    c = _container(admin_ids=set())
    task = _task("alice")
    # returns without raising
    _ensure_can_manage(c, task, "alice")


def test_admin_may_manage_any_task():
    """A configured admin may manage a task owned by someone else."""
    c = _container(admin_ids={"carol"})
    task = _task("alice")
    _ensure_can_manage(c, task, "carol")


def test_non_owner_non_admin_is_forbidden():
    """A non-owner non-admin caller is rejected with HTTP 403."""
    c = _container(admin_ids={"carol"})
    task = _task("alice")
    with pytest.raises(HTTPException) as ei:
        _ensure_can_manage(c, task, "bob")
    assert ei.value.status_code == 403
