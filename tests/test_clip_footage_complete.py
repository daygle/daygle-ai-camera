"""An event clip holds all of its footage, and only footage that plays.

* A clip used to be rendered the moment its post-event time was over, while its
  last seconds were still in ffmpeg's hands: a keyframe interval's worth of
  video - on a sparse-keyframe camera, the trigger itself - was missing.
* A clip spanning a stream change (SUB to MAIN) joined two codecs into one
  file, and everything after the change was unplayable.
"""
from __future__ import annotations

import os
import struct
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.media_utils import mp4_sample_entry_codec, mp4_video_layout
from app.recordings import RecordingService
from tests.support import _load_app, _m


def _mp4(code: bytes, width: int, height: int) -> bytes:
    """An MP4 start holding just the video sample entry the app reads."""
    entry = code + bytes(24) + struct.pack('>HH', width, height)
    return bytes(40) + b'stsd' + bytes(8) + struct.pack('>I', 100) + entry + bytes(200)


@pytest.fixture
def service(tmp_path: Path) -> RecordingService:
    return RecordingService({'storage': {'recordings_dir': str(tmp_path / 'recordings')}, 'recording': {}})


def _segment(service: RecordingService, name: str, end: float, data: bytes = b'x') -> Path:
    camera_dir = service.prebuffer_dir / 'cam'
    camera_dir.mkdir(parents=True, exist_ok=True)
    path = camera_dir / f'segment-{name}.mp4'
    path.write_bytes(data)
    os.utime(path, (end, end))
    return path


def _running_ingest(service: RecordingService) -> threading.Event:
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait, daemon=True)
    thread.start()
    service._prebuffer_workers['cam'] = {'thread': thread}
    return stop


def test_layout_reads_codec_and_picture_size(tmp_path):
    path = tmp_path / 'a.mp4'
    path.write_bytes(_mp4(b'hev1', 3840, 2160))
    assert mp4_video_layout(path) == ('hevc', 3840, 2160)
    assert mp4_sample_entry_codec(path) == 'hevc'
    path.write_bytes(b'nothing')
    assert mp4_video_layout(path) is None


def test_waits_until_the_segment_holding_the_end_is_finished(service):
    now = time.time()
    _segment(service, '1', now - 4)
    _segment(service, '2', now)  # still being written
    stop = _running_ingest(service)
    finish = threading.Timer(0.4, lambda: (_segment(service, '2', now + 3), _segment(service, '3', now + 3)))
    finish.start()
    started = time.monotonic()
    try:
        assert service.wait_for_buffered_footage('cam', now + 1) is True
    finally:
        stop.set()
        finish.join()
    assert time.monotonic() - started >= 0.35


def test_does_not_wait_when_no_more_footage_can_come(service, monkeypatch):
    now = time.time()
    started = time.monotonic()
    assert service.wait_for_buffered_footage('cam', now) is False  # no buffer
    _segment(service, '1', now - 4)
    assert service.wait_for_buffered_footage('cam', now) is False  # no ingest running
    assert time.monotonic() - started < 1

    monkeypatch.setattr(service, 'PREBUFFER_FOOTAGE_WAIT_SECONDS', 0.3)
    stop = _running_ingest(service)
    try:
        assert service.wait_for_buffered_footage('cam', now) is False  # the stream dropped
    finally:
        stop.set()


@pytest.mark.parametrize(('trigger', 'expected'), [(-3, ['3', '4']), (-11, ['1', '2'])])
def test_clip_keeps_the_stream_the_trigger_is_on(service, monkeypatch, trigger, expected):
    monkeypatch.setattr('app.recording_timeline.shutil.which', lambda _name: None)
    now = time.time()
    for name, ago, layout in (
        ('1', 12, (b'avc1', 800, 450)), ('2', 8, (b'avc1', 800, 450)),
        ('3', 4, (b'hev1', 3840, 2160)), ('4', 0, (b'hev1', 3840, 2160)),
    ):
        _segment(service, name, now - ago, _mp4(*layout))
    segments, start = service._collect_prebuffer_segments('cam', now - 14, now)
    assert len(segments) == 4
    kept, start = service._single_stream_segments('cam', segments, start, now + trigger, now)
    assert [path.stem.split('-')[1] for path in kept] == expected
    # The reported start is where the kept footage begins, not the dropped one.
    assert start == pytest.approx(now - (8 if expected[0] == '3' else 16), abs=0.01)


def test_one_stream_and_unreadable_segments_are_left_alone(service):
    now = time.time()
    segments = [
        _segment(service, '1', now - 8, _mp4(b'avc1', 800, 450)),
        _segment(service, '2', now - 4),
        _segment(service, '3', now, _mp4(b'avc1', 800, 450)),
    ]
    assert service._single_stream_segments('cam', segments, now - 12, now, now) == (segments, now - 12)


def test_capture_waits_for_its_footage_and_can_still_be_extended(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    mods = _m()
    state = mods.state
    import app.postprocess_pool as postprocess_pool

    now = time.time()
    clip = tmp_path / 'data' / 'recordings' / 'waits.mp4'
    waited: list[float] = []
    rendered: list[dict] = []
    extended: list[int | None] = []

    class FakeRecordingService:
        def prebuffer_window_seconds(self, _config=None):
            return 70

        def wait_for_buffered_footage(self, camera_id, until_ts):
            waited.append(until_ts)
            if len(waited) == 1:
                # Something moves while the clip's last seconds are written.
                extended.append(mods.recording_extension.extend_active_rtsp_recording(
                    camera_id=camera_id,
                    event_time=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
                    recording_config={'extension_step_seconds': 1},
                ))
            else:
                time.sleep(1.2)
            return True

        def write_rtsp_clip_with_prebuffer(self, **kwargs):
            rendered.append(kwargs)
            path = Path(kwargs['file_path'])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'clip')
            return now - 5.0, 6.0

    monkeypatch.setattr(state, 'recording_service', FakeRecordingService())
    state.active_rtsp_recordings.clear()
    recording_id = state.database.add_recording(
        event_id=None, camera_id='camera-1',
        started_at=datetime.fromtimestamp(now - 5, tz=timezone.utc).isoformat(),
        ended_at=datetime.fromtimestamp(now, tz=timezone.utc).isoformat(),
        duration_seconds=5.0, file_path=str(clip), thumbnail_path=None,
        source='rtsp', created_at=mods.utils.utc_now(),
    )
    # Trigger 3s ago with 2s of post-event time: the deadline has passed.
    mods.recording_extension.start_rtsp_recording_capture(
        'rtsp://example/stream',
        {'file_path': str(clip), 'duration_seconds': 5.0, 'trigger_type': 'motion'},
        1, [], recording_id=recording_id, camera_id='camera-1',
        event_time=datetime.fromtimestamp(now - 3, tz=timezone.utc).isoformat(),
        recording_config={'pre_event_seconds': 2, 'post_event_seconds': 2, 'max_clip_seconds': 60},
    )
    wait_until = time.time() + 6
    while time.time() < wait_until and not rendered:
        time.sleep(0.05)
    assert postprocess_pool.clip_pool().wait_until_idle(timeout=5)

    assert extended == [recording_id]
    # Waited for the first deadline, then again for the extended one.
    assert waited == [pytest.approx(now - 0.5, abs=0.05), pytest.approx(now + 1.5, abs=0.05)]
    # The clip ends at its deadline (now + 1), not when the wait was over.
    assert rendered[0]['post_seconds'] == 4
