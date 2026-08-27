import pytest

from app.adapters.repository_sqlite import SqliteTaskRepository
from app.domain.models import Task, TaskStatus


def _repo():
    return SqliteTaskRepository(":memory:")


def _task(**kw):
    defaults = dict(hf_url="org/name", dest_path="/storage/x", repo_id="org/name")
    defaults.update(kw)
    return Task(**defaults)


def test_add_get_list():
    repo = _repo()
    t = _task()
    repo.add(t)
    got = repo.get(t.id)
    assert got is not None
    assert got.repo_id == "org/name"
    assert got.status == TaskStatus.QUEUED.value
    assert len(repo.list()) == 1


def test_update_roundtrip():
    repo = _repo()
    t = _task()
    repo.add(t)
    t.total_bytes = 12345
    t.status = TaskStatus.DOWNLOADING.value
    t.allow_patterns = ["*.json", "sub/*"]
    repo.update(t)
    got = repo.get(t.id)
    assert got.total_bytes == 12345
    assert got.status == TaskStatus.DOWNLOADING.value
    assert got.allow_patterns == ["*.json", "sub/*"]


def test_claim_next_queued_atomic():
    repo = _repo()
    # distinct destinations: one directory may only have one active task
    t1 = _task(dest_path="/storage/x1")
    t2 = _task(dest_path="/storage/x2")
    repo.add(t1)
    repo.add(t2)
    c1 = repo.claim_next_queued("w")
    c2 = repo.claim_next_queued("w")
    c3 = repo.claim_next_queued("w")
    assert c1 is not None and c1.status == TaskStatus.RESOLVING.value
    assert c2 is not None and c2.status == TaskStatus.RESOLVING.value
    assert c1.id != c2.id
    assert c3 is None  # nothing left queued


def test_requeue_stuck():
    repo = _repo()
    t = _task(status=TaskStatus.DOWNLOADING.value)
    repo.add(t)
    n = repo.requeue_stuck()
    assert n == 1
    assert repo.get(t.id).status == TaskStatus.QUEUED.value


def test_requeue_stalled():
    repo = _repo()
    t1 = _task(dest_path="/storage/x1", status=TaskStatus.DOWNLOADING.value)
    t2 = _task(dest_path="/storage/x2", status=TaskStatus.RESOLVING.value)
    repo.add(t1)
    repo.add(t2)
    # negative cutoff -> every in-flight task is older than "now + N"
    n = repo.requeue_stalled(-1)
    assert n == 2
    assert repo.get(t1.id).status == TaskStatus.QUEUED.value
    assert repo.get(t2.id).status == TaskStatus.QUEUED.value


def test_requeue_stalled_excludes_live_tasks():
    repo = _repo()
    t1 = _task(dest_path="/storage/x1", status=TaskStatus.DOWNLOADING.value)
    t2 = _task(dest_path="/storage/x2", status=TaskStatus.DOWNLOADING.value)
    repo.add(t1)
    repo.add(t2)
    n = repo.requeue_stalled(-1, exclude_ids={t1.id})
    assert n == 1
    # t1 is owned by a live worker thread, left untouched
    assert repo.get(t1.id).status == TaskStatus.DOWNLOADING.value
    assert repo.get(t2.id).status == TaskStatus.QUEUED.value


def test_requeue_stalled_skips_recent():
    repo = _repo()
    t = _task(status=TaskStatus.DOWNLOADING.value)
    repo.add(t)
    # large cutoff -> task updated just now is not old enough
    n = repo.requeue_stalled(3600)
    assert n == 0
    assert repo.get(t.id).status == TaskStatus.DOWNLOADING.value


def test_cancel_queued_immediately():
    repo = _repo()
    t = _task()
    repo.add(t)
    assert repo.request_cancel(t.id) is True
    got = repo.get(t.id)
    assert got.status == TaskStatus.CANCELLED.value
    assert repo.is_cancel_requested(t.id) is True


def test_cancel_active_sets_flag():
    repo = _repo()
    t = _task(status=TaskStatus.DOWNLOADING.value)
    repo.add(t)
    assert repo.request_cancel(t.id) is True
    got = repo.get(t.id)
    # still downloading but flagged
    assert got.status == TaskStatus.DOWNLOADING.value
    assert repo.is_cancel_requested(t.id) is True
    # the flag is readable off the loaded task so the UI can show "cancelling"
    assert got.cancel_requested is True


def test_saving_a_stale_task_cannot_erase_a_cancel_request():
    """The worker keeps saving progress from a task loaded before the cancel."""
    repo = _repo()
    t = _task(status=TaskStatus.DOWNLOADING.value)
    repo.add(t)
    in_flight = repo.get(t.id)  # worker's copy, taken before the click
    assert in_flight.cancel_requested is False

    repo.request_cancel(t.id)
    in_flight.downloaded_bytes = 4096
    repo.update(in_flight)

    assert repo.is_cancel_requested(t.id) is True
    assert repo.get(t.id).downloaded_bytes == 4096


def test_cancel_terminal_noop():
    repo = _repo()
    t = _task(status=TaskStatus.COMPLETED.value)
    repo.add(t)
    assert repo.request_cancel(t.id) is False


def test_find_active_by_dest_reports_the_unfinished_owner():
    """An unfinished task on a destination is found, whatever its stage."""
    for status in (
        TaskStatus.QUEUED.value,
        TaskStatus.RESOLVING.value,
        TaskStatus.DOWNLOADING.value,
        TaskStatus.VERIFYING.value,
        TaskStatus.STALLED.value,
        TaskStatus.RETRYING.value,
    ):
        repo = _repo()
        repo.add(_task(dest_path="/storage/busy", status=status))
        found = repo.find_active_by_dest("/storage/busy")
        assert found is not None
        assert found.status == status


def test_find_active_by_dest_ignores_finished_tasks():
    """Completed/failed/cancelled tasks no longer own their directory."""
    repo = _repo()
    for status in (
        TaskStatus.COMPLETED.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED.value,
    ):
        repo.add(_task(dest_path="/storage/done", status=status))
    assert repo.find_active_by_dest("/storage/done") is None


def test_find_active_by_dest_is_per_directory():
    """A busy destination says nothing about a different one."""
    repo = _repo()
    repo.add(_task(dest_path="/storage/busy", status=TaskStatus.DOWNLOADING.value))
    assert repo.find_active_by_dest("/storage/other") is None


def test_storage_refuses_a_second_active_task_on_one_destination(tmp_path):
    """The partial unique index is the backstop when a caller forgets to check."""
    import sqlalchemy.exc

    repo = SqliteTaskRepository(str(tmp_path / "tasks.db"))
    repo.add(_task(dest_path="/storage/busy", status=TaskStatus.DOWNLOADING.value))
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        repo.add(_task(dest_path="/storage/busy", status=TaskStatus.QUEUED.value))


def test_storage_allows_a_new_task_once_the_old_one_finished(tmp_path):
    """Finished rows keep the history without blocking a re-download."""
    repo = SqliteTaskRepository(str(tmp_path / "tasks.db"))
    for status in (
        TaskStatus.COMPLETED.value,
        TaskStatus.FAILED.value,
        TaskStatus.CANCELLED.value,
    ):
        repo.add(_task(dest_path="/storage/busy", status=status))
    repo.add(_task(dest_path="/storage/busy", status=TaskStatus.QUEUED.value))
    assert len(repo.list()) == 4
