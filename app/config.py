"""Application settings: layered from environment (.env) + config.yaml.

Secrets (HF token, proxy credentials) come from the environment only. Non-secret
operational config (the release watcher defaults) comes from config.yaml so it
can be edited, and checked in, without touching secrets.
"""
from __future__ import annotations

import functools
from pathlib import Path
from typing import Any

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Hugging Face
    hf_endpoint: str = "https://huggingface.co"
    hf_token: str = ""
    # Endpoint the release watcher lists repositories from. Kept separate from
    # hf_endpoint on purpose: mirrors usually serve /api/models from a CDN cache,
    # and a cached listing (six-hour-old responses have been observed) hides
    # exactly the fresh release the watcher exists to catch. Point hf_endpoint at
    # a fast mirror if you like, but leave this one upstream.
    hub_index_endpoint: str = "https://huggingface.co"

    # Proxy for outbound downloads (empty = direct).
    http_proxy: str = ""
    https_proxy: str = ""

    # Destination root. Every task's dest_path must resolve inside this
    # directory; a local disk, an NFS/SMB share or a FUSE mount all work.
    storage_root: str = "/storage"

    # State / logs
    db_path: str = "/data/hf2dir.db"
    log_dir: str = "/logs"

    # Worker behaviour
    max_concurrency: int = 2
    stall_timeout: int = 600
    max_attempts: int = 8
    backoff_base: int = 5
    backoff_max: int = 300
    progress_poll_interval: int = 5
    disk_safety_factor: float = 1.05

    # Download engine: "auto" (route per repo), "aria2", or "hfhub".
    # "auto" keeps aria2 as the fast default and only routes the many-tiny-files
    # case to hfhub, which reuses one HTTP session (aria2's per-file connection
    # setup collapses through a proxy on thousands of tiny files).
    downloader: str = "auto"
    aria2_concurrent_files: int = 16

    # Set this when the destination rejects non-sequential writes. Some network
    # filesystems (several FUSE clients, a few NFS setups) fail with errno 95
    # "Operation not supported" as soon as aria2 seeks past EOF, which is what
    # multi-connection downloads do. Turning it on pins aria2 to one sequential
    # connection per file -- slower per file, still parallel across files -- and
    # enables recovery from that error. Leave it off on a local disk.
    sequential_write_only: bool = False

    # "auto" routing thresholds: send a repo to hfhub only when it has at least
    # route_count_min files AND an average file size <= route_avg_max_bytes
    # (i.e. the many-tiny-files case aria2 stalls on). Everything else -> aria2.
    route_count_min: int = 200
    route_avg_max_bytes: int = 512 * 1024
    # ...except that past this many files aria2 cannot cope whatever the sizes
    # are: its per-file connection churn through a proxy never gets to writing
    # bytes (96k files averaging 1.3MB burned 8 attempts at 0%). 0 disables.
    route_count_max: int = 20000

    # Parallel file transfers inside one hfhub download. The bottleneck on a
    # 100k-file repo is per-file round trips, not bandwidth, so this is what
    # decides the throughput there; raising it also raises the 429 rate, which a
    # configured HF_TOKEN mitigates.
    hfhub_max_workers: int = 8

    # Resident watchdog: periodically requeue tasks that are marked active in
    # the DB but have made no progress for a long time (thread died/hung without
    # the process crashing). Runs while the worker stays up, no restart needed.
    watchdog_interval: int = 60
    stuck_requeue_after: int = 1200

    # Config file
    config_yaml: str = "/config/config.yaml"

    # Timezone used for the watcher schedule and for timestamps in the UI.
    tz: str = "UTC"

    # Auth: by default the app expects to run behind an SSO/JWT gateway that
    # injects a HS256 bearer token as "Authorization: Bearer <jwt>", whose
    # payload carries {"username": ...}. When auth_enabled is False (local runs,
    # no gateway) the X-Auth-Username header is trusted, falling back to
    # auth_dev_user; that dev bypass is IGNORED when auth_enabled is True so the
    # identity cannot be spoofed on an exposed port.
    auth_enabled: bool = True
    jwt_secret_key: str = "change-me"
    auth_dev_user: str = "devuser"

    # Admins may cancel/retry ANY task and edit the watcher config; everyone
    # else may only act on their own tasks. Comma-separated usernames.
    admin_users: str = ""

    # Loaded lazily from config_yaml
    _yaml_cache: dict[str, Any] | None = None

    def proxies(self) -> dict[str, str] | None:
        p = {}
        if self.http_proxy:
            p["http"] = self.http_proxy
        if self.https_proxy:
            p["https"] = self.https_proxy
        return p or None

    def admin_ids(self) -> set[str]:
        """Admin usernames, lowercased, as stored in ``task.created_by``."""
        return {
            login.strip().lower()
            for login in self.admin_users.split(",")
            if login.strip()
        }

    def yaml_config(self) -> dict[str, Any]:
        """Load and cache config.yaml."""
        if self._yaml_cache is None:
            path = Path(self.config_yaml)
            if path.exists():
                with path.open("r", encoding="utf-8") as fh:
                    self._yaml_cache = yaml.safe_load(fh) or {}
            else:
                self._yaml_cache = {}
        return self._yaml_cache

    def notification_switches(self) -> dict[str, bool]:
        """Per-event notification switches from the ``notifications`` section.

        No notification channel ships with the project (see ports/notifier.py);
        these switches are what an added channel gets filtered by.
        """
        return self.yaml_config().get("notifications", {}) or {}

    def watch_config(self) -> dict[str, Any]:
        """Raw ``watch`` section of config.yaml (release watcher defaults)."""
        return self.yaml_config().get("watch", {}) or {}

    def secret_values(self) -> list[str]:
        """Concrete secret strings that must be masked in logs."""
        return [v for v in (self.hf_token, self.http_proxy, self.https_proxy) if v]


@functools.lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
