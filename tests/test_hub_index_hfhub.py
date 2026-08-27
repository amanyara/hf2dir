"""Tests for the hub listing adapter: endpoint choice, freshness, field mapping."""
from __future__ import annotations

import os
from datetime import datetime, timezone
from types import SimpleNamespace

import huggingface_hub

from app.adapters.hub_index_hfhub import HfHubIndex


class _FakeApi:
    """Captures how the adapter constructed the client and queried it."""

    calls = []
    inits = []
    items = []

    def __init__(self, **kwargs):
        """Record the constructor kwargs."""
        type(self).inits.append(kwargs)

    def list_models(self, **kwargs):
        """Record the query and hand back the canned listing."""
        type(self).calls.append(kwargs)
        return list(type(self).items)


def _install(monkeypatch, items):
    """Point the adapter at the fake client with the given listing."""
    _FakeApi.calls = []
    _FakeApi.inits = []
    _FakeApi.items = items
    monkeypatch.setattr(huggingface_hub, "HfApi", _FakeApi)


def _model(repo_id, last_modified=None, created_at=None, private=False):
    """Build a hub-like model object as list_models would return it."""
    return SimpleNamespace(
        id=repo_id,
        last_modified=last_modified,
        created_at=created_at,
        private=private,
    )


def test_listing_uses_the_configured_endpoint_and_asks_to_skip_caches(monkeypatch):
    """The index endpoint is used as given, with no-cache headers attached."""
    _install(monkeypatch, [])
    HfHubIndex(endpoint="https://huggingface.co", token="tok", proxies=None) \
        .list_recent_models("moonshotai", limit=5)
    init = _FakeApi.inits[0]
    assert init["endpoint"] == "https://huggingface.co"
    assert init["token"] == "tok"
    assert init["headers"]["Cache-Control"] == "no-cache"
    assert init["headers"]["Pragma"] == "no-cache"


def test_listing_asks_for_the_newest_first_with_timestamps(monkeypatch):
    """The query sorts by lastModified desc and expands the fields we filter on."""
    _install(monkeypatch, [])
    HfHubIndex(endpoint="https://huggingface.co", token=None, proxies=None) \
        .list_recent_models("Qwen", limit=7)
    call = _FakeApi.calls[0]
    assert call["author"] == "Qwen"
    assert call["sort"] == "lastModified"
    assert call["direction"] == -1
    assert call["limit"] == 7
    assert "lastModified" in call["expand"]
    assert "private" in call["expand"]


def test_hub_fields_are_mapped_onto_the_port_type(monkeypatch):
    """Timestamps and the private flag survive the conversion."""
    modified = datetime(2026, 8, 3, 2, 55, tzinfo=timezone.utc)
    created = datetime(2026, 7, 28, 10, 45, tzinfo=timezone.utc)
    _install(monkeypatch, [
        _model("MiniMaxAI/MiniMax-H3", modified, created),
        _model("MiniMaxAI/secret", modified, created, private=True),
    ])
    out = HfHubIndex(endpoint="https://huggingface.co", token=None, proxies=None) \
        .list_recent_models("MiniMaxAI")
    assert [r.repo_id for r in out] == ["MiniMaxAI/MiniMax-H3", "MiniMaxAI/secret"]
    assert out[0].last_modified == modified
    assert out[0].created_at == created
    assert out[0].private is False
    assert out[1].private is True


def test_building_the_index_does_not_hijack_the_download_endpoint(monkeypatch):
    """HF_ENDPOINT belongs to the downloader; the index must not set it."""
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    HfHubIndex(endpoint="https://huggingface.co", token=None, proxies=None)
    assert "HF_ENDPOINT" not in os.environ


def test_proxies_are_exported_for_requests(monkeypatch):
    """The hub library reads proxies from the environment, so they are set."""
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    HfHubIndex(
        endpoint="https://huggingface.co",
        token=None,
        proxies={"http": "http://p:1", "https": "http://p:2"},
    )
    assert os.environ["HTTP_PROXY"] == "http://p:1"
    assert os.environ["HTTPS_PROXY"] == "http://p:2"
