"""Tests for the lightweight IoU object tracker (app/object_tracking.py)."""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app.object_settings as os_  # noqa: E402
import app.object_tracking as ot  # noqa: E402
import app.state as st  # noqa: E402
import numpy as np  # noqa: E402
import pytest  # noqa: E402


def _det(label, x, y, w=0.1, h=0.1, conf=0.9):
    return {'label': label, 'confidence': conf, 'box': {'x': x, 'y': y, 'width': w, 'height': h}}


def _reset(cam):
    with st._object_tracks_lock:
        st._object_tracks.pop(cam, None)


def test_same_object_keeps_track_id_across_cycles():
    cam = 'trk-same'
    _reset(cam)
    d1 = ot.update_object_tracks(cam, [_det('person', 0.40, 0.40)])
    tid = d1[0]['track_id']
    assert d1[0]['track_new'] is True and d1[0]['track_age'] == 1
    # Next cycle: the box drifts slightly (overlaps) -> same id, age grows.
    d2 = ot.update_object_tracks(cam, [_det('person', 0.42, 0.41)])
    assert d2[0]['track_id'] == tid
    assert d2[0]['track_new'] is False and d2[0]['track_age'] == 2


def test_distinct_objects_get_distinct_ids():
    cam = 'trk-distinct'
    _reset(cam)
    dets = ot.update_object_tracks(cam, [_det('person', 0.1, 0.1), _det('person', 0.8, 0.8)])
    ids = {d['track_id'] for d in dets}
    assert len(ids) == 2


def test_different_label_does_not_reuse_track():
    cam = 'trk-label'
    _reset(cam)
    a = ot.update_object_tracks(cam, [_det('person', 0.4, 0.4)])
    # A cat in the same spot must NOT inherit the person's track id.
    b = ot.update_object_tracks(cam, [_det('cat', 0.4, 0.4)])
    assert b[0]['track_id'] != a[0]['track_id']
    assert b[0]['track_new'] is True


def test_two_same_label_vehicles_keep_track_identity_when_result_order_changes():
    cam = 'trk-two-cars-order'
    _reset(cam)
    first = ot.update_object_tracks(cam, [
        _det('car', 0.18, 0.45, w=0.22, h=0.14),
        _det('car', 0.62, 0.45, w=0.22, h=0.14),
    ])
    parked_id, moving_id = first[0]['track_id'], first[1]['track_id']

    # The detector commonly changes confidence/order as two same-class cars
    # approach. The boxes move slightly, but the returned order is reversed.
    second = ot.update_object_tracks(cam, [
        _det('car', 0.60, 0.45, w=0.22, h=0.14),
        _det('car', 0.20, 0.45, w=0.22, h=0.14),
    ])
    assert second[0]['track_id'] == moving_id
    assert second[1]['track_id'] == parked_id


def test_track_retired_after_max_age_then_new_id():
    cam = 'trk-age'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('car', 0.5, 0.5)])[0]['track_id']
    # Object leaves for more than max_age empty cycles.
    for _ in range(6):
        ot.update_object_tracks(cam, [], max_age=5)
    # Reappearing in the same place gets a fresh id (the old track was retired).
    reappeared = ot.update_object_tracks(cam, [_det('car', 0.5, 0.5)])[0]
    assert reappeared['track_id'] != first
    assert reappeared['track_new'] is True


def test_empty_detections_returns_empty_without_error():
    cam = 'trk-empty'
    _reset(cam)
    assert ot.update_object_tracks(cam, []) == []


def test_iou_basic():
    a = {'x': 0.0, 'y': 0.0, 'width': 1.0, 'height': 1.0}
    assert ot.box_geometry.box_iou(a, a) == 1.0
    disjoint = {'x': 0.9, 'y': 0.9, 'width': 0.05, 'height': 0.05}
    assert ot.box_geometry.box_iou(a, disjoint) < 0.01


# ---------------------------------------------------------------------------
# track_displacement annotation (feeds the still/moving classifier)
# ---------------------------------------------------------------------------


def test_displacement_none_until_enough_history():
    cam = 'trk-disp-young'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('car', 0.5, 0.5, 0.2, 0.2)])
    assert first[0]['track_displacement'] is None  # one center is no motion evidence
    second = ot.update_object_tracks(cam, [_det('car', 0.505, 0.5, 0.2, 0.2)])
    assert second[0]['track_displacement'] is None  # still under MIN_AGE=3
    third = ot.update_object_tracks(cam, [_det('car', 0.508, 0.5, 0.2, 0.2)])
    # Three matched cycles: tiny jitter -> near-zero displacement.
    assert third[0]['track_displacement'] is not None
    assert third[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT


def test_stationary_track_reports_near_zero_displacement():
    cam = 'trk-disp-still'
    _reset(cam)
    positions = [(0.4, 0.4)] * 5
    out = None
    for x, y in positions:
        out = ot.update_object_tracks(cam, [_det('car', x, y, 0.25, 0.15)])
    assert out[0]['track_displacement'] is not None
    assert out[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT


def test_jittery_stationary_track_stays_still():
    """A parked car whose box wobbles a little each frame (routine detector
    noise on a large box) must still read as stationary. The old max-deviation
    measure summed two opposite jitter spikes and reported ~0.014 (> the 0.01
    still threshold) -> a Moving Only rule kept alerting on the parked car."""
    cam = 'trk-disp-jitter'
    _reset(cam)
    # Alternating +/- ~0.8%-of-frame wobble around a fixed center.
    jitter = [0.008, -0.007, 0.006, -0.008, 0.007, -0.006, 0.008, -0.007]
    out = None
    for dx in jitter:
        out = ot.update_object_tracks(cam, [_det('car', 0.40 + dx, 0.40, 0.25, 0.15)])
    assert out[0]['track_displacement'] is not None
    assert out[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT


def test_moving_track_reports_real_displacement():
    cam = 'trk-disp-moving'
    _reset(cam)
    # A car sweeping left-to-right across the frame, matched by IoU each
    # cycle (0.04 steps on a 0.2-wide box keep IoU ~0.5 per step; larger
    # steps fragment into separate tracks at the 0.3 IoU threshold).
    out = None
    for step in range(10):
        x = 0.05 + step * 0.04
        out = ot.update_object_tracks(cam, [_det('car', x, 0.5, 0.2, 0.1)])
    with st._object_tracks_lock:
        assert len(st._object_tracks[cam]['tracks']) == 1  # stayed one track
    assert out[0]['track_displacement'] is not None
    assert out[0]['track_displacement'] > 0.05


def test_displacement_window_drops_old_positions():
    cam = 'trk-disp-window'
    _reset(cam)
    # Sweep far across the frame, then park. The old traverse must age out of
    # the bounded history so a parked-after-moving subject reads still again.
    moving = None
    for step in range(10):
        moving = ot.update_object_tracks(cam, [_det('car', 0.05 + step * 0.09, 0.5, 0.1, 0.1)])
    parked = None
    # A full history window of parked cycles flushes the traverse out.
    for _ in range(ot.TRACK_DISPLACEMENT_HISTORY):
        parked = ot.update_object_tracks(cam, [_det('car', 0.95, 0.5, 0.1, 0.1)])
    # The traverse and the parked car are one track (motion-gated matching),
    # so this really exercises the window rather than a fresh track.
    assert parked[0]['track_id'] == moving[0]['track_id']
    assert parked[0]['track_displacement'] is not None
    assert parked[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT


def test_approaching_subject_reports_motion_from_scale_alone():
    """Realistic head-on approach, measured rather than assumed.

    Geometry is a pinhole model: a 1.7m subject at ~8m shrinking to ~6.4m over
    8 cycles (~0.23 m/s), camera above the path so the box grows about a fixed
    foot anchor. Run against the threshold this is the band where a center-only
    measure lands UNDER it (0.0091) while the box's own growth lands OVER it
    (0.0181) -- i.e. the case this change actually corrects.

    Boundaries are asserted too, so the test cannot be mistaken for "approaching
    subjects are now always detected": at 12m the box changes by less than 1% of
    frame and BOTH measures call it still, and at 6m->3m the center-only measure
    already clears the threshold on its own. The change widens sensitivity by
    roughly 2x, it does not rescue distant approaches.
    """
    cam = 'trk-disp-approach-real'
    _reset(cam)
    out = None
    for step in range(8):
        distance = 8.0 - step * (1.6 / 7)
        height = 1.02 / distance
        out = ot.update_object_tracks(cam, [_det('person', 0.445, 0.72 - height, 0.11, height)])
    with st._object_tracks_lock:
        track = st._object_tracks[cam]['tracks'][0]
    centers = track['centers']
    mid = len(centers) // 2
    mean = lambda pts, axis: sum(p[axis] for p in pts) / len(pts)
    centre_only = max(
        abs(mean(centers[mid:], 0) - mean(centers[:mid], 0)),
        abs(mean(centers[mid:], 1) - mean(centers[:mid], 1)),
    )
    # The pre-fix measure really is below the threshold -- that is the bug.
    assert centre_only <= ot.TRACK_STILL_DISPLACEMENT
    assert out[0]['track_displacement'] > ot.TRACK_STILL_DISPLACEMENT
    quiet = np.zeros((72, 128), dtype=bool)
    assert os_.detection_motion_state(out[0], quiet, out[0]['track_displacement']) == os_.MODE_MOVING


def test_scale_term_verdict_is_independent_of_box_size():
    """The same relative growth must give the same verdict whatever the box size.

    Previously the scale term was thresholded in ABSOLUTE units while its noise
    is proportional to the box, so a small object's identical relative growth
    read as no motion and a large parked box cleared the bar on detector drift
    alone -- measured at the time as a hard visibility floor around 0.11 of
    frame. Thresholding the term in relative units removes both halves of that.
    """
    quiet = np.zeros((72, 128), dtype=bool)

    def displacement(size, growth_per_cycle):
        cam = f'trk-disp-sizeinv-{size}-{growth_per_cycle}'
        _reset(cam)
        out = None
        for step in range(8):
            grown = size * (1 + growth_per_cycle * step / 7)
            out = ot.update_object_tracks(cam, [
                _det('car', 0.50 - grown / 2, 0.50 - grown / 2, grown, grown)])
        return out[0]['track_displacement']

    # Approaching: identical relative growth, boxes 11x apart in size. The
    # signal is now identical too, not merely both above threshold.
    small, large = displacement(0.05, 0.16), displacement(0.55, 0.16)
    assert small == pytest.approx(large, abs=1e-9)
    assert small > ot.TRACK_STILL_DISPLACEMENT
    assert os_.detection_motion_state(_det('car', 0.3, 0.3), quiet, small) == os_.MODE_MOVING

    # Drifting: identical relative detector noise, again 11x apart. Both must
    # stay still -- the large box used to be the exposed one.
    small, large = displacement(0.05, 0.04), displacement(0.55, 0.04)
    assert small == pytest.approx(large, abs=1e-9)
    assert small <= ot.TRACK_STILL_DISPLACEMENT
    assert os_.detection_motion_state(_det('car', 0.3, 0.3), quiet, small) == os_.MODE_STILL


def test_long_range_slow_approach_is_the_honest_remaining_miss():
    """The real lower bound: a SLOW approach at LONG range lands just under the
    threshold and reads still.

    An earlier version of this test pinned the miss at 12m using a box with a
    FIXED width while only the height grew. The measured size is max(w, h), so
    the constant width clamped the measure and zeroed the scale term -- the
    same measurement artifact that produced a wrong distance bound in the PR
    description. With a proportional box (w = 0.45 x h, as a person actually is)
    a 12m approach is clearly detected. The genuine miss is ~20m at 0.23 m/s.
    """
    def displacement(d0, d1):
        cam = f'trk-disp-range-{d0}'
        _reset(cam)
        out = None
        for step in range(8):
            distance = d0 + (d1 - d0) * step / 7
            height = 1.02 / distance
            width = 0.45 * height
            out = ot.update_object_tracks(cam, [
                _det('person', 0.50 - width / 2, 0.72 - height, width, height)])
        return out[0]['track_displacement']

    # ~20m at walking pace: just under. This is a tuning choice, not a limit.
    assert displacement(20.0, 18.4) <= ot.TRACK_STILL_DISPLACEMENT
    # Same pace at 16m and 12m: clearly detected. Pins that the miss is a
    # distance/speed product, not "distant things are invisible".
    assert displacement(16.0, 14.4) > ot.TRACK_STILL_DISPLACEMENT
    assert displacement(12.0, 10.5) > ot.TRACK_STILL_DISPLACEMENT


def test_close_fast_approach_was_already_moving_pre_fix():
    """The honest upper bound: a 6m->3m approach moves the center far enough that
    the OLD measure already cleared the threshold. The change only widens the
    margin here; it is not what makes this case work."""
    cam = 'trk-disp-close'
    _reset(cam)
    out = None
    for step in range(8):
        distance = 6.0 - step * (3.0 / 7)
        height = 1.02 / distance
        out = ot.update_object_tracks(cam, [_det('person', 0.44, 0.72 - height, 0.12, height)])
    with st._object_tracks_lock:
        track = st._object_tracks[cam]['tracks'][0]
    centers = track['centers']
    mid = len(centers) // 2
    mean = lambda pts, axis: sum(p[axis] for p in pts) / len(pts)
    centre_only = max(
        abs(mean(centers[mid:], 0) - mean(centers[:mid], 0)),
        abs(mean(centers[mid:], 1) - mean(centers[:mid], 1)),
    )
    assert centre_only > ot.TRACK_STILL_DISPLACEMENT
    assert out[0]['track_displacement'] > centre_only


def test_approaching_subject_scale_growth_without_translation():
    """The degenerate worst case, kept as a unit check: the box center is
    EXACTLY parked and only the size grows. The center-only measure is exactly
    zero here, so anything above it came from the scale term alone."""
    cam = 'trk-disp-approach'
    _reset(cam)
    # Centre parked; the box grows 0.04 -> 0.22 walking straight at the lens.
    # Width tracks height at a fixed 0.45 aspect, as a person actually does --
    # a fixed width would change the aspect ratio several-fold and be mistaken
    # for the detector drawing two different extents of a stationary object.
    out = None
    for step in range(10):
        height = 0.04 + step * 0.02
        width = 0.45 * height
        out = ot.update_object_tracks(
            cam, [_det('person', 0.50 - width / 2, 0.60 - height / 2, width, height)])
    with st._object_tracks_lock:
        assert len(st._object_tracks[cam]['tracks']) == 1  # stayed one track
    assert out[0]['track_displacement'] is not None
    assert out[0]['track_displacement'] > ot.TRACK_STILL_DISPLACEMENT


def test_approaching_subject_is_classified_moving_despite_a_quiet_mask():
    """End-to-end: the tracker's scale-aware displacement must flip the
    still/moving verdict for an approaching walker even when the pixel mask
    reports no change inside the (correctly parked) box center."""
    cam = 'trk-disp-approach-state'
    _reset(cam)
    out = None
    for step in range(10):
        height = 0.04 + step * 0.02
        width = 0.45 * height
        out = ot.update_object_tracks(
            cam, [_det('person', 0.50 - width / 2, 0.60 - height / 2, width, height)])
    quiet = np.zeros((72, 128), dtype=bool)
    assert os_.detection_motion_state(out[0], quiet, out[0]['track_displacement']) == os_.MODE_MOVING


def test_jittery_stationary_box_stays_still_despite_scale_wobble():
    """The parked-but-wobbly car must not be rescued into *moving* by the new
    scale term: alternating +/- ~0.5%-of-frame edge noise around a fixed size
    cancels in the halves' means and must stay under the still threshold."""
    cam = 'trk-disp-sizejitter'
    _reset(cam)
    wobble = [0.002, -0.002, 0.0015, -0.0025, 0.002, -0.0015, 0.0025, -0.002]
    out = None
    for dw in wobble:
        # Wobble the WIDTH, which is the larger side -- the measured size is
        # max(w, h), so wobbling a smaller side would leave the measure constant
        # and make this test pass without exercising the scale term at all.
        out = ot.update_object_tracks(cam, [_det('car', 0.40, 0.40, 0.25 + dw, 0.15)])
    assert out[0]['track_displacement'] is not None
    assert out[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT


def test_scale_noise_rejection_is_independent_of_box_size():
    """Regression guard for a size-dependent false positive.

    Detector edge jitter is proportional to the box, so a parked box half the
    frame wide has several times the absolute size wobble of a small one. With
    a fixed absolute threshold that pushes a large parked car over the still
    threshold while a small one stays under -- i.e. the false-positive risk
    concentrated on exactly the large-box case the displacement override exists
    to protect (see app/object_settings.py:18). Requiring a RELATIVE change
    makes both equally immune.

    The relative wobble here (4% of the box) is well above the 1.5-3% measured
    on a real detector's parked subject and still far below the ~13% of a real
    head-on approach.
    """
    for side, label in ((0.10, 'small'), (0.55, 'large')):
        cam = f'trk-disp-jitter-{label}'
        _reset(cam)
        # Drift +2% of the box for the first half of the window, -2% for the
        # second: a 4% half-to-half difference that is pure detector drift, not
        # motion. Centres are exactly parked, so only the scale term can fire.
        out = None
        for sign in (1, 1, 1, 1, -1, -1, -1, -1):
            size = side * (1 + 0.02 * sign)
            out = ot.update_object_tracks(cam, [_det('car', 0.50 - size / 2, 0.50 - size / 2, size, size)])
        assert out[0]['track_displacement'] is not None
        assert out[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT, (
            f'{label} box (side {side}) read as moving on detector drift alone'
        )


def test_real_depth_axis_growth_survives_the_jitter_gate():
    """The jitter gate must not swallow the signal it was added around: a real
    head-on approach is ~13% relative growth per half window, an order of
    magnitude above the 5% jitter band."""
    cam = 'trk-disp-gate'
    _reset(cam)
    out = None
    for step in range(8):
        distance = 8.0 - step * (1.6 / 7)
        height = 1.02 / distance
        out = ot.update_object_tracks(cam, [_det('person', 0.445, 0.72 - height, 0.11, height)])
    assert out[0]['track_displacement'] > ot.TRACK_STILL_DISPLACEMENT


def test_approaching_subject_size_annotations_are_exposed():
    """The age-2 classifier path reads track_box/track_prev_box, so the
    tracker must stamp them on every detection, new tracks included."""
    cam = 'trk-disp-sizeannot'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('person', 0.50, 0.58, 0.04, 0.04)])[0]
    assert tuple(first['track_box']) == pytest.approx((0.50, 0.58, 0.04, 0.04))
    assert first['track_prev_box'] is None
    second = ot.update_object_tracks(cam, [_det('person', 0.50, 0.57, 0.06, 0.06)])[0]
    assert tuple(second['track_box']) == pytest.approx((0.50, 0.57, 0.06, 0.06))
    assert tuple(second['track_prev_box']) == pytest.approx((0.50, 0.58, 0.04, 0.04))
    # The box grew 0.02 on a mean size of 0.05 -- 40% relative, far above the
    # 5% jitter band. The step is reported in the units ``_TRACK_STEP_MOVING``
    # is expressed in, so 40% of jitter-band reference == 0.24, and it clears
    # the age-2 threshold regardless of the box's absolute size.
    assert max(os_._step_components(second)) == pytest.approx(0.24, abs=1e-9)
    assert max(os_._step_components(second)) >= os_._TRACK_STEP_MOVING


def _verdicts(cam, boxes, mask, *, label='person'):
    """Each sighting's ``(state, basis)``, through the real tracker."""
    states = []
    for box in boxes:
        detection = ot.update_object_tracks(cam, [_det(label, *box)])[0]
        states.append(os_.classify_motion_state(detection, mask, detection['track_displacement']))
    return states


# Recording 65902: the back corner of a parked van taken for a person, with the
# second box drawn a fifth shorter than the first.
_VAN_CORNER = [(0.671, 0.222, 0.031, 0.119), (0.671, 0.222, 0.031, 0.095), (0.668, 0.222, 0.033, 0.112)]


def test_redrawn_box_on_a_parked_object_is_not_moving():
    """Nothing in the box changed; a cat walking beside it did. The box being
    drawn at a slightly different size must not pass a Moving Only rule."""
    mask = np.zeros((240, 320), dtype=bool)
    mask[50:62, 238:246] = True  # the cat, right of the van
    _reset('trk-van')
    assert [state for state, _ in _verdicts('trk-van', _VAN_CORNER, mask)] == [os_.MODE_STILL] * 3
    with st._object_tracks_lock:
        track = st._object_tracks['trk-van']['tracks'][0]
    assert track['hits'] == 3, 'one track, as in the recording'
    assert ot._recent_displacement(track) > ot.TRACK_STILL_DISPLACEMENT, 'the box did wobble past the threshold'

    # The same again once a long-lived track's history restarts after a pan.
    _reset('trk-van-pan')
    _verdicts('trk-van-pan', [_VAN_CORNER[0]] * 10, mask)
    ot.rebase_object_tracks('trk-van-pan')
    assert [state for state, _ in _verdicts('trk-van-pan', _VAN_CORNER, mask)] == [os_.MODE_STILL] * 3


def test_young_track_that_really_moves_still_counts():
    # The cat of recording 65902 walks away, too small and faint to change
    # enough pixels: it covers half its own length, which no redraw does.
    quiet = np.zeros((240, 320), dtype=bool)
    cat = [(0.759, 0.255, 0.009, 0.038), (0.755, 0.239, 0.009, 0.038), (0.752, 0.221, 0.009, 0.038)]
    _reset('trk-cat')
    assert _verdicts('trk-cat', cat, quiet, label='cat')[-1] == (os_.MODE_MOVING, 'displacement')
    # The van-sized change with changed pixels in the box: someone is there.
    busy = np.zeros((240, 320), dtype=bool)
    busy[56:80, 216:224] = True
    _reset('trk-person')
    assert _verdicts('trk-person', _VAN_CORNER, busy)[-1][0] == os_.MODE_MOVING


def test_approaching_person_survives_the_age_two_bias():
    """A walker toward the camera on its SECOND sighting: the box has not
    translated, so the age-2 still bias used to swallow it under a Moving Only
    rule before the windowed displacement ever became available."""
    cam = 'trk-disp-approach-age2'
    _reset(cam)
    quiet = np.zeros((72, 128), dtype=bool)
    # Already close to the lens, so one cycle of approach is a real scale step
    # while both sightings still overlap (IoU 0.78 -> one track, not two).
    ot.update_object_tracks(cam, [_det('person', 0.35, 0.35, 0.30, 0.30)])
    second = ot.update_object_tracks(cam, [_det('person', 0.33, 0.33, 0.34, 0.34)])[0]
    assert second['track_age'] == 2
    assert second['track_displacement'] is None  # window not mature yet
    assert os_.detection_motion_state(second, quiet, None) == os_.MODE_MOVING


def test_malformed_box_history_degrades_gracefully():
    """A hand-built or half-migrated track with junk in its box history must not
    crash, and must not let a malformed entry contribute a bogus measurement."""
    cam = 'trk-disp-mismatch'
    _reset(cam)
    for _ in range(6):
        ot.update_object_tracks(cam, [_det('car', 0.50, 0.50, 0.20, 0.20)])
    track = st._object_tracks[cam]['tracks'][0]
    assert len(track['boxes']) == len(track['centers'])
    # Corrupt the history the way a hand-built track would.
    track['boxes'] = [None, 'junk', (0.5, 0.5, 0.2, 0.2)] + track['boxes'][:4]
    value = ot._recent_displacement(track)
    assert value is not None
    assert value <= ot.TRACK_STILL_DISPLACEMENT
    # A track with no box history at all simply reports no evidence.
    track['boxes'] = []
    assert ot._recent_displacement(track) is None


# ---------------------------------------------------------------------------
# Extent instability: the same object drawn at two different sizes
# ---------------------------------------------------------------------------

# These are the REAL boxes from event 47720 (Driveway, 04-10-2026 21:31),
# recovered from the recording's .track.json. A parked car was drawn whole in
# one cycle and as a roof-only rectangle in the next. The two boxes are 2.4x
# apart in aspect ratio and 6.1x in area, with centres 0.178 of the frame
# apart, and the car never moved. Both measurements read that as vigorous
# motion, so a Moving Only "car" rule kept it.

CAR_WHOLE = (0.200, 0.212, 0.506, 0.429)
CAR_ROOF = (0.374, 0.212, 0.319, 0.111)


def _as_det(box):
    return {'label': 'car', 'confidence': 0.9,
            'box': {'x': box[0], 'y': box[1], 'width': box[2], 'height': box[3]}}


def test_extent_instability_signature_is_recognised():
    assert ot._extent_unstable(CAR_ROOF, CAR_WHOLE) is True
    # A genuinely translating object separates its boxes -> not the signature.
    assert ot._extent_unstable((0.10, 0.40, 0.20, 0.12), (0.60, 0.40, 0.20, 0.12)) is False
    # A subject approaching the camera scales uniformly -> stable aspect.
    assert ot._extent_unstable((0.40, 0.40, 0.11, 0.20), (0.35, 0.30, 0.20, 0.36)) is False


def test_parked_car_drawn_at_two_extents_reads_still():
    """The age-2 path must not call a parked car moving just because the
    detector drew it whole one cycle and as a roof the next."""
    cam = 'trk-extent-age2'
    _reset(cam)
    ot.update_object_tracks(cam, [_as_det(CAR_WHOLE)])
    second = ot.update_object_tracks(cam, [_as_det(CAR_ROOF)])[0]
    assert second['track_age'] == 2
    assert max(os_._step_components(second)) == 0.0
    # Production reaches the age-2 branch with NO displacement yet, so the mask
    # is the only other signal. Make the mask say MOVING -- a passing car's
    # headlights sweep changed pixels right across this large box -- and check
    # the override still wins. (A quiet mask would return 'still' regardless and
    # prove nothing.)
    assert second['track_displacement'] is None
    noisy = np.zeros((72, 128), dtype=bool)
    noisy[15:24, 48:89] = True          # the roof box's own region
    assert os_.detection_motion_state(second, noisy, None) == os_.MODE_STILL


def test_extent_instability_does_not_fragment_the_track():
    """The two boxes differ 6.1x in area, which used to fail
    ``MOTION_MATCH_AREA_RATIO`` (2.5) and mint a fresh track id. A fresh id
    means a young track, and a young track never reaches the displacement
    override, so the pixel mask decides alone -- the actual failure chain on
    event 47720. Extent instability is the same object, so it must stay one
    track."""
    cam = 'trk-extent-frag'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_as_det(CAR_WHOLE)])[0]
    second = ot.update_object_tracks(cam, [_as_det(CAR_ROOF)])[0]
    assert second['track_id'] == first['track_id'], (
        'extent change minted a new track id, which strands the detection in '
        'the mask-only young-track path'
    )
    assert second['track_age'] == 2


def test_genuinely_different_objects_are_still_kept_apart():
    """The area-ratio bypass must not merge two real cars. Two same-label
    boxes that separate in space still fail the containment test and keep
    their own tracks."""
    cam = 'trk-extent-two'
    _reset(cam)
    # Two same-label boxes: 9.4x apart in area (so the ratio check is live)
    # and close enough that the distance gate PASSES (0.252 vs gate 0.45), but
    # they do not overlap at all. Only the containment test keeps them apart.
    ot.update_object_tracks(cam, [_as_det((0.10, 0.30, 0.30, 0.25))])
    out = ot.update_object_tracks(cam, [_as_det((0.45, 0.35, 0.10, 0.08))])
    with st._object_tracks_lock:
        ids = [t['id'] for t in st._object_tracks[cam]['tracks']]
    assert len(ids) == 2, 'two separate cars were merged into one track'
    assert out[0]['track_new'] is True


def test_broken_box_chain_does_not_crash_displacement():
    cam = 'trk-disp-nobox'
    _reset(cam)
    # A track whose boxes disappear entirely (detector returned no box) must
    # not crash the displacement math; the annotation just stays None.
    no_box = {'label': 'car', 'confidence': 0.9, 'box': {}}
    out = None
    for _ in range(5):
        out = ot.update_object_tracks(cam, [no_box])
    assert out[0]['track_displacement'] is None


def test_centers_are_bounded_per_track():
    cam = 'trk-disp-bound'
    _reset(cam)
    for step in range(40):
        ot.update_object_tracks(cam, [_det('person', 0.1 + step * 0.01, 0.5, 0.05, 0.05)])
    with st._object_tracks_lock:
        tracks = st._object_tracks[cam]['tracks']
        assert len(tracks) == 1
        assert len(tracks[0]['centers']) <= ot.TRACK_DISPLACEMENT_HISTORY


# ---------------------------------------------------------------------------
# Motion-gated matching: subjects that move further than their own box.
# ---------------------------------------------------------------------------

def test_walking_person_keeps_one_id_when_boxes_stop_overlapping():
    # Recording #16646: a person 3% of the frame wide stepping ~5.5% per cycle
    # never overlaps their previous box, and used to get a new id every sample.
    cam = 'trk-walker'
    _reset(cam)
    ids = []
    for step in range(6):
        out = ot.update_object_tracks(cam, [_det('person', 0.10 + step * 0.055, 0.30, 0.03, 0.15)])
        ids.append(out[0]['track_id'])
    assert len(set(ids)) == 1
    assert out[0]['track_age'] == 6


def test_walking_person_survives_a_missed_cycle():
    cam = 'trk-walker-miss'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('person', 0.10, 0.30, 0.03, 0.15)])
    ot.update_object_tracks(cam, [_det('person', 0.155, 0.30, 0.03, 0.15)])
    ot.update_object_tracks(cam, [])  # detector missed this cycle
    out = ot.update_object_tracks(cam, [_det('person', 0.265, 0.30, 0.03, 0.15)])
    assert out[0]['track_id'] == first[0]['track_id']


def test_crossing_walkers_keep_their_own_ids():
    cam = 'trk-crossing'
    _reset(cam)
    left_ids, right_ids = set(), set()
    for step in range(8):
        out = ot.update_object_tracks(cam, [
            _det('person', 0.20 + step * 0.06, 0.30, 0.03, 0.15),
            _det('person', 0.70 - step * 0.06, 0.32, 0.03, 0.15),
        ])
        left_ids.add(out[0]['track_id'])
        right_ids.add(out[1]['track_id'])
    assert len(left_ids) == 1 and len(right_ids) == 1
    assert left_ids != right_ids


def test_motion_match_rejects_a_differently_sized_box():
    cam = 'trk-size-gate'
    _reset(cam)
    car = ot.update_object_tracks(cam, [_det('car', 0.10, 0.50, 0.20, 0.10)])
    out = ot.update_object_tracks(cam, [_det('car', 0.30, 0.50, 0.04, 0.03)])
    assert out[0]['track_id'] != car[0]['track_id']


def test_motion_match_ignores_stale_tracks():
    cam = 'trk-stale-gate'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('person', 0.10, 0.30, 0.03, 0.15)])
    for _ in range(ot.MOTION_MATCH_MAX_MISSES + 1):
        ot.update_object_tracks(cam, [])
    out = ot.update_object_tracks(cam, [_det('person', 0.16, 0.30, 0.03, 0.15)])
    assert out[0]['track_id'] != first[0]['track_id']


def test_velocity_is_per_cycle_across_intermittent_misses():
    # Review case: steady 0.04/cycle with misses between sightings. The step
    # observed after a miss spans two cycles; extrapolating it per cycle
    # over-predicted and churned the id on the next intermittent miss.
    cam = 'trk-intermittent'
    _reset(cam)
    ids = []
    for x in (0.10, 0.14, None, 0.22, None, 0.30):
        if x is None:
            ot.update_object_tracks(cam, [])
            continue
        out = ot.update_object_tracks(cam, [_det('person', x, 0.30, 0.03, 0.03)])
        ids.append(out[0]['track_id'])
    assert len(set(ids)) == 1, ids


def test_parked_car_track_is_not_claimed_by_the_car_parked_beside_it():
    # Event 47935: two adjacent parked cars detected intermittently at night.
    # When car A is missed, car B (8% of the frame away, no overlap) must open
    # or keep its own track rather than take over A's stationary one.
    cam = 'trk-adjacent-parked'
    _reset(cam)
    for _ in range(4):
        parked = ot.update_object_tracks(cam, [_det('car', 0.53, 0.15, 0.06, 0.06)])
    out = ot.update_object_tracks(cam, [_det('car', 0.61, 0.15, 0.06, 0.06)])
    assert out[0]['track_id'] != parked[0]['track_id']
    # ...and A's track is still there for A when it is detected again.
    again = ot.update_object_tracks(cam, [_det('car', 0.53, 0.15, 0.06, 0.06)])
    assert again[0]['track_id'] == parked[0]['track_id']


_BODY = (0.30, 0.30, 0.506, 0.429)  # event 47720: whole parked car...
_ROOF = (0.40, 0.31, 0.319, 0.111)  # ...and the same car boxed roof-only


def _moving(cam, box):
    det = ot.update_object_tracks(cam, [_det('car', *box)])[0]
    return det, os_.detection_motion_state(det, None, det.get('track_displacement'))


def test_single_extent_flip_does_not_make_a_parked_car_move():
    # One roof-only sighting mixed into a half's summary used to blend into an
    # in-between box that passed the shape check yet shifted the centre: the
    # car read moving for most of the window (7 cycles).
    cam = 'trk-extent-flip-window'
    _reset(cam)
    states = [_moving(cam, box)[1] for box in [_BODY] * 6 + [_ROOF] + [_BODY] * 6]
    assert states.count(os_.MODE_MOVING) == 0, states


def test_alternating_extents_do_not_make_a_parked_car_move():
    cam = 'trk-extent-alternating'
    _reset(cam)
    states = [_moving(cam, box)[1] for box in [_BODY, _ROOF] * 6]
    assert states.count(os_.MODE_MOVING) == 0, states


def test_extent_flip_is_not_learned_as_velocity():
    cam = 'trk-extent-velocity'
    _reset(cam)
    for box in [_BODY] * 4 + [_ROOF]:
        det, _state = _moving(cam, box)
    track = st._object_tracks[cam]['tracks'][0]
    assert det['track_id'] == track['id']
    vx, vy = track['velocity']
    assert abs(vx) < 1e-6 and abs(vy) < 1e-6


def test_extent_flip_matches_a_stationary_track_despite_its_small_gate():
    # Roof-only track, then the whole body: centres ~0.15 apart, beyond the
    # stationary gate (0.5 x 0.319), but containment proves the same place.
    cam = 'trk-extent-stationary-gate'
    _reset(cam)
    for _ in range(4):
        roof, _state = _moving(cam, _ROOF)
    body, _state = _moving(cam, _BODY)
    assert body['track_id'] == roof['track_id']


# ---------------------------------------------------------------------------
# Anchored stationary tracks: transient changes to a parked car's box.
# ---------------------------------------------------------------------------

_SETTLED = (0.614, 0.148, 0.062, 0.066)   # event 48173, parked car (track 190)
_HIDDEN = (0.614, 0.154, 0.055, 0.050)    # same car partly hidden by a passing car
_PASSING = (0.538, 0.19, 0.131, 0.129)     # the passing car in front of it


def _states(cam, frames):
    _reset(cam)
    states = []
    for boxes in frames:
        out = ot.update_object_tracks(cam, [_det('car', *box) for box in boxes])
        states.append(os_.detection_motion_state(out[0], None, out[0].get('track_displacement')))
    return states


def test_parked_car_briefly_hidden_by_a_passing_car_stays_still():
    # Event 48173: two cycles with the parked car's box shrunk by a passing car
    # left that box in the 8-sighting window, and the unmoved car then read
    # moving for six samples.
    states = _states('trk-anchor-hidden', [[_SETTLED]] * 14 + [[_HIDDEN]] * 2 + [[_SETTLED]] * 9)
    assert os_.MODE_MOVING not in states, states


def test_occlusion_by_a_detected_passing_car_never_releases_the_anchor():
    states = _states('trk-anchor-occluder', [[_SETTLED]] * 14 + [[_HIDDEN, _PASSING]] * 5 + [[_SETTLED]] * 6)
    assert os_.MODE_MOVING not in states, states


def test_parked_car_that_pulls_out_reads_moving_within_a_few_cycles():
    departing = [[(_SETTLED[0] - step * 0.015, *_SETTLED[1:])] for step in range(1, 12)]
    states = _states('trk-anchor-departs', [[_SETTLED]] * 14 + departing)
    assert os_.MODE_MOVING in states[14:14 + ot.ANCHOR_RELEASE_CYCLES + 2], states[14:]
    assert states[-1] == os_.MODE_MOVING


def test_a_young_track_is_not_anchored_before_its_window_fills():
    cam = 'trk-anchor-young'
    _reset(cam)
    for _ in range(ot.TRACK_DISPLACEMENT_HISTORY - 1):
        ot.update_object_tracks(cam, [_det('car', *_SETTLED)])
    assert 'anchor' not in st._object_tracks[cam]['tracks'][0]


# ---------------------------------------------------------------------------
# A parked car redrawn by passing headlights is not a departure.
# ---------------------------------------------------------------------------

# Recording 17783 (Driveway, night): the minivan's real roof boxes, all three
# tagged "moving" on track 1898 though the car never moved. Its whole-car box
# is not in the clip (still sightings are filtered out before the overlay
# history), so _VAN is a whole-car box that, like the real one, holds the roof
# without the pair counting as an extent flip.
_VAN = (0.20, 0.20, 0.62, 0.50)
_VAN_ROOFS = [
    (0.2717, 0.2216, 0.4208, 0.2341),
    (0.2665, 0.2214, 0.4261, 0.2437),
    (0.2672, 0.2215, 0.4248, 0.2412),
]


def test_redrawn_roof_box_does_not_release_a_parked_car():
    from app.box_geometry import extent_unstable
    assert not extent_unstable(_VAN_ROOFS[0], _VAN), 'must exercise the redraw rule, not the extent flip'
    states = _states('trk-anchor-redraw', [[_VAN]] * 14 + [[roof] for roof in _VAN_ROOFS * 3] + [[_VAN]] * 4)
    assert os_.MODE_MOVING not in states, states


def test_redraw_then_pulling_out_still_reads_moving():
    # The car is redrawn to its roof, then really leaves: the roof box keeps
    # moving away, so the anchor is released.
    leaving = [[(_VAN_ROOFS[0][0] - step * 0.03, *_VAN_ROOFS[0][1:])] for step in range(1, 10)]
    states = _states('trk-anchor-redraw-leaves', [[_VAN]] * 14 + [[_VAN_ROOFS[0]]] * 3 + leaving)
    assert os_.MODE_MOVING in states[17:17 + ot.ANCHOR_RELEASE_CYCLES + 3], states[17:]
    assert states[-1] == os_.MODE_MOVING


def test_parked_car_driving_toward_the_camera_still_reads_moving():
    # Growing toward the lens keeps the old box nested in the new one, but the
    # box keeps changing every sighting, so it is a departure, not a redraw.
    growing = [[(0.20 - step * 0.02, 0.20 - step * 0.01, 0.62 + step * 0.04, 0.50 + step * 0.03)] for step in range(1, 10)]
    states = _states('trk-anchor-approach', [[_VAN]] * 14 + growing)
    assert os_.MODE_MOVING in states[14:14 + ot.ANCHOR_RELEASE_CYCLES + 3], states[14:]
    assert states[-1] == os_.MODE_MOVING


# ---------------------------------------------------------------------------
# A parked car lost for a while and re-detected keeps its parked track.
# ---------------------------------------------------------------------------

# Recording 21122 (night): a distant parked car hovering near the confidence
# threshold. When it came back after being unseen for longer than max_age it
# opened a new track, and a moth streak across it read it as moving.
_FAR_CAR = (0.573, 0.154, 0.091, 0.086)


def _settle(cam, box=_FAR_CAR, cycles=14):
    _reset(cam)
    for _ in range(cycles):
        out = ot.update_object_tracks(cam, [_det('car', *box)])
    assert 'anchor' in st._object_tracks[cam]['tracks'][0]
    return out[0]['track_id']


def _lose(cam, cycles=7):
    for _ in range(cycles):
        ot.update_object_tracks(cam, [])
    assert st._object_tracks[cam]['tracks'] == []


def test_reacquired_parked_car_keeps_its_track_and_reads_still_through_a_streak():
    cam = 'trk-revive'
    track_id = _settle(cam)
    _lose(cam)
    out = ot.update_object_tracks(cam, [_det('car', *_FAR_CAR)])[0]
    assert out['track_id'] == track_id and out['track_new'] is False
    assert out['track_age'] > ot.TRACK_DISPLACEMENT_MIN_AGE
    # A streak across the box would have read moving for a brand-new track.
    streak = np.ones((240, 320), dtype=bool)
    assert os_.detection_motion_state(out, streak, out.get('track_displacement')) == os_.MODE_STILL


def test_revived_track_has_no_motion_step_across_the_gap():
    cam = 'trk-revive-gap'
    track_id = _settle(cam)
    _lose(cam)
    moved_box = (_FAR_CAR[0] + 0.005, *_FAR_CAR[1:])
    revived = ot.update_object_tracks(cam, [_det('car', *moved_box)])[0]
    assert revived['track_id'] == track_id
    assert revived['track_prev_center'] is None
    assert revived['track_prev_box'] is None
    assert 'velocity' not in st._object_tracks[cam]['tracks'][0]
    next_detection = ot.update_object_tracks(cam, [_det('car', *moved_box)])[0]
    assert next_detection['track_prev_center'] == revived['track_center']
    assert next_detection['track_prev_box'] == revived['track_box']


def test_reacquired_car_lost_while_other_objects_were_seen_is_revived_too():
    cam = 'trk-revive-busy'
    track_id = _settle(cam)
    for _ in range(7):
        ot.update_object_tracks(cam, [_det('person', 0.1, 0.6)])
    out = ot.update_object_tracks(cam, [_det('car', *_FAR_CAR), _det('person', 0.1, 0.6)])
    assert out[0]['track_id'] == track_id


def test_a_car_elsewhere_is_not_given_the_parked_cars_track():
    cam = 'trk-revive-elsewhere'
    track_id = _settle(cam)
    _lose(cam)
    out = ot.update_object_tracks(cam, [_det('car', _FAR_CAR[0] + 0.05, *_FAR_CAR[1:])])[0]
    assert out['track_id'] != track_id and out['track_new'] is True


def test_revival_expires_and_needs_an_anchored_track(monkeypatch):
    cam = 'trk-revive-expired'
    track_id = _settle(cam)
    _lose(cam)
    later = ot.time.time() + ot.REVIVE_SECONDS + 1
    monkeypatch.setattr(ot.time, 'time', lambda: later)
    out = ot.update_object_tracks(cam, [_det('car', *_FAR_CAR)])[0]
    assert out['track_id'] != track_id

    # A young (never anchored) track that ages out is not kept.
    monkeypatch.undo()
    cam = 'trk-revive-young'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('car', *_FAR_CAR)])[0]
    _lose(cam)
    again = ot.update_object_tracks(cam, [_det('car', *_FAR_CAR)])[0]
    assert again['track_id'] != first['track_id']


def test_revived_car_that_drives_off_still_reads_moving():
    cam = 'trk-revive-leaves'
    _settle(cam)
    _lose(cam)
    states = []
    for step in range(0, 10):
        out = ot.update_object_tracks(cam, [_det('car', _FAR_CAR[0] - step * 0.015, *_FAR_CAR[1:])])[0]
        states.append(os_.detection_motion_state(out, None, out.get('track_displacement')))
    assert states[0] == os_.MODE_STILL
    assert states[-1] == os_.MODE_MOVING


def test_a_zoom_does_not_make_a_parked_car_read_as_moving():
    """A zoom rescales every box: a parked car's box 'grows' across it. The
    camera-motion rebase keeps the car's id but measures it afresh on the new
    view, so it reads still again instead of moving for several cycles."""
    cam = 'trk-zoom'
    _reset(cam)
    for _ in range(10):
        before = ot.update_object_tracks(cam, [_det('car', 0.40, 0.40, 0.20, 0.12)])
    tid = before[0]['track_id']
    assert before[0]['track_displacement'] <= ot.TRACK_STILL_DISPLACEMENT

    def zoomed(scale):
        # Zooming about the frame centre scales the box and its offset from it.
        w, h = 0.20 * scale, 0.12 * scale
        cx, cy = 0.5 + (0.50 - 0.5) * scale, 0.5 + (0.46 - 0.5) * scale
        return _det('car', cx - w / 2, cy - h / 2, w, h)

    # Without the rebase, the same zoom reads as motion.
    control = 'trk-zoom-control'
    _reset(control)
    for _ in range(10):
        ot.update_object_tracks(control, [_det('car', 0.40, 0.40, 0.20, 0.12)])
    for scale in (1.1, 1.2, 1.3):
        ot.update_object_tracks(control, [zoomed(scale)])
    after = None
    for _ in range(3):
        after = ot.update_object_tracks(control, [zoomed(1.3)])
    assert after[0]['track_displacement'] > ot.TRACK_STILL_DISPLACEMENT

    for scale in (1.1, 1.2, 1.3):  # the camera zooms in over three cycles
        ot.rebase_object_tracks(cam)
        out = ot.update_object_tracks(cam, [zoomed(scale)])
        assert out[0]['track_id'] == tid
    readings = [ot.update_object_tracks(cam, [zoomed(1.3)])[0]['track_displacement'] for _ in range(4)]
    assert all(r is None or r <= ot.TRACK_STILL_DISPLACEMENT for r in readings), readings
    assert readings[-1] is not None


def test_two_cats_crossing_keep_their_own_ids():
    """At the moment two same-label subjects meet, each overlaps the OTHER's
    previous box more than its own new one, so IoU against the last box swapped
    their ids for a cycle. Moving tracks are scored where their velocity
    predicts them."""
    cam = 'cam-crossing'
    _reset(cam)
    owners = []
    for step in range(12):
        right, left = 0.10 + 0.06 * step, 0.80 - 0.06 * step
        out = ot.update_object_tracks(cam, [_det('cat', right, 0.5), _det('cat', left, 0.52)])
        owners.append((out[0]['track_id'], out[1]['track_id']))
    assert set(owners) == {owners[0]}, owners


def test_prediction_leaves_stationary_tracks_on_their_last_box():
    track = {'box': {'x': 0.4, 'y': 0.4, 'width': 0.1, 'height': 0.1}, 'velocity': (0.004, 0.0), 'misses': 0}
    assert ot._predicted_box(track) is track['box']
    moving = {**track, 'velocity': (0.05, -0.02), 'misses': 1}
    predicted = ot._predicted_box(moving)
    assert predicted['x'] == pytest.approx(0.5) and predicted['y'] == pytest.approx(0.36)


def test_ai_answer_stays_with_its_track_until_the_track_ends():
    cam = 'cam-ai-label'
    _reset(cam)
    first = ot.update_object_tracks(cam, [_det('person', 0.40, 0.40)])
    track_id = first[0]['track_id']
    ot.note_ai_label(cam, [track_id, 999], 'cat')  # an unknown id is ignored
    shown = ot.apply_ai_labels(cam, ot.update_object_tracks(cam, [_det('person', 0.41, 0.40)]))
    assert shown[0]['label'] == 'cat' and shown[0]['detector_label'] == 'person' and shown[0]['ai_checked']
    ot.note_ai_label(cam, [track_id], '')
    rejected = ot.apply_ai_labels(cam, ot.update_object_tracks(cam, [_det('person', 0.42, 0.40)]))
    assert rejected[0]['label'] == 'person' and rejected[0]['ai_rejected']
    for _ in range(7):
        ot.update_object_tracks(cam, [])
    assert ot.apply_ai_labels(cam, [_det('person', 0.42, 0.40)])[0].get('ai_checked') is None


def _vehicle_ids(monkeypatch, sightings, *, seconds=0.8, changed=True):
    """Track ids of one box per check, ``seconds`` apart; ``None`` is a check without it."""
    cam = 'trk-vehicle'
    _reset(cam)
    clock = [1000.0]
    monkeypatch.setattr(ot.time, 'time', lambda: clock[0])
    ids = []
    for index, sighting in enumerate(sightings):
        clock[0] += seconds
        moved = changed[index] if isinstance(changed, list) else changed
        out = ot.update_object_tracks(cam, [sighting] if sighting else [], has_changed_pixels=lambda _d, m=moved: m)
        ids.extend(det['track_id'] for det in out)
    return ids


# Recording 66591: a 4WD coming out from behind a hedge, then in full view.
PASSING = [_det('car', 0.82, 0.15, 0.05, 0.08, 0.75), _det('car', 0.61, 0.06, 0.15, 0.12, 0.73), _det('car', 0.40, 0.03, 0.14, 0.10, 0.83)]


def _copies(dets):
    return [{**d, 'box': dict(d['box'])} if d else None for d in dets]


def test_a_passing_vehicle_keeps_its_id_from_its_second_check(monkeypatch):
    assert len(set(_vehicle_ids(monkeypatch, _copies(PASSING)))) == 1
    # A second apart it is further away still; and one missed check is no bar.
    assert len(set(_vehicle_ids(monkeypatch, _copies([PASSING[1], _det('car', 0.33, 0.03, 0.13, 0.10)]), seconds=1.0))) == 1
    assert len(set(_vehicle_ids(monkeypatch, _copies([PASSING[0], None, PASSING[2] | {'box': PASSING[1]['box']}]), seconds=0.5))) == 1


@pytest.mark.parametrize(('second', 'seconds', 'changed'), [
    (PASSING[1], 0.8, [False, True]),                             # first box stood on an unchanged picture: a parked car
    (PASSING[1], 0.8, [True, False]),                             # nothing changed where the second one is
    (_det('car', 0.61, 0.06, 0.15, 0.12, 0.45), 0.8, True),       # not a clear sighting
    (_det('car', 0.45, 0.06, 0.40, 0.30), 0.8, True),             # far too tall to be the same vehicle
    (_det('truck', 0.61, 0.06, 0.15, 0.12), 0.8, True),           # another label
    (_det('car', 0.10, 0.06, 0.15, 0.12), 0.8, True),             # further than any vehicle gets in the time
    (_det('car', 0.55, 0.15, 0.05, 0.08), 0.5, True),             # too far for a vehicle this small
])
def test_another_vehicle_does_not_take_over_the_track(monkeypatch, second, seconds, changed):
    assert len(set(_vehicle_ids(monkeypatch, _copies([PASSING[0], second]), seconds=seconds, changed=changed))) == 2


def test_a_passing_vehicle_never_takes_a_parked_cars_track(monkeypatch):
    parked = _det('car', 0.80, 0.14, 0.12, 0.10)
    ids = _vehicle_ids(monkeypatch, _copies([parked] * 3 + [PASSING[1]]))
    assert len(set(ids[:3])) == 1 and ids[3] != ids[0]


def test_a_person_does_not_get_a_vehicles_reach(monkeypatch):
    boxes = [_det('person', 0.82, 0.15, 0.05, 0.08), _det('person', 0.61, 0.10, 0.05, 0.12)]
    assert len(set(_vehicle_ids(monkeypatch, _copies(boxes)))) == 2
