"""Dependency injection assembly: build adapters + services from Settings.

Used by both the API (needs the repository) and the worker (needs the full
DownloadService). Keeps composition in one place.
"""
from __future__ import annotations

from functools import lru_cache

from app.adapters.downloader_aria2 import Aria2Downloader
from app.adapters.downloader_hfhub import HfHubDownloader
from app.adapters.downloader_routing import RoutingDownloader
from app.adapters.hub_index_hfhub import HfHubIndex
from app.adapters.notifier_composite import CompositeNotifier, EventFilterNotifier
from app.adapters.repository_sqlite import SqliteTaskRepository
from app.adapters.watch_config_store_sqlite import SqliteWatchConfigStore
from app.adapters.watch_store_sqlite import SqliteWatchStore
from app.config import Settings, get_settings
from app.logging_conf import get_task_logger, register_secrets, setup_logging
from app.ports.downloader import Downloader
from app.ports.hub_index import HubIndex
from app.ports.notifier import Notifier
from app.services.download_service import DownloadService
from app.services.hub_watcher import HubWatcher, WatchConfig


class Container:
    """Builds and holds the adapters/services the API and worker need."""

    def __init__(self, settings: Settings | None = None):
        """Load settings, set up logging, and open the shared stores."""
        self.settings = settings or get_settings()
        setup_logging(self.settings.log_dir)
        register_secrets(self.settings.secret_values())

        self.repository = SqliteTaskRepository(self.settings.db_path)
        # shared by the API (admins edit it) and the worker (reads it each round)
        self.watch_config_store = SqliteWatchConfigStore(
            self.settings.db_path,
            defaults=WatchConfig.from_yaml(
                self.settings.watch_config(), self.settings.tz
            ),
            tz=self.settings.tz,
        )

    def build_notifier(self) -> Notifier:
        """Assemble the notification channels behind the per-event filter.

        No channel ships with the project: lifecycle events are already written
        to the task log and the UI, and any real destination (chat webhook, SMTP,
        pager) is site-specific. Implement ``app.ports.notifier.Notifier`` and add
        it to ``channels`` to route them somewhere; CompositeNotifier isolates a
        failing channel so it cannot take a download down with it.
        """
        channels: list[Notifier] = []
        composite = CompositeNotifier(channels)
        return EventFilterNotifier(composite, self.settings.notification_switches())

    def build_downloader(self) -> Downloader:
        """Build the configured download engine (auto-routing by default)."""
        s = self.settings
        if s.downloader == "hfhub":
            return HfHubDownloader(
                endpoint=s.hf_endpoint,
                token=s.hf_token,
                proxies=s.proxies(),
                max_workers=s.hfhub_max_workers,
            )
        aria2 = Aria2Downloader(
            endpoint=s.hf_endpoint,
            token=s.hf_token,
            proxies=s.proxies(),
            concurrent_files=s.aria2_concurrent_files,
            sequential_write_only=s.sequential_write_only,
        )
        if s.downloader == "aria2":
            return aria2
        hfhub = HfHubDownloader(
            endpoint=s.hf_endpoint,
            token=s.hf_token,
            proxies=s.proxies(),
            max_workers=s.hfhub_max_workers,
        )
        return RoutingDownloader(
            aria2,
            hfhub,
            count_min=s.route_count_min,
            avg_max_bytes=s.route_avg_max_bytes,
            count_max=s.route_count_max,
        )

    def build_download_service(self) -> DownloadService:
        """Build the worker's DownloadService with per-task logging."""
        s = self.settings

        def logger_factory(task):
            """Return a task-scoped logger writing to the task's own log file."""
            return get_task_logger(s.log_dir, task.id)

        return DownloadService(
            downloader=self.build_downloader(),
            notifier=self.build_notifier(),
            repository=self.repository,
            stall_timeout=s.stall_timeout,
            max_attempts=s.max_attempts,
            backoff_base=s.backoff_base,
            backoff_max=s.backoff_max,
            progress_poll_interval=s.progress_poll_interval,
            disk_safety_factor=s.disk_safety_factor,
            task_logger_factory=logger_factory,
            storage_root=s.storage_root,
        )

    def build_hub_index(self) -> HubIndex:
        """Build the hub listing client used by the release watcher.

        Lists from hub_index_endpoint, not the download mirror, so a fresh
        release is visible immediately instead of whenever a mirror's CDN cache
        happens to expire.
        """
        s = self.settings
        return HfHubIndex(
            endpoint=s.hub_index_endpoint or s.hf_endpoint,
            token=s.hf_token,
            proxies=s.proxies(),
        )

    def build_hub_watcher(self) -> HubWatcher:
        """Build the release watcher.

        Always built, even when the watch section is currently disabled: the
        settings live in a store that admins edit at runtime, so the worker's
        thread has to be there to notice when watching is switched on.
        """
        s = self.settings
        return HubWatcher(
            config_store=self.watch_config_store,
            index=self.build_hub_index(),
            downloader=self.build_downloader(),
            store=SqliteWatchStore(s.db_path),
            repository=self.repository,
            notifier=self.build_notifier(),
            storage_root=s.storage_root,
            log_dir=s.log_dir,
            max_attempts=s.max_attempts,
        )


@lru_cache(maxsize=1)
def get_container() -> Container:
    return Container()
