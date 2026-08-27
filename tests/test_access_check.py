"""Tests for the pre-download access probe (gated-repo detection)."""
from app.adapters.downloader_hfhub import HfHubDownloader
from app.adapters.downloader_routing import RoutingDownloader
from app.ports.downloader import RepoManifest


class _Resp:
    """Minimal stand-in for the streaming requests.Response the probe reads."""

    def __init__(self, status_code, headers=None):
        """Record the fake status code and headers the probe inspects."""
        self.status_code = status_code
        self.headers = headers or {}

    def close(self):
        """No-op close matching the streaming-response contract."""


def _manifest():
    """Return a one-file manifest so the probe has a file URL to test."""
    return RepoManifest(
        repo_id="org/name",
        repo_type="model",
        revision="main",
        commit_sha="deadbeef",
        total_bytes=100,
        file_count=1,
        files={"model.bin": 100},
    )


def _downloader(monkeypatch, resp):
    """Build an HfHubDownloader with resolve + requests.get stubbed out."""
    import requests

    dl = HfHubDownloader(endpoint="https://hf-mirror.com", token=None, proxies=None)
    monkeypatch.setattr(dl, "resolve", lambda *a, **k: _manifest())
    monkeypatch.setattr(requests, "get", lambda *a, **k: resp)
    return dl


def test_gated_repo_is_blocked(monkeypatch):
    """A 403 carrying a GatedRepo error code marks the repo inaccessible + gated."""
    dl = _downloader(monkeypatch, _Resp(403, {"x-error-code": "GatedRepo"}))
    access = dl.check_access("org/name", "model", "main")
    assert access.accessible is False
    assert access.gated is True
    assert access.request_url == "https://huggingface.co/org/name"


def test_accessible_repo_passes(monkeypatch):
    """A 206 partial-content response marks the repo accessible."""
    dl = _downloader(monkeypatch, _Resp(206))
    access = dl.check_access("org/name", "model", "main")
    assert access.accessible is True
    assert access.gated is False


def test_probe_error_does_not_block(monkeypatch):
    """A probe exception must fail open so an outage never blocks a download."""
    import requests

    dl = HfHubDownloader(endpoint="https://hf-mirror.com", token=None, proxies=None)
    monkeypatch.setattr(dl, "resolve", lambda *a, **k: _manifest())

    def _boom(*a, **k):
        """Simulate a network failure during the probe."""
        raise requests.RequestException("boom")

    monkeypatch.setattr(requests, "get", _boom)
    access = dl.check_access("org/name", "model", "main")
    assert access.accessible is True


def test_routing_delegates_access(monkeypatch):
    """RoutingDownloader.check_access delegates to the hfhub sub-engine."""
    import requests

    hfhub = HfHubDownloader(endpoint="https://hf-mirror.com", token=None, proxies=None)
    monkeypatch.setattr(hfhub, "resolve", lambda *a, **k: _manifest())
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp(403, {"x-error-code": "GatedRepo"}))
    router = RoutingDownloader(
        hfhub, hfhub, count_min=200, avg_max_bytes=512 * 1024, count_max=20000
    )
    access = router.check_access("org/name", "model", "main")
    assert access.gated is True
