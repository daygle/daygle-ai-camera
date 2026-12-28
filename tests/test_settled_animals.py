"""A cat that walked in and sat down still counts under Moving Only.

The detector also calls parts of a parked car a cat, always in the same place.
That one must stay ignored, whatever passes in front of it. The pictures go
through the real motion engines; only the detector is a stub.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np  # noqa: E402
import pytest  # noqa: E402

import app.main as app_main  # noqa: E402  -- break the circular-import gate
assert app_main is sys.modules["app.main"]

from app import settled_animals  # noqa: E402
from app import state as st  # noqa: E402
from app.detection_motion import clear_frame_motion_state, detect_frame_motion  # noqa: E402
from app.object_settings import annotate_motion_states, filter_detections_by_motion_mode  # noqa: E402
from app.region_detection import detect_with_region_boost  # noqa: E402
import tests.test_cat_detection_flow as flow  # noqa: E402
from tests.test_headlights import CONFIRM, HEIGHT, QUIET, WIDTH, _alerts, _box, _cells, _picture  # noqa: E402

CAMERA = 'settled'
SEAT = _box(0.5)
MOVING_ONLY = {'default_mode': 'moving', 'modes': {}, 'still_alerts': {}}


class _Watch:
    """Feeds pictures and stubbed detections through motion, marking and filter."""

    def __init__(self, algorithm='mog2'):
        self.options = {'algorithm': algorithm, 'shadow_suppression': 'off', 'frame_size': (WIDTH, HEIGHT)}
        self.now = 1000.0
        clear_frame_motion_state(CAMERA)
        for _ in range(8):
            detect_frame_motion(CAMERA, _picture(), **self.options)

    def check(self, picture, box=None, *, state=None, label='cat', track=1, after=1.2):
        """Whether the detection survived the still/moving filter (None: no detection)."""
        self.now += after
        mask = detect_frame_motion(CAMERA, picture, **self.options)[2]
        found = [] if box is None else [{'label': label, 'confidence': 0.7, 'box': dict(box), 'track_id': track}]
        found = annotate_motion_states(found, mask)
        if state:
            found = [{**detection, 'motion_state': state} for detection in found]
        settled_animals.mark_settled_animals(CAMERA, found, now=self.now)
        return bool(filter_detections_by_motion_mode(found, mask, MOVING_ONLY)) if found else None


def _arrive(watch, **options):
    assert watch.check(_picture(cat=SEAT), SEAT, state='moving', **options)


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
def test_a_cat_that_sat_down_still_counts(algorithm):
    watch = _Watch(algorithm)
    _arrive(watch)
    sitting = _picture(cat=SEAT)
    assert [watch.check(sitting, SEAT, state='still') for _ in range(6)] == [True] * 6


def test_it_stops_counting_a_minute_after_it_last_moved():
    watch = _Watch()
    _arrive(watch)
    sitting = _picture(cat=SEAT)
    assert watch.check(sitting, SEAT, state='still', after=settled_animals.SETTLED_SECONDS - 1)
    assert not watch.check(sitting, SEAT, state='still', after=2)


def test_the_same_cat_counts_after_the_tracker_lost_it():
    watch = _Watch()
    _arrive(watch)
    sitting = _picture(cat=SEAT)
    watch.check(sitting)
    assert watch.check(sitting, SEAT, state='still', track=2)
    # The detector may also change its mind about which animal it is.
    assert watch.check(sitting, SEAT, state='still', track=3, label='dog')


def test_a_still_thing_that_was_always_there_never_counts():
    """Part of a parked car, read as moving once because something crossed it."""
    watch = _Watch()
    assert watch.check(_picture(cat=SEAT), SEAT, state='moving')
    assert not any(watch.check(_picture(), SEAT, state='still') for _ in range(4))


def test_something_passing_in_front_does_not_count():
    watch = _Watch()
    assert watch.check(_picture(), SEAT, state='moving')
    assert not watch.check(_picture(cat=SEAT), SEAT, state='still')  # it is in front of the box now
    assert not watch.check(_picture(), SEAT, state='still')


def test_a_still_animal_nobody_saw_arrive_does_not_count():
    watch = _Watch()
    sitting = _picture(cat=SEAT)
    assert not any(watch.check(sitting, SEAT, state='still') for _ in range(3))


def test_only_animals_are_followed():
    watch = _Watch()
    _arrive(watch, label='person')
    assert not watch.check(_picture(cat=SEAT), SEAT, state='still', label='person')


def test_a_dimmed_picture_is_not_something_new():
    watch = _Watch()
    assert watch.check(_picture(), SEAT, state='moving')
    dimmed = (_picture() * 0.6).astype(np.uint8)
    assert not any(watch.check(dimmed, SEAT, state='still') for _ in range(3))


def test_nothing_is_kept_once_the_visit_is_over():
    watch = _Watch()
    _arrive(watch)
    assert CAMERA in st._animal_visits
    watch.check(_picture(), after=settled_animals.SETTLED_SECONDS + 1)
    assert CAMERA not in st._animal_visits


def test_a_cat_seen_walking_once_then_sitting_alerts(tmp_path, monkeypatch):
    """The whole live cycle, with 2 of 3 checks needed to confirm."""
    pictures = [_picture()] * QUIET + [_picture(cat=SEAT)] * 6
    seen = [[{'label': 'cat', 'confidence': 0.7, 'box': dict(SEAT)}]] * 6
    alerts = _alerts(tmp_path, monkeypatch, pictures, [None] * QUIET + seen)
    assert alerts and alerts[0] <= QUIET + 2


def test_a_car_part_misread_as_a_cat_never_alerts(tmp_path, monkeypatch):
    pictures = [_picture()] * QUIET + [_picture(cat=SEAT)] + [_picture()] * 6
    seen = [[{'label': 'cat', 'confidence': 0.7, 'box': dict(SEAT)}]] * 7
    assert _alerts(tmp_path, monkeypatch, pictures, [None] * QUIET + seen) == []


def _spots(watch, watched=True):
    return settled_animals.spots_to_watch(CAMERA, now=watch.now, is_watched=lambda label: watched and label == 'cat')


def test_the_spot_is_watched_until_the_cat_leaves():
    watch = _Watch()
    assert _spots(watch) == []
    _arrive(watch)
    watch.check(_picture(cat=SEAT))    # the detector sees nothing without a close-up
    assert _spots(watch) == [tuple(SEAT.values())]
    assert _spots(watch, watched=False) == []
    watch.check(_picture())
    assert _spots(watch) == []


@pytest.mark.parametrize('labels', [('dog', 'cat'), ('cat', 'dog')])
def test_the_spot_is_watched_whichever_check_called_it_a_cat(labels):
    watch = _Watch()
    _arrive(watch, label=labels[0])
    sitting = _picture(cat=SEAT)
    watch.check(sitting, SEAT, state='still', label=labels[0])
    watch.check(sitting, SEAT, state='still', label=labels[1])
    assert len(_spots(watch)) == 1


def test_the_spot_is_not_watched_forever():
    watch = _Watch()
    _arrive(watch)
    watch.check(_picture(cat=SEAT), after=settled_animals.SETTLED_SECONDS + 1)
    assert _spots(watch) == []


class _CloseUpOnly:
    """Sees the cat only in a close-up, like a distant one."""

    def __init__(self):
        self.crops = []

    def detect_frame(self, crop, confidence=None):
        self.crops.append(crop.shape[:2])
        return [{'label': 'cat', 'confidence': 0.7, 'box': {'x': 0.4, 'y': 0.4, 'width': 0.2, 'height': 0.2}}]


@pytest.mark.parametrize('mask', [None, np.zeros((HEIGHT, WIDTH), dtype=bool)])
def test_a_watched_spot_gets_a_close_up_without_motion(mask):
    detector = _CloseUpOnly()
    picture = _picture(cat=SEAT)
    assert detect_with_region_boost(detector, picture, mask, [], confidence=0.3) == []
    assert not detector.crops
    found = detect_with_region_boost(detector, picture, mask, [], confidence=0.3, watch=[tuple(SEAT.values())])
    assert len(detector.crops) == 1 and len(found) == 1
    box = found[0]['box']
    assert abs(box['x'] + box['width'] / 2 - 0.525) < 0.01 and abs(box['y'] + box['height'] / 2 - 0.445) < 0.01


def test_a_distant_cat_is_still_found_after_it_sat_down(tmp_path, monkeypatch):
    """The whole live cycle with the real Region Boost and a detector that only
    recognises the cat in a close-up."""
    def tagged(cat):
        picture = _picture(cat=SEAT if cat else None)
        if cat:  # so the stub can tell where the cat is in a crop
            x, y, w, h = _cells(SEAT)
            picture[y:y + h, x:x + w, 0] = 255
        return picture

    pictures = [tagged(False)] * QUIET + [tagged(True)] * 7
    close_ups = []

    def detect_frame(crop, confidence=None):
        height, width = crop.shape[:2]
        rows, columns = np.nonzero((crop[..., 0] == 255) & (crop[..., 1] < 255))
        if (height, width) == (HEIGHT, WIDTH) or not rows.size:
            return []
        close_ups[-1] += 1
        return [{'label': 'cat', 'confidence': 0.7, 'box': {
            'x': columns.min() / width, 'y': rows.min() / height,
            'width': (np.ptp(columns) + 1) / width, 'height': (np.ptp(rows) + 1) / height,
        }}]

    def setup(lm):
        cycle, frames = lm.process_live_stream_alerts, iter(pictures)
        lm._state.detector.detect_frame = detect_frame
        from app.detection_motion import detect_frame_motion as detect  # after the app was reloaded

        monkeypatch.setattr(lm, 'detect_frame_motion', lambda camera_id, image, **options: detect(
            camera_id, image, **{**options, 'frame_size': (WIDTH, HEIGHT), 'shadow_suppression': 'off'}))

        def with_picture(_image, frame, settings, **options):
            close_ups.append(0)
            return cycle(next(frames), {**frame, 'width': WIDTH, 'height': HEIGHT}, settings, **options)

        monkeypatch.setattr(lm, 'process_live_stream_alerts', with_picture)

    live = {**CONFIRM, 'object_detection_region_boost': True}
    _state, _settings, results, _routed = flow._drive(tmp_path, monkeypatch, [None] * len(pictures), live=live, setup=setup)
    assert close_ups == [0] * QUIET + [1] * 7
    alerts = [index for index, result in enumerate(results) if result['event_id']]
    assert alerts and alerts[0] <= QUIET + 2
