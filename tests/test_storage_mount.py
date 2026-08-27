"""Tests for recognising that the destination filesystem has gone away."""
from __future__ import annotations

import errno

from app.services.storage_mount import is_disconnected, storage_available


def test_enotconn_oserror_is_recognised():
    """The kernel's own error for a dead FUSE mount."""
    assert is_disconnected(OSError(errno.ENOTCONN, "Transport endpoint is not connected"))


def test_a_wrapped_enotconn_is_recognised():
    """The service sees the failure through the engine's own exception."""
    try:
        try:
            raise OSError(errno.ENOTCONN, "Transport endpoint is not connected")
        except OSError as exc:
            raise RuntimeError("download attempt failed") from exc
    except RuntimeError as outer:
        assert is_disconnected(outer)


def test_aria2_text_is_recognised():
    """aria2c only reports it as text in its output tail."""
    detail = (
        "aria2c exited with code 1: [AbstractDiskWriter.cc:459] errNum=107 "
        "errorCode=17 Failed to write into the file /storage/x, cause: "
        "Transport endpoint is not connected"
    )
    assert is_disconnected(RuntimeError(detail))


def test_an_ordinary_failure_is_not_a_disconnect():
    """A 429 or a checksum problem must still go through the retry path."""
    assert is_disconnected(RuntimeError("HfHubHTTPError: 429 Too Many Requests")) is False
    assert is_disconnected(OSError(errno.ENOSPC, "No space left on device")) is False
    assert is_disconnected(None) is False


def test_storage_available_for_a_real_directory(tmp_path):
    """A listable directory is usable."""
    assert storage_available(str(tmp_path)) is True


def test_mount_unavailable_when_the_root_cannot_be_listed(tmp_path):
    """A missing root is unusable too: nothing could be written there."""
    assert storage_available(str(tmp_path / "gone")) is False


def test_an_unset_mount_root_is_not_treated_as_broken():
    """Tests and local runs may leave the root empty; do not block on that."""
    assert storage_available("") is True
