"""Changed-pixel geometry for motion zones.

Turns the boolean motion diff mask into the changed share of each zone, inside
the shape it is drawn as, and a tight box around the largest moving blob, so
overlays and thresholds point at where movement happened.
"""

from __future__ import annotations

import logging
from functools import lru_cache
from typing import Any

import numpy as np

import app.state as _state

logger = logging.getLogger('daygle.ai.detection')


# Tracks zones that have already logged an unexpected pixel-motion error so we
# don't flood logs on every frame. Cleared on success to allow self-healing.
_zone_pixel_motion_errors: set[str] = set()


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


@lru_cache(maxsize=128)
def _drawn_shape(shape: tuple[int, int], points: tuple[tuple[float, float], ...]) -> Any:
    """Boolean mask of a zone drawn as ``points``, or ``None`` when they are a
    plain rectangle (its pixel slice already is the zone) or enclose nothing."""
    import cv2

    outline = np.array(points, dtype=np.float64)
    if not np.isfinite(outline).all():
        return None
    xs, ys = outline[:, 0], outline[:, 1]
    area = abs(np.dot(xs, np.roll(ys, -1)) - np.dot(ys, np.roll(xs, -1))) / 2
    around = np.ptp(xs) * np.ptp(ys)
    if area >= around * 0.999:
        return None
    if np.linalg.matrix_rank(outline - outline[0], tol=1e-6) < 2:
        return None  # every corner on one line: there is no shape
    height, width = shape
    # A pixel belongs to the shape when its centre does.
    corners = np.rint(outline * (width, height) - 0.5).astype(np.int32)
    inside = np.zeros(shape, dtype=np.uint8)
    cv2.fillPoly(inside, [corners], 1)
    if not inside.any():
        return None
    inside = inside.astype(bool)
    inside.setflags(write=False)
    return inside


def zone_motion_region(diff_mask: Any, zone: dict[str, Any]) -> tuple[Any, int, tuple[int, int]] | None:
    """The changed pixels inside a zone as it is drawn.

    Returns ``(changed, size, (left, top))``: a boolean crop of the zone's
    surrounding rectangle holding only changes inside the shape, how many
    pixels the zone covers, and where the crop starts in ``diff_mask``.
    """
    bounds = _zone_pixel_bounds(diff_mask, zone)
    if bounds is None:
        return None
    left, top, right, bottom = bounds
    changed = np.asarray(diff_mask[top:bottom, left:right], dtype=bool)
    try:
        points = tuple((float(point['x']), float(point['y'])) for point in zone.get('points') or ())
        shape = _drawn_shape(tuple(diff_mask.shape), points) if len(points) >= 3 else None
    except (TypeError, ValueError, KeyError, OverflowError):
        shape = None  # an unusable outline: the rectangle is the zone
    if shape is not None:
        inside = shape[top:bottom, left:right]
        size = int(inside.sum())
        if size:
            return changed & inside, size, (left, top)
    return changed, changed.size, (left, top)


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
        found = zone_motion_region(diff_mask, zone)
        if found is None:
            return None
        region, _size, (px1, py1) = found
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


# One subject often changes in separate patches (a car's bonnet and boot, a
# person's shirt and legs). Patches this close, as a share of the box so far,
# are boxed together when they are more than specks beside the main one.
_SUBJECT_JOIN_GAP = 0.2
_SUBJECT_MIN_PATCH = 0.08


def _subject_bounds(region: Any) -> tuple[int, int, int, int] | None:
    """``(x0, y0, x1, y1)`` (end exclusive) around the main moving subject in
    ``region``: its largest patch of changed pixels plus the patches near it."""
    import cv2

    dilated = cv2.dilate(region.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=2)
    count, labels, _stats, _centroids = cv2.connectedComponentsWithStats(dilated, connectivity=8)
    if count <= 1:
        return None
    labels = np.where(region, labels, 0)
    changed = np.bincount(labels.ravel(), minlength=count)
    changed[0] = 0
    main = int(changed.argmax())
    patches = []
    # Only patches of a real size are looked at, so noise adds no work.
    for label in np.flatnonzero(changed >= max(1.0, changed[main] * _SUBJECT_MIN_PATCH)):
        columns = np.flatnonzero((labels == label).any(axis=0))
        rows = np.flatnonzero((labels == label).any(axis=1))
        bounds = (int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1)
        if label == main:
            subject = bounds
        else:
            patches.append(bounds)
    joined = True
    while joined:
        joined = False
        reach = _SUBJECT_JOIN_GAP * max(subject[2] - subject[0], subject[3] - subject[1])
        for patch in patches:
            gap_x = max(subject[0], patch[0]) - min(subject[2], patch[2])
            gap_y = max(subject[1], patch[1]) - min(subject[3], patch[3])
            if max(gap_x, gap_y) <= reach:
                subject = (
                    min(subject[0], patch[0]), min(subject[1], patch[1]),
                    max(subject[2], patch[2]), max(subject[3], patch[3]),
                )
                patches.remove(patch)
                joined = True
                break
    return subject


def zone_motion_subject_box(mask: Any, zone: dict[str, Any], *, min_pixels: float = 0.0) -> dict[str, float] | None:
    """Normalised box around the main moving subject in a zone, for display.

    ``None`` when fewer than ``min_pixels`` changed inside the zone.
    """
    try:
        found = zone_motion_region(mask, zone)
        if found is None:
            return None
        region, _size, (left, top) = found
        if not region.any() or int(region.sum()) < min_pixels:
            return None
        subject = _subject_bounds(region)
        if subject is None:
            return None
        height, width = mask.shape
        return {
            'x': round((left + subject[0]) / width, 4),
            'y': round((top + subject[1]) / height, 4),
            'width': round((subject[2] - subject[0]) / width, 4),
            'height': round((subject[3] - subject[1]) / height, 4),
        }
    except Exception as exc:  # noqa: BLE001 - a display box must not fail the detection cycle
        logger.debug('Could not box the moving subject for zone %r: %s', zone.get('id') or zone.get('name'), exc)
        return None


def _zone_pixel_motion_fraction(
    diff_mask: Any,
    zone: dict[str, Any],
    expected_shape: tuple[int, int] | None = None,
) -> float:
    """Return the fraction of a zone's pixels, inside the shape it is drawn as, that changed.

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
        found = zone_motion_region(diff_mask, zone)
        if found is None:
            return 0.0
        changed, size, _corner = found
        if size == 0:
            return 0.0
        result = float(np.count_nonzero(changed) / size)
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
