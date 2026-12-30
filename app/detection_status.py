"""Live-detection status helpers.

This module turns one detection cycle into the payloads the API exposes:

- ``update_live_detection_status`` -- thread-safe per-camera status update,
- ``detection_label_strings`` / ``detection_label_confidences`` -- label
  summaries used for recording metadata,
- ``live_detection_status_payload`` -- the payload consumed by
  ``app/api/live_router.py`` and ``app/api/status_router.py``,
- ``_camera_has_live_alert_stream`` -- does the camera have a stream URL?

Status state (``live_detection_status`` and its lock) lives in
:mod:`app.state` and is reached through the ``_state`` module object, so this
module has no dependency on the FastAPI application.
"""

from __future__ import annotations

import logging
from datetime import datetime, UTC
from typing import Any

import app.state as _state
from app.config_facades import get_camera_config

logger = logging.getLogger('daygle.ai.detection')

# Canonical set of detection labels that are NOT specific-object triggers.
# Used by detection_label_strings / detection_label_confidences to skip
# generic markers (motion, alert, human, object, none, off, continuous,
# empty) when computing per-recording label metadata, and called inside
# extend_active_rtsp_recording to decide whether a candidate trigger
# label should overwrite an existing generic trigger_label on a recording.
# Defined as a ``frozenset`` so callers cannot accidentally mutate the
# canonical list (add / remove / clear are not available on frozenset).
# Folded here as part of the F9 / P4 constants-extraction pass that
# consolidates the previously-duplicated ``generic`` set inside each of
# the two helpers below, plus the ``generic_labels`` literal that lived
# inline in ``app/recording_extension.extend_active_rtsp_recording``.
GENERIC_TRIGGER_LABELS: frozenset[str] = frozenset({
    '', 'motion', 'alert', 'human', 'object', 'none', 'off', 'continuous',
})


def json_safe_detections(detections: Any) -> list[Any]:
    """Return shallow copies of detection rows with internal fields stripped.

    The live pipeline stamps internal, tuple-keyed memo caches
    (``_zone_match_memo`` / ``_rule_match_memo``) onto the very detection dicts
    that flow to status payloads, JSON sidecars, and HTTP serialisers.
    ``json.dumps`` rejects a tuple dict-key outright, and FastAPI's
    ``jsonable_encoder`` encodes one to a list then uses it as a key --
    ``TypeError: unhashable type: 'list'``. Dropping every ``_``-prefixed key
    (the codebase's internal-field convention; no consumer reads any of them)
    keeps a row JSON-safe without depending on any single memo name, and the
    shallow copy avoids mutating the live dict mid-cycle.
    """
    sanitized: list[Any] = []
    for detection in detections or []:
        if isinstance(detection, dict):
            sanitized.append({k: v for k, v in detection.items() if not k.startswith('_')})
        else:
            sanitized.append(detection)
    return sanitized


def update_live_detection_status(camera_id: str, **updates: Any) -> None:
    # Keep a best-confidence map alongside the raw detections. The live page
    # normally receives confidence through ``detections``, but some status
    # transitions carry only ``detected_labels``; preserving this map lets the
    # Vision lane render percentages using the same confidence source as the
    # Hearing lane instead of silently dropping the score.
    if 'detections' in updates:
        best_confidences: dict[str, float] = {}
        for detection in updates.get('detections') or []:
            if not isinstance(detection, dict):
                continue
            label = str(detection.get('label') or '').strip().lower()
            if not label:
                continue
            try:
                confidence = float(detection.get('confidence'))
            except (TypeError, ValueError):
                continue
            if label not in best_confidences or confidence > best_confidences[label]:
                best_confidences[label] = confidence
        # Store sanitised copies: this status dict is served verbatim by
        # ``/api/live/detection-status`` and must stay JSON-safe even though the
        # caller's dicts carry tuple-keyed memo caches (see json_safe_detections).
        # History/event serialisation whitelists fields and so is immune.
        updates['detections'] = json_safe_detections(updates.get('detections'))
        updates['detection_confidences'] = best_confidences
    with _state.live_detection_status_lock:
        _state.live_detection_status[camera_id] = {
            **_state.live_detection_status.get(camera_id, {}),
            **updates,
            'camera_id': camera_id,
            'updated_at': datetime.now(UTC).isoformat(),
        }


def motion_sample_status(camera_id: str, **motion: Any) -> dict[str, Any]:
    """Status updates for a frame that is measured but not yet checked for objects.

    The last finished check's detections, state, reason and ``frame_timestamp``
    stay: emptying them for the length of every check hid the live view's boxes
    most of the time on a camera with a slow model.
    """
    with _state.live_detection_status_lock:
        finished = _state.live_detection_status.get(camera_id, {}).get('state') in ('checked', 'alerted')
    if finished:
        return motion
    return {'state': 'checked', 'reason': 'Motion sample measured.', 'detections': [], 'frame_timestamp': None, **motion}


def detection_label_strings(detections: list[dict[str, Any]]) -> list[str]:
    """Return the sorted, de-duplicated, non-generic labels from a detections list.

    Used to seed the recording_labels join table so a recording's "labels" field
    reflects every object that appeared inside it, not just the trigger_label.
    """
    if not detections:
        return []
    seen: set[str] = set()
    out: list[str] = []
    for detection in detections:
        label = str(detection.get('label') or '').strip().lower()
        if not label or label in GENERIC_TRIGGER_LABELS or label in seen:
            continue
        seen.add(label)
        out.append(label)
    out.sort()
    return out


def detection_label_confidences(detections: list[dict[str, Any]]) -> dict[str, float]:
    """Return the best confidence per non-generic label from a detections list.

    Used to persist a confidence alongside each recording label so the recordings
    list and timeline can show a percentage for secondary objects, not just the
    trigger object.
    """
    if not detections:
        return {}
    best: dict[str, float] = {}
    for detection in detections:
        label = str(detection.get('label') or '').strip().lower()
        if not label or label in GENERIC_TRIGGER_LABELS:
            continue
        try:
            confidence = float(detection.get('confidence'))
        except (TypeError, ValueError):
            continue
        if label not in best or confidence > best[label]:
            best[label] = confidence
    return best


def live_detection_status_payload(camera_id: str | None = None) -> dict[str, Any]:
    from app.ai_settings import ai_status_payload
    selected_config = get_camera_config(camera_id)
    camera_key = str(selected_config.get('id') or camera_id or 'camera')
    ai_state = ai_status_payload()
    with _state.live_detection_status_lock:
        status = _state.live_detection_status.get(
            camera_key,
            {'state': 'waiting', 'reason': 'No live detection has run yet.'},
        )
    return {
        'watched_labels': _watched_status_labels(selected_config, status),
        'camera_id': camera_key,
        'camera_name': selected_config.get('name'),
        'ai_backend': ai_state['active_backend'],
        'ai_configured_backend': ai_state['configured_backend'],
        'ai_available': ai_state['inference_available'],
        'ai_mode': ai_state['mode'],
        'ai_error': ai_state['error'],
        # Secondary face pass state so the live card's Faces lane can show an
        # honest Off / Monitoring / Detected state instead of guessing from the
        # absence of face detections (which is also the "no faces" case).
        'face_enabled': ai_state.get('face_enabled', False),
        'face_model_loaded': ai_state.get('face_model_loaded', False),
        **status,
    }


def viewer_detection_status(payload: dict[str, Any]) -> dict[str, Any]:
    """The live status without error text a viewer account should not read.

    Detector errors name folders on the server; the admin sees them in full.
    """
    result = dict(payload)
    checked = result.pop('ai', None) or {}
    errors = {payload.get('ai_error'), checked.get('error'), checked.get('last_detector_error')} - {None, ''}
    if result.get('ai_error'):
        result['ai_error'] = 'Detector unavailable.'
    if result.get('state') == 'error' or result.get('reason') in errors:
        result['reason'] = 'Detection failed.'
    return result


def _watched_status_labels(settings: dict[str, Any], status: dict[str, Any]) -> list[str]:
    """The labels in ``status`` this camera watches, for the live page.

    The live overlay and its Vision chips hide objects no rule on the camera
    cares about (the detector also reports every bench and potted plant). The
    browser used to rebuild that allow-list itself from the raw rule labels,
    which missed group rules (a ``pet`` rule never showed the cat it alerted
    on) and alert-only rules (Record off, delivery on a schedule). The server
    already answers this question for the detection log with the same matcher
    the alert engine uses, so the answer is sent with the status instead.
    """
    from app.zone_detection import camera_watches_label

    labels: set[str] = set()
    for detection in status.get('detections') or []:
        if isinstance(detection, dict):
            labels.add(str(detection.get('label') or '').strip().lower())
    labels.update(str(label or '').strip().lower() for label in status.get('detected_labels') or [])
    labels.discard('')
    try:
        return sorted(label for label in labels if camera_watches_label(settings, label))
    except Exception:  # noqa: BLE001 - a status read must never fail on a malformed camera config
        logger.debug('Could not resolve watched labels for the live status', exc_info=True)
        return sorted(labels)


def _camera_has_live_alert_stream(settings: dict[str, Any]) -> bool:
    from app.utils import build_stream_url
    return bool(build_stream_url(settings))
