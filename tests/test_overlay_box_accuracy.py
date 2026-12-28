"""Overlay boxes surround what moved.

Guards the motion box drawn on playback, events and snapshots (it used to be the
largest scrap of changed detail anywhere in the zone), the live status that hid
the live view's boxes during every check, and snapshot lines at 4K.
"""

from __future__ import annotations

import time

import cv2
import numpy as np
import pytest

from app import detection_status
from app import state as _state
from app.detection_state import clear_frame_motion_state, detect_frame_motion, motion_localization_mask
from app.live_snapshot import render_live_snapshot_jpeg_overlay
from app.zone_detection import localize_playback_motion, zone_motion_detections
from tests.support import _load_app, _m

ZONE = {'id': 'yard', 'name': 'Yard', 'enabled': True, 'monitor_motion': True,
        'x': 0, 'y': 0, 'width': 1, 'height': 1,
        'object_rules': [{'label': 'motion', 'min_confidence': 0.0}]}
SHAPE = (240, 320)


def _settings(**zone):
    return {'detection': {'zones': [{**ZONE, **zone}]}}


def _overlap(box, expected):
    x, y, w, h = expected
    across = max(0, min(box['x'] + box['width'], x + w) - max(box['x'], x))
    down = max(0, min(box['y'] + box['height'], y + h) - max(box['y'], y))
    return across * down / (box['width'] * box['height'] + w * h - across * down)


def _boxed(mask, **zone):
    settings = _settings(**zone)
    raw = zone_motion_detections(settings, 1.0, diff_mask=mask, frame_size=SHAPE[::-1])
    [detection] = localize_playback_motion(settings, raw, mask, mask)
    return detection['box']


def test_a_subject_in_pieces_gets_one_box():
    mask = np.zeros(SHAPE, dtype=bool)
    mask[60:100, 100:130] = True     # shirt
    mask[106:140, 104:126] = True    # legs, past the gap the mask bridges by itself
    mask[200:206, 300:306] = True    # a leaf on the other side
    assert _overlap(_boxed(mask), (100 / 320, 60 / 240, 30 / 320, 80 / 240)) > 0.98


def test_the_box_stays_on_the_subject_and_not_on_a_busier_scrap():
    camera = 'overlay-scrap'
    clear_frame_motion_state(camera)
    rng = np.random.default_rng(3)
    background = np.full((*SHAPE, 3), 90, dtype=np.uint8)
    detect_frame_motion(camera, background, algorithm='mog2')
    subject = np.zeros(SHAPE, dtype=np.float32)
    subject[60:180, 40:120] = 110    # a plain subject with soft edges, so little fine detail
    frame = (background + cv2.GaussianBlur(subject, (0, 0), 5)[..., None]).astype(np.uint8)
    frame[20:32, 280:300] = rng.integers(0, 255, (12, 20, 1), dtype=np.uint8)
    _, confidence, mask, _ = detect_frame_motion(camera, frame, algorithm='mog2')
    raw = zone_motion_detections(_settings(), confidence, diff_mask=mask, frame_size=(mask.shape[1], mask.shape[0]))
    [detection] = localize_playback_motion(_settings(), raw, motion_localization_mask(camera, mask), mask)
    clear_frame_motion_state(camera)
    # The soft edge changes too, so the box is a little larger than the subject.
    assert _overlap(detection['box'], (40 / 320, 60 / 240, 80 / 320, 120 / 240)) > 0.75


def test_movement_inside_the_drawn_shape_comes_first():
    triangle = [{'x': 0, 'y': 0}, {'x': 1, 'y': 0}, {'x': 0, 'y': 1}]
    mask = np.zeros(SHAPE, dtype=bool)
    mask[180:230, 240:310] = True    # larger, in the rectangle but outside the triangle
    mask[40:70, 40:70] = True
    assert _overlap(_boxed(mask, points=triangle), (40 / 320, 40 / 240, 30 / 320, 30 / 240)) > 0.98
    # Nothing moved inside the shape: show what set the zone off.
    mask[40:70, 40:70] = False
    assert _overlap(_boxed(mask, points=triangle), (240 / 320, 180 / 240, 70 / 320, 50 / 240)) > 0.98


@pytest.mark.parametrize('zone', [{'points': 'junk'}, {'points': [{'x': 'a'}] * 3}, {'points': [{}, {}, {}]}])
def test_a_malformed_shape_still_gets_a_box(zone):
    mask = np.zeros(SHAPE, dtype=bool)
    mask[40:90, 40:90] = True
    assert _overlap(_boxed(mask, **zone), (40 / 320, 40 / 240, 50 / 320, 50 / 240)) > 0.98


def test_boxes_stay_published_while_the_next_check_runs(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    mods = _m()
    state, monitor = mods.state, mods.live_monitor
    camera_id = 'cam-live'
    during = []

    class FakeDetector:
        backend, available, unavailable_reason = 'onnx', True, None

        def detect_image(self, _image, confidence=None):
            during.append(dict(state.live_detection_status.get(camera_id) or {}))
            return [{'label': 'cat', 'confidence': 0.9, 'box': {'x': 0.4, 'y': 0.4, 'width': 0.2, 'height': 0.2}}]

    monkeypatch.setattr(state, 'detector', FakeDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'models/fake.onnx'}, mods.utils.utc_now())
    zone = {**ZONE, 'monitor_objects': True, 'object_rules': [{'label': 'cat', 'enabled': True, 'min_confidence': 0.3}]}
    settings = {'id': camera_id, 'name': 'Yard', 'detection': {'zones': [zone]}, 'recording': {'continuous': False}}
    base = time.time() - 5
    seen = []
    for offset in (0.0, 1.0, 2.0, 3.0):
        monitor.process_live_stream_alerts(
            b'jpeg', {'timestamp': base + offset, 'width': 1280, 'height': 720}, settings, enforce_interval=False,
        )
        status = state.live_detection_status[camera_id]
        # Every finished check says which frame its boxes belong to.
        assert status['frame_timestamp'] == pytest.approx(base + offset)
        seen.append([item['label'] for item in status['detections']])
    assert seen[-1] == ['cat']
    # While the last check ran, the one before it was still published.
    assert [item['label'] for item in during[-1]['detections']] == ['cat']
    assert during[-1]['frame_timestamp'] == pytest.approx(base + 2.0)
    assert during[-1]['reason'] != 'Motion sample measured.'


def test_a_first_measurement_is_shown_before_any_check_finished():
    camera_id = 'cam-first-sample'
    _state.live_detection_status.pop(camera_id, None)
    try:
        detection_status.update_live_detection_status(
            camera_id, **detection_status.motion_sample_status(camera_id, motion_fraction=0.2),
        )
        status = _state.live_detection_status[camera_id]
        assert (status['state'], status['detections'], status['motion_fraction']) == ('checked', [], 0.2)
        # An error clears the boxes, and the next measurement does not bring them back.
        detection_status.update_live_detection_status(camera_id, state='error', detections=[])
        assert detection_status.motion_sample_status(camera_id, motion_fraction=0.1)['state'] == 'checked'
    finally:
        _state.live_detection_status.pop(camera_id, None)


def _snapshot(width, height, box, label='cat'):
    blank = cv2.imencode('.jpg', np.zeros((height, width, 3), np.uint8))[1].tobytes()
    drawn = render_live_snapshot_jpeg_overlay(
        blank, [{'label': label, 'confidence': 0.9, 'box': box}], box_colors={},
    )
    return cv2.imdecode(np.frombuffer(drawn, np.uint8), cv2.IMREAD_COLOR)


def test_snapshot_lines_keep_their_share_of_a_4k_picture():
    box = {'x': 0.3, 'y': 0.3, 'width': 0.4, 'height': 0.4}

    def side_thickness(width, height):
        picture = _snapshot(width, height, box)
        row = picture[height // 2, :width // 2, 1] > 110
        return int(row.sum())

    assert side_thickness(1280, 720) <= 4
    assert side_thickness(3840, 2160) >= 5


def test_a_snapshot_label_at_the_right_edge_is_whole():
    def label_width(x):
        picture = _snapshot(1280, 720, {'x': x, 'y': 0.4, 'width': 0.04, 'height': 0.2}, 'traffic_light')
        columns = np.flatnonzero((picture[262:281, :, 1] > 110).any(axis=0))
        return int(columns[-1] - columns[0])

    assert label_width(0.95) == pytest.approx(label_width(0.3), abs=4)
