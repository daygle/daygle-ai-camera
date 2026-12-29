"""A small animal walking across a high-resolution camera at night.

A cat on a 4K driveway camera covers more than its own length between two
checks, and changes far too little of the picture for the frame-wide motion
gate. Each test drives the real tracker or the real detection cycle through one
way such a cat was recognised on every check and still never alerted.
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

import tests.test_cat_detection_flow as flow  # noqa: E402

CONFIRM = {'detection_confirm_frames': 2, 'detection_confirm_window': 3, 'detection_confirm_iou': 0.1}
CAT_WIDTH = 0.029  # 112 of 3840 pixels
STEP = 0.068       # 1.2 m/s with a check every 1.2 s: 2.3 body lengths


def _cat(x, y=0.3, *, label='cat', confidence=0.85):
    return {'label': label, 'confidence': confidence,
            'box': {'x': x, 'y': y, 'width': CAT_WIDTH, 'height': 0.031}}


@pytest.fixture
def slow_checks(monkeypatch):
    monkeypatch.setattr(flow, 'CYCLE_SECONDS', 1.2)
    # As fine as the motion picture of the Cat / Small Animal profile.
    monkeypatch.setattr(flow, 'MASK_W', 640)
    monkeypatch.setattr(flow, 'MASK_H', 480)


def _alerts(results):
    return [index for index, result in enumerate(results) if result['event_id'] is not None]


def _track(camera, sightings, *, changed=True, seconds=1.2):
    """Track ids of one detection per cycle, ``seconds`` apart."""
    import app.object_tracking as tracking
    import app.state as state

    state._object_tracks.pop(camera, None)
    ids = []
    clock = [1000.0]
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tracking.time, 'time', lambda: clock[0])
        for sighting in sightings:
            found = tracking.update_object_tracks(
                camera, [sighting] if sighting else [], has_changed_pixels=lambda _det: changed,
            )
            ids.append(found[0]['track_id'] if found else None)
            clock[0] += seconds
    return ids


def test_a_cat_that_outruns_its_own_length_alerts_on_the_second_look(tmp_path, monkeypatch, slow_checks):
    path = [[_cat(0.8 - STEP * index)] for index in range(6)]
    _state, _settings, results, _routed = flow._drive(
        tmp_path, monkeypatch, path, live=CONFIRM, frame_has_motion=False,
    )
    assert _alerts(results) == [1]
    assert len({cat.get('track_id') for result in results for cat in result['cats']}) == 1


def test_a_cat_seen_clearly_is_followed_through_a_weaker_look():
    path = [_cat(0.8), _cat(0.8 - STEP), _cat(0.8 - 2 * STEP, confidence=0.35), None, _cat(0.8 - 4 * STEP)]
    ids = _track('small-weaker', path)
    assert ids[0] == ids[1] == ids[2] == ids[4]


def test_two_motionless_things_misread_as_cats_in_turn_stay_two():
    path = [_cat(0.8), _cat(0.8 - STEP), _cat(0.8), _cat(0.8 - STEP)]
    ids = _track('small-still', path, changed=False)
    assert ids[0] != ids[1]


def test_unsure_sightings_far_apart_are_not_joined():
    """Rain and insects change pixels too, but score low and never settle."""
    path = [_cat(0.8, confidence=0.4), _cat(0.8 - STEP, confidence=0.4), _cat(0.8 - 2 * STEP, confidence=0.45)]
    assert len(set(_track('small-noise', path))) == 3


def test_a_cat_is_not_followed_further_than_it_can_run():
    path = [_cat(0.8), _cat(0.8 - STEP)]
    # The same step in a fifth of a second would be 12 body lengths a second.
    assert len(set(_track('small-jump', path, seconds=0.2))) == 2


def test_an_animal_the_user_added_to_the_group_is_followed_too(monkeypatch):
    import app.object_tracking as tracking

    path = [_cat(0.8, label='rabbit'), _cat(0.8 - STEP, label='rabbit')]
    assert len(set(_track('small-rabbit', path))) == 2
    monkeypatch.setattr(tracking, 'cached_label_groups', lambda: {'animal': frozenset({'rabbit'})})
    assert len(set(_track('small-rabbit', path))) == 1
    assert len(set(_track('small-cat', [_cat(0.8), _cat(0.8 - STEP)]))) == 1


def test_people_keep_the_shorter_reach():
    path = [_cat(0.8, label='person'), _cat(0.8 - STEP, label='person')]
    assert len(set(_track('small-person', path))) == 2


@pytest.mark.parametrize('always_run', [True, False])
def test_a_periodic_scan_keeps_the_movement_of_a_small_animal(tmp_path, monkeypatch, slow_checks, always_run):
    """The scan dropped its cycle's motion mask, so a cat first seen on it read
    still, and Region Boost had nothing to zoom in on."""
    live = {**CONFIRM, 'periodic_scan_interval_seconds': 1, 'always_run_object_detection': always_run}
    path = [[_cat(0.8 - STEP * index)] for index in range(3)]
    _state, _settings, results, _routed = flow._drive(
        tmp_path, monkeypatch, path, live=live, frame_has_motion=False,
    )
    assert _alerts(results) == [1]


def test_a_periodic_scan_of_a_quiet_frame_leaves_motion_rules_silent(tmp_path, monkeypatch, slow_checks):
    seen = []

    def spy(lm):
        real = lm.zone_motion_detections
        monkeypatch.setattr(lm, 'zone_motion_detections', lambda *args, **kwargs: (
            seen.append(kwargs.get('diff_mask')) or real(*args, **kwargs)))

    live = {'periodic_scan_interval_seconds': 1, 'always_run_object_detection': False}
    flow._drive(tmp_path, monkeypatch, [[_cat(0.8)]], live=live, frame_has_motion=False, setup=spy)
    assert seen == [None]


@pytest.mark.parametrize('mode', ['day', 'night'])
def test_the_small_animal_preset_keeps_a_small_cat_in_the_motion_picture(mode):
    """At 320x240 the speckle clean-up erased a sitting cat this size."""
    from app.detection_motion import detect_frame_motion
    from app.profile_presets import _BUILTIN_PRESET_GROUPS

    preset = next(group for group in _BUILTIN_PRESET_GROUPS if group['id'] == 'cat-small-animal')[mode]
    rng = np.random.default_rng(1)

    def frame(cat):
        picture = np.full((1080, 1920, 3), 110, np.uint8)
        if cat:  # 14 x 34 of 1080p pixels
            picture[500:534, 900:914] = 140
        return np.clip(picture + rng.normal(0, 3, picture.shape), 0, 255).astype(np.uint8)

    def mask(cat):
        return detect_frame_motion(
            f'small-preset-{mode}', frame(cat),
            pixel_threshold=preset['motion_pixel_threshold'], denoise=preset['motion_denoise'],
            shadow_suppression=preset['motion_shadow_suppression'],
            frame_size=(preset['motion_frame_width'], preset['motion_frame_height']),
        )[2]

    for _ in range(5):
        mask(False)
    assert mask(True).sum() >= 20


def test_the_corner_of_a_parked_car_redrawn_each_time_is_not_a_moving_cat(monkeypatch):
    """Boxes the detector drew on a parked car's roof corner in a real clip."""
    import app.object_settings as object_settings
    import app.object_tracking as tracking
    import app.state as state

    boxes = [(0.673, 0.227, 0.032, 0.066), (0.663, 0.222, 0.040, 0.058), (0.655, 0.219, 0.045, 0.050)]
    states = []
    state._object_tracks.pop('small-corner', None)
    clock = [1000.0]
    monkeypatch.setattr(tracking.time, 'time', lambda: clock[0])
    for x, y, width, height in boxes:
        corner = {'label': 'cat', 'confidence': 0.4, 'box': {'x': x, 'y': y, 'width': width, 'height': height}}
        tracked = tracking.update_object_tracks('small-corner', [corner])
        states += [det['motion_state'] for det in
                   object_settings.annotate_motion_states(tracked, np.zeros((480, 640), bool))]
        clock[0] += 1.2
    assert states == ['still'] * 3


def test_what_region_boost_almost_recognised_is_logged():
    from app.region_detection import detect_with_region_boost

    frame = np.zeros((2160, 3840, 3), np.uint8)
    mask = np.zeros((480, 640), bool)
    mask[140:155, 510:530] = True
    asked = []

    class Detector:
        def detect_frame(self, image, confidence=None):
            asked.append(confidence)
            box = {'x': 0.45, 'y': 0.4, 'width': 0.1, 'height': 0.1}
            aside = {'x': 0.1, 'y': 0.1, 'width': 0.1, 'height': 0.1}
            found = [('cat', 0.28, box), ('dog', 0.7, box), ('dog', 0.25, box), ('cat', 0.22, box), ('bird', 0.1, aside)]
            return [{'label': label, 'confidence': score, 'box': dict(where)}
                    for label, score, where in found if score >= confidence]

    faint: list = []
    kept = detect_with_region_boost(Detector(), frame, mask, [], confidence=0.3, faint=faint, faint_floor=0.2)
    assert [(det['label'], det['confidence']) for det in kept] == [('dog', 0.7)]
    assert [(det['label'], det['confidence'], det['detector_pass'], det['reason']) for det in faint] == [
        ('cat', 0.28, 'region_boost', 'Below the detection minimum (0.28 < 0.30)'),
    ]
    assert asked == [0.2]
    assert detect_with_region_boost(Detector(), frame, mask, [], confidence=0.3) == kept
    assert asked == [0.2, 0.3]


def _crops_of(areas):
    """One entry per crop Region Boost looked at: whether the cat was in it."""
    from app.region_detection import detect_with_region_boost

    frame = np.zeros((2160, 3840, 3), np.uint8)
    frame[640:690, 3080:3160] = 200
    mask = np.zeros((480, 640), bool)
    for x, y, width, height in areas:
        mask[y:y + height, x:x + width] = True
    crops = []

    class Detector:
        def detect_frame(self, image, confidence=None):
            crops.append(bool(image.any()))
            return []

    detect_with_region_boost(Detector(), frame, mask, [], confidence=0.3)
    return crops


CAT_AREA = (510, 140, 20, 14)


def test_a_small_animal_gets_its_close_up_while_bushes_move():
    bushes = [(20 + 120 * index, 330, 50, 40) for index in range(5)]
    crops = _crops_of([*bushes, CAT_AREA])
    assert len(crops) == 6 and crops.count(True) == 1


def test_the_number_of_close_ups_stays_limited():
    bushes = [(20 + 60 * index, 330, 30, 30) for index in range(10)]
    assert len(_crops_of(bushes)) == 6


def test_small_movements_side_by_side_share_one_close_up():
    assert _crops_of([CAT_AREA, (535, 150, 8, 8), (495, 150, 8, 8)]) == [True]


def test_a_big_moving_area_does_not_stand_in_for_the_close_up_of_a_cat():
    """A crop of half the frame shows the cat hardly any larger than before."""
    # One L-shaped area along the top and left: the cat is within its bounds, not part of it.
    around = [(330, 60, 270, 3), (330, 60, 3, 240)]
    assert _crops_of([*around, CAT_AREA]) == [True, True]


# --- An animal walking straight at the camera --------------------------------

def test_the_scattered_outline_of_a_head_on_animal_gets_a_close_up():
    """Towards the camera an animal changes the picture only along its narrow
    outline: here two 4x4 patches of a 640x480 mask."""
    assert _crops_of([(514, 142, 4, 4), (521, 148, 4, 4)]) == [True]


def test_a_single_speck_of_a_fine_mask_gets_no_close_up():
    assert _crops_of([(514, 142, 3, 3)]) == []


@pytest.mark.parametrize(('width', 'height', 'patch', 'crops'), [(320, 240, 3, 1), (320, 240, 2, 0)])
def test_a_coarse_mask_keeps_its_floor(width, height, patch, crops):
    from app.region_detection import _MIN_REGION_AREA_FRAC, _motion_region_boxes

    mask = np.zeros((height, width), bool)
    mask[100:100 + patch, 100:100 + patch] = True
    boxes = _motion_region_boxes(mask, max_regions=None, min_area_frac=_MIN_REGION_AREA_FRAC, pad_frac=0.25)
    assert len(boxes) == crops


HEAD_ON = {'x': 0.75, 'y': 0.3, 'width': 0.012, 'height': 0.045}


def _zoomed(label='cat', confidence=0.83, person=0.0, box=HEAD_ON):
    return {'label': label, 'confidence': confidence, 'box': dict(box), '_zoomed_person': person}


def _wide_person(confidence=0.76, box=HEAD_ON):
    return {'label': 'person', 'confidence': confidence, 'box': dict(box), 'detector_pass': 'tile'}


@pytest.mark.parametrize('animal', [
    _zoomed(), _zoomed(confidence=0.63), _zoomed(label='dog', confidence=0.73), _zoomed(confidence=0.68, person=0.61),
])
def test_the_close_up_of_a_head_on_animal_settles_that_it_is_no_person(animal):
    from app.overlap_suppression import drop_people_boxed_as_animals

    assert drop_people_boxed_as_animals([_wide_person(), animal], [_wide_person(), animal]) == [animal]


@pytest.mark.parametrize(('person', 'animal'), [
    # As near the camera as the animal would have to be a metre tall.
    (_wide_person(box={**HEAD_ON, 'height': 0.2, 'width': 0.04}), _zoomed(box={**HEAD_ON, 'height': 0.2, 'width': 0.04})),
    (_wide_person(), _zoomed(person=0.85)),        # the close-up saw a person as well, and more surely
    (_wide_person(), _zoomed(confidence=0.35)),    # and here hardly an animal
    (_wide_person(), {key: value for key, value in _zoomed().items() if key != '_zoomed_person'}),  # no close-up
    (_wide_person(), _zoomed(box={**HEAD_ON, 'x': 0.77})),  # an animal beside them
    (_wide_person(), _zoomed(label='car')),
])
def test_a_person_is_kept_without_such_a_close_up(person, animal):
    from app.overlap_suppression import drop_people_boxed_as_animals

    assert person in drop_people_boxed_as_animals([person, animal], [person, animal])


@pytest.mark.parametrize('person', ['person', 'human'])  # a custom model may say either
def test_region_boost_notes_the_person_its_close_up_saw_there(person):
    from app.region_detection import detect_with_region_boost

    mask = np.zeros((480, 640), bool)
    mask[140:155, 510:530] = True

    class Detector:
        def detect_frame(self, image, confidence=None):
            box = {'x': 0.4, 'y': 0.4, 'width': 0.1, 'height': 0.2}
            return [
                {'label': 'cat', 'confidence': 0.8, 'box': dict(box)},
                {'label': person, 'confidence': 0.6, 'box': dict(box)},
                {'label': 'dog', 'confidence': 0.7, 'box': {**box, 'x': 0.8}},
            ]

    found = detect_with_region_boost(Detector(), np.zeros((2160, 3840, 3), np.uint8), mask, [], confidence=0.3)
    assert {det['label']: det.get('_zoomed_person') for det in found} == {'cat': 0.6, 'dog': 0.0, person: None}
