"""Detecting that the destination filesystem has gone away.

Network filesystems fail as a whole rather than per file. When a FUSE client dies
(one was OOM-killed after growing to 8GB of write buffers), every path
under the storage root starts answering ENOTCONN -- "Transport endpoint is not
connected". Nothing can be downloaded until it is remounted, so the service has to
tell this apart from an ordinary download failure: retrying it eight times per
task, for every queued task, produces nothing but noise and a wall of identical
errors.

The check is deliberately shallow (one listdir) so it can run before every claim
without costing anything. On a local disk it just always says yes.
"""
from __future__ import annotations

import errno
import logging
import os

_log = logging.getLogger("hf2dir.storage")

# Substrings that identify the same condition when it only reaches us as text:
# aria2c prints its own errno line, and the hfhub child's traceback arrives as
# a string from the subprocess.
_DISCONNECT_MARKERS = (
    "transport endpoint is not connected",
    "errnum=107",
    "errno 107",
)


def is_disconnected(exc: BaseException | None) -> bool:
    """Return True when the exception (or its cause) means the storage is gone."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, OSError) and exc.errno == errno.ENOTCONN:
            return True
        text = str(exc).lower()
        if any(marker in text for marker in _DISCONNECT_MARKERS):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def storage_available(storage_root: str) -> bool:
    """Return True when the storage root can still be listed.

    A missing directory counts as unavailable too: either way nothing can be
    written there, and claiming a task would only fail it.
    """
    if not storage_root:
        return True
    try:
        os.listdir(storage_root)
        return True
    except OSError as exc:
        _log.warning("storage root %s is not usable: %s", storage_root, exc)
        return False
