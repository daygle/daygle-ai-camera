"""Regression tests for Bug 2: ensure_*_worker must join the old worker's
thread BEFORE starting a replacement worker.

Without joining:
* two ffmpegs race over the same per-camera sidecar directories
  (``frames``/``latest.jpg``, ``.prebuffer``/``segment-*.mp4``,
  ``.audio``/``aud-*.wav``, ``continuous-{key}``) and a reader can observe a
  half-written JPEG/segment written by the new ffmpeg,
* the old worker's ``finally``-block segment+audio pruner can silently
  delete freshly-written segments from the new worker - destroying event
  pre-roll footage immediately after every restart,
* on a URL change, the still-running old worker can touch the
  ``.no_audio`` marker AFTER we cleared it (P1 race from earlier review),
  locking the new URL into permanent video-only mode.

Tests assert *ordered events* (recorded via monkeypatched ``_stop_worker``
and ``threading.Thread.start``), not wall-clock timing, so the suite is
deterministic and does not flake on slow CI.
"""

from __future__ import annotations

import importlib
import threading
import time

from tests.popen_patch import patch_popen


# ─────────────────────────────────────────────────────────────────────────────
# ffmpeg stand-in
# ─────────────────────────────────────────────────────────────────────────────


class _FakeProc:
    """Stand-in for ``subprocess.Popen`` whose ``poll()`` always returns
    ``None`` so the worker thread spins until ``stop_event`` is set; the
    worker's ``finally`` block then calls ``terminate()`` and the thread
    exits naturally."""

    def __init__(self) -> None:
        self.terminated = False

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.terminated = True

    def wait(self, timeout: float | None = None) -> int:  # noqa: ARG002 - stub
        return 0

    def kill(self) -> None:
        self.terminated = True


def _install_fake_popen(monkeypatch, recordings_module, counter: list[int]) -> None:
    def fake_popen(cmd, stderr=None, **_kwargs):  # noqa: ARG001 - test stub
        counter[0] += 1
        return _FakeProc()

    patch_popen(monkeypatch, fake_popen, recordings_module.subprocess)


# ─────────────────────────────────────────────────────────────────────────────
# Event recorder for ordered assertions
# ─────────────────────────────────────────────────────────────────────────────


_WORKER_THREAD_PREFIXES = ("prebuffer-", "continuous-recorder-")


def _patch_event_recording(monkeypatch, recordings_module, target_cls):
    """Monkeypatch ``_stop_worker`` and ``threading.Thread.start`` so each
    call appends a small marker to a shared ``events`` list. Tests then
    assert event-order constraints without relying on timing."""
    events_lock = threading.Lock()
    events: list[tuple[float, str]] = []

    original_start = recordings_module.threading.Thread.start

    def tracking_start(self) -> None:
        # ``Thread.start`` is patched process-wide, so any thread started while
        # the test runs (the loopback RTSP broker, a background thread left
        # running by an earlier test in the same xdist worker) would otherwise
        # be counted. Only the recording worker threads matter for the
        # join-ordering assertions.
        if self.name.startswith(_WORKER_THREAD_PREFIXES):
            with events_lock:
                events.append((time.monotonic(), "thread_start"))
        original_start(self)

    monkeypatch.setattr(recordings_module.threading.Thread, "start", tracking_start)

    def tracking_stop_worker(worker, join_timeout: float = 2.0) -> None:  # noqa: ARG001 - match helper signature
        thread = worker.get("thread")
        with events_lock:
            events.append((time.monotonic(), "stop_worker_enter"))
        # Signal the old worker like the real ``_stop_worker`` does. Without
        # this the join only times out and the replaced worker keeps running
        # for the rest of the session, launching ffmpeg (for real once this
        # test's Popen patch is undone) from a thread no test owns.
        stop_event = worker.get("stop_event")
        if isinstance(stop_event, threading.Event):
            stop_event.set()
        if isinstance(thread, threading.Thread):
            thread.join(timeout=join_timeout)
            with events_lock:
                events.append((time.monotonic(), "stop_worker_joined"))

    monkeypatch.setattr(target_cls, "_stop_worker", staticmethod(tracking_stop_worker))

    return events, events_lock


def _wait_for_first_popen(counter: list[int], timeout: float = 5.0) -> None:
    deadline = time.time() + timeout
    while counter[0] < 1 and time.time() < deadline:
        time.sleep(0.02)


def _assert_join_precedes_replacement_start(events: list[tuple[float, str]], expected_starts: int) -> None:
    starts = [idx for idx, (_, tag) in enumerate(events) if tag == "thread_start"]
    joins = [idx for idx, (_, tag) in enumerate(events) if tag == "stop_worker_joined"]
    assert len(starts) == expected_starts, (
        f"expected exactly {expected_starts} thread_start events, got {len(starts)}: {events}"
    )
    assert joins, f"expected at least one stop_worker_joined event, got none: {events}"
    last_join = max(joins)
    second_start = starts[1]
    assert last_join < second_start, (
        "old worker thread must be joined BEFORE replacement thread starts; "
        f"events={events}"
    )


def _stop_current_worker(service, lock_attr: str) -> None:
    # ``str.rstrip("_lock")`` strips ANY of those characters from the right
    # edge, so dynamically deriving the workers-dict attribute name from the
    # lock attribute name is brittle ('_prebuffer_lock' -> '_pre' + 's' ->
    # '_pres' would be wrong). Use an explicit mapping instead.
    lock = getattr(service, lock_attr)
    workers = (
        service._prebuffer_workers
        if "prebuffer" in lock_attr
        else service._continuous_workers
    )
    with lock:
        worker = workers.get("cam")
    if worker:
        worker["stop_event"].set()
        thread = worker.get("thread")
        if isinstance(thread, threading.Thread):
            thread.join(timeout=10)


# ─────────────────────────────────────────────────────────────────────────────
# _ensure_prebuffer_worker
# ─────────────────────────────────────────────────────────────────────────────


def test_ensure_prebuffer_worker_joins_old_thread_before_replacement(
    tmp_path, monkeypatch
):
    """Bug 2 regression: replacing a live prebuffer worker (e.g. on URL change)
    must call ``_stop_worker`` on the old worker AND observe ``join`` return
    BEFORE ``thread.start`` is called for the replacement. Recorded as an
    ordered event log so the assertion does not depend on timing."""
    recordings_module = importlib.import_module("app.recordings")
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    monkeypatch.setattr(recordings_module.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    popen_count = [0]
    _install_fake_popen(monkeypatch, recordings_module, popen_count)
    events, _events_lock = _patch_event_recording(monkeypatch, recordings_module, RecordingService)

    # Start worker #1.
    service._ensure_prebuffer_worker("cam", "rtsp://example/stream", 20, camera_id="cam")
    _wait_for_first_popen(popen_count)

    # Replace via URL change → forces the join path.
    service._ensure_prebuffer_worker("cam", "rtsp://example/stream/v2", 20, camera_id="cam")

    _assert_join_precedes_replacement_start(events, expected_starts=2)
    _stop_current_worker(service, "_prebuffer_lock")


def test_ensure_prebuffer_worker_url_change_clears_marker_after_old_thread_exits(
    tmp_path, monkeypatch
):
    """Bug 2 + URL-change marker race: when URL changes, the marker is
    cleared AFTER the old worker thread is fully joined, so a still-running
    old worker (which detected no-audio on the OLD URL) cannot re-touch the
    marker file and lock the new URL into permanent video-only mode."""
    recordings_module = importlib.import_module("app.recordings")
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    monkeypatch.setattr(recordings_module.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    popen_count = [0]
    _install_fake_popen(monkeypatch, recordings_module, popen_count)
    _patch_event_recording(monkeypatch, recordings_module, RecordingService)

    # Start worker #1 against the original URL.
    service._ensure_prebuffer_worker("cam", "rtsp://example/stream", 20, camera_id="cam")
    _wait_for_first_popen(popen_count)

    # Simulate "the OLD URL was video-only": the previous run wrote the marker.
    key = RecordingService._camera_key("cam")
    marker = service._audio_disabled_marker(key)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert marker.exists()

    # URL change → worker is replaced; marker must be cleared AS PART of the
    # replace path, AFTER the old worker is gone.
    service._ensure_prebuffer_worker("cam", "rtsp://example/stream/v2", 20, camera_id="cam")

    assert not marker.exists(), (
        ".no_audio marker must be cleared on URL change so the new URL is "
        "probed fresh; marker present after _ensure_prebuffer_worker returned "
        "means the clear raced the old worker's `finally` block."
    )

    # The current thread is the new replacement worker; it must be alive.
    with service._prebuffer_lock:
        worker = service._prebuffer_workers.get("cam")
    assert worker is not None
    thread = worker.get("thread")
    assert isinstance(thread, threading.Thread)
    assert thread.is_alive(), "replacement worker thread should be alive after URL change"

    _stop_current_worker(service, "_prebuffer_lock")


def test_ensure_prebuffer_worker_url_change_clears_marker_when_old_thread_dead(
    tmp_path, monkeypatch
):
    """Marker clear must not depend on the old worker still being alive.

    The marker is recorded against the OLD stream's audio layout. If the old
    worker already exited on its own (crash, SIGKILL, OOM) before a URL
    change, the replacement path used to skip the clear (``restart_reason``
    was only set in the live-worker branch), so the new worker read the
    stale marker at startup and ran video-only forever."""
    recordings_module = importlib.import_module("app.recordings")
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    monkeypatch.setattr(recordings_module.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    popen_count = [0]
    _install_fake_popen(monkeypatch, recordings_module, popen_count)

    # Start worker #1, wait for its ffmpeg, then stop it so its thread is
    # fully dead before the URL change.
    service._ensure_prebuffer_worker("cam", "rtsp://example/stream", 20, camera_id="cam")
    _wait_for_first_popen(popen_count)
    _stop_current_worker(service, "_prebuffer_lock")

    # The old URL was video-only.
    key = RecordingService._camera_key("cam")
    marker = service._audio_disabled_marker(key)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert marker.exists()

    popen_count[0] = 0
    service._ensure_prebuffer_worker(
        "cam", "rtsp://example/stream/v2", 20, camera_id="cam"
    )
    _wait_for_first_popen(popen_count)

    assert not marker.exists(), (
        ".no_audio marker must be cleared on URL change even when the old "
        "worker thread was already dead"
    )
    _stop_current_worker(service, "_prebuffer_lock")


def test_stop_camera_workers_clears_no_audio_marker(tmp_path):
    """Removing a camera must drop its no-audio memory.

    Re-adding the camera with a different stream would otherwise inherit
    video-only mode without ever re-probing the new stream."""
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    marker = service._audio_disabled_marker(RecordingService._camera_key("cam"))
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    assert marker.exists()

    service.stop_camera_workers("cam")
    assert not marker.exists()


def test_stop_camera_workers_clears_all_per_camera_state(tmp_path, monkeypatch):
    """Removing a camera must clear every per-camera worker/status map (and
    leave other cameras alone), so a re-added camera cannot inherit stale
    restart, decoder, disk-full, frame-clock or no-audio state."""
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    key = RecordingService._camera_key("cam")
    other_key = RecordingService._camera_key("other")
    stopped = []
    monkeypatch.setattr(
        RecordingService,
        "_stop_worker",
        staticmethod(lambda worker, join_timeout=None: stopped.append((worker, join_timeout))),
    )

    prebuffer_worker = {"camera_id": "cam", "buffer_seconds": 20, "thread": None}
    continuous_worker = {"camera_id": "cam", "chunk_seconds": 60, "thread": None}
    service._prebuffer_workers[key] = prebuffer_worker
    service._prebuffer_workers[other_key] = {"camera_id": "other"}
    service._prebuffer_last_restart[key] = 10.0
    service._prebuffer_last_restart[other_key] = 20.0
    service._ingest_started_at[key] = 30.0
    service._ingest_started_at[other_key] = 40.0
    service._continuous_workers[key] = continuous_worker
    service._continuous_workers[other_key] = {"camera_id": "other"}
    service._shared_continuous[key] = {"chunks_dir": tmp_path, "chunk_seconds": 60}
    service._shared_continuous[other_key] = {"chunks_dir": tmp_path / "other", "chunk_seconds": 60}
    service._ingest_decode[key] = {"camera_id": "cam", "decode": "cpu"}
    service._ingest_decode[other_key] = {"camera_id": "other", "decode": "cpu"}
    service._disk_full_warned_at[key] = 50.0
    service._disk_full_warned_at[other_key] = 60.0
    clock = service._frame_clock
    clock._rings[key] = [1.0]
    clock._rings[other_key] = [2.0]
    clock._segment_lists[key] = tmp_path / "cam-segments"
    clock._segment_lists[other_key] = tmp_path / "other-segments"
    clock._offsets[key] = (("row", 1), 1.0)
    clock._offsets[other_key] = (("row", 2), 2.0)
    clock._lags[key] = [0.1]
    clock._lags[other_key] = [0.2]
    clock._last_stamp[key] = 70.0
    clock._last_stamp[other_key] = 80.0
    clock._last_learned[key] = 90.0
    clock._last_learned[other_key] = 100.0
    marker = service._audio_disabled_marker(key)
    other_marker = service._audio_disabled_marker(other_key)
    for item in (marker, other_marker):
        item.parent.mkdir(parents=True, exist_ok=True)
        item.touch()

    service.stop_camera_workers("cam")

    assert stopped == [
        (prebuffer_worker, RecordingService.PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS),
        (continuous_worker, RecordingService.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS),
    ]
    for mapping in (
        service._prebuffer_workers,
        service._prebuffer_last_restart,
        service._ingest_started_at,
        service._continuous_workers,
        service._shared_continuous,
        service._ingest_decode,
        service._disk_full_warned_at,
        clock._rings,
        clock._segment_lists,
        clock._offsets,
        clock._lags,
        clock._last_stamp,
        clock._last_learned,
    ):
        assert key not in mapping
        assert other_key in mapping
    assert not marker.exists()
    assert other_marker.exists()


# ─────────────────────────────────────────────────────────────────────────────
# _ensure_continuous_chunk_worker
# ─────────────────────────────────────────────────────────────────────────────


def test_ensure_continuous_chunk_worker_joins_old_thread_before_replacement(
    tmp_path, monkeypatch
):
    """Bug 2 regression for the continuous chunk worker (same pattern as
    prebuffer worker). Replacing a live chunk worker must join the old
    thread before starting the new one."""
    recordings_module = importlib.import_module("app.recordings")
    from app.recordings import RecordingService

    service = RecordingService(
        {
            "storage": {"recordings_dir": str(tmp_path / "rec")},
            "recording": {},
        }
    )
    monkeypatch.setattr(recordings_module.shutil, "which", lambda _name: "/usr/bin/ffmpeg")
    popen_count = [0]
    _install_fake_popen(monkeypatch, recordings_module, popen_count)
    events, _events_lock = _patch_event_recording(monkeypatch, recordings_module, RecordingService)

    service._ensure_continuous_chunk_worker(
        "cam",
        "rtsp://example/stream",
        tmp_path / "rec" / "continuous-cam",
        60,
        None,
    )
    _wait_for_first_popen(popen_count)

    # Replace by changing chunk_seconds so the early-return path is skipped.
    service._ensure_continuous_chunk_worker(
        "cam",
        "rtsp://example/stream",
        tmp_path / "rec" / "continuous-cam",
        120,
        None,
    )

    _assert_join_precedes_replacement_start(events, expected_starts=2)

    # Cleanup.
    with service._continuous_lock:
        worker = service._continuous_workers.get("cam")
    if worker:
        worker["stop_event"].set()
        thread = worker.get("thread")
        if isinstance(thread, threading.Thread):
            thread.join(timeout=10)
