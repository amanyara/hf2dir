import os

from app.services.progress_tracker import (
    ProgressTracker,
    ProgressSnapshot,
    compute_eta,
    compute_pct,
    compute_speed,
    dir_size_bytes,
    is_stalled,
)


def _make_file(path, size):
    """Create a file of the given size, making parent directories as needed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"\0" * size)


def test_dir_size_counts_payload_and_in_flight_parts(tmp_path):
    """Finished files and hub's *.incomplete temporaries both count as progress."""
    dest = tmp_path / "dest"
    _make_file(str(dest / "data" / "a.parquet"), 100)
    _make_file(str(dest / ".cache" / "huggingface" / "download" / "b.incomplete"), 40)
    assert dir_size_bytes(str(dest)) == 140


def test_dir_size_skips_hub_bookkeeping_files(tmp_path):
    """.metadata/.lock siblings carry no payload and are not worth stat-ing."""
    dest = tmp_path / "dest"
    _make_file(str(dest / "data" / "a.parquet"), 100)
    cache = dest / ".cache" / "huggingface" / "download" / "data"
    _make_file(str(cache / "a.parquet.metadata"), 7)
    _make_file(str(cache / "a.parquet.lock"), 3)
    assert dir_size_bytes(str(dest)) == 100


def test_dir_size_of_a_missing_directory_is_zero(tmp_path):
    """A destination that does not exist yet simply has no bytes."""
    assert dir_size_bytes(str(tmp_path / "nope")) == 0


def test_compute_speed():
    assert compute_speed(0, 100, 10) == 10.0
    assert compute_speed(100, 100, 5) == 0.0
    assert compute_speed(200, 100, 5) == 0.0  # never negative
    assert compute_speed(0, 100, 0) == 0.0


def test_compute_eta():
    assert compute_eta(1000, 0, 100) == 10
    assert compute_eta(1000, 1000, 100) == 0
    assert compute_eta(1000, 0, 0) is None
    assert compute_eta(0, 0, 100) is None


def test_compute_pct():
    assert compute_pct(0, 0) == 0.0
    assert compute_pct(100, 50) == 50.0
    assert compute_pct(100, 200) == 100.0  # clamped


def test_is_stalled():
    assert is_stalled(now=1000, last_progress_at=100, stall_timeout=600) is True
    assert is_stalled(now=500, last_progress_at=100, stall_timeout=600) is False


def test_tracker_poll_progress_and_stall():
    # controllable clock + size function
    clock = {"t": 0.0}
    size = {"v": 0}

    def fake_clock():
        return clock["t"]

    def fake_size(_p):
        return size["v"]

    updates = []
    tracker = ProgressTracker(
        dest_path="/nonexistent",
        total_bytes=1000,
        stall_timeout=10,
        on_update=updates.append,
        poll_interval=1,
        clock=fake_clock,
        size_fn=fake_size,
    )

    # first poll: some progress
    clock["t"] = 1.0
    size["v"] = 100
    snap = tracker.poll_once()
    assert snap.downloaded_bytes == 100
    assert snap.progress_pct == 10.0
    assert snap.speed_bps == 100.0
    assert snap.stalled is False

    # second poll: more progress
    clock["t"] = 2.0
    size["v"] = 300
    snap = tracker.poll_once()
    assert snap.downloaded_bytes == 300
    assert snap.speed_bps == 200.0
    assert snap.stalled is False

    # no progress for a long time -> stalled
    clock["t"] = 100.0
    snap = tracker.poll_once()
    assert snap.downloaded_bytes == 300
    assert snap.stalled is True


def test_tracker_baseline_ignores_preexisting_bytes():
    # dest already holds bytes (resume / retry / already-present). The first
    # poll must not report the whole pre-existing size as freshly downloaded,
    # which previously spiked speed into TB/s.
    clock = {"t": 0.0}
    size = {"v": 1_000_000_000}  # 1 GB already on disk at construction

    def fake_clock():
        return clock["t"]

    def fake_size(_p):
        return size["v"]

    tracker = ProgressTracker(
        dest_path="/nonexistent",
        total_bytes=1_100_000_000,
        stall_timeout=10,
        on_update=lambda s: None,
        poll_interval=1,
        clock=fake_clock,
        size_fn=fake_size,
    )

    # first poll happens almost instantly after start; only 50 MB is new
    clock["t"] = 0.001
    size["v"] = 1_050_000_000
    snap = tracker.poll_once()
    assert snap.downloaded_bytes == 1_050_000_000
    # speed reflects only the 50 MB delta, not the 1 GB baseline
    assert snap.speed_bps == 50_000_000 / 0.001
