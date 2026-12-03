"""API integration tests: live-stream detection queue and its record-on-detection behaviour.

Split out of the former monolithic tests/test_api.py; the shared harness
(LocalClient, _load_app, _server, _login, _setup_admin, …) lives in
tests/support.py.
"""
import threading
import time

import pytest

from tests.support import LocalClient, _load_app, _login, _m, _server, _setup_admin, _zone_camera_settings


def test_live_status_preserves_best_object_confidence_for_vision_card(tmp_path, monkeypatch):
    """Live status keeps confidence available even when the UI falls back to labels."""
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.detection_status as detection_status

    main._state.live_detection_status.clear()
    detection_status.update_live_detection_status(
        'camera-1',
        state='checked',
        detected_labels=['person'],
        detections=[
            {'label': 'person', 'confidence': 0.71},
            {'label': 'person', 'confidence': 0.86},
        ],
    )

    payload = detection_status.live_detection_status_payload('camera-1')
    assert payload['detection_confidences'] == {'person': 0.86}


def test_live_status_strips_internal_memo_and_stays_json_encodable(tmp_path, monkeypatch):
    """The live payload must survive FastAPI serialisation even when the live
    pipeline has stamped its internal, tuple-keyed memo dicts onto the very
    detection objects handed to the status store.

    Regression: ``_zone_match_memo`` / ``_rule_match_memo`` are keyed by tuples;
    FastAPI's ``jsonable_encoder`` turns a tuple key into a list and then uses
    it as a dict key -> ``TypeError: unhashable type: 'list'`` -- crashing
    ``/api/live/detection-status``. The store must drop internal ``_``-prefixed
    fields while preserving the real ones the live overlay renders.
    """
    from fastapi.encoders import jsonable_encoder

    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.detection_status as detection_status

    main._state.live_detection_status.clear()
    detection_status.update_live_detection_status(
        'camera-1',
        state='checked',
        detected_labels=['cat'],
        detections=[
            {
                'label': 'cat',
                'confidence': 0.88,
                'box': {'x': 0.1, 'y': 0.2, 'width': 0.1, 'height': 0.1},
                'motion_state': 'moving',
                'track_id': 7,
                # Exactly what the zone/rule memoisation stamps in production.
                '_zone_match_memo': {('porch', 0.1, 0.2, 0.1, 0.1): True},
                '_rule_match_memo': {(id(object()), 'alert', 'cat', 0.88): ['Porch']},
            },
        ],
    )

    payload = detection_status.live_detection_status_payload('camera-1')
    detection = payload['detections'][0]
    # Internal stamps are gone...
    assert '_zone_match_memo' not in detection
    assert '_rule_match_memo' not in detection
    # ...and the real fields the overlay needs survive.
    assert detection['label'] == 'cat'
    assert detection['motion_state'] == 'moving'
    assert detection['track_id'] == 7
    assert detection['box'] == {'x': 0.1, 'y': 0.2, 'width': 0.1, 'height': 0.1}
    # The whole payload now round-trips through FastAPI's encoder (the crash site).
    assert jsonable_encoder(payload)


def test_live_payload_exposes_face_detection_state_and_detections(tmp_path, monkeypatch):
    """The live detection-status payload carries the face pass state and its
    detections so the live page's Faces lane can render identity + confidence."""
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.detection_status as detection_status

    main._state.live_detection_status.clear()
    detection_status.update_live_detection_status(
        'camera-1',
        state='checked',
        detected_labels=['face', 'person'],
        detections=[
            {'label': 'face', 'confidence': 0.91, 'recognized': True, 'person_name': 'Alice'},
            {'label': 'face', 'confidence': 0.77, 'recognized': True, 'person_name': None},
            {'label': 'person', 'confidence': 0.64},
        ],
    )

    payload = detection_status.live_detection_status_payload('camera-1')
    assert isinstance(payload['face_enabled'], bool)
    assert isinstance(payload['face_model_loaded'], bool)
    faces = [d for d in payload['detections'] if d['label'] == 'face']
    assert len(faces) == 2
    assert faces[0]['person_name'] == 'Alice'
    # Best-confidence map preserves the face scores for the live page.
    assert payload['detection_confidences']['face'] == 0.91


def test_live_object_status_reports_below_threshold_reason(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    from app.live_monitor import _below_threshold_object_reason

    reason = _below_threshold_object_reason(
        [{'label': 'person', 'confidence': 0.42, 'box': {'x': 0.2, 'y': 0.2, 'width': 0.2, 'height': 0.2}}],
        [{
            'id': 'porch',
            'x': 0,
            'y': 0,
            'width': 1,
            'height': 1,
            'monitor_objects': True,
            'object_rules': [{'label': 'person', 'min_confidence': 0.5, 'enabled': True}],
        }],
    )

    assert reason == {
        'code': 'below_threshold',
        'label': 'person',
        'confidence': 0.42,
        'threshold': 0.5,
    }


def test_live_snapshot_queues_foreground_detection_frame(monkeypatch):
    """The live snapshot path supplies frames when background detection is off."""
    import app.api.live_router as live_router
    import app.live_monitor as live_monitor

    captured = []
    monkeypatch.setattr(
        live_monitor,
        'queue_live_stream_alerts',
        lambda image, frame, settings, **kwargs: captured.append((image, frame, settings, kwargs)),
    )

    settings = {'id': 'camera-1', 'width': 1920, 'height': 1080}
    live_router._queue_detection_snapshot(
        settings,
        b'jpeg-frame',
        captured_ts=123.5,
        width=640,
        height=360,
    )

    assert captured == [(
        b'jpeg-frame',
        {
            'frame_number': 0,
            'timestamp': 123.5,
            'width': 640,
            'height': 360,
        },
        settings,
        {'allow_when_background_enabled': True},
    )]


def test_scaled_snapshot_cache_is_bounded_by_width_step(monkeypatch):
    """One viewer walking every width must not grow the shared downscale cache.

    ``/api/live/snapshot`` is reachable by any signed-in viewer and its cache
    key is the requested width, so an unquantised width let a single client
    pin thousands of full-frame JPEGs per camera (and force a resize + encode
    for each). Widths are rounded down to a step and the cache is capped.
    """
    import app.api.live_router as live_router
    import app.live_snapshot as live_snapshot

    rendered: list[int] = []

    def fake_render(_image_bytes, _detections, *, max_width=None):
        rendered.append(max_width)
        return b'frame:%d' % max_width

    monkeypatch.setattr(live_snapshot, 'render_live_snapshot_jpeg_overlay', fake_render)
    live_router._scaled_snapshots.clear()
    try:
        # Widths in the same step share one downscale, which is never wider
        # than the requested width.
        first = live_router._scaled_snapshot('camera-1', b'frame', 1.0, 500)
        again = live_router._scaled_snapshot('camera-1', b'frame', 1.0, 480)
        assert first == again == b'frame:480'
        assert live_router._scaled_snapshot('camera-1', b'frame', 1.0, 100) == b'frame:160'
        assert rendered == [480, 160]

        for width in range(160, 3841):
            live_router._scaled_snapshot('camera-1', b'frame', 2.0, width)
        assert len(rendered) == 2 + 24  # one per 160-px step, not one per width
        assert len(live_router._scaled_snapshots) == 24

        # The hard cap still holds when several cameras together exceed it.
        for index in range(3):
            for width in range(160, 3841, 160):
                live_router._scaled_snapshot(f'camera-{index}', b'frame', 3.0, width)
        assert len(live_router._scaled_snapshots) == live_router._SCALED_SNAPSHOT_CACHE_LIMIT
    finally:
        live_router._scaled_snapshots.clear()


def test_live_stream_detection_queue_runs_in_background_and_deduplicates(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    started = threading.Event()
    release = threading.Event()

    class SlowDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None
        calls = 0

        def detect_image(self, _image_bytes, confidence=None):
            self.calls += 1
            started.set()
            release.wait(timeout=2)
            return []

    detector = SlowDetector()
    monkeypatch.setattr(main._state, 'detector', detector)
    main._state.live_detection_last_checked.clear()
    main._state.active_live_detection_cameras.clear()
    # queue_live_stream_alerts is the frontend-triggered path and only runs detection
    # when background_detection_enabled=False (otherwise the background monitor handles it).
    main.database.set_setting('live', {'background_detection_enabled': False}, main.utc_now())
    settings = {'id': 'camera-1', 'name': 'Front Door', 'detection': {'zones': []}}

    mods.live_monitor.queue_live_stream_alerts(b'jpeg-frame-1', {'width': 1280, 'height': 720}, settings)
    assert started.wait(timeout=2)
    mods.live_monitor.queue_live_stream_alerts(b'jpeg-frame-2', {'width': 1280, 'height': 720}, settings)

    assert detector.calls == 1
    assert 'camera-1' in main._state.active_live_detection_cameras

    release.set()
    deadline = time.time() + 2
    while 'camera-1' in main._state.active_live_detection_cameras and time.time() < deadline:
        time.sleep(0.01)
    assert 'camera-1' not in main._state.active_live_detection_cameras


def test_live_stream_detection_without_alert_rule_does_not_record_by_default(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [
                {
                    'label': 'person',
                    'confidence': 0.91,
                    'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360},
                }
            ]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    # The JPEG frame fails the motion gate (diff mask None), so every
    # detection is classified 'still'. This test is about recording rules,
    # not the still/moving filter: keep the historical any default.
    main.database.set_setting('objects', {'default_mode': 'any', 'labels': {}, 'still_alerts': {}}, main.utc_now())

    event_id = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame',
        {'width': 1280, 'height': 720},
        {
            'id': 'camera-1',
            'name': 'Front Door',
            'detection': {
                'zones': [
                    {'id': 'porch', 'name': 'Porch', 'x': 0, 'y': 0, 'width': 1, 'height': 1, 'monitor_motion': True, 'monitor_objects': True},
                ],
            },
            'recording': {'continuous': False},
        },
    )

    assert event_id is not None
    event = main.database.get_event(event_id)
    assert event['recording_status'] == 'none'
    status = mods.detection_status.live_detection_status_payload('camera-1')
    assert status['state'] == 'checked'
    assert status['recording_state'] == 'skipped'
    assert 'waiting for an enabled alert rule' in status['recording_reason']


def _detect_frame_with_objects_setting(tmp_path, monkeypatch, objects_setting, detections):
    """Run one live detection cycle against the given ``objects`` setting.

    Returns ``(event_id, status_payload)``. Uses a JPEG-byte frame so the
    motion gate fails closed (diff mask ``None``) and every detection is
    classified as **still** -- which is exactly what the still/moving filter
    needs to prove it drops (or keeps) still subjects.
    """
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return detections

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    main.database.set_setting('objects', objects_setting, main.utc_now())

    event_id = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame',
        {'width': 1280, 'height': 720},
        {
            'id': 'camera-1',
            'name': 'Front Door',
            'detection': {'zones': []},
        },
    )
    status = mods.detection_status.live_detection_status_payload('camera-1')
    return event_id, status


def test_normalize_detection_boxes_discards_malformed_rows(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    from app.zone_detection import normalize_detection_boxes_for_frame

    detections = normalize_detection_boxes_for_frame([
        {'label': 'person', 'confidence': 0.9, 'box': {'x': float('nan'), 'y': 0, 'width': 1, 'height': 1}},
        {'label': 'person', 'confidence': 0.8, 'box': {'x': -10, 'y': -10, 'width': 200, 'height': 200}},
    ], {'width': 100, 'height': 100})
    assert len(detections) == 1
    assert detections[0]['box'] == {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0}


def test_live_stream_moving_only_setting_drops_still_person(tmp_path, monkeypatch):
    """A 'moving only' person must not create an event for a still subject."""
    event_id, status = _detect_frame_with_objects_setting(
        tmp_path, monkeypatch,
        {'default_mode': 'any', 'labels': {'person': 'moving'}},
        [{'label': 'person', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}],
    )
    assert event_id is None
    # Dropped from every rule; only shown on the live view, tagged still.
    assert [(d['label'], d['motion_state']) for d in status['detections']] == [('person', 'still')]
    assert 'person' not in status.get('detected_labels', [])


def test_live_stream_still_only_setting_keeps_still_person(tmp_path, monkeypatch):
    """A 'still only' person fires normally for a still subject."""
    event_id, status = _detect_frame_with_objects_setting(
        tmp_path, monkeypatch,
        {'default_mode': 'any', 'labels': {'person': 'still'}},
        [{'label': 'person', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}],
    )
    assert event_id is not None
    assert [detection['label'] for detection in status['detections']] == ['person']
    # The kept detection carries its classification so the live overlay can tag it.
    assert status['detections'][0]['motion_state'] == 'still'


def test_second_car_in_view_with_the_first_gets_its_own_event(tmp_path, monkeypatch):
    """A second car entering while the first is still in view raises its own
    event once the higher count holds for two sightings; the two cars staying
    raise nothing more, and neither does the count dropping back and rising
    again (they were already seen together)."""
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    car_a = {'label': 'car', 'confidence': 0.93, 'box': {'x': 100, 'y': 300, 'width': 320, 'height': 200}}
    car_b = {'label': 'car', 'confidence': 0.93, 'box': {'x': 800, 'y': 300, 'width': 320, 'height': 200}}
    frames = iter([[car_a], [car_a, car_b], [car_a, car_b], [car_a, car_b], [car_a], [car_a, car_b], [car_a, car_b]])

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [dict(d, box=dict(d['box'])) for d in next(frames)]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    main.database.set_setting('objects', {'default_mode': 'any', 'labels': {}, 'still_alerts': {}}, main.utc_now())
    settings = {
        'id': 'camera-1',
        'name': 'Driveway',
        'detection': {'zones': []},
        'recording': {'continuous': False},
    }
    main._state.live_event_presence.clear()
    with main._state._object_tracks_lock:
        main._state._object_tracks.pop('camera-1', None)

    def run():
        # enforce_interval=False: the cycles run back-to-back inside the 0.5s
        # detection interval, which would otherwise drop them.
        return mods.live_monitor.process_live_stream_alerts(b'jpeg', {'width': 1280, 'height': 720}, settings, enforce_interval=False)

    try:
        event1 = run()
        assert event1 is not None
        assert run() is None, 'a single sighting of a second box is not confirmed yet'
        event2 = run()
        assert event2 is not None and event2 != event1, 'the second car gets its own event'
        assert run() is None, 'both cars staying raise nothing more'
        assert run() is None
        assert run() is None and run() is None, 'two cars again: already seen together'
    finally:
        main._state.live_event_presence.clear()
        with main._state._object_tracks_lock:
            main._state._object_tracks.pop('camera-1', None)


@pytest.mark.parametrize(
    'capture_state',
    ['capped', 'frozen', 'missing-capped', 'missing-ended', 'record-off', 'no-stream'],
)
def test_continuing_track_rolls_over_at_max_clip_without_waiting_for_cooldown(tmp_path, monkeypatch, capture_state):
    """PR #452 covers fresh events, but the SAME track takes the debounce path.

    With no capture running, only a clip cut at its Max Clip ceiling rolls
    over: after one that ended normally the cooldown suppresses the duplicate
    (``missing-ended``), or every flicker of a lingering object - a parked car
    misread as moving - opened a new event each clip length."""
    from datetime import datetime, timezone

    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.utils
    mods = _m()
    camera = 'ceiling-cam'
    now = time.time()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, _image, confidence=None):
            return [{'label': 'person', 'confidence': 0.93,
                     'box': {'x': 0.2, 'y': 0.2, 'width': 0.1, 'height': 0.3}}]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, main.utc_now())
    main.database.set_setting('objects', {'default_mode': 'any'}, main.utc_now())
    config = {'pre_event_seconds': 0, 'post_event_seconds': 5,
              'extension_step_seconds': 5, 'max_clip_seconds': 10, 'continuous': False}
    monkeypatch.setattr(main._state, 'camera_event_recording_config', lambda _cfg: config)
    monkeypatch.setattr(app.utils, 'build_stream_url', lambda _cfg: 'rtsp://example/stream')
    monkeypatch.setattr(mods.live_monitor, 'zone_record_on_detect', lambda *_a: True)
    old_id = main.database.add_recording(
        event_id=None, camera_id=camera,
        started_at=datetime.fromtimestamp(now - 10, timezone.utc).isoformat(),
        ended_at=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        duration_seconds=10, file_path=str(tmp_path / 'capped.mp4'),
        thumbnail_path=None, source='rtsp', created_at=main.utc_now(),
    )
    old_session = {'recording_id': old_id, 'start_capture_ts': now - 10,
                   'capture_deadline_ts': now, 'max_capture_deadline_ts': now}
    main._state.active_rtsp_recordings[camera] = old_session
    monkeypatch.setattr(main._state, 'last_rtsp_capture_capped', {})
    settings = {'id': camera, 'name': 'Long event', 'detection': {'zones': []}}
    started = []

    def start_follow_on(*_args, **kwargs):
        started.append(kwargs['recording_id'])
        main._state.active_rtsp_recordings[camera] = {
            'recording_id': kwargs['recording_id'], 'start_capture_ts': now,
            'capture_deadline_ts': now + 5, 'max_capture_deadline_ts': now + 10,
        }

    monkeypatch.setattr(mods.recording_extension, 'start_rtsp_recording_capture', start_follow_on)
    try:
        # Seed the same track and both cooldown clocks with an earlier event.
        first = mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': now - 6, 'width': 1280, 'height': 720},
            settings, enforce_interval=False,
        )
        assert first is not None
        assert main.database.get_event(first)['recording_id'] == old_id
        if capture_state == 'frozen':
            old_session['deadline_frozen'] = True
        elif capture_state in {'missing-capped', 'missing-ended'}:
            main._state.active_rtsp_recordings.pop(camera)
            main._state.last_rtsp_capture_capped[camera] = capture_state == 'missing-capped'
        elif capture_state == 'record-off':
            monkeypatch.setattr(mods.live_monitor, 'zone_record_on_detect', lambda *_a: False)
        elif capture_state == 'no-stream':
            monkeypatch.setattr(app.utils, 'build_stream_url', lambda _cfg: '')
        second = mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': now + 0.1, 'width': 1280, 'height': 720},
            settings, enforce_interval=False,
        )
        if capture_state in {'record-off', 'no-stream', 'missing-ended'}:
            assert second is None
            assert started == []
            return
        assert second is not None, 'ongoing track must roll over even while debounced'
        assert started == [main.database.get_event(second)['recording_id']]
        assert started[0] != old_id
        assert old_session['capture_deadline_ts'] == pytest.approx(now)
        # A covered cycle still debounces, not a fresh clip/event per frame.
        third = mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': now + 0.1, 'width': 1280, 'height': 720},
            settings, enforce_interval=False,
        )
        assert third is None
        assert len(started) == 1
    finally:
        main._state.active_rtsp_recordings.pop(camera, None)
        main._state.live_event_presence.pop(camera, None)
        main._state._object_tracks.pop(camera, None)


def test_cat_return_in_the_same_recording_is_new_and_a_person_still_fires(tmp_path, monkeypatch):
    """A cat that comes back to the same footage is a new sighting.

    Gone longer than the absence window - even while the clip it was in still
    captures and under a new track id - it raises a new event, so its alert
    (and AI verification) runs again. A person walking into the same footage
    still gets its own event (and only the person's alert) on that clip.
    """
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.utils
    mods = _m()
    camera = 'yard-cam'
    now = time.time()
    cycle = {'n': 0}
    cat_far = {'label': 'cat', 'confidence': 0.9, 'box': {'x': 0.05, 'y': 0.6, 'width': 0.1, 'height': 0.1}}
    cat_near = {'label': 'cat', 'confidence': 0.9, 'box': {'x': 0.8, 'y': 0.6, 'width': 0.1, 'height': 0.1}}
    person = {'label': 'person', 'confidence': 0.93, 'box': {'x': 0.4, 'y': 0.2, 'width': 0.1, 'height': 0.3}}
    frames = [[cat_far], [cat_near], [cat_near, person], [cat_near, person]]

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, _image, confidence=None):
            cycle['n'] += 1
            return [dict(d, box=dict(d['box'])) for d in frames[min(cycle['n'], len(frames)) - 1]]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, main.utc_now())
    main.database.set_setting('objects', {'default_mode': 'any'}, main.utc_now())
    config = {'pre_event_seconds': 0, 'post_event_seconds': 5,
              'extension_step_seconds': 5, 'max_clip_seconds': 120, 'continuous': False}
    monkeypatch.setattr(main._state, 'camera_event_recording_config', lambda _cfg: config)
    monkeypatch.setattr(app.utils, 'build_stream_url', lambda _cfg: 'rtsp://example/stream')
    monkeypatch.setattr(mods.live_monitor, 'zone_record_on_detect', lambda *_a: True)
    started = []

    def start_capture(*_args, **kwargs):
        started.append(kwargs['recording_id'])
        main._state.active_rtsp_recordings[camera] = {
            'recording_id': kwargs['recording_id'], 'start_capture_ts': now,
            'capture_deadline_ts': now + 5, 'max_capture_deadline_ts': now + 120,
        }

    monkeypatch.setattr(mods.recording_extension, 'start_rtsp_recording_capture', start_capture)
    settings = {'id': camera, 'name': 'Backyard', 'detection': {'zones': [{
        'id': 'yard', 'name': 'Yard', 'x': 0, 'y': 0, 'width': 1, 'height': 1,
        'monitor_motion': False, 'monitor_objects': True,
        'object_rules': [
            {'label': label, 'enabled': True, 'record_on_detect': True, 'min_confidence': 0.5, 'alert_schedules': [{'push_enabled': True}]}
            for label in ('cat', 'person')
        ],
    }]}}

    def run():
        return mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': now, 'width': 1280, 'height': 720},
            settings, enforce_interval=False,
        )

    def alert_labels(event_id):
        return sorted(row['label'] for row in main.database.alerts(limit=50) if row['event_id'] == event_id)

    main._state.active_rtsp_recordings.pop(camera, None)
    main._state._object_tracks.pop(camera, None)
    try:
        cat_event = run()
        assert cat_event is not None
        assert alert_labels(cat_event) == ['cat']
        assert len(started) == 1
        recording_id = started[0]
        # The cat comes back after being out of sight longer than the absence
        # window (and under a new track id) while the clip it was in still
        # captures: a new sighting, so a new event with its own alert, linked
        # to the same clip (no second capture is started).
        with main._state.live_event_presence_lock:
            main._state.live_event_presence[camera]['cat']['last_seen'] = now - 600
        main._state._object_tracks.pop(camera, None)
        return_event = run()
        assert return_event is not None and return_event != cat_event
        assert main.database.get_event(return_event)['recording_id'] == recording_id
        assert len(started) == 1
        assert alert_labels(return_event) == ['cat'], 'the return is alerted (and verified) again'
        # A person enters the cat's footage: its own event, same recording.
        person_event = run()
        assert person_event is not None and person_event != cat_event
        assert main.database.get_event(person_event)['recording_id'] == recording_id
        assert len(started) == 1
        assert alert_labels(person_event) == ['person'], 'the cat already alerted; only the person is new'
        # Both in view, both already on record.
        assert run() is None
        # Once the clip has ended and the cat has been gone past the window,
        # it is new footage: a new cat event.
        main._state.active_rtsp_recordings.pop(camera)
        with main._state.live_event_presence_lock:
            for entry in main._state.live_event_presence[camera].values():
                entry['last_seen'] = now - 600
        frames.append([cat_near])
        cycle['n'] = len(frames) - 1
        assert run() is not None
        assert len(started) == 2
    finally:
        main._state.active_rtsp_recordings.pop(camera, None)
        main._state.live_event_presence.pop(camera, None)
        main._state._object_tracks.pop(camera, None)


def test_dropped_detections_are_kept_with_their_reason_for_the_detection_log(tmp_path, monkeypatch):
    """A recording's track also says what each cycle threw away and why, so a
    missed object can be explained from the recording (the person behind the
    bush: a rule minimum of 0.65 against a 0.55 detection)."""
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [
                {'label': 'person', 'confidence': 0.55, 'box': {'x': 0.70, 'y': 0.30, 'width': 0.05, 'height': 0.20}},
                {'label': 'car', 'confidence': 0.90, 'box': {'x': 0.10, 'y': 0.40, 'width': 0.20, 'height': 0.15}},
                # Not watched by this camera: never logged, however it is dropped.
                {'label': 'potted plant', 'confidence': 0.80, 'box': {'x': 0.50, 'y': 0.60, 'width': 0.10, 'height': 0.10}},
            ]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, main.utc_now())
    # JPEG-byte frames carry no diff mask, so every detection reads still.
    main.database.set_setting('objects', {'default_mode': 'moving', 'labels': {'person': 'any'}}, main.utc_now())
    settings = _zone_camera_settings([
        {'label': 'person', 'enabled': True, 'min_confidence': 0.65, 'alert_schedules': [{'push_enabled': True}]},
        {'label': 'car', 'enabled': True, 'min_confidence': 0.5, 'alert_schedules': [{'push_enabled': True}]},
    ])
    main._state.live_detection_history.pop('camera-1', None)
    before = time.time() - 1
    mods.live_monitor.process_live_stream_alerts(b'frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False)
    track = mods.detection_state.build_track_from_live_history('camera-1', before, time.time() + 1)
    assert track is not None
    sample = track[-1]
    # Nothing kept; the still car rides along display-only for playback (an
    # unwatched label never does).
    assert [(d['label'], d.get('display_only')) for d in sample['detections']] == [('car', True)]
    reasons = {item['label']: item['reason'] for item in sample['dropped']}
    assert reasons == {
        'person': 'Below the person rule minimum (0.65)',
        'car': 'Judged still (no mask); car is set to Moving Only',
    }
    assert {item['label']: item['confidence'] for item in sample['dropped']} == {'person': 0.55, 'car': 0.9}


def test_live_stream_default_any_mode_annotates_motion_state(tmp_path, monkeypatch):
    """Even with no restricted labels, detections carry a moving/still tag."""
    event_id, status = _detect_frame_with_objects_setting(
        tmp_path, monkeypatch,
        {'default_mode': 'any', 'labels': {}},
        [{'label': 'person', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}],
    )
    assert event_id is not None
    assert [detection['label'] for detection in status['detections']] == ['person']
    assert status['detections'][0]['motion_state'] == 'still'  # no diff mask on a JPEG-byte frame


def test_live_stream_still_alert_fires_once_streak_crosses_threshold(tmp_path, monkeypatch):
    """A 'still for N minutes' label alerts after N minutes of continuous stillness.

    Uses a JPEG-byte frame (no diff mask -> every detection is 'still') and a
    fake clock inside app.object_settings so the streak can be aged by six
    minutes between two cycles. The dwell event must bypass the presence gate
    (the person has been in view all along, so it is not new) and carry the
    still-alert marker into the event.
    """
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.object_settings as object_settings
    mods = _m()

    class FakeTime:
        current = 1000.0

        @classmethod
        def time(cls):
            return cls.current

    monkeypatch.setattr(object_settings, 'time', FakeTime)

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [{'label': 'person', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    main.database.set_setting('objects', {'default_mode': 'any', 'still_alerts': {'person': 5}}, main.utc_now())

    settings = {'id': 'camera-1', 'name': 'Front Door', 'detection': {'zones': []}}

    # Cycle 1 starts the still streak; it is a normal person event, no dwell marker.
    # enforce_interval=False so the 0.5s interval gate cannot swallow the
    # back-to-back test cycles.
    event1 = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False,
    )
    assert event1 is not None
    status1 = mods.detection_status.live_detection_status_payload('camera-1')
    assert status1['detections'][0]['motion_state'] == 'still'
    assert not any(d.get('still_alert') for d in status1['detections'])

    # Advance six minutes: cycle 2 crosses the 5-minute threshold -> dwell alert.
    FakeTime.current = 1000.0 + 6 * 60
    event2 = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False,
    )
    status2 = mods.detection_status.live_detection_status_payload('camera-1')
    assert event2 is not None, f"cycle 2 status: {status2}"
    assert event2 != event1
    event2_data = main.database.get_event(event2)
    dwell_dets = [d for d in (event2_data.get('detections') or []) if d.get('still_alert')]
    assert len(dwell_dets) == 1
    assert dwell_dets[0]['label'] == 'person'
    assert dwell_dets[0]['still_alert_minutes'] == 5

    # The alert history carries the named dwell rule.
    alerts = main.database.alerts(limit=50)
    assert any('Still for 5 min' in str(alert.get('rule_name') or '') for alert in alerts)

    # A third cycle while still does not re-fire (one alert per streak).
    FakeTime.current = 1000.0 + 30 * 60
    event3 = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False,
    )
    assert event3 is None  # still the same person, and the streak already alerted


def test_dwell_alert_keeps_its_zone_rule_alert_for_delivery(tmp_path, monkeypatch):
    """A dwell on an object already on record still carries the matching zone
    rule's alert (its email/push delivery), though the object itself is not new."""
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    import app.object_settings as object_settings
    mods = _m()

    class FakeTime:
        current = 1000.0

        @classmethod
        def time(cls):
            return cls.current

    monkeypatch.setattr(object_settings, 'time', FakeTime)

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [{'label': 'person', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main._state.live_event_presence.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    main.database.set_setting('objects', {'default_mode': 'any', 'still_alerts': {'person': 5}}, main.utc_now())
    settings = _zone_camera_settings([
        {'label': 'person', 'enabled': True, 'min_confidence': 0.5, 'alert_schedules': [{'push_enabled': True}]},
    ])

    def run():
        return mods.live_monitor.process_live_stream_alerts(
            b'jpeg-frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False,
        )

    def rule_names(event_id):
        return {row['rule_name'] for row in main.database.alerts(limit=50) if row['event_id'] == event_id}

    try:
        first = run()
        assert first is not None
        assert rule_names(first) == {'Front Door / Full Frame / person'}
        FakeTime.current = 1000.0 + 6 * 60
        dwell = run()
        assert dwell is not None
        names = rule_names(dwell)
        assert any(name.startswith('Still for 5 min') for name in names)
        assert 'Front Door / Full Frame / person' in names, 'the dwell keeps its zone rule alert'
    finally:
        main._state.live_event_presence.clear()


def test_live_stream_default_moving_mode_applies_to_all_labels(tmp_path, monkeypatch):
    """A global 'moving only' default filters every label without an override."""
    event_id, status = _detect_frame_with_objects_setting(
        tmp_path, monkeypatch,
        {'default_mode': 'moving', 'labels': {}},
        [{'label': 'car', 'confidence': 0.91, 'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360}}],
    )
    assert event_id is None
    # Dropped from every rule; only shown on the live view, tagged still.
    assert [(d['label'], d['motion_state']) for d in status['detections']] == [('car', 'still')]


def test_live_stream_detection_saves_only_allowed_zone_object_labels(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [
                {
                    'label': 'person',
                    'confidence': 0.91,
                    'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360},
                },
                {
                    'label': 'suitcase',
                    'confidence': 0.88,
                    'box': {'x': 500, 'y': 120, 'width': 180, 'height': 220},
                },
            ]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    # The JPEG frame fails the motion gate (diff mask None), so every
    # detection is classified 'still'. This test is about zone label
    # filtering, not the still/moving filter: keep the historical any default.
    main.database.set_setting('objects', {'default_mode': 'any', 'labels': {}, 'still_alerts': {}}, main.utc_now())

    event_id = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame',
        {'width': 1280, 'height': 720},
        {
            'id': 'camera-1',
            'name': 'Front Door',
            'detection': {
                'zones': [
                    {
                        'id': 'porch',
                        'name': 'Porch',
                        'x': 0,
                        'y': 0,
                        'width': 1,
                        'height': 1,
                        'monitor_motion': False,
                        'monitor_objects': True,
                        'object_labels': ['person', 'cat'],
                    },
                ],
            },
        },
    )

    assert event_id is not None
    event = main.database.get_event(event_id)
    assert [detection['label'] for detection in event['detections']] == ['person']
    status = mods.detection_status.live_detection_status_payload('camera-1')
    assert [detection['label'] for detection in status['detections']] == ['person']


def test_live_stream_camera_continuous_recording_records_without_alert_rule(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.main as main
    mods = _m()

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, image_bytes, confidence=None):
            return [
                {
                    'label': 'person',
                    'confidence': 0.91,
                    'box': {'x': 64, 'y': 72, 'width': 320, 'height': 360},
                }
            ]

    monkeypatch.setattr(main._state, 'detector', FakeDetector())
    main._state.live_detection_last_checked.clear()
    main.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx', 'labels_path': 'models/coco.names'}, main.utc_now())
    # The JPEG frame fails the motion gate (diff mask None), so every
    # detection is classified 'still'. This test is about continuous
    # recording, not the still/moving filter: keep the historical any default.
    main.database.set_setting('objects', {'default_mode': 'any', 'labels': {}, 'still_alerts': {}}, main.utc_now())

    event_id = mods.live_monitor.process_live_stream_alerts(
        b'jpeg-frame',
        {'width': 1280, 'height': 720},
        {
            'id': 'camera-1',
            'name': 'Front Door',
            'detection': {
                'zones': [
                    {'id': 'porch', 'name': 'Porch', 'x': 0, 'y': 0, 'width': 1, 'height': 1, 'monitor_motion': True, 'monitor_objects': True},
                ],
            },
            'recording': {'continuous': True},
        },
    )

    assert event_id is not None
    event = main.database.get_event(event_id)
    assert event['recording_status'] == 'linked'
    assert event['recordings'][0]['trigger_type'] == 'continuous'
    status = mods.detection_status.live_detection_status_payload('camera-1')
    assert status['recording_state'] == 'linked'


def _jpeg(width, height):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    ok, encoded = cv2.imencode('.jpg', np.zeros((height, width, 3), dtype=np.uint8))
    assert ok
    return encoded.tobytes()


def _jpeg_width(data):
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')
    return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR).shape[1]


def test_live_snapshot_width_downscales_and_caches_per_frame(monkeypatch):
    """Grid tiles ask for a narrower frame; one encode serves every poll of that frame."""
    import app.api.live_router as live_router
    import app.live_snapshot as live_snapshot

    monkeypatch.setattr(live_router, '_scaled_snapshots', {})
    frame = _jpeg(1920, 1080)
    renders = []
    real_render = live_snapshot.render_live_snapshot_jpeg_overlay
    monkeypatch.setattr(live_snapshot, 'render_live_snapshot_jpeg_overlay',
                        lambda *a, **kw: renders.append(kw) or real_render(*a, **kw))

    small = live_router._scaled_snapshot('camera-1', frame, 10.0, 640)
    assert _jpeg_width(small) == 640 and len(small) < len(frame)
    assert live_router._scaled_snapshot('camera-1', frame, 10.0, 640) is small
    assert len(renders) == 1
    # A new frame is encoded again; no width serves the frame untouched.
    live_router._scaled_snapshot('camera-1', frame, 11.0, 640)
    assert len(renders) == 2
    assert live_router._scaled_snapshot('camera-1', frame, 11.0, None) is frame
    # Never upscaled.
    assert _jpeg_width(live_router._scaled_snapshot('camera-1', _jpeg(320, 180), 12.0, 1280)) == 320


def test_live_snapshot_endpoint_serves_the_requested_width(monkeypatch):
    import app.api.live_router as live_router

    monkeypatch.setattr(live_router, '_scaled_snapshots', {})
    monkeypatch.setattr(live_router, 'require_user', lambda _request: None)
    monkeypatch.setattr(live_router, 'get_camera_config', lambda _cid: {'id': 'camera-1'})
    monkeypatch.setattr(live_router, 'build_stream_url', lambda _config: 'rtsp://camera')
    monkeypatch.setattr(live_router, '_queue_detection_snapshot', lambda *a, **kw: None)
    frame = _jpeg(1920, 1080)

    class Recording:
        def latest_frame_jpeg(self, _camera_id):
            return frame, 42.0

    full = live_router.live_snapshot(None, camera_id='camera-1', width=None, recording_service=Recording())
    assert full.body == frame and full.headers['X-Frame-Timestamp'] == '42.000000'
    tile = live_router.live_snapshot(None, camera_id='camera-1', width=640, recording_service=Recording())
    assert _jpeg_width(tile.body) == 640


@pytest.mark.parametrize('width', [10, 100000, 'wide'])
def test_live_snapshot_rejects_an_unusable_width(tmp_path, monkeypatch, width):
    app, _db = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    client = LocalClient(base_url)
    try:
        _setup_admin(client)
        _login(client)
        status, _headers, _body = client.request(f'/api/live/snapshot?camera_id=camera-1&width={width}')
        assert status == 422
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_live_motion_reseeds_only_when_ingest_process_changes(tmp_path, monkeypatch):
    import numpy as np

    _load_app(tmp_path, monkeypatch)
    import app.live_monitor as lm
    from app import state

    cam = {'id': 'motion-reconnect'}
    now = time.time()
    outcomes = []
    real_detect = lm.detect_frame_motion

    def detect(*args, **kwargs):
        result = real_detect(*args, **kwargs)
        outcomes.append((result[0], result[3]))
        return result

    monkeypatch.setattr(lm, 'detect_frame_motion', detect)

    def process(image, started_at):
        lm.process_live_stream_alerts(
            image, {'timestamp': now, 'ingest_started_at': started_at, 'width': 320, 'height': 240},
            cam, enforce_interval=False,
        )

    first = np.full((240, 320, 3), 45, dtype=np.uint8)
    reconnected = np.full_like(first, 160)
    process(first, now - 2)
    state._motion_confirm_streaks[cam['id']] = {'driveway': 1}
    process(reconnected, now - 1)
    assert outcomes == [(False, 0.0), (False, 0.0)]
    assert not state._motion_confirm_streaks.get(cam['id'])

    moving = reconnected.copy()
    moving[30:150, 50:180] = 230
    process(moving, now - 1)
    assert outcomes[-1][0]


def test_ingest_startup_suppresses_only_near_full_frame_motion(tmp_path, monkeypatch):
    import numpy as np

    _load_app(tmp_path, monkeypatch)
    import app.live_monitor as lm

    now = time.time()
    measured = []
    real_zone_detections = lm.zone_motion_detections

    def zone_detections(settings, confidence, *, diff_mask, **kwargs):
        if 'levels' in kwargs:
            measured.append((confidence, diff_mask is not None))
        return real_zone_detections(settings, confidence, diff_mask=diff_mask, **kwargs)

    monkeypatch.setattr(lm, 'zone_motion_detections', zone_detections)
    full_mask = np.ones((240, 320), dtype=bool)
    local_mask = np.zeros_like(full_mask)
    local_mask[:, :40] = True
    motions = iter([
        (False, 0.0, None, 0.0),
        (True, 1.0, full_mask, 1.0),
        (True, 1.0, local_mask, 0.125),
        (True, 1.0, full_mask, 1.0),
    ])
    monkeypatch.setattr(lm, 'detect_frame_motion', lambda *args, **kwargs: next(motions))
    cam = {'id': 'motion-startup'}
    for offset in (5, 4, 3, 1):
        lm.process_live_stream_alerts(
            b'frame', {'timestamp': now - offset, 'ingest_started_at': now - 8, 'width': 320, 'height': 240},
            cam, enforce_interval=False,
        )

    assert measured == [(0.0, False), (0.0, False), (1.0, True), (1.0, True)]
