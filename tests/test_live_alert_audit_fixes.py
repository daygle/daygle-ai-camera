"""Regression tests for the three live-alert integration audit fixes.

1. **Per-camera detector confidence floor.** ``compute_minimum_rule_confidence``
   with ``camera_settings`` scopes the ONNX floor to that camera's own rules, so
   a low-threshold rule on one camera can no longer drag every camera's floor
   down. A camera with no enabled object rules falls back to the AI-settings
   confidence (motion and face rules are always skipped).

2. **Per-label event debounce.** ``live_event_fresh_labels`` gives each label
   its OWN cooldown window: a fast label can fire its own event while a slower
   label on the same camera is still cooling. Motion-only events after a
   non-motion event keep the short trailing suppression window.

3. **Motion Record/Email/Push independence.** A motion detection is stamped
   ``alert_triggered`` ONLY from the motion rule's own Record flag - an enabled
   Email/Push alert fires the alert but must not silently force a recording
   when Record is off.

The app-level test reuses the ``_load_app`` pattern from ``tests/support.py``
(config.yaml + app-namespace wipe + explicit ``_startup``), while the unit
tests exercise the extracted modules directly. ``import app.main`` is preloaded
at module top to break the circular-import gate (same pattern as
``tests/test_ai_settings.py``).
"""

from __future__ import annotations

import importlib
import sys
import time
from pathlib import Path

import pytest  # noqa: E402  -- used below

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Top-level preload to break the Phase-N circular-import gate (same pattern as
# tests/test_ai_settings.py): populating sys.modules['app.main'] first lets
# sibling app modules resolve their own ``import app.main`` from the cache.
import app.main as app_main  # noqa: E402  -- must precede the imports below
assert app_main is sys.modules["app.main"]
import app.alert_dispatch as _ad  # noqa: E402
from tests.support import _m  # noqa: E402  -- reload-safe app.state handle


# ---------------------------------------------------------------------------
# Finding 1: per-camera detector confidence floor
# ---------------------------------------------------------------------------


def test_min_rule_confidence_camera_scoped(monkeypatch):
    """camera_settings scopes the floor to that camera's OWN rules; the global
    no-camera form still returns the lowest across all cameras."""
    camera_a = {'id': 'cam-a', 'detection': {'zones': [{'id': 'z', 'object_rules': [{'label': 'person', 'min_confidence': 0.35, 'enabled': True}]}]}}
    camera_b = {'id': 'cam-b', 'detection': {'zones': [{'id': 'z', 'object_rules': [{'label': 'person', 'min_confidence': 0.10, 'enabled': True}]}]}}
    monkeypatch.setattr(_ad, 'effective_cameras_config', lambda: [camera_a, camera_b])
    monkeypatch.setattr(_ad, 'effective_ai_config', lambda: {'backend': 'onnx', 'confidence': 0.45, 'model_path': 'fake.onnx'})
    _ad._min_rule_confidence_cache = None
    _ad._per_camera_min_rule_confidence_cache.clear()
    try:
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera_a) == pytest.approx(0.35)
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera_b) == pytest.approx(0.10)
        # The global floor still reflects the lowest across all cameras.
        assert _ad.compute_minimum_rule_confidence() == pytest.approx(0.10)
    finally:
        _ad._min_rule_confidence_cache = None
        _ad._per_camera_min_rule_confidence_cache.clear()


def test_min_rule_confidence_camera_scoped_no_rules(monkeypatch):
    """A camera with no enabled object rules falls back to the AI-settings
    confidence for its own floor (motion rules are skipped too)."""
    monkeypatch.setattr(_ad, 'effective_ai_config', lambda: {'backend': 'onnx', 'confidence': 0.42, 'model_path': 'fake.onnx'})
    camera = {'id': 'cam-c', 'detection': {'zones': [{'id': 'z', 'object_rules': [{'label': 'motion', 'min_confidence': 0.05, 'enabled': True}]}]}}
    _ad._min_rule_confidence_cache = None
    _ad._per_camera_min_rule_confidence_cache.clear()
    try:
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.42)
    finally:
        _ad._min_rule_confidence_cache = None
        _ad._per_camera_min_rule_confidence_cache.clear()


def test_min_rule_confidence_skips_face_rules(monkeypatch):
    """Faces run on the separate face model with its own threshold, so a low
    zone face rule must not lower the object detector's floor."""
    monkeypatch.setattr(_ad, 'effective_ai_config', lambda: {'confidence': 0.45})
    camera = {'id': 'cam-face', 'detection': {'zones': [{'id': 'z', 'object_rules': [
        {'label': 'face', 'min_confidence': 0.0, 'enabled': True},
        {'label': 'person', 'min_confidence': 0.6, 'enabled': True},
    ]}]}}
    _ad._min_rule_confidence_cache = None
    _ad._per_camera_min_rule_confidence_cache.clear()
    try:
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.45)
    finally:
        _ad._min_rule_confidence_cache = None
        _ad._per_camera_min_rule_confidence_cache.clear()


def test_min_rule_confidence_cache_tracks_rule_edits_and_skips_disabled_zones(monkeypatch):
    """A settings edit invalidates the hot-path cache immediately.

    Disabled zones must not lower the detector confidence floor for a camera.
    """
    camera = {
        'id': 'cam-edit',
        'detection': {'zones': [{
            'id': 'z', 'enabled': True,
            'object_rules': [{'label': 'person', 'min_confidence': 0.20, 'enabled': True}],
        }]},
    }
    monkeypatch.setattr(_ad, 'effective_ai_config', lambda: {'confidence': 0.45})
    _ad._min_rule_confidence_cache = None
    _ad._per_camera_min_rule_confidence_cache.clear()
    try:
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.20)
        camera['detection']['zones'][0]['object_rules'][0]['min_confidence'] = 0.60
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.45)
        camera['detection']['zones'][0]['enabled'] = False
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.45)
    finally:
        _ad._min_rule_confidence_cache = None
        _ad._per_camera_min_rule_confidence_cache.clear()



def test_confidence_signature_ignores_irrelevant_camera_metadata(monkeypatch):
    camera = {
        'id': 'signature-cam',
        'detection': {'zones': [{
            'id': 'driveway', 'name': 'Driveway', 'enabled': True,
            'object_rules': [{'label': 'person', 'enabled': True, 'min_confidence': 0.2}],
        }]},
        'description': 'initial',
    }
    monkeypatch.setattr(_ad, 'effective_ai_config', lambda: {'confidence': 0.45})
    _ad._min_rule_confidence_cache = None
    _ad._per_camera_min_rule_confidence_cache.clear()
    try:
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.2)
        camera['description'] = 'changed but unrelated'
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.2)
        camera['detection']['zones'][0]['object_rules'][0]['min_confidence'] = 0.4
        assert _ad.compute_minimum_rule_confidence(camera_settings=camera) == pytest.approx(0.4)
    finally:
        _ad._min_rule_confidence_cache = None
        _ad._per_camera_min_rule_confidence_cache.clear()


def _presence_module():
    # Other test modules reload app.* modules; use the live one (and ITS state).
    return importlib.import_module('app.event_presence')


def _presence(counts, *, now, absence=45.0, recording_id=None, camera='camera-1'):
    return _presence_module().observe_presence(camera, counts, absence=absence, recording_id=recording_id, now=now)


@pytest.fixture
def _clean_presence():
    presence_state = _presence_module()._state
    presence_state.live_event_presence.clear()
    yield
    presence_state.live_event_presence.clear()


def test_presence_one_event_while_an_object_stays(_clean_presence):
    """No cooldown: the cat fires on first sight and never again while it is
    seen, however long it stays."""
    assert _presence({'cat': 1}, now=0.0) == {'cat'}
    for t in range(1, 600):
        assert _presence({'cat': 1}, now=float(t)) == set()


def test_presence_brief_disappearance_is_still_the_same_object(_clean_presence):
    """A cat behind a bush for a while (a new track id when it comes back) is
    still one cat in view: no new event inside the absence window."""
    assert _presence({'cat': 1}, now=0.0) == {'cat'}
    assert _presence({}, now=20.0) == set()
    assert _presence({'cat': 1}, now=40.0) == set()


def test_presence_second_object_of_same_type_fires_once_confirmed(_clean_presence):
    """Two cats in view together fire a second event - after two sightings, so
    one frame of a duplicated box is not a "second cat"."""
    assert _presence({'cat': 1}, now=0.0) == {'cat'}
    assert _presence({'cat': 2}, now=1.0) == set(), 'a single-frame second box is not confirmed'
    assert _presence({'cat': 1}, now=2.0) == set()
    assert _presence({'cat': 2}, now=3.0) == set()
    assert _presence({'cat': 2}, now=4.0) == {'cat'}
    # Back to one and up to two again: both already seen together.
    assert _presence({'cat': 1}, now=5.0) == set()
    assert _presence({'cat': 2}, now=6.0) == set()
    assert _presence({'cat': 2}, now=7.0) == set()


def test_presence_different_type_fires_immediately(_clean_presence):
    assert _presence({'cat': 1}, now=0.0) == {'cat'}
    assert _presence({'cat': 1, 'person': 1}, now=1.0) == {'person'}


def test_presence_forgets_after_absence_window(_clean_presence):
    assert _presence({'cat': 1}, now=0.0) == {'cat'}
    assert _presence({'cat': 1}, now=40.0, absence=45.0) == set(), 'unseen 40s: still the same cat'
    assert _presence({'cat': 1}, now=86.0, absence=45.0) == {'cat'}, 'unseen 46s: new event'


def test_presence_reappearance_in_the_same_recording_is_new(_clean_presence):
    """A cat back after the absence window is a new sighting, even while the
    clip it was first seen in is still capturing (other activity kept it going).

    The return raises a new event on that clip, so its alert rule runs again and
    AI verification checks the return too: a confirmed sighting does not cover
    every later appearance in the same footage.
    """
    assert _presence({'cat': 1}, now=0.0, recording_id=7) == {'cat'}
    assert _presence({'cat': 1}, now=40.0, recording_id=7) == set(), 'seen continuously: same sighting'
    assert _presence({}, now=100.0, recording_id=7) == set()
    assert _presence({'cat': 1}, now=101.0, recording_id=7) == {'cat'}, 'unseen past the window mid-clip'
    # Once the clip has ended the same absence rule still opens a new event.
    assert _presence({'cat': 1}, now=200.0, recording_id=None) == {'cat'}


def test_presence_rejected_object_is_rechecked_once(_clean_presence):
    """A weak first sighting the AI rejected must not cover the real person
    seconds later in the same clip: the next sighting is new again, once."""
    reopen = _presence_module().reopen_rejected
    assert _presence({'person': 1}, now=0.0, recording_id=7) == {'person'}
    assert reopen('camera-1', {'person'}, recording_id=7) == {'person'}
    assert _presence({'person': 1}, now=10.0, recording_id=7) == {'person'}, 'next sighting re-checks'
    assert _presence({'person': 1}, now=11.0, recording_id=7) == set()
    # A second rejection stands: a persistent false positive costs one re-check.
    assert reopen('camera-1', {'person'}, recording_id=7) == set()
    assert _presence({'person': 1}, now=12.0, recording_id=7) == set()


def test_presence_reopen_leaves_other_keys_and_clips_alone(_clean_presence):
    reopen = _presence_module().reopen_rejected
    assert _presence({'person': 1, 'cat': 1}, now=0.0, recording_id=8) == {'person', 'cat'}
    assert reopen('camera-1', {'person', 'dog'}, recording_id=7) == set(), 'person is on a later clip'
    assert reopen('camera-2', {'person'}) == set()
    assert reopen('camera-1', {'person'}, recording_id=8) == {'person'}
    assert _presence({'person': 1, 'cat': 1}, now=5.0, recording_id=8) == {'person'}


def test_presence_does_not_leak_across_cameras(_clean_presence):
    assert _presence({'cat': 1}, now=0.0, camera='camera-1') == {'cat'}
    assert _presence({'cat': 1}, now=0.0, camera='camera-2') == {'cat'}


def test_presence_absence_window_follows_the_extension_step():
    from app.event_presence import MIN_ABSENCE_SECONDS, absence_seconds
    assert absence_seconds({'extension_step_seconds': 45}) == 45.0
    assert absence_seconds({'post_event_seconds': 20}) == 20.0
    assert absence_seconds({'extension_step_seconds': 0}) == MIN_ABSENCE_SECONDS
    assert absence_seconds(None) == 45.0


# ---------------------------------------------------------------------------
# App harness (mirrors tests/support.py::_load_app)
# ---------------------------------------------------------------------------


def _load_app(tmp_path: Path, monkeypatch):
    config_path = tmp_path / "config.yaml"
    database_path = tmp_path / "data" / "daygle.sqlite3"
    config_path.write_text(
        f"""
server:
  host: 127.0.0.1
  port: 8080
auth:
  enabled: true
ai:
  backend: onnx
  confidence: 0.45
live:
  # These tests drive motion frames and assert the event at once; the
  # object-priority hold is covered by tests/test_motion_object_priority.py.
  motion_object_grace_seconds: 0
storage:
  data_dir: {tmp_path / 'data'}
  database: {database_path}
  snapshots_dir: {tmp_path / 'data' / 'snapshots'}
  events_dir: {tmp_path / 'data' / 'events'}
  recordings_dir: {tmp_path / 'data' / 'recordings'}
recording:
  enabled: true
  mode: motion
  continuous: false
  pre_event_seconds: 5
  post_event_seconds: 10
  max_clip_seconds: 60
  format: mp4
  retention_days: 14
  max_storage_gb: 20
  auto_purge_enabled: true
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("DAYGLE_CONFIG", str(config_path))
    for mod in list(sys.modules.keys()):
        if mod == "app" or mod.startswith("app."):
            sys.modules.pop(mod, None)
    main_mod = importlib.import_module("app.main")
    main_mod._startup()
    return sys.modules["app.state"], database_path


# ---------------------------------------------------------------------------
# Finding 3: motion Record/Email/Push independence
# ---------------------------------------------------------------------------


def test_motion_alert_does_not_record_when_record_off(tmp_path, monkeypatch):
    """Motion Record/Email/Push are independent channels: an enabled Email/Push
    alert on the motion rule fires the alert but must NOT attach a recording when
    the motion rule's Record flag is off."""
    state, _database_path = _load_app(tmp_path, monkeypatch)
    import app.live_monitor as _lm

    class FakeDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_image(self, _bytes, confidence=None):
            return []

    monkeypatch.setattr(state, 'detector', FakeDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'fake.onnx'}, _m().utils.utc_now())
    monkeypatch.setattr(_lm, 'detect_frame_motion', lambda *a, **k: (False, 0.0, None, 0.0))

    def _motion_zone_settings(record_on_detect: bool) -> dict:
        return {
            'id': 'camera-1',
            'name': 'Front Door',
            'detection': {
                'zones': [{
                    'id': 'driveway',
                    'name': 'Driveway',
                    'x': 0, 'y': 0, 'width': 1, 'height': 1,
                    'monitor_motion': True,
                    'monitor_objects': False,
                    'object_rules': [{'label': 'motion', 'record_on_detect': record_on_detect, 'min_confidence': 0.0, 'cooldown_seconds': 0, 'alert_schedules': [{'email_enabled': True}]}],
                }],
            },
            'recording': {'continuous': False},
        }

    motion_detection = {'zone_id': 'driveway', 'zone_name': 'Driveway', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.4, 'height': 0.4}}
    monkeypatch.setattr(_lm, 'zone_motion_detections', lambda *a, **k: [dict(motion_detection)])

    attached: list[list] = []

    def fake_attach(event_id, event_time, source, detections, camera_id=None, recording_config=None, hold_seconds=None):
        attached.append(list(detections))
        return 'rec-fake'
    monkeypatch.setattr(_lm, 'attach_event_recording', fake_attach)

    def _reset_state() -> None:
        state.live_detection_last_checked.clear()
        state.live_event_presence.clear()
        state._motion_confirm_streaks.clear()
        attached.clear()

    # Record OFF + Email ON: alert fires (event created, alert_matched) but NO recording.
    _reset_state()
    settings = _motion_zone_settings(record_on_detect=False)
    first_motion = _lm.process_live_stream_alerts(b'frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False)
    assert first_motion is None, 'the first motion frame must wait for confirmation'
    event_id = _lm.process_live_stream_alerts(b'frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False)
    assert event_id is not None
    assert len(attached) == 1
    motion_rec = attached[0][-1]
    assert motion_rec['label'] == 'motion'
    assert motion_rec['alert_triggered'] is False, 'an Email/Push alert must not force a recording when Record is off'
    assert motion_rec['alert_matched'] is True, 'the motion alert itself must still fire'

    # Record ON + Email ON: the same motion now records.
    _reset_state()
    settings = _motion_zone_settings(record_on_detect=True)
    first_motion = _lm.process_live_stream_alerts(b'frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False)
    assert first_motion is None, 'the first motion frame must wait for confirmation'
    event_id = _lm.process_live_stream_alerts(b'frame', {'width': 1280, 'height': 720}, settings, enforce_interval=False)
    assert event_id is not None
    assert len(attached) == 1
    assert attached[0][-1]['alert_triggered'] is True


def test_live_pipeline_captures_unknown_face_for_review(tmp_path, monkeypatch):
    """End-to-end guard for the whole live face pipeline: a detected, unrecognised
    face on the live path is stored in the unknown-faces review queue.

    This reproduces the field bug where ``process_live_stream_alerts`` handed
    ``annotate_face_identities`` the frame-metadata dict instead of the decoded
    numpy image. With no ``.shape`` on that dict, annotation early-returned every
    cycle, so identity was never applied and NO unknown face was ever captured --
    exactly what a user reports as "unknown faces not appearing for review", even
    though face boxes (from the separate detector) still showed.
    """
    import numpy as np

    # Load the app FIRST: _load_app wipes and re-imports the ``app.*`` namespace,
    # so the live-monitor / face-identity modules must be imported afterwards to
    # bind the freshly-started app.state (with its configured database).
    state, _database_path = _load_app(tmp_path, monkeypatch)
    import app.live_monitor as _lm
    import app.face_identity as _fi
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'fake.onnx'}, _m().utils.utc_now())

    class FakeObjectDetector:
        backend = 'onnx'
        available = True
        unavailable_reason = None

        def detect_frame(self, _frame, confidence=None):
            # The person the face belongs to: faces only count on a person
            # (face_require_person, on by default); the face itself comes
            # from the secondary detector.
            return [{'label': 'person', 'confidence': 0.9,
                     'box': {'x': 0.35, 'y': 0.25, 'width': 0.3, 'height': 0.7}}]

        def detect_image(self, _bytes, confidence=None):
            return []

    class FakeFaceDetector:
        available = True

        def detect_frame(self, _frame, confidence=None):
            return [{'label': 'face', 'confidence': 0.9,
                     'box': {'x': 0.4, 'y': 0.3, 'width': 0.2, 'height': 0.3}}]

    class FakeRecognition:
        available = True
        auto_enrich_enabled = False
        model_id = 'arcface'
        matcher_generation = 1

        def recognize(self, _crop):
            return None  # unknown -> should be captured for review

        def recognizable(self, _crop):
            return True

        def embed_face(self, _crop):
            return np.ones(512, dtype=np.float32)

    recognition = FakeRecognition()
    monkeypatch.setattr(state, 'detector', FakeObjectDetector())
    monkeypatch.setattr(state, 'face_detector', FakeFaceDetector(), raising=False)
    monkeypatch.setattr(_fi, 'get_face_recognition_service', lambda: recognition)
    # The cadence gate only runs the secondary model when this camera has a
    # consumer. Model this test's fake recognition service as the configured,
    # loaded service that consumes faces for unknown-person review.
    monkeypatch.setattr(_lm, 'effective_face_recognition_config', lambda: {'enabled': True})
    import app.face_recognition_service as _frs
    monkeypatch.setattr(_frs, 'get_face_recognition_service', lambda: recognition)
    monkeypatch.setattr(_lm, 'detect_frame_motion', lambda *a, **k: (False, 0.0, None, 0.0))

    _fi.reset_camera_identities('camera-face')
    settings = {
        'id': 'camera-face', 'name': 'Front Door',
        'detection': {'object_detection_enabled': True, 'zones': []},
        'recording': {'continuous': False},
    }
    # A real numpy frame is the live (RTSP) path -- exactly where recognition
    # must run. ``frame`` is only per-frame metadata.
    image = np.zeros((720, 1280, 3), dtype=np.uint8)
    meta = {'width': 1280, 'height': 720, 'timestamp': time.time()}

    assert state.database.count_unknown_faces(status='pending') == 0
    _lm.process_live_stream_alerts(image, meta, settings, enforce_interval=False)

    # The capture stores off the hot path in a background thread; give it a beat.
    for _ in range(40):
        if state.database.count_unknown_faces(status='pending') >= 1:
            break
        time.sleep(0.05)
    assert state.database.count_unknown_faces(status='pending') == 1, (
        'an unrecognised face on the live path must be captured for review'
    )


# ---------------------------------------------------------------------------
# Alert-delivery diagnostics: "enabled" is not the same as "configured"
# ---------------------------------------------------------------------------


def test_email_dispatch_warns_when_enabled_without_a_usable_smtp_setup(monkeypatch, caplog):
    """``enabled`` with no SMTP host/From silently dropped every alert.

    ``EmailAlertService.send_alert`` returns without sending when the host or
    From address is missing; a settings row restored from an older backup can
    carry exactly that, and the drop used to leave no trace in the log.
    """
    delivered: list[dict] = []

    class FakeEmailAlertService:
        def __init__(self, settings):
            self.settings = settings

        def send_alert(self, alert, **kwargs):
            delivered.append(alert)

    import app.alert_dispatch as dispatch
    rules = [{'name': 'Cat', 'email_enabled': True, 'email_recipients': ['ops@example.com']}]
    triggered = [{'label': 'cat', 'rule_name': 'Cat', 'confidence': 0.9, 'message': 'Cat matched'}]
    event = {'metadata': {}, 'snapshot_path': None, 'created_at': ''}
    monkeypatch.setattr(dispatch, 'EmailAlertService', FakeEmailAlertService)
    monkeypatch.setattr(dispatch, 'effective_email_alert_settings', lambda: {'enabled': True})

    caplog.set_level('WARNING', logger='daygle.ai.alerts')
    dispatch.deliver_email_alerts(triggered, 7, rules=rules, event=event)
    messages = [record.getMessage() for record in caplog.records]
    assert any('SMTP host or From address is not configured' in message for message in messages), messages

    # Configured: no warning, and the rule's email still goes out.
    caplog.clear()
    monkeypatch.setattr(dispatch, 'effective_email_alert_settings', lambda: {
        'enabled': True, 'host': 'smtp.example.com', 'from_address': 'alerts@example.com',
    })
    dispatch.deliver_email_alerts(triggered, 8, rules=rules, event=event)
    messages = [record.getMessage() for record in caplog.records]
    assert not any('SMTP host or From address is not configured' in message for message in messages), messages
    assert len(delivered) == 2


def test_push_dispatch_does_not_report_sent_when_push_is_not_configured(monkeypatch, caplog):
    """A push ``send_alert`` skipped must not be logged as sent.

    ``PushNotificationService.configured()`` also needs the server URL and
    topic; an ``enabled`` row without them (e.g. restored from an older
    backup) made every rule log "Push notification sent" for a push that
    never left the host.
    """
    sent: list[dict] = []

    class FakePushNotificationService:
        def __init__(self, settings):
            self.settings = settings

        def send_alert(self, alert, **kwargs):
            sent.append(alert)

    import app.alert_dispatch as dispatch
    rules = [{'name': 'Cat', 'push_enabled': True}]
    triggered = [{'label': 'cat', 'rule_name': 'Cat', 'confidence': 0.9, 'message': 'Cat matched'}]
    event = {'metadata': {}, 'snapshot_path': None, 'created_at': ''}
    monkeypatch.setattr(dispatch, 'PushNotificationService', FakePushNotificationService)
    monkeypatch.setattr(dispatch, 'effective_push_notification_settings', lambda: {'enabled': True})

    caplog.set_level('INFO', logger='daygle.ai.alerts')
    dispatch.deliver_push_notifications(triggered, 7, rules=rules, event=event)
    messages = [record.getMessage() for record in caplog.records]
    assert not any('Push notification sent' in message for message in messages), messages
    assert any('server URL or topic is not configured' in message for message in messages), messages

    caplog.clear()
    monkeypatch.setattr(dispatch, 'effective_push_notification_settings', lambda: {
        'enabled': True, 'server_url': 'https://ntfy.example', 'topic': 'shared',
    })
    dispatch.deliver_push_notifications(triggered, 8, rules=rules, event=event)
    assert any('Push notification sent for event 8' in record.getMessage() for record in caplog.records)
    assert len(sent) == 2
