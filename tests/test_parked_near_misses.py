"""Objects that stay put just under the threshold (a parked car at night).

They must not be shown to the AI model every 20 seconds all night, nor use up
Second Look's two re-checks per cycle while a fainter cat goes unseen.
"""
from __future__ import annotations

import numpy as np
import pytest

from app import ai_near_miss as near
from app import second_look as sl

FRAME = np.zeros((720, 1280, 3), dtype=np.uint8)


class Clock:
    now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(near, 'time', clock)
    monkeypatch.setattr(sl, 'time', clock)
    near.reset()
    sl.reset()
    yield clock
    near.reset()
    sl.reset()


@pytest.fixture
def model(monkeypatch):
    """Answers each request at once; ``asked`` lists them, ``answer`` is the reply."""
    class Model:
        answer = True
        asked: list[str] = []

        def ask(self, _image, label, _camera):
            self.asked.append(label)
            return self.answer, 'because'

    model = Model()
    model.asked = []

    class Pool:
        def submit(self, fn, *args, **_kwargs):
            fn(*args, verifier=model)
            return True

    monkeypatch.setattr('app.postprocess_pool.verification_pool', lambda: Pool())
    monkeypatch.setattr('app.ai_verification.effective_ai_verification_settings',
                        lambda: {'server_url': 'http://model', 'model': 'm'})
    monkeypatch.setattr('app.diagnostics.log_ai_diagnostic', lambda *_a, **_k: None)
    return model


def _det(label='car', x=0.3, y=0.3, w=0.2, h=0.2, confidence=0.4):
    return {'label': label, 'confidence': confidence, 'box': {'x': x, 'y': y, 'width': w, 'height': h}}


def _run(clock, seconds, det, step=1.0):
    """Seconds in which ``det`` counted as confirmed, asking whenever it did not."""
    confirmed = 0
    for _ in range(int(seconds / step)):
        clock.now += step
        if near.is_confirmed('cam', det):
            confirmed += 1
        else:
            near.submit('cam', 'Cam', FRAME, det)
    return confirmed


@pytest.mark.parametrize(('answer', 'most'), [(True, 11), (False, 9)])
def test_a_parked_object_is_asked_about_less_and_less(clock, model, answer, most):
    model.answer = answer
    _run(clock, 3600, _det())
    assert 5 <= len(model.asked) <= most  # was 180 (yes) or 60 (no) an hour


def test_a_different_answer_starts_again_at_the_short_period(clock, model):
    _run(clock, 300, _det())
    model.answer = False
    while near.is_confirmed('cam', _det()):
        clock.now += 1
    model.asked.clear()
    near.submit('cam', 'Cam', FRAME, _det())
    clock.now += near.REJECT_TTL_SECONDS - 1
    assert not near.submit('cam', 'Cam', FRAME, _det())
    clock.now += 2
    assert near.submit('cam', 'Cam', FRAME, _det())


def test_one_wrong_answer_is_not_kept_for_long(clock, model):
    near.submit('cam', 'Cam', FRAME, _det())
    assert near.is_confirmed('cam', _det())
    clock.now += near.CONFIRM_TTL_SECONDS + 1
    assert not near.is_confirmed('cam', _det())


def test_an_object_that_moves_is_still_asked_about_beside_a_parked_one(clock, model):
    _run(clock, 600, _det())
    assert near.is_confirmed('cam', _det())
    beside = _det(x=0.38)  # overlaps the parked one by well over MATCH_IOU
    assert not near.is_confirmed('cam', beside)
    model.asked.clear()
    clock.now += near.MIN_SUBMIT_INTERVAL_SECONDS
    assert near.submit('cam', 'Cam', FRAME, beside) and model.asked == ['car']


def test_a_moving_object_keeps_its_answer_for_the_first_period(clock, model):
    near.submit('cam', 'Cam', FRAME, _det())
    clock.now += near.CONFIRM_TTL_SECONDS - 1
    assert near.is_confirmed('cam', _det(x=0.38))


def test_an_object_gone_for_a_while_is_new_again(clock, model):
    _run(clock, 100, _det())
    clock.now += near.MAX_TTL_SECONDS + near.REPEAT_GRACE_SECONDS + 1
    near.submit('cam', 'Cam', FRAME, _det())
    clock.now += near.CONFIRM_TTL_SECONDS + 1
    assert not near.is_confirmed('cam', _det())


class Detector:
    """Sees a cat only in the crop around the cat; never confirms the cars."""

    def __init__(self, frame):
        self.frame, self.calls = frame, 0

    def detect_frame(self, image, confidence=0.0):
        self.calls += 1
        if image.max() == 0:
            return []
        return [_det('cat', x=0.3, y=0.3, w=0.4, h=0.4, confidence=0.8)]


def _scene():
    frame = FRAME.copy()
    cat = _det('cat', x=0.8, y=0.8, w=0.06, h=0.06, confidence=0.32)
    frame[620, 1060] = 255  # inside the cat's crop only
    cars = [_det(x=0.1, y=0.1), _det(x=0.5, y=0.1, confidence=0.45)]
    return frame, cars, cat


def test_parked_cars_do_not_keep_a_fainter_cat_from_second_look(clock):
    frame, cars, cat = _scene()
    detector = Detector(frame)
    found = []
    for _ in range(10):
        clock.now += 0.3
        before = detector.calls
        kept = sl.confirm_borderline_detections(detector, frame, [*cars, cat], threshold=0.5, camera_id='cam')
        assert detector.calls - before <= 2 * sl.MAX_CANDIDATES
        found.append([det['label'] for det in kept])
    # The cars go first once; after that the cat is looked at every cycle.
    assert found == [[]] + [['cat']] * 9


def test_failures_are_kept_per_camera_and_forgotten(clock):
    frame, cars, cat = _scene()
    detector = Detector(frame)
    look = lambda camera: [d['label'] for d in sl.confirm_borderline_detections(  # noqa: E731
        detector, frame, [*cars, cat], threshold=0.5, camera_id=camera)]
    assert look('cam') == []
    assert look('other') == []
    clock.now += sl.FAILED_MEMORY_SECONDS + 1
    assert look('cam') == []


def test_every_failing_candidate_gets_its_turn(clock):
    frame = FRAME
    dets = [_det(x=0.05 + 0.2 * i, w=0.1, confidence=0.45 - 0.02 * i) for i in range(4)]
    looked = []
    for _ in range(4):
        clock.now += 0.3
        rejected = []
        sl.confirm_borderline_detections(
            Detector(frame), frame, dets, threshold=0.5, camera_id='cam', rejected=rejected)
        looked.append({round(d['box']['x'], 2) for d in rejected if 'at a time' not in d['reason']})
    assert looked == [{0.05, 0.25}, {0.45, 0.65}, {0.05, 0.25}, {0.45, 0.65}]


def test_an_ai_confirmed_object_does_not_use_a_recheck(clock):
    frame, cars, cat = _scene()
    kept = sl.confirm_borderline_detections(
        Detector(frame), frame, [*cars, cat], threshold=0.5, ai_confirmed=lambda det: det['label'] == 'car')
    assert sorted(det['label'] for det in kept) == ['car', 'car', 'cat']
