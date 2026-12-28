"""The motion box goes around a vehicle, not around everything its headlights light up."""

from __future__ import annotations

import time

import cv2
import numpy as np
import pytest

from app import state as _state
from app.detection_state import clear_frame_motion_state, detect_frame_motion, motion_localization_mask
from app.headlight_motion import headlight_subject_mask
from app.zone_detection import localize_playback_motion, zone_motion_detections
from tests.support import _load_app, _m

WIDTH, HEIGHT = 640, 480
ZONE = {'id': 'yard', 'name': 'Yard', 'enabled': True, 'monitor_motion': True,
        'x': 0, 'y': 0, 'width': 1, 'height': 1,
        'object_rules': [{'label': 'motion', 'min_confidence': 0.0}]}


@pytest.fixture(params=['mog2', 'diff'])
def camera(request):
    name = f'headlights-{request.param}'
    clear_frame_motion_state(name)
    yield name, request.param
    clear_frame_motion_state(name)


GRASS = cv2.resize(np.random.default_rng(7).uniform(0.4, 1.6, (HEIGHT // 4, WIDTH // 4)), (WIDTH, HEIGHT)).astype(np.float32)


def _night():
    return np.full((HEIGHT, WIDTH), 30, dtype=np.float32) * GRASS


def _picture(grey):
    noise = np.random.default_rng(1).normal(0, 1, grey.shape)
    return np.repeat(np.clip(grey + noise, 0, 255).astype(np.uint8)[..., None], 3, axis=2)


def _check(camera, *frames, zones=(ZONE,)):
    """Run the checks one after another; box the last one without and with the vehicle mask."""
    name, engine = camera
    for frame in (_night(), _night(), *frames):
        _, confidence, mask, _ = detect_frame_motion(
            name, _picture(frame), algorithm=engine, pixel_threshold=50, frame_size=(WIDTH, HEIGHT), shadow_suppression='off',
        )
    settings = {'detection': {'zones': list(zones)}}
    raw = zone_motion_detections(settings, confidence, diff_mask=mask, frame_size=(WIDTH, HEIGHT))
    detail = motion_localization_mask(name, mask)
    vehicle = headlight_subject_mask(name, mask, detail)
    before, after = (
        {item['zone_id']: item['box'] for item in localize_playback_motion(settings, raw, detail, mask, found)}
        for found in (None, vehicle)
    )
    return vehicle, before, after


def _overlap(box, expected):
    x, y, w, h = expected[0] / WIDTH, expected[1] / HEIGHT, expected[2] / WIDTH, expected[3] / HEIGHT
    across = max(0, min(box['x'] + box['width'], x + w) - max(box['x'], x))
    down = max(0, min(box['y'] + box['height'], y + h) - max(box['y'], y))
    return across * down / (box['width'] * box['height'] + w * h - across * down)


def _passing_car(left):
    """An evenly lit road with grass beside it, and a car that covers part of the light."""
    scene = _night()
    scene[160:190, 40:600] *= 4
    scene[100:160, 40:600] = 120
    scene[90:150, left:left + 90] = 12
    scene[104:122, left + 76:left + 94] = 250
    scene[104:122, left - 4:left + 14] = 250
    return scene


def test_a_passing_car_is_boxed_and_not_the_road_it_lights_up(camera):
    vehicle, before, after = _check(camera, _passing_car(140), _passing_car(300))
    assert vehicle is not None
    assert before['yard']['width'] > 0.6
    # Never the road the car has just left: that is lit again, and changed more than the car did.
    box = after['yard']
    assert 296 <= (box['x'] + box['width'] / 2) * WIDTH <= 394
    assert 90 <= (box['y'] + box['height'] / 2) * HEIGHT <= 150
    assert box['width'] < before['yard']['width'] * 0.3


def _beam(reach):
    """A car driving at the camera: two lamps, and ground that lights up further every check."""
    scene = _night()
    scene[150:150 + reach, 280:560] *= 4
    scene[150:150 + reach, 320:520] = 150
    scene[150:190, 390:470] = 252
    return scene


def test_a_car_facing_the_camera_is_boxed_at_its_lamps(camera):
    vehicle, before, after = _check(camera, _beam(80), _beam(280))
    assert vehicle is not None
    assert before['yard']['height'] > 0.5
    assert _overlap(after['yard'], (390, 150, 80, 40)) > 0.35
    assert _overlap(after['yard'], (390, 150, 80, 40)) > 3 * _overlap(before['yard'], (390, 150, 80, 40))


def test_rain_in_the_infrared_light_is_no_headlight(camera):
    scene = _night()
    for x in range(20, 620, 14):
        cv2.line(scene, (x, 60), (x + 18, 420), 245, 3)
    vehicle, before, after = _check(camera, scene)
    assert vehicle is None
    assert before == after


def test_a_large_subject_without_lamps_keeps_its_box(camera):
    scene = _night()
    scene[120:400, 200:420] = 140
    vehicle, before, after = _check(camera, scene)
    assert vehicle is None
    assert before == after
    assert _overlap(after['yard'], (200, 120, 220, 280)) > 0.95


def test_other_zones_keep_their_box_while_a_car_lights_the_scene(camera):
    street = {**ZONE, 'id': 'street', 'name': 'Street', 'height': 0.7}
    garden = {**ZONE, 'id': 'garden', 'name': 'Garden', 'y': 0.8, 'height': 0.2, 'width': 0.3}
    still = [_beam(80), _beam(180)]
    for scene in still:
        scene[420:450, 60:110] = 140   # it changed, but not since the last check
    vehicle, before, after = _check(camera, *still, zones=(street, garden))
    assert vehicle is not None
    assert after['garden'] == before['garden']
    assert _overlap(after['garden'], (60, 420, 50, 30)) > 0.9


def test_nothing_is_guessed_without_an_earlier_check():
    name = 'headlights-first'
    clear_frame_motion_state(name)
    mask = np.ones((HEIGHT, WIDTH), dtype=bool)
    assert headlight_subject_mask(name, None, None) is None
    assert headlight_subject_mask(name, mask, mask) is None
    detect_frame_motion(name, _picture(_night()))
    detect_frame_motion(name, _picture(_night()))
    assert name in _state._frame_motion_earlier_frame
    clear_frame_motion_state(name)
    assert name not in _state._frame_motion_earlier_frame


def test_the_live_monitor_saves_the_vehicle_box_to_the_recording(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    from app.detection_state import build_track_from_live_history
    mods = _m()
    state, monitor = mods.state, mods.live_monitor
    camera_id = 'cam-headlights'

    class FakeDetector:
        backend, available, unavailable_reason = 'onnx', True, None

        def detect_frame(self, _frame, **_kwargs):
            return []

        detect_image = detect_frame

    monkeypatch.setattr(state, 'detector', FakeDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, mods.utils.utc_now())
    rules = [{'label': 'motion', 'enabled': True, 'min_confidence': 0.0, 'confirm_cycles': 1}]
    settings = {'id': camera_id, 'name': 'Yard', 'detection': {'zones': [{**ZONE, 'object_rules': rules}]},
                'recording': {'continuous': False}}
    base = time.time() - 5
    for second, scene in enumerate((_night(), _night(), _beam(80), _beam(280))):
        monitor.process_live_stream_alerts(
            _picture(scene), {'timestamp': base + second, 'width': WIDTH, 'height': HEIGHT}, settings, enforce_interval=False,
        )
    track = build_track_from_live_history(camera_id, base, base + 5)
    boxes = [item['box'] for sample in track for item in sample['detections'] if item.get('label') == 'motion']
    assert len(boxes) == 2
    # Without telling the car from its beam, the last box covers all the lit ground.
    assert _overlap(boxes[-1], (390, 150, 80, 40)) > 0.35
