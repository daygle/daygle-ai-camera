"""Zone detection orchestration extracted from ``app/main.py`` (Phase-23).

The 21 helpers shipped here cluster around the **zone detection pipeline
that runs inside the live-stream alert monitor**: per-detection geometry
(box centre inside the zone polygon), per-zone object/motion rule
matching, label aliasing through the per-zone ``object_labels`` allow-lists,
recording-rule decisions, and the live-detection box normalization that
threads detector output through the per-camera settings dict.

This is the largest remaining pure cluster in ``app/main.py`` after the
prior 7 hybrid phases. Two of its 21 helpers (``get_camera_instance``,
``_zone_pixel_motion_fraction``) cross the cluster boundary with state
or numpy on main.py; the other 19 reach siblings only.

Like the prior extractions (``app/auth_gates.py`` Phase-16,
``app/config_facades.py`` Phase-17, ``app/camera_config.py`` Phase-18,
``app/recording_settings.py`` Phase-19, ``app/ai_settings.py`` Phase-20,
``app/zone_schema.py`` Phase-21, ``app/payload_validators.py`` Phase-22),
these are extracted using the **hybrid-pattern template**:

- Cluster functions reach ``main.<attr>`` at *call time* (NOT import
  time) for their cross-module dependencies, so they continue to work
  seamlessly when ``app/main.py`` is partially loaded during the
  Pool A rebind loop.
- The Pool A from-import rebinds live at the TOP of ``app/main.py``
  (in the existing rebind section) so that the eager-evaluation
  order at module load has ``main.<name>`` wired correctly before
  any sibling body references it as a bare name.

Cluster membership (21 helpers, 290 lines original):

- ``get_camera_instance`` -- resolves ``camera_id`` -> live OpenCvStreamCamera
  instance via ``main.get_camera_config`` (Phase-17 route) and
  ``main.camera_instances`` (main module state, mutated by ``apply_cameras_settings``).
  Raises ``fastapi.HTTPException(404)`` when the instance is missing so
  router handlers can return a clean 404 instead of a stack trace.

- ``point_in_polygon`` -- bounding-ray even-odd test for arbitrary
  polygon ``zone['points']``. Tolerates non-numeric point dicts by
  skipping them (continues the loop from the next iteration).

- ``point_on_segment`` -- exact cross-product segment membership with
  a 1e-9 float tolerance so polygon edges are closed.

- ``detection_center_in_zone`` -- dispatches to ``point_in_polygon``
  when the zone has 3+ points, otherwise falls back to the rectangle
  containment test using ``zone['x']/['width']`` / ``zone['y']/['height']``.

- ``detection_matches_zone`` -- memoised ``detection_center_in_zone``:
  a detection belongs to a zone when its box centre is inside it.
  ``normalize_monitoring_zones`` gives every saved zone polygon points,
  so the rectangle branch only serves raw, un-normalised zone dicts.

- ``_zone_pixel_motion_fraction`` -- numpy-based per-zone motion
  pixel fraction using the boolean ``diff_mask`` from
  ``detect_frame_motion``. Geometry is taken from the mask's own shape so
  cameras may use different motion thumbnail sizes concurrently. Falls back to
  bounds derived from ``zone['points']`` when the rectangle fields are missing
  so polygon-only zones can still be measured.

- ``zone_motion_detections`` -- per-camera motion-to-detection
  converter. Emits a pseudo-detection for each zone whose changed-pixel
  share clears its motion rule's trigger (``zone_motion_trigger_fraction``).

- ``filter_detections_for_camera_zones`` -- the per-zone filter
  combining ``detection_matches_zone`` with each zone's label allow-list
  (its ``object_labels``, else the camera's). When no zones match the monitor key, falls back to the camera-level
  ``object_labels`` allow-list (so a camera with NO zones still filters
  by its labels) -- unless ``require_zones=True`` was requested.

- ``filter_detections_for_camera`` -- thin wrapper that calls
  ``filter_detections_for_camera_zones`` with ``zone_monitor_key='monitor_objects'``.

- ``zone_object_rule_matches`` -- returns ``[(zone, rule)]`` pairs
  matching the detection label + confidence at or above the rule's
  ``min_confidence``, filtered by ``action`` ('alert' = email/push on,
  'record' = record_on_detect on). Uses ``_LABEL_ALIASES`` for label
  normalization so 'human' aliases to 'person'.

- ``zone_object_alert_rules`` -- builds the per-zone AlertEngine rule
  list with contact fields, and 4 notification-window
  strings. Routes ``email_recipients`` through
  ``main.normalize_email_recipients`` and ``email_enabled`` /
  ``push_enabled`` through ``main.normalize_bool_setting``.

- ``zone_rule_name`` -- the human-readable rule name
  ``<camera> / <zone> / <label>`` used by AlertEngine and
  /api/alerts listing.

- ``zone_alert_detections`` -- applies ``zone_object_rule_matches``
  with action='alert' to filter detections down to those that match
  at least one alert rule; attaches ``zone_id`` / ``zone_name`` for
  the timeline / recordings overlay.

- ``zone_name_for_detection`` -- the FIRST matching zone for either
  action='alert' or action='record'; used by the recordings overlay
  when stamping the zone hint onto a detection.

- ``zone_record_on_detect`` -- ``bool(zone_object_rule_matches(... 'record'))``
  so a single record rule fires the recorder; back-compat with the
  flat ``record_objects`` flag removed in Phase-9.

- ``zone_motion_record_on_detect`` -- the motion-axis counterpart:
  checks the ``monitor_motion=True`` zone(s) for a motion rule with
  ``record_on_detect=True`` in the given zone only (per-zone recording:
  motion in a record-off zone cannot piggyback on a record-on rule
  elsewhere). Intentionally separate
  from ``zone_record_on_detect`` which filters on
  ``monitor_objects=True``.

- ``zone_detection_alert_rule_names`` -- ``{zone_rule_name(...)}`` set
  of matched rule names so the renderer / status payload can show
  which rules fired for each detection.

- ``normalize_detection_boxes_for_frame`` -- converts pixel-coord
  boxes to normalised [0,1] coords using ``frame['width'] /
  frame['height']``. Returns the input list unchanged when the
  frame dimensions are missing or the box already looks normalised
  (``max <= 1``).

Pool C reach sites (resolved via ``main.<attr>`` at call time):

- ``main.get_camera_config`` (``get_camera_instance`` -- Phase-17 rebind)
- ``main.camera_instances`` (``get_camera_instance`` -- module-level
  dict state, mutated in place by ``apply_cameras_settings``; main.py
  retains ownership as the source of truth so the recorder + admin
  handlers and the helper all read/write the same dict)
- ``main.HTTPException`` (``get_camera_instance`` -- re-exported from
  ``fastapi`` at the top of main.py)
- ``app.state._MOTION_FRAME_W`` / ``app.state._MOTION_FRAME_H`` remain only
  as defaults for standalone motion callers. Live camera profiles pass a
  local size to ``detect_frame_motion``; zone scoring uses the returned mask
  shape and does not read those globals.
- ``app.state._MOTION_SCALE_FRACTION`` (``zone_motion_detections``
  default scale)
- ``main.normalize_label_list`` (Phase-21 rebind, called 2x)
- ``main._LABEL_ALIASES`` (Phase-21 dict rebind, used 3x)
- ``main.normalize_email_recipients`` (still on main.py, called 1x)
- ``main.normalize_bool_setting`` (still on main.py, called 2x)
"""

from __future__ import annotations

import logging
import math
from typing import Any

from fastapi import HTTPException
import numpy as np

import app.state as _state
from app.alerts import AlertEngine

logger = logging.getLogger('daygle.ai.detection')
from app.config_facades import get_camera_config
from app.camera_policy import camera_policy

# Tracks zones that have already logged an unexpected pixel-motion error so we
# don't flood logs on every frame. Cleared on success to allow self-healing.
_zone_pixel_motion_errors: set[str] = set()
from app.label_groups import cached_label_groups
from app.utils import normalize_email_recipients, normalize_push_recipients
from app.zone_schema import (
    BOX_LIMIT_KEYS,
    canonical_label,
    detection_label_in_allowed,
    detection_within_box_limits,
    label_matches,
    zone_motion_confirm_cycles,
    zone_motion_trigger_fraction,
)


def get_camera_instance(camera_id: str | None = None):
    configured = get_camera_config(camera_id)
    instance = _state.camera_instances.get(str(configured['id']))
    if instance is None:
        raise HTTPException(status_code=404, detail='Camera not found')
    return instance


def point_in_polygon(x: float, y: float, points: list[dict[str, Any]]) -> bool:
    if len(points) < 3:
        return False
    inside = False
    previous = points[-1]
    for current in points:
        try:
            current_x = float(current.get('x') or 0)
            current_y = float(current.get('y') or 0)
            previous_x = float(previous.get('x') or 0)
            previous_y = float(previous.get('y') or 0)
        except (TypeError, ValueError):
            previous = current
            continue
        if point_on_segment(x, y, previous_x, previous_y, current_x, current_y):
            return True
        intersects = (current_y > y) != (previous_y > y)
        if intersects:
            slope_x = (previous_x - current_x) * (y - current_y) / (previous_y - current_y or 1e-12) + current_x
            if x < slope_x:
                inside = not inside
        previous = current
    return inside


def point_on_segment(x: float, y: float, x1: float, y1: float, x2: float, y2: float) -> bool:
    cross = (y - y1) * (x2 - x1) - (x - x1) * (y2 - y1)
    if abs(cross) > 1e-09:
        return False
    return min(x1, x2) - 1e-09 <= x <= max(x1, x2) + 1e-09 and min(y1, y2) - 1e-09 <= y <= max(y1, y2) + 1e-09


def detection_center_in_zone(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    box = detection.get('box') if isinstance(detection, dict) else None
    if not isinstance(box, dict):
        return False
    try:
        x, y = float(box['x']), float(box['y'])
        width, height = float(box['width']), float(box['height'])
    except (KeyError, TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in (x, y, width, height)) or width <= 0 or height <= 0:
        return False
    center_x = x + width / 2
    center_y = y + height / 2
    points = zone.get('points') or []
    if isinstance(points, list) and len(points) >= 3:
        return point_in_polygon(center_x, center_y, points)
    return float(zone.get('x') or 0) <= center_x <= float(zone.get('x') or 0) + float(zone.get('width') or 0) and float(zone.get('y') or 0) <= center_y <= float(zone.get('y') or 0) + float(zone.get('height') or 0)


def _detection_matches_compiled_zone(detection: dict[str, Any], compiled_zone: Any) -> bool:
    """Broad-phase bounds check followed by the exact polygon/rectangle test."""
    box = detection.get('box') or {}
    try:
        dx, dy = float(box.get('x') or 0), float(box.get('y') or 0)
        dw, dh = float(box.get('width') or 0), float(box.get('height') or 0)
        left, top, width, height = compiled_zone.bounds
        if dx + max(0.0, dw) < left or dx > left + width or dy + max(0.0, dh) < top or dy > top + height:
            return False
    except (TypeError, ValueError):
        pass
    return detection_matches_zone(detection, compiled_zone.zone)


def _detection_matches_zone_uncached(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    return detection_center_in_zone(detection, zone) and not _in_ignore_area(detection, zone)


def _in_ignore_area(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    """Whether the detection's centre is in one of the zone's ignore areas
    for its label (``zone.ignore_areas``, see app.zone_schema): that label is
    not watched there, e.g. a bush the detector keeps reading as a dog."""
    areas = zone.get('ignore_areas')
    if not areas:
        return False
    label = str(detection.get('label') or '').strip().lower()
    box = detection.get('box') if isinstance(detection, dict) else None
    if not label or not isinstance(box, dict):
        return False
    try:
        cx = float(box['x']) + float(box['width']) / 2
        cy = float(box['y']) + float(box['height']) / 2
    except (KeyError, TypeError, ValueError):
        return False
    for area in areas:
        if str(area.get('label') or '') != label:
            continue
        try:
            x, y = float(area['x']), float(area['y'])
            if x <= cx <= x + float(area['width']) and y <= cy <= y + float(area['height']):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False


# Key under which a memo records the object it was computed for. A string key
# cannot collide with the tuple keys that hold the memoised verdicts.
_MEMO_OWNER = '__memo_owner__'


def _memo_for(detection: dict[str, Any], field: str, owner: Any) -> dict[Any, Any]:
    """Return the detection's memo for ``field``, reset unless it was built for ``owner``."""
    memo = detection.get(field)
    if memo is None or memo.get(_MEMO_OWNER) is not owner:
        memo = {_MEMO_OWNER: owner}
        detection[field] = memo
    return memo


def detection_matches_zone(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    """Whether a detection's box centre falls inside a zone.

    The same (detection, zone) pair is tested several times per cycle -- the
    camera/zone filter, alert-rule matching, the record-on-detect check, and the
    zone-name stamping for playback all ask independently. The verdict is a pure
    function of the detection box and the zone geometry, so it is memoised on the
    detection: the result is cached under a key of (zone id, box) so a ``{**det}``
    copy that keeps its box reuses the answer while one that changes its box
    recomputes. The ``_zone_match_memo`` field is internal -- history
    and event serialisation both whitelist detection fields, so it never leaves
    the process.
    """
    zone_id = zone.get('id') or zone.get('name')
    box = detection.get('box')
    if zone_id is None or not isinstance(detection, dict) or not isinstance(box, dict):
        return _detection_matches_zone_uncached(detection, zone)
    # The label is part of the key: a zone's ignore areas apply to one label,
    # and a relabelled copy of a detection keeps its box (and this memo).
    key = (zone_id, detection.get('label'), box.get('x'), box.get('y'), box.get('width'), box.get('height'))
    # Anchored to the zone object itself: a zone edited under the same id has
    # new geometry, and an ``id()`` could be reused after the old zone is freed.
    memo = _memo_for(detection, '_zone_match_memo', zone)
    cached = memo.get(key)
    if cached is not None:
        return cached
    result = _detection_matches_zone_uncached(detection, zone)
    memo[key] = result
    return result


def _zone_pixel_bounds(diff_mask: Any, zone: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """Return the zone's pixel slice ``(px1, py1, px2, py2)`` inside the
    motion thumbnail (the mask's own ``H × W`` shape), or ``None`` when the zone
    geometry cannot be resolved.

    Zone coordinates are normalised (0-1) and are converted to pixel indices
    before slicing, falling back to ``zone.points`` when the rectangle fields
    are missing (same fallback as the fraction / bounds helpers).
    """
    zone_id = str(zone.get('id') or zone.get('name') or id(zone))
    try:
        x = zone.get('x')
        y = zone.get('y')
        w = zone.get('width')
        h = zone.get('height')
        points = zone.get('points') or []
        if (x is None or w is None) and isinstance(points, list) and (len(points) >= 2):
            xs = [float(p.get('x', 0)) for p in points if isinstance(p, dict)]
            ys = [float(p.get('y', 0)) for p in points if isinstance(p, dict)]
            if xs and ys:
                x = x if x is not None else min(xs)
                y = y if y is not None else min(ys)
                w = w if w is not None else max(xs) - float(x)
                h = h if h is not None else max(ys) - float(y)
        x = float(x if x is not None else 0)
        y = float(y if y is not None else 0)
        w = float(w if w is not None else 1)
        h = float(h if h is not None else 1)
        # Clamp the start index to at most W-1 / H-1 so a degenerate zone at the
        # far edge (x=1.0 or y=1.0, e.g. a zero-width rectangle) can never
        # produce ``px1 == W`` and an empty ``[W:W]`` slice. An empty slice makes
        # ``np.mean`` return NaN, and NaN survives every ``<``/``>`` gate in
        # ``zone_motion_detections`` -- emitting a spurious motion detection with
        # NaN confidence that later serialises to invalid JSON. The ``max(px1+1,
        # ...)`` below then guarantees ``px2 > px1`` (and ``py2 > py1``), so the
        # slice is always at least 1px and the fraction is always finite.
        frame_h, frame_w = diff_mask.shape
        px1 = max(0, min(frame_w - 1, int(x * frame_w)))
        py1 = max(0, min(frame_h - 1, int(y * frame_h)))
        px2 = min(frame_w, max(px1 + 1, int(round((x + w) * frame_w))))
        py2 = min(frame_h, max(py1 + 1, int(round((y + h) * frame_h))))
        return (px1, py1, px2, py2)
    except (TypeError, ValueError) as exc:
        logger.debug('Expected error resolving pixel bounds for zone %r: %s', zone_id, exc)
        return None


def _largest_motion_blob(region: Any) -> tuple[int, int, int, int] | None:
    """Inclusive ``(x0, y0, x1, y1)`` pixel bounds of the largest connected
    group of changed pixels in ``region`` (a boolean zone crop).

    Boxing the min/max of *every* changed pixel let unrelated movement
    anywhere in the zone -- a swaying bush, a flickering shadow, sensor noise
    on a fence edge -- stretch one moving car's box across the whole zone.
    The mask is dilated first so one subject broken into fragments (windows,
    wheels, limbs) still merges into a single blob, then only the biggest blob
    is boxed, using the original (undilated) changed pixels inside it.
    """
    try:
        import cv2
    except ImportError:  # pragma: no cover - cv2 ships with the app
        cv2 = None
    if cv2 is None:
        ys, xs = np.where(region)
        if not xs.size:
            return None
        return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())
    mask_u8 = region.astype(np.uint8)
    # Bridge gaps of a few pixels (the motion mask is ~320x240) so a single
    # subject isn't split into several blobs.
    dilated = cv2.dilate(mask_u8, np.ones((3, 3), np.uint8), iterations=2)
    count, labels, _stats, _centroids = cv2.connectedComponentsWithStats(dilated, connectivity=8)
    if count <= 1:
        return None
    # Rank blobs by how many genuinely changed pixels they hold, not by their
    # dilated footprint, so a scatter of noise specks can't outrank a subject.
    real_counts = np.bincount(labels[region], minlength=count)
    real_counts[0] = 0
    best = int(real_counts.argmax())
    if real_counts[best] <= 0:
        return None
    ys, xs = np.where(region & (labels == best))
    return int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max())


def _zone_motion_pixel_box(diff_mask: Any, zone: dict[str, Any]) -> dict[str, float] | None:
    """Return the tight normalised bounding box of the main moving blob inside
    a zone, or ``None`` when the mask/geometry can't produce one.

    Motion pseudo-detections used to carry the zone's FULL rectangle as their
    box, so every green overlay box (annotated snapshots, recording fallback
    clips, playback overlays) covered the whole area even when movement was
    confined to one corner. With the diff mask available, the box is shrunk to
    the actual changed region so the overlay points at where motion happened.
    """
    zone_id = str(zone.get('id') or zone.get('name') or id(zone))
    try:
        bounds = _zone_pixel_bounds(diff_mask, zone)
        if bounds is None:
            return None
        px1, py1, px2, py2 = bounds
        region = np.asarray(diff_mask[py1:py2, px1:px2], dtype=bool)
        if not region.any():
            return None
        blob = _largest_motion_blob(region)
        if blob is None:
            return None
        bx0, by0, bx1, by1 = blob
        x0, y0, x1, y1 = bx0 + px1, by0 + py1, bx1 + px1, by1 + py1
        frame_h, frame_w = diff_mask.shape
        return {
            'x': round(max(0.0, min(1.0, x0 / frame_w)), 4),
            'y': round(max(0.0, min(1.0, y0 / frame_h)), 4),
            'width': round(max(0.001, min(1.0, (x1 - x0 + 1) / frame_w)), 4),
            'height': round(max(0.001, min(1.0, (y1 - y0 + 1) / frame_h)), 4),
        }
    except (TypeError, ValueError, IndexError, AttributeError) as exc:
        logger.debug('Expected error computing motion pixel box for zone %r: %s', zone_id, exc)
        return None
    except Exception as exc:  # noqa: BLE001 - unexpected mask shapes must not fail the detection cycle
        if zone_id not in _zone_pixel_motion_errors:
            logger.warning('Unexpected error computing motion pixel box for zone %r: %s', zone_id, exc)
            _zone_pixel_motion_errors.add(zone_id)
        return None


def _zone_pixel_motion_fraction(
    diff_mask: Any,
    zone: dict[str, Any],
    expected_shape: tuple[int, int] | None = None,
) -> float:
    """Return the fraction of pixels inside a zone's bounding box that changed.

    ``diff_mask`` is the boolean (H×W) array from ``detect_frame_motion``.  The
    live monitor supplies the camera-local expected shape; direct callers
    without one get the process-default shape check.
    """
    zone_id = str(zone.get('id') or zone.get('name') or id(zone))
    try:
        # A stale/corrupt mask must never be treated as evidence. In particular,
        # slicing a mask with the configured coordinates can produce an empty
        # array when a camera resolution or motion-frame size changed between
        # producers; ``np.mean(empty)`` is NaN, which bypasses normal threshold
        # comparisons and can leak NaN confidence into an event payload.
        if getattr(diff_mask, 'ndim', None) != 2 or not all(int(value) > 0 for value in diff_mask.shape):
            logger.debug('Ignoring invalid pixel-motion mask for zone %r with shape %s', zone_id, getattr(diff_mask, 'shape', None))
            return 0.0
        if expected_shape is None:
            expected_shape = (int(_state._MOTION_FRAME_H), int(_state._MOTION_FRAME_W))
        if tuple(int(value) for value in diff_mask.shape) != tuple(expected_shape):
            logger.debug(
                'Ignoring stale pixel-motion mask for zone %r with shape %s; expected %s',
                zone_id, getattr(diff_mask, 'shape', None), expected_shape,
            )
            return 0.0
        bounds = _zone_pixel_bounds(diff_mask, zone)
        if bounds is None:
            return 0.0
        px1, py1, px2, py2 = bounds
        region = diff_mask[py1:py2, px1:px2]
        if region.size == 0:
            return 0.0
        result = float(np.mean(region))
        if not np.isfinite(result):
            return 0.0
        _zone_pixel_motion_errors.discard(zone_id)
        return result
    except (TypeError, ValueError, IndexError, AttributeError) as exc:
        # Expected malformed zone/mask inputs; fail open with zero motion.
        logger.debug('Expected error computing pixel motion for zone %r: %s', zone_id, exc)
        return 0.0
    except Exception as exc:  # noqa: BLE001 - unexpected mask shapes must not fail the detection cycle
        if zone_id not in _zone_pixel_motion_errors:
            logger.warning('Unexpected error computing pixel motion for zone %r: %s', zone_id, exc)
            _zone_pixel_motion_errors.add(zone_id)
        return 0.0


def zone_motion_detections(
    settings: dict[str, Any],
    frame_motion_confidence: float = 0.5,
    *,
    diff_mask: Any = None,
    scale_fraction: float | None = None,
    frame_size: tuple[int, int] | None = None,
    levels: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Motion pseudo-detections for every motion zone over its trigger.

    ``levels``, when given, is filled with one entry per motion zone --
    ``{zone_id, zone_name, fraction, trigger}`` -- whether or not the zone
    fired, so the live page can show how close each zone is to its trigger
    in the same units the operator set it in. ``fraction`` is ``None`` when
    there is no usable diff mask this cycle.

    ``scale_fraction`` only converts a zone's changed-pixel share into the
    detection's 0-1 ``confidence``; firing is decided by the zone's trigger.
    """
    if scale_fraction is None:
        scale_fraction = _state._MOTION_SCALE_FRACTION
    expected_shape = None if frame_size is None else (int(frame_size[1]), int(frame_size[0]))
    detection_settings = settings.get('detection') or {}
    zones = [zone for zone in detection_settings.get('zones', []) if zone.get('enabled', True) and zone.get('monitor_motion', True)]
    if not zones:
        return []
    seen_zones: set[str] = set()
    result: list[dict[str, Any]] = []
    for zone in zones:
        zone_id = str(zone.get('id') or zone.get('name') or id(zone))
        if zone_id in seen_zones:
            continue
        # "Trigger when X% of this zone moves". A zone without an enabled
        # motion rule has no trigger and never fires.
        trigger = zone_motion_trigger_fraction(zone)
        if trigger is None:
            continue
        zone_fraction = -1.0
        if diff_mask is not None:
            zone_fraction = _zone_pixel_motion_fraction(diff_mask, zone, expected_shape=expected_shape)
        if levels is not None:
            levels.append({
                'zone_id': zone_id,
                'zone_name': zone.get('name') or zone_id,
                'fraction': round(zone_fraction, 6) if zone_fraction >= 0 else None,
                'trigger': round(trigger, 6),
            })
        if diff_mask is not None:
            if zone_fraction < trigger:
                continue
            zone_confidence = round(min(1.0, zone_fraction / max(scale_fraction, 1e-09)), 3)
        else:
            # Without a mask (first frame, fail-open, forced scan) there is
            # nothing zone-local to compare, so fall back to the frame-wide
            # confidence at 0.45 -- a forced scan's zero confidence never fires.
            zone_confidence = frame_motion_confidence
            if zone_confidence < 0.45:
                logger.debug(
                    'Motion zone %r: no diff mask and frame confidence %.3f below 0.45',
                    zone_id, zone_confidence,
                )
                continue
        seen_zones.add(zone_id)
        # Shrink the box to the changed-pixel region when the diff mask is
        # available so overlays point at where movement actually happened;
        # fall back to the zone rectangle (first frame, fail-open, forced
        # scan) exactly as before.
        box = None
        if diff_mask is not None:
            box = _zone_motion_pixel_box(diff_mask, zone)
        result.append({
            'confidence': zone_confidence,
            # The share of the zone's pixels that changed (0-1). Confidence
            # is this divided by the scale fraction and capped at 1, so it
            # reads 100% for most real movement; the raw share is what the
            # recordings and events pages show.
            **({'motion_fraction': round(zone_fraction, 6)} if zone_fraction >= 0 else {}),
            'zone_id': zone_id,
            'zone_name': zone.get('name') or zone_id,
            'box': box or {
                'x': float(zone.get('x', 0)),
                'y': float(zone.get('y', 0)),
                'width': float(zone.get('width', 1)),
                'height': float(zone.get('height', 1)),
            },
        })
    return result


def zone_motion_follow_detections(
    settings: dict[str, Any],
    diff_mask: Any,
    levels: list[dict[str, Any]],
    zone_ids: set[str],
    *,
    min_trigger_ratio: float,
    min_fraction: float = 0.0,
) -> list[dict[str, Any]]:
    """Motion boxes for ``zone_ids`` that still move but are under their trigger.

    ``levels`` is the list ``zone_motion_detections`` filled this cycle. A zone
    qualifies when its moving share is at least ``min_trigger_ratio`` of its
    trigger (and ``min_fraction``) but below the trigger itself: a zone over
    its trigger already produced its own detection. Each result carries
    ``motion_follow: True`` and is meant for the playback track only.
    """
    if diff_mask is None or not zone_ids or not levels:
        return []
    zones = {
        str(zone.get('id') or zone.get('name') or id(zone)): zone
        for zone in (settings.get('detection') or {}).get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }
    result: list[dict[str, Any]] = []
    for level in levels:
        zone_id = str(level.get('zone_id') or '')
        zone = zones.get(zone_id)
        fraction = level.get('fraction')
        trigger = level.get('trigger')
        if zone is None or zone_id not in zone_ids or fraction is None or not trigger:
            continue
        if fraction >= trigger or fraction < max(min_fraction, trigger * min_trigger_ratio):
            continue
        box = _zone_motion_pixel_box(diff_mask, zone)
        if box is None:
            continue
        result.append({
            'confidence': round(min(1.0, fraction / trigger), 3),
            'motion_fraction': round(float(fraction), 6),
            'zone_id': zone_id,
            'zone_name': zone.get('name') or zone_id,
            'box': box,
            'motion_follow': True,
        })
    return result


def localize_playback_motion(
    settings: dict[str, Any],
    detections: list[dict[str, Any]],
    detail_mask: Any,
) -> list[dict[str, Any]]:
    """Prefer scene-detail changes when drawing a motion zone on playback."""
    if detail_mask is None:
        return detections
    zones = {
        str(zone.get('id') or zone.get('name') or id(zone)): zone
        for zone in (settings.get('detection') or {}).get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }
    result = []
    for detection in detections:
        zone = zones.get(detection.get('zone_id'))
        box = _zone_motion_pixel_box(detail_mask, zone) if zone is not None else None
        result.append({**detection, 'box': box} if box is not None else detection)
    return result


def motion_zone_confirm_cycles(settings: dict[str, Any]) -> dict[str, int]:
    """Each enabled motion zone's "Must last: N checks", keyed the same way
    ``zone_motion_detections`` keys its detections."""
    detection_settings = settings.get('detection') or {}
    return {
        str(zone.get('id') or zone.get('name') or id(zone)): zone_motion_confirm_cycles(zone)
        for zone in detection_settings.get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }


def _rule_schedules(rule: dict[str, Any]) -> list[dict[str, Any]]:
    """A zone rule's alert schedules (``normalize_zone_alert_schedules`` always
    gives a normalized rule at least one)."""
    schedules = rule.get('alert_schedules')
    return [schedule for schedule in schedules if isinstance(schedule, dict)] if isinstance(schedules, list) else []


def _schedule_delivers(schedule: dict[str, Any]) -> bool:
    return bool(schedule.get('email_enabled') or schedule.get('push_enabled'))


def _has_enabled_face_rule(zone: dict[str, Any]) -> bool:
    return any(
        str(rule.get('label') or '').strip().lower() == 'face'
        and rule.get('enabled', True)
        for rule in zone.get('object_rules') or []
    )


def filter_detections_for_camera_zones(
    detections: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    zone_monitor_key: str,
    require_zones: bool = False,
) -> list[dict[str, Any]]:
    policy = camera_policy(settings)
    compiled_zones = tuple(
        zone
        for zone in (policy.object_zones if zone_monitor_key == 'monitor_objects' else policy.motion_zones)
        if zone.zone.get(zone_monitor_key, True)
    )
    camera_labels = set(policy.camera_labels)
    # Track-id preservation: the live overlay renders each box's stable track
    # id beside its label so operators can verify tracker/classifier behavior
    # (and two same-label objects never look like one). Detection dicts pass
    # through this filter on the ~4 Hz hot path, so the id rides along with the
    # dict itself -- no reconstruction needed.
    # Face scoping: when the camera defines zones carrying an enabled ``face``
    # rule (including face-only zones with ``monitor_objects`` off), a ``face``
    # detection must land geometrically inside one of them -- its confidence
    # window is enforced later by the matching rule. When no zone carries a
    # face rule, faces follow the same path as every other label below.
    face_scope_zones = tuple(policy.face_zones) if zone_monitor_key == 'monitor_objects' else ()

    def _face_allowed(detection: dict[str, Any]) -> bool | None:
        """None = no face scoping configured; True/False = scoped."""
        if not face_scope_zones or canonical_label(detection.get('label')) != 'face':
            return None
        return any(_detection_matches_compiled_zone(detection, zone) for zone in face_scope_zones)

    if not compiled_zones:
        if not require_zones and face_scope_zones:
            # Every zone is face-only: the object axis has no zones, but
            # face scoping must still bite while non-face detections keep
            # the camera-label / accept-all fallbacks.
            kept: list[dict[str, Any]] = []
            for detection in detections:
                verdict = _face_allowed(detection)
                if verdict is False:
                    continue
                if (
                    verdict is None
                    and camera_labels
                    and not detection_label_in_allowed(detection.get('label'), camera_labels)
                ):
                    continue
                kept.append(detection)
            return kept
        if zone_monitor_key == 'monitor_objects' and camera_labels and (not require_zones):
            # Canonicalise the detection label through ``_LABEL_ALIASES`` exactly
            # like the zones path below does.
            # ``camera_labels`` was already aliased by ``normalize_label_list``
            # ('human' -> 'person'), so a raw comparison here would silently drop
            # a 'human' detection that the same camera accepts once a zone is
            # configured -- the two paths must agree on what 'person' means.
            return [
                detection
                for detection in detections
                if detection_label_in_allowed(detection.get('label'), camera_labels)
            ]  # dict pass-through carries track_id
        # No zones and no camera labels: accept everything so a
        # camera with object detection enabled but unconfigured still records
        # and alerts. Log the fallback once per call to aid debugging.
        if not camera_labels and not require_zones:
            logger.debug('filter_detections_for_camera_zones: no zones or camera labels configured; returning %d detections unfiltered', len(detections))
        return [] if require_zones else detections
    # Pre-compute each zone's allow-list once instead of re-parsing
    # ``zone['object_labels']`` for every (detection, zone) pair on the ~4 Hz
    # hot path. Empty sets keep the "no allow-list anywhere ->
    # accept all" behavior of ``detection_label_allowed_for_zone``.
    need_labels = zone_monitor_key == 'monitor_objects'
    zones_with_labels = [
        (zone, frozenset(zone.object_labels) or frozenset(camera_labels)) if need_labels else (zone, None)
        for zone in compiled_zones
    ]
    matched: list[dict[str, Any]] = []
    for detection in detections:
        verdict = _face_allowed(detection)
        if verdict is not None:
            if verdict:
                matched.append(detection)
            continue
        if any(
            _detection_matches_compiled_zone(detection, zone)
            and (
                not need_labels
                or not labels
                or detection_label_in_allowed(detection.get('label'), labels)
            )
            for zone, labels in zones_with_labels
        ):
            matched.append(detection)
    # Detection dicts (with their track_id annotation) pass through unchanged.
    return matched


def filter_detections_for_camera(detections: list[dict[str, Any]], settings: dict[str, Any]) -> list[dict[str, Any]]:
    detection_settings = settings.get('detection') or {}
    if not detection_settings.get('object_detection_enabled', True):
        return []
    return filter_detections_for_camera_zones(detections, settings, zone_monitor_key='monitor_objects')


def zone_object_rule_matches(settings: dict[str, Any], detection: dict[str, Any], *, action: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Zone/rule pairs a detection matches for ``action`` (``alert``/``record``).

    The same detection is asked this several times per cycle -- ``zone_alert_detections``,
    ``zone_record_on_detect`` (called ~3x), ``zone_name_for_detection`` and
    ``zone_detection_alert_rule_names`` all funnel through here. The result is a
    pure function of the settings, the action, and the detection's label /
    confidence / box, so it is memoised on the detection under those exact keys.
    The memo is anchored to the (per-cycle stable) settings object, so a different
    settings dict resets it; the ``_rule_match_memo`` field is internal and
    dropped by history / event serialisation. Callers only read the returned
    list, so returning the cached list is safe.
    """
    if action not in ('alert', 'record'):
        raise ValueError(f"action must be 'alert' or 'record', got {action!r}")
    box = detection.get('box') if isinstance(detection, dict) else None
    if not isinstance(box, dict):
        return _zone_object_rule_matches_uncached(settings, detection, action)
    # Rule results also depend on frame aspect and the current detect window.
    # Include time only when a rule has a window, avoiding a clock lookup for
    # the common unrestricted case.
    timed = any(
        rule.get('active_start') and rule.get('active_end')
        for zone in camera_policy(settings).zones for rule in zone.rules
    )
    if timed:
        from app.alerts import _now_hm_in_admin_tz
        minute = _now_hm_in_admin_tz()
    else:
        minute = None
    key = (
        action, canonical_label(detection.get('label')),
        float(detection.get('confidence') or 0), float(detection.get('_frame_aspect') or 1.0), minute,
        box.get('x'), box.get('y'), box.get('width'), box.get('height'),
    )
    memo = _memo_for(detection, '_rule_match_memo', settings)
    if key in memo:
        return memo[key]
    result = _zone_object_rule_matches_uncached(settings, detection, action)
    memo[key] = result
    return result


def _zone_object_rule_matches_uncached(settings: dict[str, Any], detection: dict[str, Any], action: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    label = canonical_label(detection.get('label'))
    if not label:
        return []
    # Face rules are independent of the object axis. A face rule in a
    # face-only zone must not activate its other object rules, even when an
    # overlapping object-monitoring zone admitted the same detection.
    compiled_zones = [
        compiled_zone for compiled_zone in camera_policy(settings).zones
        if compiled_zone.zone.get('monitor_objects', True)
        or (label == 'face' and _has_enabled_face_rule(compiled_zone.zone))
    ]
    # Hoisted out of the zone/rule loop: one coercion per detection, not one
    # per matched rule.
    confidence = float(detection.get('confidence') or 0)
    matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for compiled_zone in compiled_zones:
        zone = compiled_zone.zone
        if not _detection_matches_compiled_zone(detection, compiled_zone):
            continue
        for rule in compiled_zone.rules:
            if not rule.get('enabled', True):
                continue
            if action == 'alert':
                if not any(_schedule_delivers(schedule) for schedule in _rule_schedules(rule)):
                    continue
            if action == 'record' and (not rule.get('record_on_detect', True)):
                continue
            # The rule's detect window gates recording and alerting alike.
            if not AlertEngine._is_active_now(rule):
                continue
            # ``label_matches`` canonicalizes the rule label the same way the
            # detection label is (so ``human``/``people``/``pedestrian`` all
            # match a ``person`` detection) AND expands umbrella group rules
            # (an ``animal``/``pet`` rule matches a ``cat`` detection). The
            # AlertEngine applies the same matcher, and recording goes through
            # this function with ``action='record'``, so they all agree.
            if not label_matches(label, rule.get('label')):
                continue
            # Per-rule confidence window (confidence hoisted above): the
            # detection must sit inside
            # ``[min_confidence, max_confidence]``. ``max_confidence`` defaults
            # to 1.0 (no upper limit) so rules that never configured it behave
            # exactly as before. This window is authoritative over the global
            # ONNX confidence slider -- a higher ``min`` gates here even though
            # the detector floor is lower, and a ``max`` below 1.0 drops
            # over-confident detections the global slider would otherwise pass.
            if confidence < float(rule.get('min_confidence', 0.5)):
                continue
            if confidence > float(rule.get('max_confidence', 1.0)):
                continue
            # Optional object size / shape limits (e.g. a "person" covering
            # most of the frame, or one wider than it is tall).
            if not detection_within_box_limits(detection, rule):
                continue
            matches.append((zone, rule))
    return matches


def camera_watches_label(settings: dict[str, Any], label: Any) -> bool:
    """Whether this camera cares about ``label`` at all (diagnostics).

    True when an enabled zone rule matches it, or a camera / zone label list
    allows it; a camera with no rules and no label lists accepts everything.
    The recording detection log uses this so it only explains drops of
    objects the camera watches, not every bench and potted plant the
    detector also recognises.
    """
    if not canonical_label(label):
        return False
    policy = camera_policy(settings)
    rule_labels = [
        rule.get('label') for zone in policy.zones for rule in zone.rules
        if rule.get('enabled', True) and str(rule.get('label') or '').strip()
    ]
    if any(label_matches(label, rule_label) for rule_label in rule_labels):
        return True
    allowed = set(policy.camera_labels).union(*(zone.object_labels for zone in policy.zones))
    if allowed:
        return detection_label_in_allowed(label, allowed)
    return not rule_labels


def ai_check_rule_label(settings: dict[str, Any], detection: dict[str, Any]) -> str | None:
    """The rule label an unwatched detection should be AI-checked as, or None.

    The detector can read one animal as another every cycle - a cat it calls
    ``dog`` - and a camera with only a ``cat`` rule then never alerted, nor
    asked the vision model. When no rule or allow-list watches the detection's
    label, and a zone containing it has an enabled, delivering ``cat`` rule
    with AI verification on whose label shares a label group with it, the
    detection is checked as that label: it alerts only if the model confirms
    one is there (see ``ai_required``). A ``pet``/``animal`` rule needs none of
    this - it already watches every member.
    """
    label = canonical_label(detection.get('label'))
    if not label or label == 'face' or camera_watches_label(settings, label):
        return None
    mates = {
        member for members in cached_label_groups().values() if label in members for member in members
    } - {label}
    if not mates:
        return None
    for compiled_zone in camera_policy(settings).zones:
        if not compiled_zone.zone.get('monitor_objects', True) or not _detection_matches_compiled_zone(detection, compiled_zone):
            continue
        for rule in compiled_zone.rules:
            rule_label = canonical_label(rule.get('label'))
            if (
                rule_label in mates
                and rule.get('enabled', True)
                and bool(rule.get('ai_verify'))
                and any(_schedule_delivers(schedule) for schedule in _rule_schedules(rule))
                and AlertEngine._is_active_now(rule)
            ):
                return rule_label
    return None


def rule_rejection_reason(settings: dict[str, Any], detection: dict[str, Any]) -> str:
    """Plain-language reason no zone rule accepted ``detection`` (alert or record).

    Diagnostic only: it mirrors the checks in ``_zone_object_rule_matches_uncached``
    in order and names the first one every candidate rule failed, so a recording's
    detection log can say "below the person rule's minimum (0.65)" rather than
    just "dropped".
    """
    label = canonical_label(detection.get('label'))
    if not label:
        return 'No label'
    compiled_zones = [
        compiled_zone for compiled_zone in camera_policy(settings).zones
        if compiled_zone.zone.get('monitor_objects', True)
        or (label == 'face' and _has_enabled_face_rule(compiled_zone.zone))
    ]
    containing = [cz for cz in compiled_zones if _detection_matches_compiled_zone(detection, cz)]
    if not containing:
        return 'Outside every zone'
    rules = [
        rule for cz in containing for rule in cz.rules
        if rule.get('enabled', True) and label_matches(label, rule.get('label'))
    ]
    if not rules:
        return f'No enabled {label} rule in this zone'
    confidence = float(detection.get('confidence') or 0)
    minimums = [float(rule.get('min_confidence', 0.5)) for rule in rules]
    if all(confidence < minimum for minimum in minimums):
        return f'Below the {label} rule minimum ({min(minimums):.2f})'
    maximums = [float(rule.get('max_confidence', 1.0)) for rule in rules]
    if all(confidence > maximum for maximum in maximums):
        return f'Above the {label} rule maximum ({max(maximums):.2f})'
    if not any(detection_within_box_limits(detection, rule) for rule in rules):
        return f'Outside the {label} rule size/shape limits'
    if not any(AlertEngine._is_active_now(rule) for rule in rules):
        return f'Outside the {label} rule detect window'
    return f'The {label} rule neither alerts nor records'


def zone_object_alert_rules(settings: dict[str, Any]) -> list[dict[str, Any]]:
    detection_settings = settings.get('detection') or {}
    # A zone that monitors ONLY motion (``monitor_objects=False`` but
    # ``monitor_motion=True``) must still contribute its motion rules to the
    # AlertEngine rule list. Filtering on ``monitor_objects`` alone silently
    # disabled email/push motion alerts for motion-only zones -- the recording
    # axis (``zone_motion_record_on_detect``) already honours those zones, so
    # the alert axis must too. Object rules inside a motion-only zone remain
    # harmless: object detections are filtered through the ``monitor_objects``
    # axis before they can carry that zone's id, so they can never match here.
    zones = [
        zone for zone in detection_settings.get('zones', [])
        if zone.get('enabled', True)
        and (zone.get('monitor_objects', True) or zone.get('monitor_motion', True) or _has_enabled_face_rule(zone))
    ]
    rules: list[dict[str, Any]] = []
    for zone in zones:
        zone_id = str(zone.get('id') or zone.get('name') or 'zone')
        label_totals: dict[str, int] = {}
        for _rule in zone.get('object_rules') or []:
            _label = str(_rule.get('label') or '').strip().lower()
            has_delivery = any(_schedule_delivers(_schedule) for _schedule in _rule_schedules(_rule))
            _monitored = (
                zone.get('monitor_objects', True)
                or (_label == 'motion' and zone.get('monitor_motion', True))
                or (_label == 'face' and _has_enabled_face_rule(zone))
            )
            if _label and _rule.get('enabled', True) and has_delivery and _monitored:
                label_totals[_label] = label_totals.get(_label, 0) + 1
        label_seen: dict[str, int] = {}
        for rule in zone.get('object_rules') or []:
            if not rule.get('enabled', True):
                continue
            label = str(rule.get('label') or '').strip().lower()
            if not label:
                continue
            # A motion-only zone (``monitor_objects=False``) contributes ONLY its
            # motion rules to the alert list. Object rules inside it stay inert:
            # object detections are filtered through the ``monitor_objects`` axis
            # and can never carry this zone's id, so including them would just
            # add dead rules to the engine's list.
            if not zone.get('monitor_objects', True) and label not in ('motion', 'face'):
                continue
            schedules = _rule_schedules(rule)
            deliverable_schedules = [
                (schedule_index, schedule)
                for schedule_index, schedule in enumerate(schedules, start=1)
                if _schedule_delivers(schedule)
            ]
            if not deliverable_schedules:
                continue
            label_seen[label] = label_seen.get(label, 0) + 1
            rule_suffix = f" [{rule.get('id') or label_seen[label]}]" if label_totals.get(label, 0) > 1 else ''
            base_name = zone_rule_name(settings, zone, rule) + rule_suffix
            for schedule_index, schedule in deliverable_schedules:
                schedule_id = str(schedule.get('id') or f'schedule-{schedule_index}')
                schedule_name = f'{base_name} [Schedule {schedule_index}]' if len(schedules) > 1 else base_name
                rules.append({
                    'name': schedule_name,
                    'schedule_name': base_name,
                    'object': label,
                    'zone_id': zone_id,
                    # Motion's and face's canonical confidence default is 0.45
                    # (the Face Confidence setting); object classes default to
                    # 0.5. Normalized motion rules carry 0 (trigger-gated). Matching the
                    # detection axis here keeps a rule missing min_confidence
                    # gating alerts at the same threshold that produced the
                    # detection in the first place.
                    'min_confidence': rule.get('min_confidence', 0.45 if label in ('motion', 'face') else 0.5),
                    'max_confidence': rule.get('max_confidence', 1.0),
                    **{key: rule.get(key) for key in BOX_LIMIT_KEYS},
                    'ai_verify': bool(rule.get('ai_verify', False)),
                    'ai_verify_skip_above': rule.get('ai_verify_skip_above', 1.0),
                    'enabled': True,
                    'email_enabled': bool(schedule.get('email_enabled', False)),
                    'email_recipients': normalize_email_recipients(schedule.get('email_recipients', [])),
                    'push_recipients': normalize_push_recipients(schedule.get('push_recipients', [])),
                    'push_enabled': bool(schedule.get('push_enabled', False)),
                    'active_start': rule.get('active_start'),
                    'active_end': rule.get('active_end'),
                    'notify_start': schedule.get('notify_start'),
                    'notify_end': schedule.get('notify_end'),
                    'schedule_id': schedule_id,
                    'schedule': schedule,
                })
    return rules


def zone_rule_name(settings: dict[str, Any], zone: dict[str, Any], rule: dict[str, Any]) -> str:
    camera_name = str(settings.get('name') or settings.get('id') or 'Camera')
    zone_name = str(zone.get('name') or zone.get('id') or 'Zone')
    label = str(rule.get('label') or '').strip().lower()
    return f'{camera_name} / {zone_name} / {label}'


def zone_alert_detections(settings: dict[str, Any], detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for index, detection in enumerate(detections):
        for zone, _rule in zone_object_rule_matches(settings, detection, action='alert'):
            zone_id = str(zone.get('id') or zone.get('name') or 'zone')
            key = (index, zone_id)
            if key in seen:
                continue
            seen.add(key)
            matched.append({**detection, 'zone_id': zone_id, 'zone_name': zone.get('name') or zone_id})
    return matched


def zone_name_for_detection(settings: dict[str, Any], detection: dict[str, Any]) -> str | None:
    for action in ('alert', 'record'):
        matches = zone_object_rule_matches(settings, detection, action=action)
        if matches:
            zone = matches[0][0]
            zone_name = str(zone.get('name') or zone.get('id') or '').strip()
            return zone_name or None
    return None


def zone_record_on_detect(detection: dict[str, Any], settings: dict[str, Any]) -> bool:
    return bool(zone_object_rule_matches(settings, detection, action='record'))


def zone_motion_record_on_detect(settings: dict[str, Any], zone_id: str) -> bool:
    """Return True if the motion rule covering ``zone_id`` has record_on_detect=True.

    zone_record_on_detect / zone_object_rule_matches filter by monitor_objects=True and therefore
    skip motion-only zones (monitor_objects=False, monitor_motion=True). This helper checks the
    correct monitor_motion axis so motion-only zones are not silently excluded from recording.

    Only ``zone_id`` is considered, so the recording decision is per-zone:
    motion in a record-off zone cannot piggyback on a record-on rule in a
    different zone.
    """
    detection_settings = settings.get('detection') or {}
    for zone in detection_settings.get('zones', []):
        if not zone.get('enabled', True) or not zone.get('monitor_motion', True):
            continue
        zone_key = str(zone.get('id') or zone.get('name') or id(zone))
        if zone_key != str(zone_id):
            continue
        for rule in zone.get('object_rules') or []:
            if not rule.get('enabled', True):
                continue
            if (
                str(rule.get('label') or '').strip().lower() == 'motion'
                and rule.get('record_on_detect', True)
                and AlertEngine._is_active_now(rule)
            ):
                return True
    return False


def zone_detection_alert_rule_names(settings: dict[str, Any], detection: dict[str, Any]) -> set[str]:
    matched = zone_object_rule_matches(settings, detection, action='alert')
    names: set[str] = set()
    for zone, rule in matched:
        label = str(rule.get('label') or '').strip().lower()
        same_label_rules = [
            candidate for candidate in zone.get('object_rules') or []
            if candidate.get('enabled', True)
            and str(candidate.get('label') or '').strip().lower() == label
            and any(_schedule_delivers(schedule) for schedule in _rule_schedules(candidate))
        ]
        if len(same_label_rules) > 1:
            rule_position = next((index for index, candidate in enumerate(same_label_rules, start=1) if candidate is rule), 1)
            suffix = f" [{rule.get('id') or rule_position}]"
        else:
            suffix = ''
        base_name = zone_rule_name(settings, zone, rule) + suffix
        schedules = _rule_schedules(rule)
        for schedule_index, schedule in enumerate(schedules, start=1):
            if not _schedule_delivers(schedule):
                continue
            names.add(f'{base_name} [Schedule {schedule_index}]' if len(schedules) > 1 else base_name)
    return names


def filter_motion_detections_by_objects(
    motion_detections: list[dict[str, Any]],
    object_detections: list[dict[str, Any]],
    *,
    min_motion_overlap: float = 0.15,
) -> list[dict[str, Any]]:
    """Use object detections as the authoritative label over generic motion.

    A motion box is a fallback signal. When a concrete object box covers a
    meaningful part of that motion box, keeping both creates a misleading
    second ``Motion`` subject (and can make motion appear to replace the
    object). Motion boxes that do not overlap an object remain available for
    motion-only recording and alerts.

    ``min_motion_overlap`` is measured against the motion box, not the object
    box: an object may be much smaller than a configured zone while still
    explaining the changed pixels inside it.
    """
    if not motion_detections or not object_detections:
        return motion_detections
    try:
        threshold = min(1.0, max(0.0, float(min_motion_overlap)))
    except (TypeError, ValueError):
        threshold = 0.15

    def _area(box: Any) -> float:
        if not isinstance(box, dict):
            return 0.0
        try:
            return max(0.0, float(box.get('width') or 0)) * max(0.0, float(box.get('height') or 0))
        except (TypeError, ValueError):
            return 0.0

    def _overlap_ratio(motion_box: Any, object_box: Any) -> float:
        motion_area = _area(motion_box)
        object_area = _area(object_box)
        if motion_area <= 0 or object_area <= 0:
            return 0.0
        try:
            mx1 = float(motion_box.get('x') or 0)
            my1 = float(motion_box.get('y') or 0)
            mx2 = mx1 + float(motion_box.get('width') or 0)
            my2 = my1 + float(motion_box.get('height') or 0)
            ox1 = float(object_box.get('x') or 0)
            oy1 = float(object_box.get('y') or 0)
            ox2 = ox1 + float(object_box.get('width') or 0)
            oy2 = oy1 + float(object_box.get('height') or 0)
        except (TypeError, ValueError):
            return 0.0
        intersection = max(0.0, min(mx2, ox2) - max(mx1, ox1)) * max(0.0, min(my2, oy2) - max(my1, oy1))
        return intersection / motion_area

    concrete_boxes = [
        detection.get('box')
        for detection in object_detections
        if isinstance(detection, dict)
        and detection.get('box')
        and str(detection.get('label') or '').strip().lower() not in {'', 'motion', 'alert', 'human', 'object', 'none', 'off', 'continuous'}
        and not detection.get('motion_event')
    ]
    if not concrete_boxes:
        return motion_detections
    return [
        motion for motion in motion_detections
        if not any(0 < _overlap_ratio(motion.get('box'), object_box) >= threshold for object_box in concrete_boxes)
    ]


def normalize_detection_boxes_for_frame(detections: list[dict[str, Any]], frame: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize detector boxes without letting one malformed row kill a cycle.

    Detector plugins and crop-based inference both feed this boundary. Invalid,
    non-finite, or zero-area geometry is not useful to any downstream zone,
    tracker, snapshot, or recording consumer, so those rows are discarded.
    Valid normalized boxes are clipped to the frame; pixel-space boxes are
    converted first and then receive the same clipping.
    """
    try:
        width = float(frame.get('width') or 0)
        height = float(frame.get('height') or 0)
    except (AttributeError, TypeError, ValueError):
        return detections
    if not math.isfinite(width) or not math.isfinite(height) or width <= 0 or height <= 0:
        return detections
    normalized: list[dict[str, Any]] = []
    for detection in detections:
        if not isinstance(detection, dict):
            continue
        box = detection.get('box')
        if not isinstance(box, dict):
            normalized_detection = dict(detection)
            if 'confidence' in normalized_detection:
                try:
                    confidence = float(normalized_detection.get('confidence') or 0)
                    normalized_detection['confidence'] = round(confidence, 3) if math.isfinite(confidence) else 0.0
                except (TypeError, ValueError):
                    normalized_detection['confidence'] = 0.0
            normalized.append(normalized_detection)
            continue
        try:
            box_x = float(box.get('x') or 0)
            box_y = float(box.get('y') or 0)
            box_width = float(box.get('width') or 0)
            box_height = float(box.get('height') or 0)
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (box_x, box_y, box_width, box_height)):
            continue
        if box_width <= 0 or box_height <= 0:
            continue
        is_fully_normalized = (
            max(abs(box_x), abs(box_y), box_width, box_height) <= 1
            and 0 <= box_x <= 1
            and 0 <= box_y <= 1
            and box_x + box_width <= 1
            and box_y + box_height <= 1
        )
        confidence_is_safe = True
        if 'confidence' in detection:
            try:
                confidence_is_safe = math.isfinite(float(detection.get('confidence') or 0))
            except (TypeError, ValueError):
                confidence_is_safe = False
        if is_fully_normalized and confidence_is_safe:
            normalized.append(detection)
            continue
        if max(abs(box_x), abs(box_y), box_width, box_height) > 1:
            box_x /= width
            box_y /= height
            box_width /= width
            box_height /= height
        x1 = max(0.0, min(1.0, box_x))
        y1 = max(0.0, min(1.0, box_y))
        x2 = max(x1, min(1.0, box_x + box_width))
        y2 = max(y1, min(1.0, box_y + box_height))
        if x2 <= x1 or y2 <= y1:
            continue
        normalized_detection = {
            **detection,
            'box': {
                'x': round(x1, 4),
                'y': round(y1, 4),
                'width': round(x2 - x1, 4),
                'height': round(y2 - y1, 4),
            },
        }
        if 'confidence' in normalized_detection:
            try:
                confidence = float(normalized_detection.get('confidence') or 0)
                normalized_detection['confidence'] = round(confidence, 3) if math.isfinite(confidence) else 0.0
            except (TypeError, ValueError):
                normalized_detection['confidence'] = 0.0
        normalized.append(normalized_detection)
    return normalized


def stamp_frame_aspect(detections: list[dict[str, Any]], frame: dict[str, Any]) -> None:
    """Record the frame's width / height on each detection as ``_frame_aspect``.

    Boxes are normalized to the frame, so their width / height ratio is only a
    real pixel aspect on a square frame. Object rules with a shape limit (see
    ``detection_within_box_limits``) read this to compare true proportions. The
    leading underscore keeps it out of JSON payloads (``json_safe_detections``).
    """
    try:
        width = float(frame.get('width') or 0)
        height = float(frame.get('height') or 0)
    except (AttributeError, TypeError, ValueError):
        return
    if not (math.isfinite(width) and math.isfinite(height)) or width <= 0 or height <= 0:
        return
    aspect = round(width / height, 6)
    for detection in detections:
        if isinstance(detection, dict):
            detection['_frame_aspect'] = aspect
