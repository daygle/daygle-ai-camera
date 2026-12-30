"""Second look at borderline detections.

A subject that is small, dark, partly hidden or at an odd angle often scores
just under the alert threshold on the full-frame pass: the model saw *something*
but the 640px downscale left it too few pixels to be sure. Lowering the
threshold to catch it lets every other weak guess through as well.

This module gives only those near-misses a closer look instead. The full-frame
pass runs at a lower floor (``second_look_floor``), and each detection that
lands between that floor and the real threshold is re-checked:

1. crop the full-resolution frame around the box (with context), so the small
   subject fills far more of the model input,
2. run the detector on the crop, and again on a mirrored copy of the crop,
3. require a matching detection in both views and an average confidence
   that clears the real threshold.

Everything still under the threshold after that is dropped, so downstream code
sees exactly what it saw before, plus the confirmed near-misses. The cost is
two extra inferences per candidate, capped at ``MAX_CANDIDATES`` per cycle and
spent on the strongest candidates first. A candidate that just failed the
re-check goes behind the others while it stays in the same place, so two parked
cars cannot use up every cycle and keep a fainter cat from being looked at. Off
by default (``object_detection_second_look``).
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any
from collections.abc import Callable

from app.box_geometry import box_iou

logger = logging.getLogger('daygle.ai.detection')

# The full-frame pass runs at ``threshold * FLOOR_RATIO`` (never below
# ``MIN_FLOOR``) so near-misses are visible to the re-check. 0.6 turns a 0.5
# threshold into a 0.3 floor.
FLOOR_RATIO = 0.6
MIN_FLOOR = 0.05

# Extra inferences are two per candidate, so this bounds the added cost at
# four model runs per cycle.
MAX_CANDIDATES = 2

# The crop is the box grown to this multiple of its size (for context), and
# never smaller than ``MIN_CROP_FRACTION`` of the frame on each axis so a tiny
# box still gets enough surroundings to be recognisable.
CROP_SCALE = 2.5
MIN_CROP_FRACTION = 0.15

# A re-check detection counts as the same object when its box overlaps the
# candidate by at least this IoU.
MATCH_IOU = 0.3

# Two boxes of one label this alike, at different times, are an object that has
# not moved.
SAME_PLACE_IOU = 0.6

# How long a failed re-check puts a candidate behind the others.
FAILED_MEMORY_SECONDS = 10.0

_failed_lock = threading.Lock()
# camera id -> [(label, box, when it failed)]
_failed: dict[str, list[tuple[str, dict[str, float], float]]] = {}


def second_look_enabled(live_settings: dict[str, Any]) -> bool:
    """Resolve the ``object_detection_second_look`` toggle (default off)."""
    from app.utils import normalize_bool_setting
    return normalize_bool_setting(live_settings.get('object_detection_second_look'), False)


def second_look_floor(threshold: float) -> float:
    """Confidence the full-frame pass runs at so near-misses are kept."""
    threshold = float(threshold)
    return min(threshold, max(MIN_FLOOR, threshold * FLOOR_RATIO))


def _box(value: Any) -> dict[str, float] | None:
    """A finite, positive-area normalized box clipped to [0, 1], or None."""
    if not isinstance(value, dict):
        return None
    try:
        x = float(value.get('x') or 0)
        y = float(value.get('y') or 0)
        width = float(value.get('width') or 0)
        height = float(value.get('height') or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(v) for v in (x, y, width, height)) or width <= 0 or height <= 0:
        return None
    x1, y1 = max(0.0, min(1.0, x)), max(0.0, min(1.0, y))
    x2, y2 = max(x1, min(1.0, x + width)), max(y1, min(1.0, y + height))
    if x2 <= x1 or y2 <= y1:
        return None
    return {'x': x1, 'y': y1, 'width': x2 - x1, 'height': y2 - y1}


def _crop_region(box: dict[str, float]) -> tuple[float, float, float, float]:
    """Normalized ``(x, y, w, h)`` crop centred on ``box`` with context."""
    width = min(1.0, max(box['width'] * CROP_SCALE, MIN_CROP_FRACTION))
    height = min(1.0, max(box['height'] * CROP_SCALE, MIN_CROP_FRACTION))
    cx = box['x'] + box['width'] / 2.0
    cy = box['y'] + box['height'] / 2.0
    x = max(0.0, min(1.0 - width, cx - width / 2.0))
    y = max(0.0, min(1.0 - height, cy - height / 2.0))
    return x, y, width, height


def _best_match(
    detections: list[dict[str, Any]],
    label: str,
    candidate_box: dict[str, float],
    region: tuple[float, float, float, float],
    *,
    mirrored: bool,
) -> tuple[float, dict[str, float] | None]:
    """Highest confidence (and its frame-space box) among same-label crop
    detections that overlap the candidate; ``(0.0, None)`` when none do."""
    rx, ry, rw, rh = region
    best_confidence, best_box = 0.0, None
    for det in detections or []:
        if not isinstance(det, dict) or str(det.get('label') or '').strip().lower() != label:
            continue
        local = _box(det.get('box'))
        if local is None:
            continue
        local_x = 1.0 - (local['x'] + local['width']) if mirrored else local['x']
        mapped = {
            'x': rx + local_x * rw,
            'y': ry + local['y'] * rh,
            'width': local['width'] * rw,
            'height': local['height'] * rh,
        }
        if box_iou(mapped, candidate_box) < MATCH_IOU:
            continue
        try:
            confidence = float(det.get('confidence') or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(confidence) and confidence > best_confidence:
            best_confidence, best_box = confidence, mapped
    return best_confidence, best_box


def _failed_at(failures: list[tuple[str, dict[str, float], float]], det: dict[str, Any]) -> float:
    """When an object in this place last failed the re-check; 0 when it has not."""
    box = _box(det.get('box'))
    label = str(det.get('label') or '').strip().lower()
    if box is None:
        return 0.0
    return max((
        when for failed_label, failed_box, when in failures
        if failed_label == label and box_iou(failed_box, box) >= SAME_PLACE_IOU
    ), default=0.0)


def _recent_failures(camera_id: Any) -> list[tuple[str, dict[str, float], float]]:
    if camera_id is None:
        return []
    with _failed_lock:
        recent = [item for item in _failed.get(str(camera_id), []) if time.monotonic() - item[2] < FAILED_MEMORY_SECONDS]
        _failed[str(camera_id)] = recent
        return list(recent)


def _remember_result(camera_id: Any, label: str, box: dict[str, float], *, failed: bool) -> None:
    if camera_id is None:
        return
    with _failed_lock:
        others = [
            item for item in _failed.get(str(camera_id), [])
            if item[0] != label or box_iou(item[1], box) < SAME_PLACE_IOU
        ]
        _failed[str(camera_id)] = [*others, (label, box, time.monotonic())] if failed else others


def forget_camera(camera_id: Any) -> None:
    """Drop the failed re-checks of a removed camera."""
    with _failed_lock:
        _failed.pop(str(camera_id), None)


def reset() -> None:
    """Forget every failed re-check (test helper)."""
    with _failed_lock:
        _failed.clear()


def confirm_borderline_detections(
    detector: Any,
    frame: Any,
    detections: list[dict[str, Any]],
    *,
    threshold: float,
    is_relevant: Callable[[list[dict[str, Any]]], list[dict[str, Any]]] | None = None,
    max_candidates: int = MAX_CANDIDATES,
    rejected: list[dict[str, Any]] | None = None,
    ai_confirmed: Callable[[dict[str, Any]], bool] | None = None,
    ai_submit: Callable[[dict[str, Any]], Any] | None = None,
    camera_id: Any = None,
) -> list[dict[str, Any]]:
    """Re-check detections scoring below ``threshold`` and keep the confirmed.

    ``detections`` is the full-frame pass run at ``second_look_floor``. Every
    detection at or above ``threshold`` passes straight through. Below it, the
    strongest ``max_candidates`` that ``is_relevant`` keeps (e.g. ones inside a
    watched zone, with a watched label) get the crop + mirror re-check; all
    other sub-threshold detections are dropped. Never raises: a failed re-check
    simply drops that candidate.

    ``rejected``, when given, receives every dropped sub-threshold detection
    with a ``reason`` (diagnostics for the recording's detection log).

    With the AI near-miss check (app.ai_near_miss): ``ai_confirmed`` lets a
    candidate the vision model recently confirmed at that place pass without
    the re-check (scored at ``threshold``, its detector score kept as
    ``detector_confidence``), and ``ai_submit`` receives each candidate the
    re-check still rejects, for the model to look at in the background. A
    candidate that passes this way does not count towards ``max_candidates``.

    With ``camera_id``, candidates that failed the re-check in the last
    ``FAILED_MEMORY_SECONDS`` and have not moved go last, longest ago first.
    """
    threshold = float(threshold)
    kept: list[dict[str, Any]] = []
    borderline: list[dict[str, Any]] = []
    for det in detections or []:
        if not isinstance(det, dict):
            continue
        try:
            confidence = float(det.get('confidence') or 0)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence):
            continue
        (kept if confidence >= threshold else borderline).append(det)
    def _reject(det: dict[str, Any], why: str) -> None:
        if rejected is not None:
            rejected.append({
                **det,
                'reason': f"Below threshold ({float(det.get('confidence') or 0):.2f} < {threshold:.2f}); {why}",
            })

    if not borderline or max_candidates <= 0:
        return kept
    if not (hasattr(frame, 'shape') and getattr(frame, 'ndim', 0) == 3) or not hasattr(detector, 'detect_frame'):
        for det in borderline:
            _reject(det, 'Second Look could not re-check')
        return kept
    if is_relevant is not None:
        try:
            relevant = is_relevant(borderline)
        except Exception:  # noqa: BLE001 - relevance filtering is best-effort
            logger.debug('Second-look relevance filter failed', exc_info=True)
            # Report them like any other drop: the function's contract is that
            # every discarded sub-threshold detection carries a reason, and a
            # failed filter is a reason an operator needs to see.
            for det in borderline:
                _reject(det, 'Second Look relevance filter failed')
            return kept
        # Not a watched label in a watched zone: never worth a re-check, and not
        # worth logging either (it is noise this camera does not care about).
        borderline = relevant
    if ai_confirmed is not None:
        unconfirmed = []
        for det in borderline:
            try:
                confirmed_by_ai = ai_confirmed(det)
            except Exception:  # noqa: BLE001 - an optional hint; fall back to the re-check
                confirmed_by_ai = False
            if confirmed_by_ai:
                kept.append({
                    **det,
                    'detector_confidence': float(det.get('confidence') or 0),
                    'confidence': round(max(float(det.get('confidence') or 0), threshold), 4),
                    'ai_near_miss': True,
                })
            else:
                unconfirmed.append(det)
        borderline = unconfirmed
    failures = _recent_failures(camera_id)
    borderline = sorted(borderline, key=lambda det: (_failed_at(failures, det), -float(det.get('confidence') or 0)))
    for det in borderline[max_candidates:]:
        _reject(det, f'Second Look re-checks only {max_candidates} at a time')

    import numpy as np

    frame_h, frame_w = frame.shape[:2]
    floor = second_look_floor(threshold)
    for det in borderline[:max_candidates]:
        candidate_box = _box(det.get('box'))
        label = str(det.get('label') or '').strip().lower()
        if candidate_box is None or not label:
            # A near-miss with no usable box or label cannot be re-checked, but
            # it is still dropped: report it so the detection log explains the
            # miss instead of leaving an unexplained gap.
            _reject(det, 'no usable box or label to re-check')
            continue
        region = _crop_region(candidate_box)
        rx, ry, rw, rh = region
        x1, y1 = int(rx * frame_w), int(ry * frame_h)
        x2, y2 = int((rx + rw) * frame_w), int((ry + rh) * frame_h)
        if x2 - x1 < 8 or y2 - y1 < 8:
            _reject(det, 'too small for Second Look')
            _remember_result(camera_id, label, candidate_box, failed=True)
            continue
        crop = frame[y1:y2, x1:x2]
        # The crop's own pixel bounds, so mapped boxes line up exactly.
        region = (x1 / frame_w, y1 / frame_h, (x2 - x1) / frame_w, (y2 - y1) / frame_h)
        try:
            crop_confidence, crop_box = _best_match(
                detector.detect_frame(crop, confidence=floor), label, candidate_box, region, mirrored=False,
            )
            mirror_confidence, mirror_box = 0.0, None
            if crop_box is not None:
                mirrored = np.ascontiguousarray(crop[:, ::-1])
                mirror_confidence, mirror_box = _best_match(
                    detector.detect_frame(mirrored, confidence=floor), label, candidate_box, region, mirrored=True,
                )
        except Exception:  # noqa: BLE001 - a failed re-check drops the candidate
            logger.debug('Second-look re-check failed for %s', label, exc_info=True)
            _reject(det, 'Second Look re-check failed')
            continue
        combined = (crop_confidence + mirror_confidence) / 2.0
        confirmed = crop_box is not None and mirror_box is not None and combined >= threshold
        logger.debug(
            'Second look: %s full=%.3f crop=%.3f mirror=%.3f combined=%.3f threshold=%.3f -> %s',
            label, float(det.get('confidence') or 0), crop_confidence, mirror_confidence,
            combined, threshold, 'kept' if confirmed else 'dropped',
        )
        _remember_result(camera_id, label, candidate_box, failed=not confirmed)
        if not confirmed:
            if combined >= threshold:
                _reject(det, 'Second Look did not find the same object in both views')
            else:
                _reject(det, f'Second Look zoomed in and scored {combined:.2f}')
            if ai_submit is not None:
                try:
                    ai_submit(det)
                except Exception:  # noqa: BLE001 - an optional background check
                    logger.debug('AI near-miss submit failed', exc_info=True)
            continue
        kept.append({
            **det,
            'confidence': round(combined, 4),
            'box': {key: round(value, 4) for key, value in crop_box.items()},
            'second_look': True,
        })
    return kept
