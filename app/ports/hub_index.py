"""Hub index port: enumerate what a Hugging Face owner has published.

Deliberately separate from the Downloader port: downloading needs one repo's
file manifest, while release watching needs the owner's repository list. Keeping
them apart lets the watcher be tested without any download engine.
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from datetime import datetime


@dataclass
class RepoListing:
    """One repository as the hub lists it, without any file-level detail."""

    repo_id: str
    created_at: datetime | None = None
    last_modified: datetime | None = None
    private: bool = False


class HubIndex(abc.ABC):
    """Enumerates what an owner has published on the hub."""

    @abc.abstractmethod
    def list_recent_models(self, owner: str, limit: int = 50) -> list[RepoListing]:
        """Return an owner's most recently modified models, newest first.

        Modification order (not creation order) is what matters: a vendor often
        creates the repo well before the release and only pushes the weights on
        launch day, so the publish event surfaces as a modification.

        An owner with no visible models yields an empty list rather than an
        error. Network/transport failures may raise: the caller isolates them
        per owner so one unreachable owner cannot abort a whole scan round.
        """
