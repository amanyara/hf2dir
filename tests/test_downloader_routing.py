"""Tests for RoutingDownloader engine selection and delegation."""
from app.adapters.downloader_routing import RoutingDownloader
from app.ports.downloader import RepoManifest


class _FakeEngine:
    """Downloader stub recording resolve/download/verify calls."""

    def __init__(self, name, manifest=None):
        """Store the engine name and an optional manifest to return."""
        self.name = name
        self._manifest = manifest
        self.download_calls = []

    def resolve(self, repo_id, repo_type, revision, token=None):
        """Return the preset manifest for this fake engine."""
        return self._manifest

    def download(self, repo_id, repo_type, revision, dest_path, cancel_check=None, token=None):
        """Record that this engine was asked to download."""
        self.download_calls.append((repo_id, dest_path))

    def verify(self, manifest, dest_path):
        """Report a trivial successful verification."""
        return True, "%s ok" % self.name


def _manifest(file_count, total_bytes, repo_id="org/repo", revision="main"):
    """Build a RepoManifest with the given file profile for routing tests."""
    return RepoManifest(
        repo_id=repo_id,
        repo_type="dataset",
        revision=revision,
        commit_sha="sha123",
        total_bytes=total_bytes,
        file_count=file_count,
        files={},
    )


def _router(manifest, count_min=200, avg_max_bytes=512 * 1024, count_max=20000):
    """Wire a RoutingDownloader over two fakes that both resolve to manifest."""
    aria2 = _FakeEngine("aria2", manifest)
    hfhub = _FakeEngine("hfhub", manifest)
    router = RoutingDownloader(
        aria2, hfhub,
        count_min=count_min,
        avg_max_bytes=avg_max_bytes,
        count_max=count_max,
    )
    return router, aria2, hfhub


def test_many_tiny_files_route_to_hfhub():
    """Thousands of ~12KB files (like Fable) should pick hfhub."""
    manifest = _manifest(file_count=4798, total_bytes=4798 * 12 * 1024)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert hfhub.download_calls == [("org/repo", "/dest")]
    assert aria2.download_calls == []


def test_few_files_route_to_aria2():
    """A repo under the count floor stays on the aria2 default."""
    manifest = _manifest(file_count=10, total_bytes=10 * 100 * 1024)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert aria2.download_calls == [("org/repo", "/dest")]
    assert hfhub.download_calls == []


def test_large_files_route_to_aria2():
    """Many files but large average size stays on aria2 (not tiny)."""
    manifest = _manifest(file_count=500, total_bytes=500 * 50 * 1024 * 1024)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert aria2.download_calls == [("org/repo", "/dest")]
    assert hfhub.download_calls == []


def test_boundary_exactly_at_thresholds_routes_to_hfhub():
    """count == count_min and avg == avg_max (inclusive) picks hfhub."""
    manifest = _manifest(file_count=200, total_bytes=200 * 512 * 1024)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert hfhub.download_calls == [("org/repo", "/dest")]


def test_download_resolves_when_no_cached_manifest():
    """Without a cached manifest, download resolves via hfhub first."""
    manifest = _manifest(file_count=4798, total_bytes=4798 * 12 * 1024)
    router, aria2, hfhub = _router(manifest)
    router.download("org/repo", "dataset", "main", "/dest")
    assert hfhub.download_calls == [("org/repo", "/dest")]


def test_resolve_delegates_to_hfhub_and_caches():
    """resolve returns hfhub's manifest and caches it for routing."""
    manifest = _manifest(file_count=1, total_bytes=1024)
    router, aria2, hfhub = _router(manifest)
    out = router.resolve("org/repo", "dataset", "main")
    assert out is manifest
    assert router._last_manifest is manifest


def test_verify_delegates_to_hfhub():
    """verify is engine-agnostic and delegates to hfhub."""
    manifest = _manifest(file_count=1, total_bytes=1024)
    router, aria2, hfhub = _router(manifest)
    ok, detail = router.verify(manifest, "/dest")
    assert ok is True
    assert detail == "hfhub ok"


def test_a_hundred_thousand_mid_sized_files_route_to_hfhub():
    """Past the count ceiling aria2 is skipped even though the files are big.

    robocasa_mg_gr00t_1000 (96k files averaging 1.3MB) sat at 0% for eight
    attempts on aria2: the per-file connection churn never reached any bytes.
    """
    manifest = _manifest(file_count=96004, total_bytes=124752913040)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert hfhub.download_calls == [("org/repo", "/dest")]
    assert aria2.download_calls == []


def test_just_under_the_count_ceiling_still_uses_aria2():
    """Large files below the ceiling keep the faster engine."""
    manifest = _manifest(file_count=19999, total_bytes=19999 * 2 * 1024 * 1024)
    router, aria2, hfhub = _router(manifest)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert aria2.download_calls == [("org/repo", "/dest")]
    assert hfhub.download_calls == []


def test_a_zero_ceiling_disables_the_count_rule():
    """count_max=0 restores the previous behaviour for anyone who wants it."""
    manifest = _manifest(file_count=96004, total_bytes=124752913040)
    router, aria2, hfhub = _router(manifest, count_max=0)
    router._last_manifest = manifest
    router.download("org/repo", "dataset", "main", "/dest")
    assert aria2.download_calls == [("org/repo", "/dest")]
    assert hfhub.download_calls == []
