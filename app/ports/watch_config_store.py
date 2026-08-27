"""WatchConfigStore port: where the release watcher's live settings come from.

The yaml file only seeds the defaults. Admins edit the settings from the web UI
while the worker is running, so the effective config has to be read from shared
storage rather than captured once at startup.
"""
from __future__ import annotations

import abc
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps ports free of services
    from app.services.hub_watcher import WatchConfig


class WatchConfigStore(abc.ABC):
    """Reads and writes the watcher settings that are in force right now."""

    @abc.abstractmethod
    def current(self) -> "WatchConfig":
        """Return the effective config: the stored override, else the defaults."""

    @abc.abstractmethod
    def save(self, config: "WatchConfig", updated_by: str) -> "WatchConfig":
        """Persist an override on behalf of updated_by and return what took effect."""
