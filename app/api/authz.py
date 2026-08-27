"""Shared authorization helpers for the API layer.

Ownership is recorded as the creator's lowercased username, so the caller is
normalized the same way before any comparison.
"""
from __future__ import annotations

import logging

from fastapi import HTTPException

_log = logging.getLogger("hf2dir.api")


def caller_id(c, username: str) -> str:
    """Normalize a gateway login to the identity stored as an owner."""
    return (username or "").strip().lower()


def is_admin(c, username: str) -> bool:
    """Return True when the caller is a configured admin."""
    return caller_id(c, username) in c.settings.admin_ids()


def ensure_owner_or_admin(c, owner: str, username: str, *, what: str, ref: str) -> None:
    """Allow the owner or a configured admin; otherwise raise HTTP 403.

    what/ref only shape the log line and the message, so one helper covers every
    owned resource without each call site inventing its own wording.
    """
    caller = caller_id(c, username)
    if caller == owner or caller in c.settings.admin_ids():
        return
    _log.warning("%s action denied: caller=%s ref=%s owner=%s", what, caller, ref, owner)
    raise HTTPException(status_code=403, detail=f"not allowed to act on another user's {what}")
