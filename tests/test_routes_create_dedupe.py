"""Tests for submit-time deduplication: one active task per destination."""
from __future__ import annotations

from types import SimpleNamespace

from app.api import routes
from app.api.schemas import CreateTasksRequest
from app.domain.models import TaskStatus

_MOUNT = "/mnt/storage"


class _Repo:
    """Records added tasks and answers the active-destination lookup."""

    def __init__(self, active=None):
        """Optionally pretend one destination already has an unfinished task."""
        self.added = []
        self._active = active

    def add(self, task):
        """Record a created task."""
        self.added.append(task)
        return task

    def find_active_by_dest(self, dest_path):
        """Return the preconfigured unfinished task for this destination."""
        if self._active is not None and self._active.dest_path == dest_path:
            return self._active
        return None


def _container(repo):
    """Build a fake container exposing what the task routes touch."""
    return SimpleNamespace(
        repository=repo,
        settings=SimpleNamespace(
            storage_root=_MOUNT,
            max_attempts=8,
            log_dir="/logs",
            admin_ids=lambda: {"carol"},
        ),
    )


def _install(monkeypatch, repo):
    """Point the routes module at the fake container."""
    monkeypatch.setattr(routes, "get_container", lambda: _container(repo))


def _active(dest_path, status=TaskStatus.DOWNLOADING.value):
    """Build a stand-in for an unfinished task on the given destination."""
    return SimpleNamespace(id="busy1", status=status, dest_path=dest_path)


def test_a_repo_without_an_active_task_is_created(monkeypatch):
    """The normal path is untouched: a free destination gets its task."""
    repo = _Repo()
    _install(monkeypatch, repo)
    resp = routes.create_tasks(
        CreateTasksRequest(urls=["https://huggingface.co/datasets/org/name"]),
        username="carol",
    )
    assert len(resp.created) == 1
    assert resp.errors == []
    assert resp.skipped == []
    assert repo.added[0].dest_path == f"{_MOUNT}/hf_datasets/org/name"


def test_a_second_submission_of_a_running_repo_is_skipped(monkeypatch):
    """The duplicate is refused with a readable reason instead of queued again."""
    dest = f"{_MOUNT}/hf_datasets/org/name"
    repo = _Repo(active=_active(dest))
    _install(monkeypatch, repo)
    resp = routes.create_tasks(
        CreateTasksRequest(urls=["https://huggingface.co/datasets/org/name"]),
        username="carol",
    )
    assert resp.created == []
    assert resp.errors == []
    assert len(resp.skipped) == 1
    skip = resp.skipped[0]
    assert "already has a task in flight" in skip["reason"]
    assert skip["status"] == "DOWNLOADING"
    assert skip["repo_id"] == "org/name"
    assert skip["task_id"] == "busy1"
    assert repo.added == []


def test_a_queued_duplicate_is_skipped_too(monkeypatch):
    """Not only downloads: anything unfinished owns the destination."""
    dest = f"{_MOUNT}/hf_datasets/org/name"
    repo = _Repo(active=_active(dest, TaskStatus.QUEUED.value))
    _install(monkeypatch, repo)
    resp = routes.create_tasks(
        CreateTasksRequest(urls=["https://huggingface.co/datasets/org/name"]),
        username="carol",
    )
    assert repo.added == []
    assert "QUEUED" in resp.skipped[0]["reason"]


def test_a_different_repo_in_the_same_batch_still_goes_through(monkeypatch):
    """One busy repo does not block the rest of the submission."""
    dest = f"{_MOUNT}/hf_datasets/org/busy"
    repo = _Repo(active=_active(dest))
    _install(monkeypatch, repo)
    resp = routes.create_tasks(
        CreateTasksRequest(urls=[
            "https://huggingface.co/datasets/org/busy",
            "https://huggingface.co/datasets/org/free",
        ]),
        username="carol",
    )
    assert [t.repo_id for t in resp.created] == ["org/free"]
    assert len(resp.skipped) == 1
    assert resp.errors == []


def test_the_same_name_as_a_model_is_not_confused_with_a_dataset(monkeypatch):
    """Models and datasets live in different directories, so neither blocks the other."""
    repo = _Repo(active=_active(f"{_MOUNT}/hf_datasets/org/name"))
    _install(monkeypatch, repo)
    resp = routes.create_tasks(
        CreateTasksRequest(urls=["https://huggingface.co/org/name"]),
        username="carol",
    )
    assert len(resp.created) == 1
    assert repo.added[0].dest_path == f"{_MOUNT}/hf_models/org/name"


def _retry(repo, task, username="carol"):
    """Call the retry endpoint against a fake repository."""
    return routes.retry_task(task_id=task.id, username=username)


class _RetryRepo(_Repo):
    """Adds the get/update/clear_cancel surface the retry endpoint uses."""

    def __init__(self, task, active=None):
        """Hold the task being retried plus any other owner of its destination."""
        super().__init__(active=active)
        self.task = task
        self.updated = []

    def get(self, task_id):
        """Return the held task when its id matches."""
        return self.task if task_id == self.task.id else None

    def update(self, task):
        """Record the requeue write."""
        self.updated.append(task.status)
        return task

    def clear_cancel(self, task_id):
        """Accept the cancel-flag reset."""


def test_retry_is_refused_while_another_task_owns_the_destination(monkeypatch):
    """Requeueing would break the one-active-task-per-directory rule."""
    dest = f"{_MOUNT}/hf_datasets/org/name"
    old = SimpleNamespace(
        id="old1",
        status=TaskStatus.CANCELLED.value,
        dest_path=dest,
        created_by="carol",
    )
    repo = _RetryRepo(old, active=_active(dest))
    monkeypatch.setattr(routes, "get_container", lambda: _container(repo))
    resp = _retry(repo, old)
    assert resp.ok is False
    assert "already has a task in flight" in resp.detail
    assert repo.updated == []


def test_retry_goes_through_when_the_destination_is_free(monkeypatch):
    """With nothing else on the directory the task is requeued as before."""
    dest = f"{_MOUNT}/hf_datasets/org/name"
    old = SimpleNamespace(
        id="old1",
        status=TaskStatus.FAILED.value,
        dest_path=dest,
        created_by="carol",
        attempts=8,
        error_message="boom",
        finished_at="x",
        started_at="y",
        progress_pct=42.0,
        downloaded_bytes=123,
    )
    repo = _RetryRepo(old)
    monkeypatch.setattr(routes, "get_container", lambda: _container(repo))
    resp = _retry(repo, old)
    assert resp.ok is True
    assert repo.updated == [TaskStatus.QUEUED.value]

