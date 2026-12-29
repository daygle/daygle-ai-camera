"""Detection-log reason strings and the faint-detection log cap.

Extracted from ``app/live_monitor.py``. These helpers answer two questions the
live status and the recording detection log need: why a frame produced no
zone-rule match, and which faint detections are worth logging. They are called
from ``process_live_stream_alerts`` and re-imported into ``app.live_monitor``,
so ``live_monitor.<name>`` stays a valid name and patch point.
"""
from __future__ import annotations

import math
from typing import Any

from app.zone_detection import detection_matches_zone, filter_detections_for_camera
from app.zone_schema import label_matches


# Faint detections for the recording detection log: the detector is asked down
# to this confidence, and whatever lands under the real floor is logged as
# dropped ("Below the detection minimum") instead of silently never existing.
# Only watched labels in watched zones are logged, at most FAINT_LOG_MAX per
# cycle, strongest first, so a bush that looks 20% like a person does not
# flood the log.
FAINT_LOG_FLOOR = 0.20
FAINT_LOG_MAX = 5


def _no_object_match_reason(
    detections: list[dict[str, Any]],
    raw_labels: list[str],
    monitored_zones: list[dict[str, Any]],
) -> str:
    """Explain why detections produced no zone-rule match, for the live status.

    Distinguishes the two very different cases the old catch-all "outside
    monitored zones" message conflated:
    - a detection is geometrically *inside* a monitored zone but no enabled
      object rule matched it (e.g. a full-frame zone with no enabled ``car``
      rule) -> name the object and point at the zone's Object Rules;
    - the detection is genuinely outside every zone area;
    - nothing was detected at all.
    """
    inside_zone = bool(monitored_zones) and any(
        detection_matches_zone(d, z) for d in detections for z in monitored_zones
    )
    if inside_zone:
        labels = ', '.join(sorted({str(d.get('label')) for d in detections if d.get('label')})) or 'object'
        return f'in a zone, but no enabled rule matched {labels} (check the zone Object Rules)'
    if raw_labels:
        return 'outside your zone areas'
    return 'No detections matched this camera and its zone areas.'


def _below_threshold_object_reason(
    detections: list[dict[str, Any]],
    monitored_zones: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a sound-style diagnostic for an object below its zone threshold."""
    candidates: list[dict[str, Any]] = []
    for detection in detections:
        label = str(detection.get('label') or '').strip().lower()
        if not label:
            continue
        try:
            confidence = float(detection.get('confidence'))
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence):
            continue
        for zone in monitored_zones:
            if not detection_matches_zone(detection, zone):
                continue
            matching_rules = [
                rule for rule in zone.get('object_rules') or []
                if rule.get('enabled', True)
                and str(rule.get('label') or '').strip().lower() != 'motion'
                and label_matches(label, rule.get('label'))
            ]
            if not matching_rules:
                continue
            thresholds: list[float] = []
            for rule in matching_rules:
                # Not ``or 0.5``: 0 is a real minimum (accept any confidence).
                try:
                    threshold = float(rule.get('min_confidence', 0.5))
                except (TypeError, ValueError, OverflowError):
                    threshold = 0.5
                thresholds.append(threshold if math.isfinite(threshold) else 0.5)
            if thresholds and not any(confidence >= threshold for threshold in thresholds):
                candidates.append({
                    'code': 'below_threshold',
                    'label': label,
                    'confidence': round(max(0.0, confidence), 3),
                    'threshold': round(min(thresholds), 3),
                })
    if not candidates:
        return None
    return max(candidates, key=lambda item: item['confidence'])


def _faint_log_floor(detect_floor: float) -> float:
    """Confidence to ask the detector for: the log floor, unless the real one is lower."""
    return min(float(detect_floor), FAINT_LOG_FLOOR)


def _split_faint_detections(
    detections: list[dict[str, Any]], detect_floor: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(kept, faint)``: faint detections scored under ``detect_floor``.

    Stamp the full-frame pass on both lists for the recording detection log.
    """
    floor = float(detect_floor)
    kept: list[dict[str, Any]] = []
    faint: list[dict[str, Any]] = []
    for det in detections:
        try:
            confidence = float(det.get('confidence') or 0)
        except (AttributeError, TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(confidence):
            continue
        det = {**det, 'detector_pass': 'full_frame'}
        if confidence < floor:
            faint.append({
                **det,
                'reason': f'Below the detection minimum ({confidence:.2f} < {floor:.2f})',
            })
        else:
            kept.append(det)
    return kept, faint


def _faint_log_entries(early_dropped: list[dict[str, Any]], settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep only the faint detections worth logging (see FAINT_LOG_FLOOR);
    Second Look rejections pass through untouched."""
    faint = []
    others = []
    for det in early_dropped:
        if str(det.get('reason') or '').startswith('Below the detection minimum'):
            faint.append(det)
        else:
            others.append(det)
    if not faint:
        return early_dropped
    watched = filter_detections_for_camera(faint, settings)
    watched.sort(key=lambda det: float(det.get('confidence') or 0), reverse=True)
    return others + watched[:FAINT_LOG_MAX]
