"""Notifier port: abstract notification channel."""
from __future__ import annotations

import abc

from app.domain.models import Task, TaskEvent


class Notifier(abc.ABC):
    @abc.abstractmethod
    def notify(self, event: TaskEvent, task: Task, detail: str = "") -> None:
        """Deliver a notification for the given event/task.

        Implementations must be best-effort: raising is acceptable (the
        composite notifier isolates failures), but they must never block the
        download for long. Network calls should carry a short timeout.
        """
