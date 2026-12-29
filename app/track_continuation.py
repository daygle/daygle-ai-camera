"""Keep drawing an object whose track qualified a moment ago: weak sightings, and still ones."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.detection_status import GENERIC_TRIGGER_LABELS
from app.object_tracking import apply_ai_labels, match_weak_track_boxes, remember_track_qualifications
from app.zone_detection import zone_object_rule_matches
from app.zone_schema import canonical_label

CONTINUATION_SECONDS = 3.0
WEAK_TRACK_MIN_CONFIDENCE = 0.15
RuleKey = tuple[str, str, str, float, float]


@dataclass(frozen=True)
class _Qualification:
    timestamp: float
    label: str
    confidence: float
    rules: frozenset[RuleKey]


def _matches(settings: dict[str, Any], detection: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    return (zone_object_rule_matches(settings, detection, action='alert')
            + zone_object_rule_matches(settings, detection, action='record'))


def _rule_key(zone: dict[str, Any], rule: dict[str, Any]) -> RuleKey:
    return (
        str(zone.get('id') or zone.get('name') or ''), str(rule.get('id') or ''),
        canonical_label(rule.get('label')), float(rule.get('min_confidence', 0.5)),
        float(rule.get('max_confidence', 1.0)),
    )


def weak_track_candidates(
    camera_id: str, detections: list[dict[str, Any]], *, sample_ts: float,
) -> list[dict[str, Any]]:
    """Find display candidates among detections rejected by the detector checks."""
    candidates = [
        {**detection, '_weak_detection_index': index}
        for index, detection in enumerate(detections)
        if isinstance(detection.get('box'), dict)
        and float(detection.get('confidence') or 0) >= WEAK_TRACK_MIN_CONFIDENCE
    ]
    matches = match_weak_track_boxes(
        camera_id, candidates, now=sample_ts, max_age=CONTINUATION_SECONDS,
    )
    return apply_ai_labels(camera_id, matches)


def continued_object_detections(
    camera_id: str,
    settings: dict[str, Any],
    candidates: list[dict[str, Any]],
    qualified: list[dict[str, Any]],
    *,
    sample_ts: float,
) -> list[dict[str, Any]]:
    """A short confidence grace period for the display of an existing track.

    Start and refresh the period only when temporal confirmation and a regular
    zone rule both passed. Weak boxes still pass camera scope and movement
    mode, and can reuse recent confirmation for display. Recheck the
    originally qualified rule at the current position with the last qualified
    score to isolate the minimum confidence from the other rule conditions.
    """
    qualified_ids = {detection.get('track_id') for detection in qualified}
    remembered = {}
    continued = []
    for detection in candidates:
        track_id = detection.get('track_id')
        label = canonical_label(detection.get('label'))
        if (not isinstance(track_id, int) or track_id <= 0 or not detection.get('box')
                or not label or label in GENERIC_TRIGGER_LABELS or label == 'face'
                or detection.get('ai_required') or detection.get('ai_rejected')):
            continue
        confidence = float(detection.get('confidence') or 0)
        if track_id in qualified_ids:
            rules = frozenset(_rule_key(zone, rule) for zone, rule in _matches(settings, detection))
            if rules:
                remembered[track_id] = _Qualification(sample_ts, label, confidence, rules)
            continue
        previous = detection.get('_track_qualification')
        if (not isinstance(previous, _Qualification) or previous.label != label
                or not 0 <= sample_ts - previous.timestamp <= CONTINUATION_SECONDS):
            continue
        for zone, rule in _matches(settings, {**detection, 'confidence': previous.confidence}):
            key = _rule_key(zone, rule)
            minimum = key[3]
            # Allow modest dips below the zone minimum, without admitting
            # arbitrarily weak matches for high-confidence rules.
            floor = (WEAK_TRACK_MIN_CONFIDENCE if '_weak_detection_index' in detection
                     else max(minimum * 0.60, minimum - 0.20))
            if key in previous.rules and floor <= confidence < minimum:
                continued.append({**detection, 'display_only': True, 'track_continued': True})
                break
    remember_track_qualifications(camera_id, remembered)
    return continued


def just_stopped_detections(
    settings: dict[str, Any], detections: list[dict[str, Any]], *, sample_ts: float,
) -> list[dict[str, Any]]:
    """The still objects that qualified within the last ``CONTINUATION_SECONDS``.

    A slow, distant walker is judged still for a check or two on its way. The
    live view leaves out what Moving Only drops, so its box would blink off.
    """
    return [
        detection for detection in detections
        if isinstance(previous := detection.get('_track_qualification'), _Qualification)
        and previous.label == canonical_label(detection.get('label'))
        and 0 <= sample_ts - previous.timestamp <= CONTINUATION_SECONDS
        and _matches(settings, detection)
    ]


def playback_track(track: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    """A recording's track with the boxes the live view draws.

    The saved track also holds the still objects Moving Only dropped. Like on
    the live view, one stays only for ``CONTINUATION_SECONDS`` after its track
    last counted; the detection log still lists it as dropped. A "still for N
    minutes" alert is saved beside the dropped box and does not count here.
    """
    if not track:
        return track

    def track_key(detection: dict[str, Any]) -> tuple[Any, str]:
        return detection.get('track_id'), canonical_label(detection.get('label'))

    counted: dict[tuple[Any, str], float] = {}
    shown = []
    for sample in track:
        if not isinstance(sample, dict) or not isinstance(sample.get('detections'), list):
            shown.append(sample)
            continue
        at = float(sample.get('t') or 0)
        dropped = {
            track_key(detection) for detection in sample['detections']
            if isinstance(detection, dict) and detection.get('display_only') and not detection.get('track_continued')
        }
        kept = []
        for detection in sample['detections']:
            if isinstance(detection, dict):
                key = track_key(detection)
                if not detection.get('display_only'):
                    if key[0] is not None and key not in dropped:
                        counted[key] = at
                elif not detection.get('track_continued') and (
                    key not in counted or at - counted[key] > CONTINUATION_SECONDS
                ):
                    continue
            kept.append(detection)
        shown.append({**sample, 'detections': kept})
    return shown
