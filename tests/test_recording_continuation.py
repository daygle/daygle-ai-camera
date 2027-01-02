"""Clip continuation and extension markers (app/recording_extension.py).

An active clip continues on what follows its object - a still object it already
followed (briefly), or motion - and records each run of extensions so the
playback bar can mark what kept the clip going and where it would have ended.

Shared harness (``_load_app``, ``_m``) lives in tests/support.py.
"""
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from tests.support import _load_app, _m

CONFIG = {'extension_step_seconds': 45, 'post_event_seconds': 15, 'max_clip_seconds': 300}


@pytest.fixture()
def clip(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    mods = _m()
    state = mods.state
    now = datetime.now(timezone.utc)
    recording_id = state.database.add_recording(
        event_id=None, camera_id='camera-1',
        started_at=(now - timedelta(seconds=10)).isoformat(), ended_at=now.isoformat(),
        duration_seconds=10.0, file_path=str(tmp_path / 'clip.mp4'), thumbnail_path=None,
        source='rtsp', created_at=now.isoformat(), trigger_type='object', trigger_label='car',
    )
    session = {
        'recording_id': recording_id,
        'start_capture_ts': now.timestamp() - 10,
        'capture_deadline_ts': now.timestamp() + 15,
        'max_capture_deadline_ts': now.timestamp() + 290,
        'original_deadline_ts': now.timestamp() + 15,
        'track_ids': {7},
        'last_object_ts': now.timestamp(),
        'extension_runs': [],
    }
    with state.active_rtsp_recordings_lock:
        state.active_rtsp_recordings['camera-1'] = session
    yield state, mods.recording_extension, session, now.timestamp(), recording_id
    with state.active_rtsp_recordings_lock:
        state.active_rtsp_recordings.pop('camera-1', None)


def _continue(ext, ts, motion=None, still=None):
    return ext.continue_active_recording(
        camera_id='camera-1', frame_ts=ts, motion_detections=motion,
        still_detections=still, recording_config=CONFIG,
    )


def _motion():
    return [{'label': 'motion', 'zone_id': 'driveway', 'motion_fraction': 0.02}]


def _still_car(track_id=7):
    return [{'label': 'car', 'track_id': track_id, 'motion_state': 'still'}]


def test_motion_after_the_object_keeps_the_clip_going(clip):
    state, ext, session, now, recording_id = clip
    assert _continue(ext, now + 20, motion=_motion()) == recording_id
    # Extended by the post-event time, not the 45s extension step.
    assert session['capture_deadline_ts'] == pytest.approx(now + 35)
    assert session['extension_runs'][-1]['reason'] == 'motion'


def test_nothing_happening_does_not_extend(clip):
    _main, ext, session, now, _rid = clip
    assert _continue(ext, now + 5) is None
    assert session['capture_deadline_ts'] == pytest.approx(now + 15)


def test_motion_never_starts_a_clip(clip):
    state, ext, _session, now, _rid = clip
    with state.active_rtsp_recordings_lock:
        state.active_rtsp_recordings.pop('camera-1', None)
    assert _continue(ext, now + 5, motion=_motion()) is None


def test_a_still_object_the_clip_followed_continues_it_briefly(clip):
    _main, ext, session, now, recording_id = clip
    # Within the post-event time of its last moving sighting: continues.
    assert _continue(ext, now + 10, still=_still_car()) == recording_id
    assert session['extension_runs'][-1]['reason'] == 'still'
    assert session['extension_runs'][-1]['label'] == 'car'
    deadline = session['capture_deadline_ts']
    # Past that window a parked car no longer holds the clip open.
    assert _continue(ext, now + 16, still=_still_car()) is None
    assert session['capture_deadline_ts'] == deadline


def test_a_still_object_the_clip_never_followed_does_not_continue_it(clip):
    _main, ext, session, now, _rid = clip
    assert _continue(ext, now + 5, still=_still_car(track_id=99)) is None
    assert session['extension_runs'] == []


def test_extensions_coalesce_into_runs_and_are_stored(clip):
    state, ext, session, now, recording_id = clip
    for offset in (1.0, 1.5, 2.0):
        ext.extend_active_rtsp_recording(
            camera_id='camera-1', event_time=datetime.fromtimestamp(now + offset, tz=timezone.utc).isoformat(),
            recording_config=CONFIG, detections=[{'label': 'car', 'track_id': 7}],
        )
    # The object pushed the end to now+47 (45s step); motion inside that window
    # moves nothing, so it marks nothing. Motion after it does.
    _continue(ext, now + 20.0, motion=_motion())
    for offset in (50.0, 51.0):
        _continue(ext, now + offset, motion=_motion())
    runs = session['extension_runs']
    assert [run['reason'] for run in runs] == ['object', 'motion']
    assert runs[0]['label'] == 'car'
    assert runs[0]['end'] == pytest.approx(now + 2.0)
    stored = state.database.get_recording(recording_id)['extensions']
    assert [run['reason'] for run in stored['runs']] == ['object', 'motion']
    assert stored['original_end'] == datetime.fromtimestamp(now + 15, tz=timezone.utc).isoformat()


def test_object_extensions_record_the_tracks_the_clip_follows(clip):
    _main, ext, session, now, _rid = clip
    ext.extend_active_rtsp_recording(
        camera_id='camera-1', event_time=datetime.fromtimestamp(now + 3, tz=timezone.utc).isoformat(),
        recording_config=CONFIG, detections=[{'label': 'person', 'track_id': 12}],
    )
    assert session['track_ids'] == {7, 12}
    assert session['last_object_ts'] == pytest.approx(now + 3)


def test_max_clip_duration_still_caps_continuation(clip):
    _main, ext, session, now, _rid = clip
    _continue(ext, now + 285, motion=_motion())
    assert session['capture_deadline_ts'] == pytest.approx(now + 290)


def test_recording_rows_parse_extensions_safely(clip):
    state, _ext, _session, _now, recording_id = clip
    assert state.database.get_recording(recording_id)['extensions'] is None
    with state.database.connect() as db:
        db.execute("UPDATE recordings SET extensions = 'not json' WHERE id = ?", (recording_id,))
    assert state.database.get_recording(recording_id)['extensions'] is None


# A sighting that is not a new event is only recorded if a clip is still open for it.

def _pipeline(tmp_path, monkeypatch, config, zones, box):
    """The live pipeline on a fake clock: ``see(at, box)`` is one check.

    Captures never render; a clip's session is dropped once its deadline passes,
    as the capture does.
    """
    _load_app(tmp_path, monkeypatch)
    mods = _m()
    state = mods.state
    import app.utils
    from app import event_presence
    camera = 'gap-cam'
    base = float(int(time.time()))  # whole seconds: event times round to the microsecond
    clock = {'now': base}
    current = {'box': box}
    clips = []

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, _image, confidence=None):
            return [{'label': 'cat', 'confidence': 0.9, 'box': dict(current['box'])}]

    monkeypatch.setattr(state, 'detector', FakeDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, mods.utils.utc_now())
    state.database.set_setting('objects', {'default_mode': 'any'}, mods.utils.utc_now())
    monkeypatch.setattr(state, 'camera_event_recording_config', lambda _cfg: config)
    monkeypatch.setattr(app.utils, 'build_stream_url', lambda _cfg: 'rtsp://example/stream')
    monkeypatch.setattr(state, 'last_rtsp_capture_capped', {})
    # Only these modules see the fake clock: background workers keep real time.
    fake_time = SimpleNamespace(**{**vars(time), 'time': lambda: clock['now']})
    monkeypatch.setattr(event_presence, 'time', fake_time)
    monkeypatch.setattr(mods.live_monitor, 'time', fake_time)

    class FakeThread:
        """The capture's wait-and-render thread, which must not run here."""

        def __init__(self, *_args, **_kwargs):
            pass

        def start(self):
            clips.append(state.active_rtsp_recordings[camera])

    monkeypatch.setattr(
        mods.recording_extension, 'threading', SimpleNamespace(**{**vars(threading), 'Thread': FakeThread}))
    settings = {'id': camera, 'name': 'Yard', 'detection': {'zones': zones}}

    def see(at, where=None):
        clock['now'] = base + at
        current['box'] = where or box
        session = state.active_rtsp_recordings.get(camera)
        if session and session['capture_deadline_ts'] < clock['now']:
            state.active_rtsp_recordings.pop(camera)
        return mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': clock['now'], 'width': 1280, 'height': 720}, settings, enforce_interval=False,
        )

    def covered(at):
        return any(c['start_capture_ts'] <= base + at <= c['capture_deadline_ts'] for c in clips)

    return state, see, covered, clips


def _zone(name, x, record, alert=True):
    return {
        'id': name, 'name': name, 'x': x, 'y': 0, 'width': 0.5, 'height': 1,
        'monitor_motion': False, 'monitor_objects': True,
        'object_rules': [{
            'label': 'cat', 'enabled': True, 'record_on_detect': record, 'min_confidence': 0.5,
            'alert_schedules': [{'push_enabled': True}] if alert else [],
        }],
    }


CAT_LEFT = {'x': 0.1, 'y': 0.6, 'width': 0.1, 'height': 0.1}
CAT_RIGHT = {'x': 0.8, 'y': 0.6, 'width': 0.1, 'height': 0.1}


@pytest.mark.parametrize(('post', 'step', 'again'), [(15, 45, 40), (15, 45, 20), (30, 60, 50), (60, 30, 50), (0, 0, 4)])
def test_a_second_sighting_soon_after_the_first_is_always_recorded(tmp_path, monkeypatch, post, step, again):
    """A cat seen once, then again before it is forgotten, is no new event: the
    first clip must still be open, or the second sighting is never recorded."""
    config = {'pre_event_seconds': 0, 'post_event_seconds': post,
              'extension_step_seconds': step, 'max_clip_seconds': 300, 'continuous': False}
    _state, see, covered, clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('yard', 0, True)], CAT_LEFT)
    assert see(0) is not None
    see(again)
    assert covered(again)
    assert len(clips) == 1


def test_an_object_gone_longer_than_the_step_still_starts_a_new_clip(tmp_path, monkeypatch):
    config = {'pre_event_seconds': 0, 'post_event_seconds': 15,
              'extension_step_seconds': 45, 'max_clip_seconds': 300, 'continuous': False}
    _state, see, covered, clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('yard', 0, True)], CAT_LEFT)
    see(0)
    assert see(50) is not None
    assert covered(50) and not covered(47)
    assert len(clips) == 2


def test_a_cat_first_seen_where_nothing_records_is_recorded_once_it_reaches_a_zone_that_does(tmp_path, monkeypatch):
    """Already on record, so not a new event, but no clip has ever held it."""
    config = {'pre_event_seconds': 0, 'post_event_seconds': 30,
              'extension_step_seconds': 30, 'max_clip_seconds': 300, 'continuous': False}
    state, see, covered, clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('path', 0, False), _zone('yard', 0.5, True)], CAT_LEFT)
    first = see(0)
    assert first is not None and clips == []
    assert see(2) is None and clips == []
    entered = see(4, CAT_RIGHT)
    assert covered(4) and len(clips) == 1
    assert [a for a in state.database.alerts(limit=20) if a['event_id'] == entered] == [], 'the same cat: no second alert'
    assert see(6, CAT_RIGHT) is None
    assert len(clips) == 1


def test_a_cat_first_seen_where_nothing_alerts_alerts_once_when_it_reaches_a_zone_that_does(tmp_path, monkeypatch):
    """Already on record, so not a new object, but nobody was told about it."""
    config = {'pre_event_seconds': 0, 'post_event_seconds': 30,
              'extension_step_seconds': 30, 'max_clip_seconds': 300, 'continuous': False}
    state, see, _covered, clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('path', 0, True, alert=False), _zone('yard', 0.5, True)], CAT_LEFT)

    def alerted():
        return [row['event_id'] for row in state.database.alerts(limit=20)]

    first = see(0)
    assert first is not None and alerted() == []
    assert see(2) is None
    entered = see(4, CAT_RIGHT)
    assert entered is not None and alerted() == [entered]
    assert state.database.get_event(entered)['recording_id'] == state.database.get_event(first)['recording_id']
    assert len(clips) == 1, 'the same visit stays in the same clip'
    # Staying, or going back and forth, is still the same visit.
    for at, where in ((6, CAT_RIGHT), (8, CAT_LEFT), (10, CAT_RIGHT)):
        assert see(at, where) is None
    assert alerted() == [entered]


def test_a_cat_that_alerted_does_not_alert_again_in_the_next_alert_zone(tmp_path, monkeypatch):
    config = {'pre_event_seconds': 0, 'post_event_seconds': 30,
              'extension_step_seconds': 30, 'max_clip_seconds': 300, 'continuous': False}
    state, see, _covered, _clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('path', 0, True), _zone('yard', 0.5, True)], CAT_LEFT)
    first = see(0)
    assert see(2, CAT_RIGHT) is None
    assert [row['event_id'] for row in state.database.alerts(limit=20)] == [first]


def test_a_cat_covered_by_a_co_presence_alert_does_not_alert_when_the_cover_ends(tmp_path, monkeypatch):
    config = {'pre_event_seconds': 0, 'post_event_seconds': 30,
              'extension_step_seconds': 30, 'max_clip_seconds': 300, 'continuous': False}
    state, see, _covered, _clips = _pipeline(
        tmp_path, monkeypatch, config, [_zone('yard', 0, True)], CAT_LEFT)
    monitor = _m().live_monitor
    uncovered = monitor.suppress_co_presence_object_detections
    monkeypatch.setattr(monitor, 'suppress_co_presence_object_detections', lambda _camera, _detections: [])
    assert see(0) is not None
    monkeypatch.setattr(monitor, 'suppress_co_presence_object_detections', uncovered)
    assert see(2) is None
    assert state.database.alerts(limit=20) == []
