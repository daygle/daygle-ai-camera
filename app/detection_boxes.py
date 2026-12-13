"""Detection box normalisation and motion / object overlap filtering.

Detector plugins and crop-based inference enter the pipeline through
``normalize_detection_boxes_for_frame``; ``stamp_frame_aspect`` records the
frame ratio for shape limits; ``filter_motion_detections_by_objects`` drops a
motion box that a concrete object box already explains.
"""

from __future__ import annotations

import math
from typing import Any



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
