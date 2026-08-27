"""Watch store port: remember which discovered repositories were handled.

The release watcher runs unattended every couple of hours and must be idempotent
across rounds and process restarts: a repo that was already queued (or reported
as needing a human) must never be acted on again.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from datetime import datetime


@dataclass
class SeenRepo:
    """A repository the watcher has already acted on, and what it did."""

    repo_id: str
    owner: str
    action: str
    task_id: str | None = None
    detail: str | None = None
    hub_created_at: datetime | None = None
    hub_last_modified: datetime | None = None
    first_seen_at: datetime | None = None


class WatchStore(abc.ABC):
    """Remembers which discovered repositories the watcher already handled."""

    @abc.abstractmethod
    def is_seen(self, repo_id: str) -> bool:
        """Return True if this repo was already acted on in an earlier round."""

    @abc.abstractmethod
    def mark_seen(self, entry: SeenRepo) -> None:
        """Record that a repo was handled. Must be safe to call twice."""
