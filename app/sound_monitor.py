"""Sound-monitor helpers.

Cluster membership:
- ``_sound_status_reason(diagnostics)`` - pick the most-relevant class from a
  diagnostic snapshot for status surface
- ``_on_sound_detected(camera_id, class_id, rule_name, confidence, meta)`` -
  per-camera SoundDetector callback: record event, fire recording, queue alerts
- ``_make_sound_detect_callback(camera_id)`` - factory that closes over camera_id
- ``apply_sound_settings()`` - start one SoundDetector per enabled camera
- ``stop_sound_monitor()`` - stop all running SoundDetectors

State lives in ``app.state``:
- ``_sound_detectors`` / ``_sound_detectors_lock``
- ``_sound_statuses`` / ``_sound_statuses_lock``

Shared dependencies:
- ``_state.camera_event_recording_config`` (registered at startup)
- ``app.utils.build_stream_url``
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, UTC
from typing import Any

import app.state as _state
from app.alert_dispatch import (
    _rule_notify_active_now,
    deliver_sound_alert_notifications as _deliver_sound_alert_notifications,
    submit_sound_alert_notification,
)
from app.sound_detector import SOUND_CLASSES, SoundDetector
from app.utils import normalize_bool_setting, normalize_email_recipients, normalize_push_recipients, build_stream_url

logger = logging.getLogger('daygle.ai.sound')


def _sound_status_reason(diagnostics: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the single most relevant class to explain the current listening state.

    Mirrors how the live object status surfaces an alert reason: prefer the
    loudest class at/above its threshold (would alert, possibly held back by
    cooldown), otherwise the loudest class heard below threshold. Returns None
    when nothing notable is being heard.
    """
    if not diagnostics:
        return None
    above = [d for d in diagnostics if d['confidence'] > 0 and d['confidence'] >= d['threshold']]
    if above:
        top = above[0]
        code = 'cooldown' if top['in_cooldown'] else 'detected'
    else:
        below = [d for d in diagnostics if 0 < d['confidence'] < d['threshold']]
        if not below:
            return None
        top = below[0]
        code = 'below_threshold'
    return {'code': code, 'class': top['class'], 'class_label': top['label'], 'confidence': top['confidence'], 'threshold': top['threshold'], 'cooldown_remaining': top['cooldown_remaining']}


def _on_sound_detected(camera_id: str, class_id: str, rule_name: str, confidence: float, meta: dict[str, Any]) -> None:
    """Callback invoked by a per-camera SoundDetector when a sound class is detected."""
    from app.recording_extension import attach_event_recording
    class_label = SOUND_CLASSES.get(class_id, {}).get('label', class_id)
    now_iso = datetime.now(UTC).isoformat()
    with _state._sound_statuses_lock:
        status = _state._sound_statuses.setdefault(camera_id, {})
        status['state'] = 'detected'
        status['last_detected_at'] = now_iso
        status['last_class'] = class_id
        status['last_class_label'] = class_label
        status['last_confidence'] = round(confidence, 3)
        status['backend'] = meta.get('backend', 'unknown')
    logger.info('Sound detected on %s: %s (confidence=%.2f, backend=%s)', camera_id, class_label, confidence, meta.get('backend'))
    cam_settings = next((c for c in _state.cameras_config if str(c.get('id') or '') == camera_id), None)
    sound_rules = cam_settings.get('detection', {}).get('sound', {}).get('rules', []) if cam_settings else []
    fired_rule = next((r for r in sound_rules if r.get('class') == class_id), {})
    email_enabled = normalize_bool_setting(fired_rule.get('email_enabled'), False)
    email_recipients = normalize_email_recipients(fired_rule.get('email_recipients', []))
    push_recipients = normalize_push_recipients(fired_rule.get('push_recipients', []))
    push_enabled = normalize_bool_setting(fired_rule.get('push_enabled'), False)
    notify_enabled = email_enabled or push_enabled
    message = f'{class_label} detected ({confidence:.0%} confidence)'
    alert_active = notify_enabled and _rule_notify_active_now(fired_rule)
    alerts = [{
        'created_at': now_iso, 'rule_name': rule_name, 'label': class_id,
        'confidence': confidence, 'message': message,
    }] if alert_active else []
    event_id = _state.database.add_event_with_alerts(
        created_at=now_iso, source='sound', snapshot_path=None,
        detections=[], alerts=alerts, alert_triggered=alert_active,
        metadata={
            'source': 'sound-detection', 'sound_source': 'rtsp',
            'camera_id': camera_id,
            'camera_name': str((cam_settings or {}).get('name') or '').strip() or None,
            'label': class_id, 'class_label': class_label,
            'confidence': round(confidence, 3),
        },
    )
    sound_detection = {'label': class_id, 'confidence': confidence, 'alert_triggered': True}
    should_record = normalize_bool_setting(fired_rule.get('record_on_detect'), True)
    if should_record and cam_settings:
        try:
            stream_url = build_stream_url(cam_settings)
            if stream_url:
                cam_rec_config = _state.camera_event_recording_config(cam_settings)
                _state.recording_service.prime_rtsp_prebuffer(stream_url=stream_url, camera_id=camera_id, recording_config=cam_rec_config)
                rid = attach_event_recording(event_id, now_iso, 'rtsp', [sound_detection], camera_id=camera_id, recording_config=cam_rec_config)
                if rid is not None:
                    logger.debug('Sound event %s linked to recording %s (camera %s)', event_id, rid, camera_id)
        except Exception:  # noqa: BLE001 - see below
            # The event is stored: raising would lose its notification and make
            # the detector store it a second time.
            logger.exception('Could not start the recording for sound event %s (camera %s)', event_id, camera_id)
    alert_payload = {'rule_name': rule_name, 'label': class_id, 'confidence': confidence, 'message': message}
    notify_rule = {'name': rule_name, 'email_enabled': email_enabled, 'push_enabled': push_enabled, 'email_recipients': email_recipients, 'push_recipients': push_recipients, 'notify_start': str(fired_rule.get('notify_start') or '').strip() or None, 'notify_end': str(fired_rule.get('notify_end') or '').strip() or None}
    # Outside the rule's notify window no alert row was written and delivery
    # would drop the alert anyway, so the event is not flagged as an alert and
    # nothing is queued (matching the object-detection path).
    if alert_active:
        submit_sound_alert_notification(_deliver_sound_alert_notifications, [alert_payload], event_id, notify_rule)


def _sound_rules_fingerprint(enabled_rules: list[dict[str, Any]], detection_interval_seconds: float = 0.5) -> str:
    """Canonical fingerprint of a camera's sound-detection configuration.

    ``apply_sound_settings`` compares this against a running detector's stored
    fingerprint to decide whether that detector is still valid (see the
    idempotency note in its docstring). Rules are plain JSON-able dicts after
    ``_normalize_camera_sound_settings``, so a canonical JSON dump is a stable
    identity for the rule set; sorting by class makes it insensitive to
    client-side rule ordering, which UI saves can permute without changing
    behavior. The classification interval is part of the identity because it
    only takes effect on a detector that is (re)started - a camera whose
    interval changed must not be left running on the old cadence.
    Stored on each detector as ``sound_rules_fingerprint``.
    """
    normalized = sorted(
        (dict(rule) for rule in enabled_rules),
        key=lambda item: str(item.get('class') or ''),
    )
    return json.dumps(
        {'interval_seconds': float(detection_interval_seconds), 'rules': normalized},
        sort_keys=True, default=str,
    )


def _make_sound_detect_callback(camera_id: str):
    def _callback(class_id: str, rule_name: str, confidence: float, meta: dict[str, Any]) -> None:
        _on_sound_detected(camera_id, class_id, rule_name, confidence, meta)
    return _callback


def apply_sound_settings(*, prime: bool = False) -> None:
    """Start one SoundDetector per RTSP camera that has sound detection enabled.

    Idempotent for unchanged cameras: every camera / zones / sounds settings
    save funnels ``apply_cameras_settings`` into here, and the old
    stop-everything-then-restart-everything behavior turned each save into a
    full sound-monitor outage -- dropped rolling audio buffers, reset
    last-detected status, and one "Sound monitor started" log line per
    camera (the repeated log spam operators reported). A running detector
    whose enabled-rule fingerprint is unchanged (``_sound_rules_fingerprint``)
    is now left running; only new, changed, or dead detectors are restarted.

    Bug 7 follow-up: ``prime=False`` (default) is a no-op for the per-camera
    ``prime_rtsp_prebuffer`` side effect -- it still stops existing detectors
    and updates the status surface for cameras that have sound disabled, but
    it does NOT spawn fresh prebuffer workers. Reasons:

    - During a fresh database restore (Bug 7), the storage / recording
      swap has just replaced ``_state.recording_service`` with a NEW
      ``RecordingService`` and is in its prime window. Re-priming here
      would either land on the OLD service (if apply_cameras_settings
      ran first) or race a concurrent monitor poll on the NEW service,
      neither of which is the intended outcome.
    - On any settings-update path (settings_router / admin_router /
      on-startup refresh), live_alert_monitor_loop's per-poll loop
      already primes each camera within seconds of the function call.
      Re-priming here is redundant and pays an ffmpeg-connect + SIGTERM
      + reconnect cost on every enabled camera.
    - _on_sound_detected's per-detection callback also primes the camera
      when a sound is actually detected -- so the prime is still
      guaranteed before SoundDetector's first audio_segments_after call
      can be answered.

    Pass ``prime=True`` only when the caller KNOWS no other prime path
    will fire for these cameras before the SoundDetector is ready to
    consume audio (e.g. a one-shot startup hook before live_alert_monitor
    has its first poll complete). Outside that narrow exception, the
    default is correct: a no-op-for-prime apply that still keeps the
    SoundDetector set + status surface aligned with the current config.
    """
    with _state._sound_detectors_lock:
        existing: dict[str, SoundDetector] = dict(_state._sound_detectors)

    # Pass 1 -- classify each configured camera as keep / restart / disable.
    # Cameras removed from the config have no entry here and are torn down by
    # the stop pass below (apply_cameras_settings prunes their status row via
    # _cleanup_camera_runtime_state).
    keep_ids: set[str] = set()
    to_start: list[tuple[str, dict[str, Any], str, list[dict[str, Any]], str]] = []
    for cam in list(_state.cameras_config):
        cam_id = str(cam.get('id') or '')
        stream_url = build_stream_url(cam)
        if not cam_id:
            continue
        if not stream_url:
            # Its detector is stopped below, so its status must not stay
            # 'listening'.
            with _state._sound_statuses_lock:
                _state._sound_statuses.pop(cam_id, None)
            continue
        sound_cfg = cam.get('detection', {}).get('sound', {})
        if cam.get('enabled') is False or not normalize_bool_setting(sound_cfg.get('enabled'), False):
            with _state._sound_statuses_lock:
                _state._sound_statuses[cam_id] = {'state': 'disabled', 'last_detected_at': None, 'last_confidence': 0.0, 'backend': None}
            continue
        enabled_rules = [r for r in sound_cfg.get('rules') or [] if r.get('enabled')]
        if not enabled_rules:
            with _state._sound_statuses_lock:
                _state._sound_statuses[cam_id] = {'state': 'disabled', 'last_detected_at': None, 'last_confidence': 0.0, 'backend': None}
            continue
        fingerprint = _sound_rules_fingerprint(enabled_rules, sound_cfg.get('detection_interval_seconds', 0.5))
        current = existing.get(cam_id)
        if current is not None and getattr(current, 'sound_rules_fingerprint', None) == fingerprint and current.running:
            # Unchanged rules on a live detector: leave it alone. No stop, no
            # start, no status reset (its last-detected state stays intact),
            # no log line. A DEAD worker thread is restarted even when the
            # fingerprint matches, preserving the old apply-as-recovery
            # semantics.
            keep_ids.add(cam_id)
            continue
        to_start.append((cam_id, cam, stream_url, enabled_rules, fingerprint))

    # Pass 2 -- stop everything that is not kept: configs that changed,
    # cameras disabled or removed, and detectors whose worker died.
    with _state._sound_detectors_lock:
        for cam_id, det in list(_state._sound_detectors.items()):
            if cam_id in keep_ids:
                continue
            det.stop()
            _state._sound_detectors.pop(cam_id, None)

    # Pass 3 -- (re)start the new / changed detectors.
    for cam_id, cam, stream_url, enabled_rules, fingerprint in to_start:
        if prime:
            _state.recording_service.prime_rtsp_prebuffer(stream_url=stream_url, camera_id=cam_id, recording_config=_state.camera_event_recording_config(cam))
        # The classification interval is read from the camera's own sound
        # settings: it is a per-camera cost/latency trade (how often YAMNet
        # runs), not a global one.
        interval_seconds = (cam.get('detection') or {}).get('sound', {}).get('detection_interval_seconds', 0.5)
        det = SoundDetector(on_detect=_make_sound_detect_callback(cam_id), rules=enabled_rules, source='ingest', sample_duration_seconds=1.0, detection_interval_seconds=interval_seconds, audio_segment_provider=lambda after, _cid=cam_id: _state.recording_service.audio_segments_after(_cid, after))
        # Idempotency marker for the next apply: see _sound_rules_fingerprint.
        det.sound_rules_fingerprint = fingerprint
        det.start()
        with _state._sound_detectors_lock:
            _state._sound_detectors[cam_id] = det
        with _state._sound_statuses_lock:
            _state._sound_statuses[cam_id] = {'state': 'listening', 'last_detected_at': None, 'last_confidence': 0.0, 'backend': det.backend}
        logger.info('Sound monitor started for camera %s (rules=%s, interval=%.2fs)', cam_id, [r.get('class') for r in enabled_rules], interval_seconds)


def stop_sound_monitor() -> None:
    with _state._sound_detectors_lock:
        for det in list(_state._sound_detectors.values()):
            det.stop()
        _state._sound_detectors.clear()
    with _state._sound_statuses_lock:
        for cam_id in list(_state._sound_statuses.keys()):
            _state._sound_statuses[cam_id]['state'] = 'stopped'
