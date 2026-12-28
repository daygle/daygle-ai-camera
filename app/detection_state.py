"""Live-detection state: the temporal confirmation gates.

This module owns the N-of-M gates a detection cycle passes through:

- ``confirm_object_detections`` -- an object label must appear in
  ``required_frames`` of the last ``window_frames`` cycles, optionally in the
  same place (``location_iou``), and a same-group sighting under another label
  counts when it overlaps; and
- ``confirm_motion_detections`` -- each motion zone must persist across
  consecutive samples.

The rest of the old module moved out unchanged: the detection history
(:mod:`app.detection_history`), the camera-motion window
(:mod:`app.detection_camera_motion`) and the frame-motion engines
(:mod:`app.detection_motion`). Their names are imported back here, so every
``app.detection_state.<name>`` reference still resolves. A patch here only
reaches callers that look the name up through this module: the moved code
reads its own module's globals, so patch a moved constant where it now lives.

All mutable state lives in :mod:`app.state` and is reached through the
``_state`` module object, so the helpers can be imported from any layer
without importing the FastAPI application.
"""

from __future__ import annotations

import logging
import time  # noqa: F401 -- re-exported: tests patch detection_state.time
from collections import deque
from typing import Any

import app.state as _state
from app.detection_camera_motion import (
    _CAMERA_MOTION_FRACTION,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    _CAMERA_MOTION_REQUIRED_FRAMES,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    _CAMERA_MOTION_HOLD_SECONDS,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    _CAMERA_MOTION_HOLD_GAP_FACTOR,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    _CAMERA_MOTION_MAX_HOLD_SECONDS,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    _CAMERA_MOTION_SETTLE_SECONDS,  # noqa: F401 -- re-exported for reads; patch app.detection_camera_motion.<name> instead
    mark_camera_motion,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    clear_camera_motion,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    update_camera_motion,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
)
from app.detection_history import (
    _PTZ_HISTORY_KEYS,  # noqa: F401 -- re-exported for reads; patch app.detection_history.<name> instead
    _history_entry,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _history_sample_ts,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _ptz_history_entry,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    build_track_from_live_history,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    record_live_detection_history,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
)
from app.detection_motion import (
    _EXPECTED_MOTION_ERRORS,  # noqa: F401 -- re-exported for reads; patch app.detection_motion.<name> instead
    _MOG2_VAR_THRESHOLD_MAX,  # noqa: F401 -- re-exported for reads; patch app.detection_motion.<name> instead
    _MOG2_VAR_THRESHOLD_MIN,  # noqa: F401 -- re-exported for reads; patch app.detection_motion.<name> instead
    _MOTION_LOG_INTERVAL,  # noqa: F401 -- re-exported for reads; patch app.detection_motion.<name> instead
    _detect_frame_motion_diff,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _detect_frame_motion_mog2,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _denoise_mask,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _is_global_luminance_shift,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _mog2_available,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _motion_log_last_at,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _resolve_motion_frame_size,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _resolve_shadow_suppression,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    _to_motion_thumbnail_bgr,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    clear_frame_motion_state,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    clear_motion_log_throttle,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    detect_frame_motion,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    frame_motion_lock,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    frame_motion_locks,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    mark_light_only_changes,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    motion_localization_mask,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
    shadow_inclusive_motion_mask,  # noqa: F401 -- re-exported: app.detection_state.<name> is a patch point
)
from app.box_geometry import box_tuple, extent_unstable
from app.label_groups import cached_label_groups
from app.zone_schema import canonical_label


logger = logging.getLogger('daygle.ai.detection')


def _box_iou(box_a: Any, box_b: Any) -> float:
    """Intersection-over-union of two normalized ``{x,y,width,height}`` boxes.

    Returns ``0.0`` when either box is missing/degenerate. Kept local to the
    confirmation gate so it stays self-contained; it mirrors the tracker's IoU
    but does not depend on the object-tracking module.
    """
    if not isinstance(box_a, dict) or not isinstance(box_b, dict):
        return 0.0
    try:
        ax1 = float(box_a.get('x') or 0.0)
        ay1 = float(box_a.get('y') or 0.0)
        ax2 = ax1 + max(0.0, float(box_a.get('width') or 0.0))
        ay2 = ay1 + max(0.0, float(box_a.get('height') or 0.0))
        bx1 = float(box_b.get('x') or 0.0)
        by1 = float(box_b.get('y') or 0.0)
        bx2 = bx1 + max(0.0, float(box_b.get('width') or 0.0))
        by2 = by1 + max(0.0, float(box_b.get('height') or 0.0))
    except (TypeError, ValueError):
        return 0.0
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = ix2 - ix1
    ih = iy2 - iy1
    if iw <= 0 or ih <= 0:
        return 0.0
    intersection = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - intersection
    return intersection / union if union > 0 else 0.0


# How much a sighting under a different label of the same group (``animal``)
# must overlap a box to count as the same object for confirmation. Different
# labels never share a tracker id, so overlap is the only evidence; it is
# required even when the spatial lever is off, so a bird in one corner never
# confirms a dog in another.
GROUP_MATE_MIN_IOU = 0.3


def _group_mates(label: str) -> frozenset[str]:
    """Labels sharing a label group with ``label`` (``cat`` -> dog, bird...)."""
    mates: set[str] = set()
    for members in cached_label_groups().values():
        if label in members:
            mates.update(members)
    mates.discard(label)
    return frozenset(mates)


def confirm_object_detections(
    camera_id: str,
    detections: list[dict[str, Any]],
    *,
    required_frames: Any,
    window_frames: Any,
    location_iou: Any = 0.0,
    skip_confidence: Any = 0.0,
) -> list[dict[str, Any]]:
    """Temporal N-of-M confirmation gate for object detections.

    Suppresses a detection until its label has appeared in at least
    ``required_frames`` of the last ``window_frames`` detection *cycles* for
    this camera. This filters transient single-frame false positives (a
    flicker misread as a ``cat``) while letting a genuinely present object -- of
    any label -- through once it has persisted, so it applies uniformly to
    ``person``, ``car``, ``cat``, and every other class.

    The gate passes detections through when ``required_frames <= 1`` (the
    default), clearing any old confirmation history for this camera. The
    window counts detection cycles that actually ran inference (a
    quiet frame with no motion is skipped upstream and never reaches here), not
    wall-clock frames.

    Labels are compared case-insensitively on the raw detector label, matching
    what the downstream zone/alert pipeline consumes.

    ``location_iou`` (0.0 = off, the default) adds an optional *spatial*
    persistence requirement on top of the label count. When set above zero a
    detection is confirmed only if a same-label box overlapping its own box by
    at least this IoU has appeared in ``required_frames`` of the last
    ``window_frames`` cycles -- i.e. the object has to persist in roughly the
    *same place*, not merely produce the same label somewhere in frame. This
    targets noise sources whose false detections jump around the frame between
    cycles (rain and snow streaks, IR/low-light sensor noise, wind-blown
    foliage): a genuine cat/person barely moves at the 2-4 Hz detection cadence
    and clears the overlap easily, while a rain-ghost ``cat`` that lands in a
    different spot each cycle never accrues the spatial streak. A detection with
    no usable box, and the ``face`` label, bypass the spatial test and fall back
    to label-only confirmation.

    ``skip_confidence`` (0.0 = off, the default) lets a detection scoring at
    least this confidence through on first sight: false detections are almost
    always borderline, so a clear sighting need not wait a cycle (or be lost
    when the object is only in view for one). It is still recorded in the
    history, and borderline detections are gated as before. A detection let
    through only by it is marked ``confirmed_by: 'confidence'`` for the log.

    Sightings of the same object under another label of one of its label
    groups count too: at night an IR-lit cat can read as ``person``, then
    ``bird``, then ``dog`` on successive cycles, and no single label repeats.
    Such a sighting counts only when its box overlaps this one by
    ``GROUP_MATE_MIN_IOU`` (or ``location_iou`` if higher) or is the same
    object drawn at another extent. The detection keeps its own label, and
    one confirmed only this way is marked ``confirmed_by: 'group'``.
    """
    try:
        skip_at = float(skip_confidence or 0.0)
    except (TypeError, ValueError):
        skip_at = 0.0
    try:
        required = int(required_frames)
    except (TypeError, ValueError):
        required = 1
    if required <= 1:
        # Do not reuse sightings from before confirmation was disabled.
        with _state.live_detection_confirm_lock:
            _state.live_detection_confirm_history.pop(camera_id, None)
        return detections
    try:
        window = int(window_frames)
    except (TypeError, ValueError):
        window = required
    # A window smaller than the requirement can never confirm anything; clamp it
    # up so ``required`` of ``window`` is always satisfiable.
    window = max(required, window)
    try:
        loc_iou = float(location_iou)
    except (TypeError, ValueError):
        loc_iou = 0.0
    # Clamp to the same band the settings validator enforces. An IoU of exactly
    # 1.0 would demand a pixel-perfect box match every cycle (nothing would ever
    # confirm), so the spatial lever is capped well below that.
    loc_iou = min(0.9, max(0.0, loc_iou))

    # Each cycle stores ``label -> [boxes seen this cycle]``. The set of keys is
    # exactly the old per-cycle label set (so the label-count logic below is
    # unchanged), while the box lists power the optional spatial check.
    cycle_boxes: dict[str, list[dict[str, Any]]] = {}
    for detection in detections:
        label = canonical_label(detection.get('label'))
        if not label:
            continue
        boxes = cycle_boxes.setdefault(label, [])
        box = detection.get('box')
        if isinstance(box, dict):
            # The tracker id rides along so a moving object can confirm on
            # identity rather than overlap (see ``_spatially_confirmed``).
            track_id = detection.get('track_id')
            boxes.append({**box, '_track_id': track_id} if isinstance(track_id, int) and track_id > 0 else box)
    labels_now = set(cycle_boxes.keys())
    with _state.live_detection_confirm_lock:
        history = _state.live_detection_confirm_history.get(camera_id)
        if history is None or history.maxlen != window:
            # Preserve recent cycles when the operator resizes the window so a
            # setting change doesn't reset every camera's confirmation state.
            history = deque(history or [], maxlen=window)
            _state.live_detection_confirm_history[camera_id] = history
        history.append(cycle_boxes)
        history_cycles = list(history)
    counts: dict[str, int] = {}
    for cycle_labels in history_cycles:
        for label in cycle_labels:
            counts[label] = counts.get(label, 0) + 1
    confirmed = {label for label, count in counts.items() if count >= required}
    if labels_now and not confirmed:
        logger.debug(
            'Confirmation gate for camera %s holding %d detection(s) '
            '(need %d of last %d cycles): %s',
            camera_id, len(detections), required, window, sorted(labels_now),
        )

    def _spatially_confirmed(label: str, box: Any, track_id: Any = None) -> bool:
        """How many recent cycles hold a same-label box overlapping ``box``.

        A cycle also counts when its box is the same object drawn at a
        different EXTENT -- a roof-only box nested inside a whole-vehicle box
        scores IoU 0.163 even though nothing moved, so a spatial gate would
        reject the object every cycle and it would never confirm at all.

        It also counts when the tracker matched the same object there (same
        ``track_id``): a person or car crossing the frame moves further than
        its own width between cycles a couple of seconds apart, so its boxes
        never overlap and it could never confirm (recordings 23753 / 23755).
        Noise the spatial gate exists for (rain, snow, IR speckle) does not
        keep a tracker identity, so this does not let it through.
        """
        current = box_tuple(box)
        tracked = track_id if isinstance(track_id, int) and track_id > 0 else None
        streak = 0
        for cycle_labels in history_cycles:
            cycle_label_boxes = cycle_labels.get(label)
            if not cycle_label_boxes:
                continue
            for prior in cycle_label_boxes:
                if tracked is not None and prior.get('_track_id') == tracked:
                    streak += 1
                    break
                if _box_iou(box, prior) >= loc_iou:
                    streak += 1
                    break
                if current is not None:
                    previous = box_tuple(prior)
                    if previous is not None and extent_unstable(current, previous):
                        streak += 1
                        break
        return streak >= required

    def _confirmed_with_mates(label: str, box: Any) -> bool:
        """How many recent cycles hold this object under its own label or
        an overlapping one of a label that shares a group with it."""
        if not isinstance(box, dict):
            return False
        mates = _group_mates(label)
        if not mates:
            return False
        current = box_tuple(box)
        mate_iou = max(loc_iou, GROUP_MATE_MIN_IOU)
        streak = 0
        for cycle_labels in history_cycles:
            matched = False
            for name, prior_boxes in cycle_labels.items():
                if name != label and name not in mates:
                    continue
                need = loc_iou if name == label else mate_iou
                for prior in prior_boxes:
                    previous = box_tuple(prior) if current is not None else None
                    if _box_iou(box, prior) >= need or (
                        previous is not None and extent_unstable(current, previous)
                    ):
                        matched = True
                        break
                if matched:
                    break
            if matched:
                streak += 1
        return streak >= required

    def _keep(detection: dict[str, Any]) -> bool:
        if _gate(detection):
            return True
        label = canonical_label(detection.get('label'))
        if label != 'face' and _confirmed_with_mates(label, detection.get('box')):
            detection['confirmed_by'] = 'group'
            return True
        if skip_at > 0.0:
            try:
                confidence = float(detection.get('confidence') or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence >= skip_at:
                detection['confirmed_by'] = 'confidence'
                return True
        return False

    def _gate(detection: dict[str, Any]) -> bool:
        # Canonicalize the same way the ``cycle_boxes`` keys and ``confirmed``
        # set above do, so an aliased detector label (``human`` / ``people`` /
        # ``pedestrian`` -> ``person``) is looked up under the same key it was
        # counted under. A raw-lowercase lookup here would never find its
        # canonical entry and would silently drop every aliased detection.
        label = canonical_label(detection.get('label'))
        # ``face`` is exempt from the persistence gate: faces flicker far more
        # than objects (small targets, pose changes), so 2-of-3 confirmation
        # dropped a disproportionate share of them and delayed every face alert
        # by a full window. Face noise is already bounded downstream (Face
        # Confidence threshold, per-rule minimums, cooldowns, one-alert-per-track).
        if label == 'face':
            return True
        # The tracker has already seen this object on ``required`` cycles.
        # Its earlier sightings may never have reached this gate - a fast
        # car's first box judged still and dropped by the Moving Only filter
        # (recording 24085) - but they prove it is really there just the same.
        # Noise does not hold a tracker identity across cycles.
        track_age = detection.get('track_age')
        if isinstance(track_age, int) and track_age >= required and isinstance(detection.get('track_id'), int):
            return True
        if label not in confirmed:
            return False
        if loc_iou <= 0.0:
            return True
        box = detection.get('box')
        if not isinstance(box, dict):
            # No usable geometry to evaluate spatially: fall back to the
            # label-only confirmation already satisfied above.
            return True
        return _spatially_confirmed(label, box, detection.get('track_id'))

    return [detection for detection in detections if _keep(detection)]


def confirm_motion_detections(
    camera_id: str,
    detections: list[dict[str, Any]],
    *,
    required_frames: int = 2,
    required_by_zone: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Require each motion zone to persist across consecutive frames.

    Motion is sampled independently from object inference and can be raised by
    a one-frame decoder or exposure artifact. Keeping the streak per zone means
    a genuine subject moving through a zone is confirmed on the second sample,
    while a transient zone diff never reaches the event/recording path.

    ``required_by_zone`` carries each zone's own "Must last: N checks" value;
    zones missing from it use ``required_frames``.
    """
    try:
        required = max(1, int(required_frames))
    except (TypeError, ValueError):
        required = 2

    def _required_for(zone_id: str) -> int:
        if required_by_zone and zone_id in required_by_zone:
            try:
                return max(1, int(required_by_zone[zone_id]))
            except (TypeError, ValueError):
                return required
        return required

    if required <= 1 and not any(_required_for(key) > 1 for key in (required_by_zone or {})):
        # Confirmation is off: drop any streak left from when it was on, so
        # re-enabling it later cannot confirm on the first frame from old data.
        with _state._motion_confirm_lock:
            _state._motion_confirm_streaks.pop(camera_id, None)
        return detections

    current_zone_ids = {
        str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
        for detection in detections
        if str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
    }
    with _state._motion_confirm_lock:
        previous = _state._motion_confirm_streaks.get(camera_id, {})
        current = {
            zone_id: min(_required_for(zone_id), int(previous.get(zone_id, 0)) + 1)
            for zone_id in current_zone_ids
        }
        _state._motion_confirm_streaks[camera_id] = current

    if detections and not current_zone_ids:
        return []
    confirmed_zone_ids = {
        zone_id for zone_id, streak in current.items() if streak >= _required_for(zone_id)
    }
    if detections and not confirmed_zone_ids:
        logger.debug(
            'Motion confirmation for camera %s holding %d zone(s) until the next frame',
            camera_id,
            len(current_zone_ids),
        )
    return [
        detection
        for detection in detections
        if str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
        in confirmed_zone_ids
    ]


