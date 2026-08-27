"""HfHubIndex: HubIndex backed by huggingface_hub's listing API.

Sorting by lastModified descending with a small limit keeps a scan round to a
single request per owner, which matters because the watcher polls on a timer
against a mirror that rate-limits. lastModified (not createdAt) is the release
signal: vendors routinely create a repo weeks before pushing the weights into
it, so the publish moment shows up as a modification, not a creation.

The endpoint is separate from the download endpoint on purpose. Listing through
hf-mirror.com was measured returning CDN-cached responses up to six hours old
(``Age: 21769`` on one request, with the newest model missing while an identical
retry showed it), which silently defeats the whole feature. No-cache headers go
out with every listing as well, for whatever endpoint is configured.
"""
from __future__ import annotations

import logging
import os

from app.ports.hub_index import HubIndex, RepoListing

_log = logging.getLogger("hf2dir.hubindex")

# Fields the listing endpoint must return; without expand it omits timestamps.
_EXPAND = ["createdAt", "lastModified", "private"]

# Ask intermediate caches for the current state; a stale list means a missed
# release, which is worse than a slower request.
_NO_CACHE_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


class HfHubIndex(HubIndex):
    """List an owner's models through the configured hub endpoint."""

    def __init__(
        self,
        endpoint: str,
        token: str | None,
        proxies: dict[str, str] | None,
    ):
        """Store the listing endpoint/token and make requests honour the proxy."""
        self._endpoint = endpoint
        self._token = token or None
        # NB: HF_ENDPOINT is deliberately left alone. It is the download
        # endpoint for the whole process, and defaulting it to the listing
        # endpoint here would quietly move downloads off the mirror.
        if proxies:
            if proxies.get("http"):
                os.environ.setdefault("HTTP_PROXY", proxies["http"])
            if proxies.get("https"):
                os.environ.setdefault("HTTPS_PROXY", proxies["https"])
        _log.info("hub index endpoint=%s", endpoint)

    def list_recent_models(self, owner: str, limit: int = 50) -> list[RepoListing]:
        """Return the owner's most recently modified models via HfApi."""
        from huggingface_hub import HfApi

        api = HfApi(
            endpoint=self._endpoint or None,
            token=self._token,
            headers=dict(_NO_CACHE_HEADERS),
        )
        items = api.list_models(
            author=owner,
            sort="lastModified",
            direction=-1,
            limit=limit,
            expand=_EXPAND,
        )
        out = [
            RepoListing(
                repo_id=m.id,
                created_at=getattr(m, "created_at", None),
                last_modified=getattr(m, "last_modified", None),
                private=bool(getattr(m, "private", False)),
            )
            for m in items
        ]
        _log.info("hub index: owner=%s listed=%s", owner, len(out))
        return out
