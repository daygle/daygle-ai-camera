"""Headlights sweeping over parked cars.

A beam changes nearly every pixel it crosses. A part of a parked car the
detector takes for a cat or a person in that moment must not read as moving,
while a real cat walking through the beam still does. The pictures go through
the real motion engines; only the detector is a stub.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import pytest  # noqa: E402

import app.main as app_main  # noqa: E402  -- break the circular-import gate
assert app_main is sys.modules["app.main"]

import tests.test_cat_detection_flow as flow  # noqa: E402

WIDTH, HEIGHT = 640, 480
QUIET = 3    # checks of the dark, empty scene before anything happens
CONFIRM = {'detection_confirm_frames': 2, 'detection_confirm_window': 3, 'detection_confirm_iou': 0.1}
_rng = np.random.default_rng(3)
# A dark scene with its own pattern: seats, trim and reflections.
SCENE = np.clip(70 + cv2.GaussianBlur(_rng.normal(0, 90, (HEIGHT, WIDTH)).astype(np.float32), (0, 0), 3), 10, 140)
FUR = np.clip(150 + cv2.GaussianBlur(_rng.normal(0, 90, (HEIGHT, WIDTH)).astype(np.float32), (0, 0), 2), 90, 210)


def _picture(*, beam=None, cat=None):
    """The scene, optionally with a cat box on it and a beam centred on ``beam``."""
    picture = SCENE.copy()
    if cat is not None:
        x, y, w, h = _cells(cat)
        picture[y:y + h, x:x + w] = FUR[y:y + h, x:x + w]
    if beam is not None:
        across = np.arange(WIDTH, dtype=np.float32)[None] / WIDTH
        picture = picture * (1 + 1.2 * np.exp(-(((across - beam) / 0.15) ** 2)))
    return np.repeat(np.clip(picture, 0, 255).astype(np.uint8)[..., None], 3, axis=2)


def _cells(box):
    return (round(box['x'] * WIDTH), round(box['y'] * HEIGHT), round(box['width'] * WIDTH), round(box['height'] * HEIGHT))


def _box(x, y=0.4, width=0.05, height=0.09):
    return {'x': x, 'y': y, 'width': width, 'height': height}


def _judge(camera, picture, box, algorithm='mog2', background=None):
    from app.detection_motion import clear_frame_motion_state, detect_frame_motion, mark_light_only_changes
    from app.object_settings import annotate_motion_states

    clear_frame_motion_state(camera)
    options = {'algorithm': algorithm, 'shadow_suppression': 'off', 'frame_size': (WIDTH, HEIGHT)}
    for _ in range(QUIET):
        detect_frame_motion(camera, _picture() if background is None else background, **options)
    mask = detect_frame_motion(camera, picture, **options)[2]
    detections = mark_light_only_changes(camera, [{'label': 'cat', 'confidence': 0.7, 'box': dict(box)}], mask)
    [judged] = annotate_motion_states(detections, mask)
    clear_frame_motion_state(camera)
    return judged['motion_state'], judged['motion_basis']


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
def test_light_falling_on_a_parked_car_is_not_movement(algorithm):
    assert _judge('light', _picture(beam=0.5), _box(0.45), algorithm) == ('still', 'light')


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
@pytest.mark.parametrize('beam', [None, 0.5])
def test_a_cat_is_moving_in_and_out_of_the_beam(algorithm, beam):
    box = _box(0.45)
    assert _judge('cat', _picture(beam=beam, cat=box), box, algorithm) == ('moving', 'mask')


def test_a_change_inside_the_box_alone_is_never_put_down_to_light():
    """A small lamp, or a subject like its background: the surroundings are quiet."""
    picture = _picture()
    x, y, w, h = _cells(_box(0.45))
    picture[y:y + h, x:x + w] = np.clip(picture[y:y + h, x:x + w].astype(int) * 2, 0, 255)
    assert _judge('inside', picture, _box(0.45)) == ('moving', 'mask')


def test_a_flat_background_has_no_pattern_to_recognise():
    flat = np.full((HEIGHT, WIDTH, 3), 40, np.uint8)
    assert _judge('flat', np.full_like(flat, 120), _box(0.45), background=flat) == ('moving', 'mask')


@pytest.mark.parametrize('sightings', [3, 8])
def test_a_box_redrawn_by_the_light_is_still_a_parked_car(sightings):
    from app.object_settings import classify_motion_state

    mask = np.ones((HEIGHT, WIDTH), bool)
    track = {'track_box': (0.45, 0.4, 0.05, 0.09), '_track_history': sightings, 'track_id': 1, 'track_age': 20, 'box': _box(0.45)}
    assert classify_motion_state({**track, '_light_only': True}, mask, 0.02) == ('still', 'light')
    # Further than half its own length is no redraw, whatever the light does.
    assert classify_motion_state({**track, '_light_only': True}, mask, 0.06) == ('moving', 'displacement')


def _alerts(tmp_path, monkeypatch, pictures, seen):
    frames = iter(pictures)

    def setup(lm):
        from app.detection_motion import detect_frame_motion  # after the app was reloaded

        monkeypatch.setattr(lm, 'detect_frame_motion', lambda camera_id, _image, **options: detect_frame_motion(
            camera_id, next(frames), **{**options, 'frame_size': (WIDTH, HEIGHT), 'shadow_suppression': 'off'}))

    _state, _settings, results, _routed = flow._drive(tmp_path, monkeypatch, seen, live=CONFIRM, setup=setup)
    return [index for index, result in enumerate(results) if result['event_id']]


def test_a_car_part_misread_while_a_beam_passes_never_alerts(tmp_path, monkeypatch):
    beams = [0.3, 0.38, 0.46, 0.54, 0.62]
    pictures = [_picture()] * QUIET + [_picture(beam=beam) for beam in beams]
    # The detector redraws its box a little on every check.
    misread = [[{'label': 'cat', 'confidence': 0.7, 'box': _box(0.45 + shift)}] for shift in (0, 0.012, 0, 0.012, 0)]
    assert _alerts(tmp_path, monkeypatch, pictures, [None] * QUIET + misread) == []


def test_a_cat_walking_through_the_beam_alerts(tmp_path, monkeypatch):
    beams = [0.3, 0.38, 0.46, 0.54, 0.62]
    boxes = [_box(0.6 - 0.06 * index) for index in range(len(beams))]
    pictures = [_picture()] * QUIET + [_picture(beam=beam, cat=box) for beam, box in zip(beams, boxes)]
    seen = [[{'label': 'cat', 'confidence': 0.7, 'box': dict(box)}] for box in boxes]
    assert _alerts(tmp_path, monkeypatch, pictures, [None] * QUIET + seen) == [QUIET + 1]
