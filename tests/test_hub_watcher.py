"""Release watcher tests: schedule, release detection, and the safety caps."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.domain.models import TaskEvent, TaskStatus
from app.ports.downloader import RepoAccess, RepoManifest
from app.ports.hub_index import HubIndex, RepoListing
from app.ports.watch_store import SeenRepo, WatchStore
from app.services.hub_watcher import HubWatcher, WatchConfig

_MOUNT = "/mnt/storage"
# 2026-08-01 12:00 Asia/Shanghai, the start time the watcher is configured with
_START = datetime(2026, 8, 1, 4, 0, tzinfo=timezone.utc)
_MIB = 1024 ** 2
_GIB = 1024 ** 3
_TIB = 1024 ** 4


class FakeIndex(HubIndex):
    """Serve canned listings per owner, optionally failing for some owners."""

    def __init__(self, listings, failing=()):
        """Store the per-owner listings and the owners that must raise."""
        self._listings = listings
        self._failing = set(failing)
        self.calls = []

    def list_recent_models(self, owner, limit=50):
        """Return the canned listing, or raise for a configured bad owner."""
        self.calls.append((owner, limit))
        if owner in self._failing:
            raise RuntimeError("hub unreachable")
        return list(self._listings.get(owner, []))


class FakeStore(WatchStore):
    """In-memory WatchStore recording exactly what the watcher marked."""

    def __init__(self, seen=()):
        """Seed the store with repo ids that count as already handled."""
        self.entries: dict[str, SeenRepo] = {}
        for repo_id in seen:
            self.entries[repo_id] = SeenRepo(
                repo_id=repo_id, owner="", action="queued"
            )

    def is_seen(self, repo_id):
        """Return True if the repo was already recorded."""
        return repo_id in self.entries

    def mark_seen(self, entry):
        """Record the handled repo."""
        self.entries[entry.repo_id] = entry


class FakeEngine:
    """Downloader stand-in: resolves a fixed size and answers access probes."""

    def __init__(self, total_bytes=10 * _GIB, file_count=5, access=None, fail=()):
        """Configure the resolved size, the access verdict and failing repos."""
        self._total = total_bytes
        self._count = file_count
        self._access = access
        self._fail = set(fail)
        self.resolved = []

    def resolve(self, repo_id, repo_type, revision, token=None):
        """Return a manifest of the configured size, or raise for bad repos."""
        self.resolved.append(repo_id)
        if repo_id in self._fail:
            raise RuntimeError("resolve failed")
        return RepoManifest(
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            commit_sha="abc123",
            total_bytes=self._total,
            file_count=self._count,
            files={},
        )

    def check_access(self, repo_id, repo_type, revision, token=None):
        """Return the configured access verdict (accessible unless overridden)."""
        if self._access is not None:
            return self._access
        return RepoAccess(
            repo_id=repo_id,
            repo_type=repo_type,
            accessible=True,
            gated=False,
            reason="",
            request_url=None,
        )


class FakeRepo:
    """Collect the tasks the watcher creates."""

    def __init__(self, active=None):
        """Start with no tasks, optionally pretending one dest is busy."""
        self.tasks = []
        self._active = active

    def add(self, task):
        """Record a created task."""
        self.tasks.append(task)

    def find_active_by_dest(self, dest_path):
        """Report the preconfigured unfinished task for this destination."""
        if self._active is not None and self._active.dest_path == dest_path:
            return self._active
        return None


class FakeNotifier:
    """Record notifications instead of sending them."""

    def __init__(self):
        """Start with an empty outbox."""
        self.sent = []

    def notify(self, event, task, detail=""):
        """Record the event, task and detail of one notification."""
        self.sent.append((event, task, detail))


class FakeConfigStore:
    """Hand out a config the test can swap mid-flight, like an admin edit."""

    def __init__(self, config):
        """Hold the config that is currently in force."""
        self.config = config

    def current(self):
        """Return the config in force right now."""
        return self.config

    def save(self, config, updated_by):
        """Replace the config, recording who changed it."""
        config.updated_by = updated_by
        self.config = config
        return config


def _cfg(**overrides):
    """Build an enabled one-owner WatchConfig, with the given fields replaced."""
    cfg = WatchConfig(
        enabled=True,
        owners=["moonshotai"],
        start_at=_START,
        interval_hours=2.0,
        notify_users=["carol"],
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg


def _listing(repo_id, modified):
    """Build a public listing for a repo created long before it was modified."""
    return RepoListing(
        repo_id=repo_id,
        created_at=_START - timedelta(days=30),
        last_modified=modified,
    )


def _watcher(cfg, index, engine=None, store=None, repo=None):
    """Assemble a HubWatcher over fakes; return it with store, repo, notifier."""
    engine = engine or FakeEngine()
    store = store or FakeStore()
    repo = repo or FakeRepo()
    notifier = FakeNotifier()
    watcher = HubWatcher(
        config_store=FakeConfigStore(cfg),
        index=index,
        downloader=engine,
        store=store,
        repository=repo,
        notifier=notifier,
        storage_root=_MOUNT,
        log_dir="/logs",
    )
    return watcher, store, repo, notifier


def test_next_run_at_anchors_slots_on_start_at():
    """Slots begin at start_at and repeat every interval_hours."""
    watcher, _, _, _ = _watcher(_cfg(), FakeIndex({}))
    step = timedelta(hours=2)
    assert watcher.next_run_at(_START - timedelta(hours=1)) == _START
    assert watcher.next_run_at(_START) == _START + step
    assert watcher.next_run_at(_START + timedelta(minutes=1)) == _START + step
    assert watcher.next_run_at(_START + timedelta(hours=5)) == _START + 3 * step


def test_next_run_at_is_none_when_watcher_cannot_run():
    """No schedule without the enable flag, an owner list and a start time."""
    for cfg in (_cfg(enabled=False), _cfg(owners=[]), _cfg(start_at=None)):
        watcher, _, _, _ = _watcher(cfg, FakeIndex({}))
        assert watcher.next_run_at(_START) is None


def test_disabled_watcher_does_not_touch_the_hub():
    """A disabled watch section must not even list the owners."""
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, _, repo, _ = _watcher(_cfg(enabled=False), index)
    result = watcher.run_once(_START + timedelta(hours=4))
    assert index.calls == []
    assert repo.tasks == []
    assert result.candidates == 0


def test_new_release_is_queued_with_dest_and_recipients():
    """A freshly modified repo becomes a QUEUED task and is marked handled."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({
        "moonshotai": [_listing("moonshotai/Kimi-K3", now - timedelta(hours=2))],
    })
    watcher, store, repo, notifier = _watcher(_cfg(), index)
    result = watcher.run_once(now)
    assert result.queued == ["moonshotai/Kimi-K3"]
    assert len(repo.tasks) == 1
    task = repo.tasks[0]
    assert task.status == TaskStatus.QUEUED.value
    assert task.repo_id == "moonshotai/Kimi-K3"
    assert task.repo_type == "model"
    assert task.dest_path == "/mnt/storage/hf_models/moonshotai/Kimi-K3"
    assert task.notify_usernames == ["carol"]
    assert task.created_by == "carol"
    assert task.total_bytes == 10 * _GIB
    entry = store.entries["moonshotai/Kimi-K3"]
    assert (entry.action, entry.task_id) == ("queued", task.id)
    assert notifier.sent[0][0] is TaskEvent.WATCH_FOUND


def test_back_catalogue_before_start_at_is_ignored():
    """Repos untouched since start_at are the back catalogue, not releases."""
    index = FakeIndex({
        "moonshotai": [_listing("moonshotai/Kimi-K2", _START - timedelta(days=3))],
    })
    watcher, store, repo, _ = _watcher(_cfg(), index)
    result = watcher.run_once(_START + timedelta(hours=4))
    assert result.candidates == 0
    assert repo.tasks == []
    assert store.entries == {}


def test_already_handled_repo_is_never_acted_on_twice():
    """The store makes a round idempotent across restarts."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, _, repo, notifier = _watcher(
        _cfg(), index, store=FakeStore(seen=["moonshotai/Kimi-K3"])
    )
    result = watcher.run_once(now)
    assert result.candidates == 0
    assert repo.tasks == []
    assert notifier.sent == []


def test_exclude_pattern_filters_quantisation_spinoffs():
    """Excluded name globs never become candidates."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [
        _listing("moonshotai/Kimi-K3-GGUF", _START),
        _listing("moonshotai/Kimi-K3", _START),
    ]})
    watcher, _, repo, _ = _watcher(_cfg(exclude_patterns=["*-GGUF"]), index)
    result = watcher.run_once(now)
    assert result.queued == ["moonshotai/Kimi-K3"]
    assert [t.repo_id for t in repo.tasks] == ["moonshotai/Kimi-K3"]


def test_include_pattern_restricts_to_matching_names():
    """A non-empty include list is a whitelist for repo names."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [
        _listing("moonshotai/Kimi-K3", _START),
        _listing("moonshotai/Kosmos-1", _START),
    ]})
    watcher, _, _, _ = _watcher(_cfg(include_patterns=["kimi-*"]), index)
    assert watcher.run_once(now).queued == ["moonshotai/Kimi-K3"]


def test_repo_without_weights_yet_is_deferred_and_left_unmarked():
    """A README-only placeholder is retried later, not queued or recorded."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, store, repo, _ = _watcher(
        _cfg(), index, engine=FakeEngine(total_bytes=5 * _MIB)
    )
    result = watcher.run_once(now)
    assert result.deferred == ["moonshotai/Kimi-K3"]
    assert repo.tasks == []
    assert store.entries == {}


def test_upload_still_in_flight_is_deferred_before_resolving():
    """A repo touched seconds ago is left alone: its manifest would be partial."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({
        "moonshotai": [_listing("moonshotai/Kimi-K3", now - timedelta(minutes=5))],
    })
    engine = FakeEngine()
    watcher, store, repo, _ = _watcher(_cfg(quiet_minutes=30), index, engine=engine)
    result = watcher.run_once(now)
    assert result.deferred == ["moonshotai/Kimi-K3"]
    assert engine.resolved == []
    assert store.entries == {}


def test_oversized_release_is_downloaded_with_a_size_warning():
    """Above warn_bytes the download still runs; the mail just flags the size."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, store, repo, notifier = _watcher(
        _cfg(warn_bytes=2 * _TIB), index, engine=FakeEngine(total_bytes=3 * _TIB)
    )
    result = watcher.run_once(now)
    assert result.queued == ["moonshotai/Kimi-K3"]
    assert len(repo.tasks) == 1
    assert store.entries["moonshotai/Kimi-K3"].action == "queued"
    event, task, detail = notifier.sent[0]
    assert event is TaskEvent.WATCH_FOUND
    assert task.status == TaskStatus.QUEUED.value
    assert "queued for download" in detail
    assert "larger than the warn threshold" in detail


def test_release_below_the_warn_threshold_is_announced_plainly():
    """A normal-sized release carries no size warning."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, _, _, notifier = _watcher(
        _cfg(warn_bytes=2 * _TIB), index, engine=FakeEngine(total_bytes=10 * _GIB)
    )
    watcher.run_once(now)
    assert "larger than the warn threshold" not in notifier.sent[0][2]


def test_notify_only_mode_never_queues():
    """auto_download=false turns the watcher into a pure announcement channel."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, store, repo, _ = _watcher(_cfg(auto_download=False), index)
    result = watcher.run_once(now)
    assert result.reported == ["moonshotai/Kimi-K3"]
    assert repo.tasks == []
    assert store.entries["moonshotai/Kimi-K3"].action == "reported"


def test_gated_release_is_reported_with_the_probe_reason():
    """A repo whose bytes are not servable is announced, not queued to stall."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    denied = RepoAccess(
        repo_id="moonshotai/Kimi-K3",
        repo_type="model",
        accessible=False,
        gated=True,
        reason="the repository requires access approval",
        request_url="https://huggingface.co/moonshotai/Kimi-K3",
    )
    watcher, store, repo, notifier = _watcher(
        _cfg(), index, engine=FakeEngine(access=denied)
    )
    result = watcher.run_once(now)
    assert result.reported == ["moonshotai/Kimi-K3"]
    assert repo.tasks == []
    assert "requires access approval" in store.entries["moonshotai/Kimi-K3"].detail
    assert "requires access approval" in notifier.sent[0][2]


def test_per_round_cap_defers_the_rest_in_publication_order():
    """Only max_new_per_round repos are queued; the oldest release goes first."""
    now = _START + timedelta(hours=8)
    index = FakeIndex({"moonshotai": [
        _listing("moonshotai/d", _START + timedelta(hours=4)),
        _listing("moonshotai/a", _START + timedelta(hours=1)),
        _listing("moonshotai/c", _START + timedelta(hours=3)),
        _listing("moonshotai/b", _START + timedelta(hours=2)),
    ]})
    watcher, store, repo, _ = _watcher(_cfg(max_new_per_round=3), index)
    result = watcher.run_once(now)
    assert result.queued == ["moonshotai/a", "moonshotai/b", "moonshotai/c"]
    assert result.deferred == ["moonshotai/d"]
    # deliberately unmarked, so the next round picks it up
    assert "moonshotai/d" not in store.entries
    assert len(repo.tasks) == 3


def test_one_unreachable_owner_does_not_abort_the_round():
    """Listing errors are per-owner: the other owners are still scanned."""
    now = _START + timedelta(hours=4)
    index = FakeIndex(
        {"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]},
        failing=["broken"],
    )
    cfg = _cfg(owners=["broken", "moonshotai"])
    watcher, _, repo, _ = _watcher(cfg, index)
    result = watcher.run_once(now)
    assert result.queued == ["moonshotai/Kimi-K3"]
    assert len(result.errors) == 1
    assert "broken" in result.errors[0]
    assert len(repo.tasks) == 1


def test_resolve_failure_leaves_the_repo_for_a_later_round():
    """A resolve error is recorded and the repo stays unmarked."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    watcher, store, repo, _ = _watcher(
        _cfg(), index, engine=FakeEngine(fail=["moonshotai/Kimi-K3"])
    )
    result = watcher.run_once(now)
    assert result.queued == []
    assert len(result.errors) == 1
    assert repo.tasks == []
    assert store.entries == {}


def test_from_yaml_parses_local_start_time_and_users():
    """start_at is read in the configured timezone; logins are normalized."""
    cfg = WatchConfig.from_yaml({
        "enabled": True,
        "owners": ["moonshotai", "  ", "deepseek-ai"],
        "start_at": "2026-08-01 12:00",
        "interval_hours": 3,
        "notify_users": ["carol"],
        "exclude_patterns": ["*-GGUF"],
    }, "Asia/Shanghai")
    assert cfg.enabled is True
    assert cfg.owners == ["moonshotai", "deepseek-ai"]
    assert cfg.start_at == _START
    assert cfg.interval_hours == 3.0
    assert cfg.notify_users == ["carol"]
    assert cfg.exclude_patterns == ["*-GGUF"]


def test_from_yaml_of_an_absent_section_is_disabled():
    """A missing watch section yields a config that can never run."""
    cfg = WatchConfig.from_yaml(None, "Asia/Shanghai")
    assert cfg.enabled is False
    assert cfg.owners == []
    assert cfg.start_at is None


def test_config_round_trips_through_to_dict():
    """to_dict/from_yaml is lossless, so a stored override reloads unchanged."""
    original = _cfg(
        owners=["moonshotai", "Qwen"],
        interval_hours=1.5,
        warn_bytes=3 * _TIB,
        exclude_patterns=["*-GGUF"],
    )
    restored = WatchConfig.from_yaml(original.to_dict(), "Asia/Shanghai")
    assert restored.owners == ["moonshotai", "Qwen"]
    assert restored.start_at == original.start_at
    assert restored.interval_hours == 1.5
    assert restored.warn_bytes == 3 * _TIB
    assert restored.exclude_patterns == ["*-GGUF"]
    assert restored.notify_users == original.notify_users


def test_settings_edited_at_runtime_take_effect_without_a_restart():
    """The watcher re-reads its store, so a UI edit changes the next round."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({
        "moonshotai": [_listing("moonshotai/Kimi-K3", _START)],
        "Qwen": [_listing("Qwen/Qwen4", _START)],
    })
    watcher, _, repo, _ = _watcher(_cfg(enabled=False), index)
    assert watcher.next_run_at(now) is None
    assert watcher.run_once(now).candidates == 0

    watcher._config_store.config = _cfg(owners=["moonshotai", "Qwen"])
    assert watcher.next_run_at(_START) == _START + timedelta(hours=2)
    result = watcher.run_once(now)
    assert sorted(result.queued) == ["Qwen/Qwen4", "moonshotai/Kimi-K3"]
    assert len(repo.tasks) == 2


def test_a_repo_someone_already_queued_is_not_queued_again():
    """A manual task on the same destination wins; the watcher only reports."""
    now = _START + timedelta(hours=4)
    index = FakeIndex({"moonshotai": [_listing("moonshotai/Kimi-K3", _START)]})
    existing = SimpleNamespace(
        id="manual1",
        status="DOWNLOADING",
        dest_path=f"{_MOUNT}/hf_models/moonshotai/Kimi-K3",
    )
    watcher, store, repo, notifier = _watcher(
        _cfg(), index, repo=FakeRepo(active=existing)
    )
    result = watcher.run_once(now)
    assert result.queued == []
    assert result.reported == ["moonshotai/Kimi-K3"]
    assert repo.tasks == []
    assert "already in flight" in notifier.sent[0][2]
    # still marked handled, so it is not re-reported every two hours
    assert store.entries["moonshotai/Kimi-K3"].action == "reported"
