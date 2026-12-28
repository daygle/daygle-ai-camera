"""A camera is checked again as soon as it is due.

The monitor used to look for due cameras once per interval. A check slightly
longer than the interval, normal on a 4K stream, missed that look and the camera
waited for the next one: half a second of work, once a second.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

import app.main  # noqa: E402,F401  -- break the circular-import gate
from app import live_monitor, state as st  # noqa: E402
from app.detector import OnnxYoloDetector  # noqa: E402
from app.inference_scheduler import LiveInferenceScheduler  # noqa: E402


def _starts(monkeypatch, *, check_seconds, interval=0.2, seconds=1.7):
    """When each check of one camera began, with the real monitor loop and scheduler."""
    starts: list[float] = []

    def check(_image, _frame, _camera):
        starts.append(time.monotonic())
        time.sleep(check_seconds)

    class _Recorder:
        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    settings = {'detection_interval_seconds': interval, 'adaptive_detection_enabled': False}
    scheduler = LiveInferenceScheduler(
        check, on_claim=live_monitor._scheduler_claim, on_release=live_monitor._scheduler_release,
    )
    scheduler.start()
    monkeypatch.setattr(st, 'cameras_config', [{'id': 'cam', 'enabled': True}])
    monkeypatch.setattr(st, 'recording_service', _Recorder())
    monkeypatch.setattr(st, 'camera_event_recording_config', lambda _camera: {}, raising=False)
    monkeypatch.setattr(st, 'active_live_detection_cameras', set())
    monkeypatch.setattr(st, 'live_detection_last_checked', {})
    monkeypatch.setattr(st, 'live_detection_retry_after', {})
    stop = threading.Event()
    monkeypatch.setattr(st, 'live_alert_monitor_stop', stop)
    for name, value in {
        'effective_live_config': lambda: dict(settings),
        'effective_camera_live_settings': lambda _camera, _live: dict(settings),
        '_camera_has_live_alert_stream': lambda _camera: True,
        'build_stream_url': lambda _camera: 'rtsp://camera',
        'read_live_detection_frame': lambda _camera_id: ('picture', {}),
        'get_live_inference_scheduler': lambda: scheduler,
        '_check_cameras_health': lambda: None,
        '_prune_frame_motion_state': lambda: None,
        'purge_camera_diagnostics_by_policy': lambda: 0,
        'purge_ai_diagnostics_by_policy': lambda: 0,
    }.items():
        monkeypatch.setattr(live_monitor, name, value)
    loop = threading.Thread(target=live_monitor.live_alert_monitor_loop, daemon=True)
    loop.start()
    time.sleep(seconds)
    stop.set()
    loop.join(timeout=5)
    scheduler.stop()
    assert not loop.is_alive()
    return starts


def _typical_gap(starts):
    return float(np.median(np.diff(starts)))


def test_a_check_longer_than_the_interval_is_followed_by_the_next(monkeypatch):
    # One look per interval would only start a check every 0.4 seconds.
    assert _typical_gap(_starts(monkeypatch, check_seconds=0.23)) < 0.33


def test_a_quick_check_keeps_to_the_interval(monkeypatch):
    assert _typical_gap(_starts(monkeypatch, check_seconds=0.01)) >= 0.19


def test_with_no_camera_due_the_monitor_sleeps_the_whole_interval(monkeypatch):
    monkeypatch.setattr(live_monitor, '_next_checks', {})
    waits: list[float] = []

    class _Stop:
        def wait(self, seconds):
            waits.append(seconds)
            return False

    live_monitor._wait_for_next_check(_Stop(), 0.5)
    assert waits == [0.5]


# ─── Fairness between cameras ─────────────────────────────────────────────


def _served(cameras, recording, turns):
    """Who is served when every camera asks again as soon as it was served and
    a check takes one second. No worker runs: the turns are taken by hand."""
    now = [1000.0]
    scheduler = LiveInferenceScheduler(
        lambda *_args: None, is_priority=lambda camera_id: camera_id in recording, clock=lambda: now[0],
    )
    scheduler._started = True
    scheduler._ensure_threads_locked = lambda: None
    order = []

    def ask(camera_id):
        assert scheduler.submit(camera_id, {}, lambda: None, interval=0.5)

    for camera_id in cameras:
        ask(camera_id)
    for _ in range(turns):
        job, _depth = scheduler._take_next()
        order.append(job.camera_id)
        now[0] += 1.0
        scheduler._running.discard(job.camera_id)
        scheduler._last_finished[job.camera_id] = now[0]
        ask(job.camera_id)
    return order


def test_two_recording_cameras_do_not_shut_out_the_others():
    order = _served(['front', 'drive', 'back', 'door'], {'front', 'drive'}, 24)
    for camera_id in ('back', 'door'):
        turns = [index for index, served in enumerate(order) if served == camera_id]
        assert turns, f'{camera_id} was never checked'
        assert max(np.diff([-1, *turns, len(order)])) <= 6


def test_the_others_do_not_shut_out_a_recording_camera():
    order = _served(['front', *(f'other-{index}' for index in range(8))], {'front'}, 24)
    turns = [index for index, served in enumerate(order) if served == 'front']
    assert max(np.diff([-1, *turns, len(order)])) <= 2


# ─── Preparing the picture ────────────────────────────────────────────────


@pytest.mark.parametrize('dtype', [np.float32, np.float16])
def test_the_model_gets_the_same_numbers_as_before(dtype):
    detector = OnnxYoloDetector.__new__(OnnxYoloDetector)
    detector.input_width = detector.input_height = 96
    detector._input_dtype = dtype
    picture = np.random.default_rng(3).integers(0, 256, (96, 96, 3), dtype=np.uint8)
    picture[0, :, 0] = np.arange(96)

    tensor = detector._preprocess(picture)[0]

    expected = np.transpose(picture[:, :, ::-1], (2, 0, 1)).astype(np.float32) / np.float32(255.0)
    assert tensor.dtype == dtype and tensor.flags['C_CONTIGUOUS']
    assert np.array_equal(tensor, expected.astype(dtype)[None])
