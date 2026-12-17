"""Live Person and animal boxes, including detections on a person’s head."""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.overlap_suppression import (  # noqa: E402
    covering_animal,
    drop_people_boxed_as_animals,
    overlap_reason,
)


def _det(label, confidence, x, y, w, h):
    return {'label': label, 'confidence': confidence, 'box': {'x': x, 'y': y, 'width': w, 'height': h}}


# ── Person box drawn on an animal ─────────────────────────────────────────


def test_squat_person_box_on_a_stronger_cat_is_dropped():
    """The driveway cat: cat 85% and person 68% on the same spot. The person
    box is ~2.6x wider than tall in a 16:9 frame, so it is not a person."""
    cat = _det('cat', 0.85, 0.425, 0.465, 0.086, 0.04)
    person = _det('person', 0.68, 0.422, 0.46, 0.092, 0.064)
    assert drop_people_boxed_as_animals([cat, person], [cat, person], frame_aspect=16 / 9) == [cat]
    assert overlap_reason(person, [cat, person], frame_aspect=16 / 9) == 'Same object as cat (85%)'


def test_flat_stored_boxes_work_too():
    cat = {'label': 'cat', 'confidence': 0.85, 'x': 0.4, 'y': 0.4, 'width': 0.1, 'height': 0.05}
    person = {'label': 'person', 'confidence': 0.6, 'x': 0.4, 'y': 0.4, 'width': 0.1, 'height': 0.055}
    assert covering_animal(person, [cat]) is cat


@pytest.mark.parametrize(('person', 'animal'), [
    # A person standing over a large, confidently detected dog (the case that
    # removed the plain overlap rule): high overlap, but person-shaped.
    (_det('person', 0.65, 0.30, 0.28, 0.24, 0.42), _det('dog', 0.98, 0.32, 0.3, 0.21, 0.36)),
    # Someone holding a cat: the cat is a small part of the person's box.
    (_det('person', 0.6, 0.3, 0.2, 0.2, 0.6), _det('cat', 0.9, 0.35, 0.4, 0.08, 0.08)),
    # A squat person box over a WEAKER dog box is left alone.
    (_det('person', 0.9, 0.4, 0.4, 0.1, 0.05), _det('dog', 0.7, 0.4, 0.4, 0.1, 0.05)),
    # Not an animal: a person in a car's box is not suppressed here.
    (_det('person', 0.6, 0.4, 0.4, 0.1, 0.05), _det('car', 0.9, 0.4, 0.4, 0.1, 0.05)),
])
def test_people_who_are_not_the_animal_are_kept(person, animal):
    assert drop_people_boxed_as_animals([person], [person, animal], frame_aspect=16 / 9) == [person]


def test_shape_is_judged_in_pixels_not_normalized_units():
    """The same normalized boxes in a portrait frame are person-shaped."""
    cat = _det('cat', 0.85, 0.425, 0.465, 0.086, 0.04)
    person = _det('person', 0.68, 0.422, 0.46, 0.092, 0.064)
    assert covering_animal(person, [cat], frame_aspect=16 / 9) is cat
    assert covering_animal(person, [cat], frame_aspect=9 / 16) is None


def test_only_person_boxes_are_dropped():
    cat = _det('cat', 0.9, 0.4, 0.4, 0.1, 0.05)
    dog = _det('dog', 0.5, 0.4, 0.4, 0.1, 0.05)
    assert drop_people_boxed_as_animals([dog], [cat, dog]) == [dog]


np = pytest.importorskip("numpy")
pytest.importorskip("cv2")


class _DogAndPersonDetector:
    backend = 'onnx'
    available = True
    unavailable_reason = None

    def detect_frame(self, image, confidence=None):
        return [
            _det('dog', 0.98, 0.32, 0.3, 0.21, 0.36),
            _det('person', 0.65, 0.30, 0.28, 0.24, 0.42),
        ]


@pytest.mark.parametrize('dog_enabled', [True, False])
def test_higher_confidence_dog_cannot_hide_a_person(tmp_path, monkeypatch, dog_enabled):
    from tests.support import _m
    from tests.test_live_track_ordering import _load_app

    state = _load_app(tmp_path, monkeypatch)
    import app.live_monitor as _lm
    state.live_detection_history.pop('camera-drive', None)
    monkeypatch.setattr(state, 'detector', _DogAndPersonDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'fake.onnx'}, _m().utils.utc_now())
    monkeypatch.setattr(_lm, 'detect_frame_motion', lambda *a, **k: (False, 0.0, None, 0.0))
    monkeypatch.setattr(_lm, 'filter_detections_by_motion_mode', lambda detections, *a, **k: detections)
    alerts = []
    monkeypatch.setattr(_lm, 'submit_alert_notification_with_verification',
                        lambda triggered, *_args, **_kwargs: alerts.extend(row['label'] for row in triggered))
    rules = [
        {'label': label, 'enabled': enabled, 'min_confidence': 0.5,
         'alert_schedules': [{'push_enabled': True}]}
        for label, enabled in [('person', True), ('dog', dog_enabled)]
    ]
    camera = {
        'id': 'camera-drive', 'name': 'Driveway',
        'detection': {'object_detection_enabled': True, 'zones': [{
            'id': 'drive', 'name': 'Driveway', 'enabled': True, 'monitor_objects': True,
            'x': 0, 'y': 0, 'width': 1, 'height': 1,
            'object_rules': rules,
        }]},
        'recording': {'continuous': False},
    }
    event_id = _lm.process_live_stream_alerts(
        np.full((720, 1280, 3), 20, dtype=np.uint8),
        {'width': 1280, 'height': 720, 'timestamp': time.time()}, camera, enforce_interval=False,
    )
    assert event_id is not None
    expected = ['dog', 'person'] if dog_enabled else ['person']
    assert sorted(alerts) == expected
    assert sorted(d['label'] for d in state.database.get_event(event_id)['detections']) == expected
    history = state.live_detection_history['camera-drive']
    assert sorted(d['label'] for d in history[-1][1]) == expected


class _CatAndPersonDetector:
    backend = 'onnx'
    available = True
    unavailable_reason = None

    def detect_frame(self, image, confidence=None):
        return [
            _det('cat', 0.85, 0.425, 0.465, 0.086, 0.04),
            _det('person', 0.68, 0.422, 0.46, 0.092, 0.064),
        ]


def test_live_cycle_drops_the_squat_person_box_on_a_cat_and_logs_why(tmp_path, monkeypatch):
    """A camera watching only people: the cat is not watched, but it still
    explains the squat person box, which never reaches the alert rules."""
    from tests.support import _m
    from tests.test_live_track_ordering import _load_app

    state = _load_app(tmp_path, monkeypatch)
    import app.live_monitor as _lm
    state.live_detection_history.pop('camera-drive', None)
    monkeypatch.setattr(state, 'detector', _CatAndPersonDetector())
    state.database.set_setting('ai', {'backend': 'onnx', 'model_path': 'fake.onnx'}, _m().utils.utc_now())
    monkeypatch.setattr(_lm, 'detect_frame_motion', lambda *a, **k: (False, 0.0, None, 0.0))
    monkeypatch.setattr(_lm, 'filter_detections_by_motion_mode', lambda detections, *a, **k: detections)
    alerts = []
    monkeypatch.setattr(_lm, 'submit_alert_notification_with_verification',
                        lambda triggered, *_args, **_kwargs: alerts.extend(row['label'] for row in triggered))
    camera = {
        'id': 'camera-drive', 'name': 'Driveway',
        'detection': {'object_detection_enabled': True, 'zones': [{
            'id': 'drive', 'name': 'Driveway', 'enabled': True, 'monitor_objects': True,
            'x': 0, 'y': 0, 'width': 1, 'height': 1,
            'object_rules': [{'label': 'person', 'enabled': True, 'min_confidence': 0.5,
                              'alert_schedules': [{'push_enabled': True}]}],
        }]},
        'recording': {'continuous': False},
    }
    event_id = _lm.process_live_stream_alerts(
        np.full((720, 1280, 3), 20, dtype=np.uint8),
        {'width': 1280, 'height': 720, 'timestamp': time.time()}, camera, enforce_interval=False,
    )
    assert event_id is None
    assert alerts == []
    history = state.live_detection_history.get('camera-drive')
    assert history and not [d for d in history[-1][1] if d.get('label') == 'person']
    assert ('person', 'Same object as cat (85%)') in [(d['label'], d['reason']) for d in history[-1][2]]


# The reported doorway frame (800x450): an overhead camera boxed a woman's
# head "Cat 76%" inside her own person box.
def _px(label, confidence, x1, y1, x2, y2):
    return _det(label, confidence, x1 / 800, y1 / 450, (x2 - x1) / 800, (y2 - y1) / 450)


DOORWAY_PERSON = _px('person', 0.85, 345, 88, 490, 360)
DOORWAY_HEAD_CAT = _px('cat', 0.76, 346, 98, 428, 165)


def test_animal_box_on_a_persons_head_is_dropped():
    from app.overlap_suppression import drop_animals_on_heads, head_reason

    seen = [DOORWAY_PERSON, DOORWAY_HEAD_CAT]
    assert drop_animals_on_heads(seen, seen) == [DOORWAY_PERSON]
    assert head_reason(DOORWAY_HEAD_CAT, seen) == "A person's head (85% person)"


@pytest.mark.parametrize('animal', [
    _px('cat', 0.8, 360, 190, 450, 260),   # carried at the chest
    _px('cat', 0.8, 500, 300, 580, 360),   # at her feet, beside her
    _px('dog', 0.8, 330, 80, 520, 300),    # a large box: not a head
])
def test_animals_held_or_beside_a_person_are_kept(animal):
    from app.overlap_suppression import drop_animals_on_heads

    assert drop_animals_on_heads([DOORWAY_PERSON, animal], [DOORWAY_PERSON, animal]) == [DOORWAY_PERSON, animal]


def test_a_weak_person_box_does_not_hide_an_animal():
    from app.overlap_suppression import drop_animals_on_heads

    weak = {**DOORWAY_PERSON, 'confidence': 0.4}
    assert drop_animals_on_heads([weak, DOORWAY_HEAD_CAT], [weak, DOORWAY_HEAD_CAT]) == [weak, DOORWAY_HEAD_CAT]
