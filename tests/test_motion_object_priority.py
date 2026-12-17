"""Objects take priority over motion across cycles, not only within one.

Night case this guards: a passing car's headlights sweep a motion zone a second
or more before the car is recognisable. Motion used to confirm and open a
``motion`` event (and alert) first, then the car opened a second event.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from app.motion_object_priority import MotionObjectArbiter, object_zone_keys
from tests.support import _load_app, _m

ZONE = {'id': 'drive', 'name': 'Drive', 'x': 0, 'y': 0, 'width': 1, 'height': 1,
        'monitor_motion': True, 'monitor_objects': True}
MOTION_RULE = {'label': 'motion', 'record_on_detect': True, 'alert_schedules': [{'push_enabled': True}]}
CAR_RULE = {'label': 'car', 'record_on_detect': True}
DRIVEWAY = {**ZONE, 'object_rules': [MOTION_RULE, CAR_RULE]}
GARDEN = {**ZONE, 'id': 'garden', 'name': 'Garden', 'x': 0.6, 'width': 0.4,
          'monitor_objects': False, 'object_rules': [MOTION_RULE]}
MOTION = {'confidence': 0.9, 'zone_id': 'drive', 'zone_name': 'Drive',
          'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.3}}

GARDEN_MOTION = {**MOTION, 'zone_id': 'garden', 'zone_name': 'Garden',
                 'box': {'x': 0.7, 'y': 0.2, 'width': 0.2, 'height': 0.2}}
SPILL = {**MOTION, 'box': {'x': 0.6, 'y': 0.5, 'width': 0.3, 'height': 0.2}}


def _resolve(arbiter, now, motion=(), object_zones=(), image='frame', has_objects=None, grace=3.0):
    return arbiter.resolve(
        'cam', now=now, grace_seconds=grace, motion_detections=list(motion),
        object_zone_keys=set(object_zones), image=image, image_is_numpy=False,
        has_objects=bool(object_zones) if has_objects is None else has_objects,
    )


# ---------------------------------------------------------------------------
# Arbiter
# ---------------------------------------------------------------------------

def test_motion_only_is_held_then_released_at_its_start():
    arbiter = MotionObjectArbiter()
    first = _resolve(arbiter, 100.0, [MOTION], image='t0-frame')
    assert first.motion_detections == [] and first.held_zones == ['drive']
    assert arbiter.has_held('cam')
    assert _resolve(arbiter, 101.5, [MOTION]).motion_detections == []
    released = _resolve(arbiter, 103.0)  # motion has stopped; grace elapsed
    assert released.motion_detections == [MOTION]
    assert released.event_ts == 100.0 and released.image == 't0-frame'
    assert not arbiter.has_held('cam')


def test_held_motion_is_absorbed_when_an_object_appears():
    arbiter = MotionObjectArbiter()
    _resolve(arbiter, 100.0, [MOTION])
    car_cycle = _resolve(arbiter, 101.5, [MOTION], object_zones={'drive'})
    assert car_cycle.motion_detections == []
    assert car_cycle.attributed_zones == ['drive']
    assert not arbiter.has_held('cam')
    # ...and nothing is released later.
    assert _resolve(arbiter, 104.0).motion_detections == []


def test_trailing_motion_after_an_object_is_attributed_to_it():
    arbiter = MotionObjectArbiter()
    _resolve(arbiter, 100.0, object_zones={'drive'})
    trailing = _resolve(arbiter, 102.0, [MOTION])
    assert trailing.motion_detections == [] and trailing.attributed_zones == ['drive']
    # Well after the object left, motion is held (and later fires) as usual.
    late = _resolve(arbiter, 110.0, [MOTION])
    assert late.held_zones == ['drive']


def test_motion_in_a_zone_without_the_object_is_not_absorbed():
    arbiter = MotionObjectArbiter()
    other = {**MOTION, 'zone_id': 'garden', 'zone_name': 'Garden'}
    _resolve(arbiter, 100.0, [other])
    _resolve(arbiter, 101.0, [other], object_zones={'drive'})
    released = _resolve(arbiter, 103.0, object_zones={'drive'})
    assert released.motion_detections == [other]
    # It rides along with the object cycle's event: the cycle's own time applies.
    assert released.event_ts is None


def test_object_seen_after_an_expired_hold_does_not_absorb_it():
    # Review case: a gap between cycles - motion held at t=0, next cycle at
    # t=10 sees a car. The hold had expired; its motion is released, not
    # silently absorbed by an object that arrived long after.
    arbiter = MotionObjectArbiter()
    _resolve(arbiter, 100.0, [MOTION])
    late = _resolve(arbiter, 110.0, object_zones={'drive'})
    assert late.motion_detections == [MOTION]


def test_zero_grace_is_legacy_immediate_motion():
    arbiter = MotionObjectArbiter()
    result = _resolve(arbiter, 100.0, [MOTION], grace=0)
    assert result.motion_detections == [MOTION]
    assert not arbiter.has_held('cam')


def test_object_zone_keys_matches_objects_to_motion_zones():
    zones = [ZONE, {**ZONE, 'id': 'garden', 'x': 0.8, 'width': 0.2}]
    car = {'label': 'car', 'box': {'x': 0.1, 'y': 0.1, 'width': 0.2, 'height': 0.2}}
    keys = object_zone_keys(zones, [car], lambda det, zone: det['box']['x'] >= zone['x'])
    assert keys == {'drive'}


# ---------------------------------------------------------------------------
# Live pipeline
# ---------------------------------------------------------------------------

def _pipeline(tmp_path, monkeypatch, *, detector_available=True, zones=None):
    _load_app(tmp_path, monkeypatch)
    mods = _m()
    state = mods.state
    plan = {'motion': [], 'objects': [], 'car_state': 'moving'}

    class FakeDetector:
        backend = 'onnx'
        available = detector_available
        unavailable_reason = None if detector_available else 'model missing'

        def detect_image(self, _image, confidence=None):
            return [dict(obj) for obj in plan['objects']]

    monkeypatch.setattr(state, 'detector', FakeDetector())
    monkeypatch.setattr(mods.live_monitor, 'annotate_motion_states', lambda detections, *_args, **_kwargs: [
        {**det, 'motion_state': plan['car_state']} for det in detections
    ])
    monkeypatch.setattr(mods.live_monitor, 'submit_alert_notification_with_verification', lambda *_a, **_k: None)
    monkeypatch.setattr(mods.live_monitor, 'zone_motion_detections', lambda *_a, **_k: [dict(m) for m in plan['motion']])
    monkeypatch.setattr(mods.live_monitor, 'confirm_motion_detections', lambda _cam, detections, **_kw: detections)
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, _m().utils.utc_now())
    state.database.set_setting('objects', {'default_mode': 'any', 'labels': {}, 'still_alerts': {}}, _m().utils.utc_now())
    # The shared test config pins the hold off for plumbing tests; this is the
    # behaviour under test, at the shipped default.
    state.database.set_setting('live', {'motion_object_grace_seconds': 3.0}, _m().utils.utc_now())
    settings = {'id': 'cam-night', 'name': 'Front Yard', 'detection': {'zones': zones if zones is not None else [DRIVEWAY]},
                'recording': {'continuous': False}}
    base = time.time() - 30
    # The debounce windows read wall-clock time; keep it in step with the
    # frames so a multi-second scene plays out as it would live.
    clock = {'now': base}
    monkeypatch.setattr(mods.event_debounce, 'time', SimpleNamespace(time=lambda: clock['now']))

    def cycle(offset, *, motion=False, car=False, car_state='moving'):
        clock['now'] = base + offset
        plan['car_state'] = car_state
        if isinstance(motion, list):
            plan['motion'] = motion
        else:
            plan['motion'] = [motion if isinstance(motion, dict) else MOTION] if motion else []
        plan['objects'] = [{'label': 'car', 'confidence': 0.8,
                            'box': {'x': 200, 'y': 120, 'width': 300, 'height': 160}}] if car else []
        return mods.live_monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': base + offset, 'width': 1280, 'height': 720},
            settings, enforce_interval=False,
        )

    def labels(event_id):
        return sorted(str(d.get('label')) for d in state.database.get_event(event_id)['detections'])

    return state, cycle, labels, base


def test_headlights_then_car_make_one_car_event(tmp_path, monkeypatch):
    state, cycle, labels, _base = _pipeline(tmp_path, monkeypatch)
    assert cycle(0.0, motion=True) is None   # headlights: held
    assert cycle(0.5, motion=True) is None   # still held
    event_id = cycle(1.5, motion=True, car=True)
    assert event_id is not None
    assert labels(event_id) == ['car']
    # No motion event follows once the hold would have expired.
    assert cycle(4.0) is None
    assert [event['id'] for event in state.database.search_events(limit=10)] == [event_id]


def test_unconfirmed_object_does_not_hide_overlapping_motion(tmp_path, monkeypatch):
    state, cycle, labels, _base = _pipeline(tmp_path, monkeypatch)
    state.database.set_setting('live', {'motion_object_grace_seconds': 0,
                                      'detection_confirm_frames': 2,
                                      'detection_confirm_window': 2}, _m().utils.utc_now())
    event_id = cycle(0.0, motion=True, car=True)
    assert event_id is not None
    assert labels(event_id) == ['motion']


def test_motion_without_an_object_fires_after_the_hold_at_its_start(tmp_path, monkeypatch):
    state, cycle, labels, base = _pipeline(tmp_path, monkeypatch)
    assert cycle(0.0, motion=True) is None
    assert cycle(1.0, motion=True) is None
    event_id = cycle(3.2)
    assert event_id is not None
    assert labels(event_id) == ['motion']
    from datetime import datetime
    created = datetime.fromisoformat(state.database.get_event(event_id)['created_at']).timestamp()
    assert abs(created - base) < 0.01  # stamped when the motion began


def test_held_motion_stays_in_playback_history_at_each_cycle_time(tmp_path, monkeypatch):
    """Held motion is real movement: every held cycle is recorded in the
    playback history at that cycle's own time, so the released motion event's
    clip shows boxes from where the motion began through its release."""
    state, cycle, _labels, base = _pipeline(tmp_path, monkeypatch)
    assert cycle(0.0, motion=True) is None
    assert cycle(1.0, motion=True) is None
    assert cycle(3.2) is not None

    motion_sample_times = [
        entry[0]
        for entry in state.live_detection_history['cam-night']
        if any(det.get('label') == 'motion' for det in entry[1])
    ]
    assert len(motion_sample_times) == 2
    assert abs(motion_sample_times[0] - base) < 0.01
    assert abs(motion_sample_times[1] - (base + 1.0)) < 0.01


def test_motion_beside_a_lingering_car_makes_no_motion_event(tmp_path, monkeypatch):
    # The camera-wide trailing window (5s after a non-motion event) used to
    # expire while the car was still in view: beam spill beside its box then
    # opened a separate motion event mid-scene.
    state, cycle, labels, _base = _pipeline(tmp_path, monkeypatch)
    # Beam spill on the road ahead of the car: same zone, outside the car's
    # box, so the same-cycle overlap filter does not explain it.
    event_id = cycle(0.0, car=True)
    assert labels(event_id) == ['car']
    for second in range(1, 9):
        cycle(float(second), motion=SPILL, car=True)
    cycle(9.0, motion=SPILL)      # tail-light glow as it leaves
    cycle(13.0)
    assert [event['id'] for event in state.database.search_events(limit=10)] == [event_id]


def test_a_parked_car_does_not_suppress_unrelated_motion_in_its_zone(tmp_path, monkeypatch):
    state, cycle, labels, _ = _pipeline(tmp_path, monkeypatch)
    assert labels(cycle(0.0, car=True, car_state='still')) == ['car']
    assert cycle(1.0, car=True, car_state='still', motion=SPILL) is None
    event_id = cycle(4.1, car=True, car_state='still')
    assert labels(event_id) == ['car', 'motion']
    assert [alert['label'] for alert in state.database.alerts()] == ['motion']


def test_a_motion_only_zone_does_not_let_an_unmatched_car_claim_motion(tmp_path, monkeypatch):
    zone = {**ZONE, 'monitor_objects': False, 'object_rules': [MOTION_RULE]}
    state, cycle, labels, _ = _pipeline(tmp_path, monkeypatch, zones=[zone])
    assert cycle(0.0, motion=True, car=True) is None
    assert labels(cycle(3.1, motion=True, car=True)) == ['motion']
    assert [alert['label'] for alert in state.database.alerts()] == ['motion']


def test_an_object_in_one_zone_does_not_hide_motion_in_another(tmp_path, monkeypatch):
    driveway = {**DRIVEWAY, 'width': 0.5}
    state, cycle, labels, _ = _pipeline(tmp_path, monkeypatch, zones=[driveway, GARDEN])
    assert labels(cycle(0.0, car=True)) == ['car']
    assert cycle(1.0, car=True, motion=GARDEN_MOTION) is None
    event_id = cycle(4.1, car=True)
    assert labels(event_id) == ['car', 'motion']
    assert [(alert['event_id'], alert['rule_name']) for alert in state.database.alerts()] == [
        (event_id, 'Front Yard / Garden / motion'),
    ]


def test_motion_presence_and_alerts_are_independent_per_zone(tmp_path, monkeypatch):
    driveway = {**DRIVEWAY, 'width': 0.5}
    state, cycle, labels, _ = _pipeline(tmp_path, monkeypatch, zones=[driveway, GARDEN])
    state.database.set_setting('live', {'motion_object_grace_seconds': 0}, _m().utils.utc_now())
    first = cycle(0.0, motion=True)
    assert labels(first) == ['motion']

    second = cycle(1.0, motion=[MOTION, GARDEN_MOTION])
    assert labels(second) == ['motion', 'motion']
    assert cycle(2.0, motion=[MOTION, GARDEN_MOTION]) is None
    assert [(alert['event_id'], alert['rule_name']) for alert in reversed(state.database.alerts())] == [
        (first, 'Front Yard / Drive / motion'), (second, 'Front Yard / Garden / motion'),
    ]


def test_held_motion_is_discarded_by_a_camera_move(tmp_path, monkeypatch):
    state, cycle, labels, _ = _pipeline(tmp_path, monkeypatch)
    camera_moving = False
    monkeypatch.setattr(_m().live_monitor, 'update_camera_motion', lambda *_a, **_k: {'active': camera_moving})
    assert cycle(0.0, motion=True) is None
    assert state.motion_object_arbiter.has_held('cam-night')

    camera_moving = True
    assert cycle(3.2, motion=True) is None
    assert not state.motion_object_arbiter.has_held('cam-night')
    camera_moving = False
    assert cycle(4.0) is None
    assert cycle(4.5, motion=True) is None
    assert labels(cycle(7.6)) == ['motion']


def _shadow_motion_only(mods, monkeypatch):
    """Motion the regular mask lost to shadow suppression: only the
    shadow-inclusive mask clears the zone trigger."""
    shadow_mask = object()
    monkeypatch.setattr(mods.live_monitor, 'shadow_inclusive_motion_mask', lambda _cam: shadow_mask)
    monkeypatch.setattr(mods.live_monitor, 'detect_frame_motion', lambda *_a, **_k: (False, 0.0, 'mask', 0.0))

    def zone_motion(_settings, _confidence, *, diff_mask=None, **_kwargs):
        return [dict(MOTION)] if diff_mask is shadow_mask else []

    monkeypatch.setattr(mods.live_monitor, 'zone_motion_detections', zone_motion)


def test_shadow_classed_motion_continues_an_active_clip(tmp_path, monkeypatch):
    # Recording 27613: a dark-blue van reversing down a grey driveway was
    # classed as shadow, so the motion mask lost it a second after it started
    # moving and the clip ended 30s after that, with the van still in view.
    from datetime import datetime, timezone

    state, cycle, _labels, base = _pipeline(tmp_path, monkeypatch)
    mods = _m()
    config = {'pre_event_seconds': 5, 'post_event_seconds': 30,
              'extension_step_seconds': 45, 'max_clip_seconds': 300}
    monkeypatch.setattr(state, 'camera_event_recording_config', lambda _settings: config)
    recording_id = state.database.add_recording(
        event_id=None, camera_id='cam-night',
        started_at=datetime.fromtimestamp(base - 10, timezone.utc).isoformat(),
        ended_at=datetime.fromtimestamp(base + 10, timezone.utc).isoformat(),
        duration_seconds=20, file_path=str(tmp_path / 'active.mp4'),
        thumbnail_path=None, source='rtsp', created_at=_m().utils.utc_now(),
    )
    state.active_rtsp_recordings['cam-night'] = {
        'recording_id': recording_id,
        'start_capture_ts': base - 10,
        'capture_deadline_ts': base + 10,
        'max_capture_deadline_ts': base + 300,
        'original_deadline_ts': base + 10,
        'extension_runs': [],
    }
    _shadow_motion_only(mods, monkeypatch)

    assert cycle(11.8) is None
    session = state.active_rtsp_recordings['cam-night']
    assert session['capture_deadline_ts'] == pytest.approx(base + 41.8)
    assert [run['reason'] for run in session['extension_runs']] == ['motion']
    assert state.database.search_events(limit=10) == []


def test_shadow_classed_motion_never_starts_a_clip_or_event(tmp_path, monkeypatch):
    state, cycle, _labels, _base = _pipeline(tmp_path, monkeypatch)
    _shadow_motion_only(_m(), monkeypatch)
    for offset in (0.0, 1.0, 4.0, 8.0):
        assert cycle(offset) is None
    assert 'cam-night' not in state.active_rtsp_recordings
    assert state.database.search_events(limit=10) == []


def test_shipped_default_holds_motion_for_three_seconds():
    from app.config_facades import DEFAULT_LIVE_CONFIG
    from app.motion_object_priority import DEFAULT_GRACE_SECONDS
    assert DEFAULT_LIVE_CONFIG['motion_object_grace_seconds'] == DEFAULT_GRACE_SECONDS == 3.0


def test_held_motion_still_fires_without_an_object_detector(tmp_path, monkeypatch):
    # Review case: with no detector, a quiet cycle used to return before the
    # arbiter, so a short motion pulse stayed held forever. Motion-only rules
    # are documented to keep working without a detector.
    state, cycle, labels, base = _pipeline(tmp_path, monkeypatch, detector_available=False)
    assert cycle(0.0, motion=True) is None
    event_id = cycle(3.5)
    assert event_id is not None
    assert labels(event_id) == ['motion']
