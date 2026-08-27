"""Release watcher: poll whitelisted hub owners and queue their new models.

Vendors publish without any push notification, so polling is the only option.
Every round lists each whitelisted owner's most recently modified models, keeps
the ones touched after the configured start time that were never handled before,
and queues a download task for them.

lastModified is the release signal rather than createdAt: vendors often create
the repository weeks ahead and only push the weights on launch day, so a
creation-time filter would miss exactly the releases we care about. The start
time therefore doubles as the baseline -- the entire back catalogue is excluded
for free because it has not been touched since.

Every effect is bounded so an unattended round can never run away: a repo is
acted on at most once (persisted in the watch store), at most max_new_per_round
tasks are created per round, and repos that are still too small (weights not
pushed yet) or were modified seconds ago (upload in flight) are left for a later
round. Unusually large repos are still downloaded, with the notification calling
the size out so someone can intervene.

The settings themselves come from a store rather than a frozen snapshot, because
admins edit them from the web UI while the worker is running. Each round reads
one snapshot and uses it throughout, so a mid-round edit can never produce a
half-old, half-new decision.
"""
from __future__ import annotations

import fnmatch
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.domain.models import Task, TaskEvent, TaskStatus
from app.logging_conf import task_log_path
from app.ports.hub_index import HubIndex, RepoListing
from app.ports.watch_store import SeenRepo, WatchStore
from app.services.paths import repository_dest

_log = logging.getLogger("hf2dir.watcher")

_MIB = 1024 ** 2
_GIB = 1024 ** 3
_TIB = 1024 ** 4

# Accepted start_at spellings in config.yaml (local time, per settings.tz).
_TIME_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d")


@dataclass
class WatchConfig:
    """Watcher settings: yaml defaults, overridable from the web UI."""

    enabled: bool = False
    owners: list[str] = field(default_factory=list)
    start_at: datetime | None = None
    interval_hours: float = 2.0
    auto_download: bool = True
    max_new_per_round: int = 3
    scan_limit: int = 50
    min_bytes: int = 100 * _MIB
    # Above this the download still runs; the notification just flags the size.
    warn_bytes: int = 2 * _TIB
    quiet_minutes: float = 30.0
    include_patterns: list[str] = field(default_factory=list)
    exclude_patterns: list[str] = field(default_factory=list)
    notify_users: list[str] = field(default_factory=list)
    # Provenance, filled in by the config store, never by from_yaml.
    updated_by: str = ""
    updated_at: datetime | None = None

    @classmethod
    def from_yaml(cls, raw: dict | None, tz: str = "UTC") -> "WatchConfig":
        """Build a config from a raw mapping (yaml file or stored override)."""
        raw = raw or {}
        cfg = cls()
        cfg.enabled = bool(raw.get("enabled", False))
        cfg.owners = [str(o).strip() for o in (raw.get("owners") or []) if str(o).strip()]
        cfg.start_at = _parse_start_at(raw.get("start_at"), tz)
        cfg.interval_hours = float(raw.get("interval_hours", cfg.interval_hours))
        cfg.auto_download = bool(raw.get("auto_download", cfg.auto_download))
        cfg.max_new_per_round = int(raw.get("max_new_per_round", cfg.max_new_per_round))
        cfg.scan_limit = int(raw.get("scan_limit", cfg.scan_limit))
        cfg.min_bytes = int(raw.get("min_bytes", cfg.min_bytes))
        cfg.warn_bytes = int(raw.get("warn_bytes", cfg.warn_bytes))
        cfg.quiet_minutes = float(raw.get("quiet_minutes", cfg.quiet_minutes))
        cfg.include_patterns = [str(p) for p in (raw.get("include_patterns") or [])]
        cfg.exclude_patterns = [str(p) for p in (raw.get("exclude_patterns") or [])]
        cfg.notify_users = [
            str(u).strip().lower() for u in (raw.get("notify_users") or []) if str(u).strip()
        ]
        return cfg

    def to_dict(self) -> dict:
        """Serialize back to the from_yaml shape, for storing an override."""
        return {
            "enabled": self.enabled,
            "owners": list(self.owners),
            "start_at": self.start_at.isoformat() if self.start_at else None,
            "interval_hours": self.interval_hours,
            "auto_download": self.auto_download,
            "max_new_per_round": self.max_new_per_round,
            "scan_limit": self.scan_limit,
            "min_bytes": self.min_bytes,
            "warn_bytes": self.warn_bytes,
            "quiet_minutes": self.quiet_minutes,
            "include_patterns": list(self.include_patterns),
            "exclude_patterns": list(self.exclude_patterns),
            "notify_users": list(self.notify_users),
        }


@dataclass
class WatchRound:
    """Outcome of one polling round, for logging and tests."""

    scanned: int = 0
    candidates: int = 0
    queued: list[str] = field(default_factory=list)
    reported: list[str] = field(default_factory=list)
    deferred: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _parse_start_at(value, tz: str) -> datetime | None:
    """Parse a config start time in the given timezone into an aware UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = _parse_time_text(str(value).strip())
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo(tz))
    return parsed.astimezone(timezone.utc)


def _parse_time_text(text: str) -> datetime:
    """Parse an ISO timestamp or one of the plain config spellings."""
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        pass
    normalized = text.replace("T", " ")
    for fmt in _TIME_FORMATS:
        try:
            return datetime.strptime(normalized, fmt)
        except ValueError:
            continue
    raise ValueError(f"could not parse the start time: {text!r}")


def _fmt_size(num_bytes: int) -> str:
    """Render a byte count as GiB for human-facing log lines and mails."""
    return f"{num_bytes / _GIB:.2f} GiB"


def next_run_at(cfg: WatchConfig, after: datetime) -> datetime | None:
    """Return the first scan instant strictly after ``after``, or None.

    Slots are anchored at start_at and spaced interval_hours apart, so the
    schedule is stable across restarts. Slots missed while the process was down
    are skipped rather than replayed: the store dedupes anyway, and a catch-up
    burst would only delay the current round. Shared with the API so the UI
    shows exactly the instant the worker will act on.
    """
    if not cfg.enabled or not cfg.owners or cfg.start_at is None:
        return None
    step = timedelta(hours=cfg.interval_hours)
    if step <= timedelta(0):
        return None
    if after < cfg.start_at:
        return cfg.start_at
    slots = int((after - cfg.start_at) / step) + 1
    return cfg.start_at + slots * step


class HubWatcher:
    """Scan whitelisted owners on a fixed schedule and act on new releases."""

    def __init__(
        self,
        config_store,
        index: HubIndex,
        downloader,
        store: WatchStore,
        repository,
        notifier,
        storage_root: str,
        log_dir: str,
        max_attempts: int = 8,
    ):
        """Wire the watcher to the config store, hub index and task store."""
        self._config_store = config_store
        self._index = index
        self._downloader = downloader
        self._store = store
        self._repository = repository
        self._notifier = notifier
        self._storage_root = storage_root
        self._log_dir = log_dir
        self._max_attempts = max_attempts

    def config(self) -> WatchConfig:
        """Return the settings in force right now (admins edit them live)."""
        return self._config_store.current()

    # ------------------------------------------------------------- schedule
    def next_run_at(self, after: datetime) -> datetime | None:
        """Return the next scan instant under the settings in force now."""
        return next_run_at(self.config(), after)

    # ----------------------------------------------------------- scan round
    def run_once(self, now: datetime | None = None) -> WatchRound:
        """Scan every owner once and act on whatever qualifies as new."""
        now = now or datetime.now(timezone.utc)
        result = WatchRound()
        # one snapshot for the whole round: a concurrent edit must not split a
        # single round's decisions between old and new settings
        cfg = self.config()
        if not cfg.enabled or cfg.start_at is None:
            return result

        candidates: list[tuple[str, RepoListing]] = []
        for owner in cfg.owners:
            try:
                listings = self._index.list_recent_models(owner, limit=cfg.scan_limit)
            except Exception as exc:
                _log.warning("watch: listing owner=%s failed: %s", owner, exc)
                result.errors.append(f"{owner}: {exc}")
                continue
            result.scanned += len(listings)
            candidates.extend(
                (owner, item) for item in listings if self._is_candidate(cfg, item)
            )

        # oldest release first, so a backlog is drained in publication order
        candidates.sort(key=lambda pair: pair[1].last_modified or _EPOCH)
        result.candidates = len(candidates)
        for owner, item in candidates:
            if len(result.queued) >= cfg.max_new_per_round:
                # left unmarked on purpose: picked up again next round
                _log.info(
                    "watch: per-round cap %s reached, deferring %s",
                    cfg.max_new_per_round, item.repo_id,
                )
                result.deferred.append(item.repo_id)
                continue
            self._handle(cfg, owner, item, now, result)
        return result

    def _is_candidate(self, cfg: WatchConfig, item: RepoListing) -> bool:
        """Decide whether a listed repo is an unhandled release worth resolving."""
        if item.private:
            return False
        if item.last_modified is None or item.last_modified < cfg.start_at:
            return False
        name = item.repo_id.split("/")[-1]
        if cfg.include_patterns and not _matches_any(name, cfg.include_patterns):
            return False
        if _matches_any(name, cfg.exclude_patterns):
            return False
        return not self._store.is_seen(item.repo_id)

    def _handle(
        self,
        cfg: WatchConfig,
        owner: str,
        item: RepoListing,
        now: datetime,
        result: WatchRound,
    ) -> None:
        """Resolve one candidate and queue, report, or defer it."""
        repo_id = item.repo_id
        if item.last_modified is not None:
            age = (now - item.last_modified).total_seconds()
            if age < cfg.quiet_minutes * 60:
                # an upload still in flight would resolve to a partial manifest
                _log.info(
                    "watch: %s modified %.0fs ago, waiting for the upload to settle",
                    repo_id, age,
                )
                result.deferred.append(repo_id)
                return

        try:
            manifest = self._downloader.resolve(repo_id, "model", "main")
        except Exception as exc:
            _log.warning("watch: resolve failed repo=%s: %s", repo_id, exc)
            result.errors.append(f"{repo_id}: {exc}")
            return

        if manifest.total_bytes < cfg.min_bytes:
            # placeholder repo (README/config only): weights not pushed yet
            _log.info(
                "watch: %s holds only %s so far, waiting for the weights",
                repo_id, _fmt_size(manifest.total_bytes),
            )
            result.deferred.append(repo_id)
            return

        size_text = f"{_fmt_size(manifest.total_bytes)} / {manifest.file_count} files"
        if not cfg.auto_download:
            self._report(
                cfg, owner, item, manifest,
                f"notify-only mode, not downloaded ({size_text})", result,
            )
            return
        busy = self._active_task_for(repo_id)
        if busy is not None:
            # somebody already queued it by hand; two writers on one directory
            # only duplicate requests and confuse each other's progress
            self._report(
                cfg, owner, item, manifest,
                f"a task is already in flight ({busy}), not queued again ({size_text})", result,
            )
            return
        ok, reason = self._probe_access(repo_id)
        if not ok:
            self._report(cfg, owner, item, manifest, f"{reason}（{size_text}）", result)
            return

        self._queue(cfg, owner, item, manifest, size_text, result)

    def _active_task_for(self, repo_id: str) -> str | None:
        """Return the status of an unfinished task on this repo's directory."""
        dest = repository_dest(self._storage_root, "model", repo_id)
        existing = self._repository.find_active_by_dest(dest)
        return existing.status if existing is not None else None

    def _probe_access(self, repo_id: str) -> tuple[bool, str]:
        """Check the repo is actually downloadable before queueing a task."""
        probe = getattr(self._downloader, "check_access", None)
        if probe is None:
            return True, ""
        try:
            access = probe(repo_id, "model", "main")
        except Exception as exc:  # pragma: no cover - defensive
            _log.warning("watch: access probe failed repo=%s: %s", repo_id, exc)
            return True, ""
        if access.accessible:
            return True, ""
        return False, access.reason

    def _queue(
        self,
        cfg: WatchConfig,
        owner: str,
        item: RepoListing,
        manifest,
        size_text: str,
        result: WatchRound,
    ) -> None:
        """Create a QUEUED download task for a new release and announce it."""
        repo_id = item.repo_id
        task = Task(
            hf_url=f"https://huggingface.co/{repo_id}",
            dest_path=repository_dest(self._storage_root, "model", repo_id),
            repo_id=repo_id,
            repo_type="model",
            revision="main",
            notify_usernames=list(cfg.notify_users),
            created_by=(cfg.notify_users[0] if cfg.notify_users else ""),
            max_attempts=self._max_attempts,
            status=TaskStatus.QUEUED.value,
        )
        task.log_path = task_log_path(self._log_dir, task.id)
        task.total_bytes = manifest.total_bytes
        task.file_count = manifest.file_count
        self._repository.add(task)
        self._store.mark_seen(SeenRepo(
            repo_id=repo_id,
            owner=owner,
            action="queued",
            task_id=task.id,
            detail=size_text,
            hub_created_at=item.created_at,
            hub_last_modified=item.last_modified,
        ))
        _log.info(
            "watch: queued new release repo=%s task=%s size=%s",
            repo_id, task.id, size_text,
        )
        result.queued.append(repo_id)
        detail = f"new release by {owner} detected and queued for download ({size_text})"
        if cfg.warn_bytes and manifest.total_bytes > cfg.warn_bytes:
            # downloaded all the same, but big enough that someone should look
            detail += (
                f"; larger than the warn threshold {_fmt_size(cfg.warn_bytes)}, "
                f"keep an eye on free space"
            )
            _log.warning(
                "watch: %s exceeds the warn threshold (%s > %s) and is still queued",
                repo_id, _fmt_size(manifest.total_bytes), _fmt_size(cfg.warn_bytes),
            )
        self._notify(task, detail)

    def _report(
        self,
        cfg: WatchConfig,
        owner: str,
        item: RepoListing,
        manifest,
        reason: str,
        result: WatchRound,
    ) -> None:
        """Announce a new release that was found but deliberately not queued."""
        repo_id = item.repo_id
        self._store.mark_seen(SeenRepo(
            repo_id=repo_id,
            owner=owner,
            action="reported",
            detail=reason,
            hub_created_at=item.created_at,
            hub_last_modified=item.last_modified,
        ))
        _log.info("watch: reported new release repo=%s reason=%s", repo_id, reason)
        result.reported.append(repo_id)
        # a display-only Task: never persisted, only rendered by the notifiers
        placeholder = Task(
            hf_url=f"https://huggingface.co/{repo_id}",
            dest_path=repository_dest(self._storage_root, "model", repo_id),
            repo_id=repo_id,
            repo_type="model",
            revision="main",
            status="DETECTED",
            total_bytes=manifest.total_bytes,
            file_count=manifest.file_count,
            notify_usernames=list(cfg.notify_users),
        )
        self._notify(placeholder, f"new release by {owner} detected but not downloaded: {reason}")

    def _notify(self, task: Task, detail: str) -> None:
        """Send the watch notification, never letting a channel break the round."""
        try:
            self._notifier.notify(TaskEvent.WATCH_FOUND, task, detail)
        except Exception:  # pragma: no cover - composite already isolates
            _log.exception("watch: notification failed repo=%s", task.repo_id)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _matches_any(name: str, patterns: list[str]) -> bool:
    """Return True if the repo name matches any glob pattern, case-insensitively."""
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, p.lower()) for p in patterns)
