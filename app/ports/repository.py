"""Repository port: persistence abstraction for tasks."""
from __future__ import annotations

import abc

from app.domain.models import Task


class TaskRepository(abc.ABC):
    @abc.abstractmethod
    def add(self, task: Task) -> Task:
        ...

    @abc.abstractmethod
    def get(self, task_id: str) -> Task | None:
        ...

    @abc.abstractmethod
    def list(self, limit: int = 200) -> list[Task]:
        ...

    @abc.abstractmethod
    def update(self, task: Task) -> Task:
        """Persist all fields of the task; refreshes updated_at."""

    @abc.abstractmethod
    def claim_next_queued(self, owner: str) -> Task | None:
        """Atomically move one QUEUED task to RESOLVING and return it.

        Returns None if no task is available. Must be safe against concurrent
        workers (atomic UPDATE ... WHERE status='QUEUED').
        """

    @abc.abstractmethod
    def requeue_stuck(self) -> int:
        """On startup, reset non-terminal in-flight tasks back to QUEUED.

        Returns the number of tasks requeued.
        """

    @abc.abstractmethod
    def requeue_stalled(self, older_than_seconds: float, exclude_ids: set[str] | None = None) -> int:
        """Requeue active tasks whose updated_at is older than the cutoff.

        Used by a resident watchdog to recover tasks whose worker thread died
        or hung without the process crashing. Tasks currently owned by a live
        worker thread are passed via exclude_ids and left untouched. Returns the
        number of tasks requeued.
        """

    @abc.abstractmethod
    def request_cancel(self, task_id: str) -> bool:
        """Mark a task for cancellation. Returns True if state changed."""

    @abc.abstractmethod
    def is_cancel_requested(self, task_id: str) -> bool:
        ...

    @abc.abstractmethod
    def find_active_by_dest(self, dest_path: str) -> Task | None:
        """Return an unfinished task already writing to dest_path, if any.

        The destination directory is the resource that cannot be shared: two
        tasks downloading the same repo into it duplicate every request and
        measure each other's bytes. Callers use this to refuse a second one.
        """
