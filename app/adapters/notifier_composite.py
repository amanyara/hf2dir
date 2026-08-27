"""CompositeNotifier: fan out to multiple channels, isolating per-channel failures.

A failure in one channel is logged and swallowed so it never affects other
channels or the download flow.
"""
from __future__ import annotations

import logging

from app.domain.models import Task, TaskEvent
from app.ports.notifier import Notifier

_log = logging.getLogger("hf2dir.notifier.composite")


class CompositeNotifier(Notifier):
    def __init__(self, channels: list[Notifier]):
        self._channels = list(channels)

    def notify(self, event: TaskEvent, task: Task, detail: str = "") -> None:
        for channel in self._channels:
            name = type(channel).__name__
            try:
                channel.notify(event, task, detail)
            except Exception:
                _log.exception(
                    "notifier channel %s failed for task=%s event=%s",
                    name, task.id, event,
                )


# Maps TaskEvent -> config.yaml notifications switch key.
_EVENT_SWITCH = {
    TaskEvent.QUEUED: "on_queued",
    TaskEvent.STARTED: "on_started",
    TaskEvent.STALLED: "on_stalled",
    TaskEvent.RETRYING: "on_retrying",
    TaskEvent.VERIFY_FAILED: "on_verify_failed",
    TaskEvent.COMPLETED: "on_completed",
    TaskEvent.FAILED: "on_failed",
    TaskEvent.WATCH_FOUND: "on_watch_found",
}

# Default enablement when a switch is absent from config.
_EVENT_DEFAULT = {
    TaskEvent.QUEUED: False,
    TaskEvent.STARTED: False,
    TaskEvent.STALLED: True,
    TaskEvent.RETRYING: True,
    TaskEvent.VERIFY_FAILED: True,
    TaskEvent.COMPLETED: True,
    TaskEvent.FAILED: True,
    TaskEvent.WATCH_FOUND: True,
}


class EventFilterNotifier(Notifier):
    """Wraps an inner notifier, forwarding only events enabled by switches."""

    def __init__(self, inner: Notifier, switches: dict[str, bool]):
        self._inner = inner
        self._switches = switches or {}

    def enabled(self, event: TaskEvent) -> bool:
        key = _EVENT_SWITCH.get(event)
        if key is None:
            return True
        return bool(self._switches.get(key, _EVENT_DEFAULT.get(event, True)))

    def notify(self, event: TaskEvent, task: Task, detail: str = "") -> None:
        if self.enabled(event):
            self._inner.notify(event, task, detail)
