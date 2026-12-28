"""Live-alert delivery: email, push and sound-rule notifications.

* ``deliver_alert_notifications`` - runs email and push delivery for a
  triggered event.
* ``deliver_email_alerts`` / ``deliver_push_notifications`` - per-channel
  delivery built on ``app.email_alerts`` and ``app.push_notifications``.
* ``deliver_sound_alert_notifications`` - the same two channels for a sound rule.
* ``submit_alert_notification`` / ``submit_sound_alert_notification`` - queue one
  delivery on the bounded pool in ``app.postprocess_pool`` without blocking the
  detection callback. Dispatch never creates a thread per event.
* ``wait_for_pending_alert_notifications`` - test barrier that waits for queued
  deliveries to finish.

The event row is loaded once per dispatch and shared by the channels that
deliver. A channel called directly loads it itself.

Dependencies that tests replace are imported into this module's namespace
(``EmailAlertService``, ``PushNotificationService``, ``effective_*_settings``),
so patch them on ``app.alert_dispatch``.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import datetime, UTC
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import app.state as _state
from app.config_facades import (
    effective_ai_config,
    effective_cameras_config,
    effective_email_alert_settings,
    effective_push_notification_settings,
)
from app import alert_outbox
from app.email_alerts import EmailAlertError, EmailAlertService
from app.live_snapshot import filter_object_priority_detections, render_live_snapshot_jpeg_overlay
from app.media_utils import safe_storage_path
from app.push_notifications import PushNotificationError, PushNotificationService
from app.alert_recipients import resolve_email_recipients, resolve_push_topics

logger = logging.getLogger('daygle.ai.alerts')

_MIN_RULE_CONFIDENCE_TTL = 5.0
_min_rule_confidence_cache: tuple[float, float, str | None] | None = None
_per_camera_min_rule_confidence_cache: dict[str, tuple[float, float, str]] = {}
_min_rule_confidence_lock = threading.Lock()


def invalidate_min_rule_confidence_cache() -> None:
    """Drop every cached rule-confidence floor.

    The per-camera entries already self-invalidate on a settings-signature
    change, but the GLOBAL (no-camera) form has no settings argument to hash,
    so a rule edit made through the API or the profile monitor would leave it
    serving the previous floor for up to ``_MIN_RULE_CONFIDENCE_TTL``. Every
    settings writer that can change a rule calls this so the next read is
    correct immediately rather than eventually.
    """
    global _min_rule_confidence_cache
    with _min_rule_confidence_lock:
        _min_rule_confidence_cache = None
        _per_camera_min_rule_confidence_cache.clear()


# Rule labels that never reach the object detector: motion is gated on the
# pixel diff and faces run on the separate face model with its own Face
# Confidence threshold, so neither may lower the object detector's floor.
_NON_OBJECT_RULE_LABELS = frozenset({'motion', 'face'})


def _confidence_rules_signature(camera_settings: dict[str, Any]) -> tuple[Any, ...]:
    """Fingerprint only the active zones and rule fields used by the floor."""
    detection = camera_settings.get('detection') or {}
    zones_signature = []
    for zone in detection.get('zones') or []:
        if not isinstance(zone, dict) or zone.get('enabled', True) is False:
            continue
        rules_signature = []
        for rule in zone.get('object_rules') or []:
            if not isinstance(rule, dict) or not rule.get('enabled', True):
                continue
            label = str(rule.get('label') or '').strip().lower()
            if label in _NON_OBJECT_RULE_LABELS:
                continue
            raw_confidence = rule.get('min_confidence')
            try:
                confidence = float(raw_confidence)
                confidence_key: float | str | None = confidence if math.isfinite(confidence) else None
            except (TypeError, ValueError):
                confidence_key = None
            rules_signature.append((label, confidence_key))
        if rules_signature:
            zones_signature.append(tuple(sorted(rules_signature, key=repr)))
    zones_signature.sort(key=repr)
    # Tuple repr is a compact deterministic signature of the exact behaviorally
    # relevant subset; hashing serialized whole-camera settings was unnecessary.
    return (
        str(camera_settings.get('id') or camera_settings.get('name') or '').strip(),
        tuple(zones_signature),
    )


def compute_minimum_rule_confidence(fallback: float | None = None, camera_settings: dict | None = None) -> float:
    """Return the confidence the object detector should run at.

    That is the lower of the AI-settings confidence and every enabled object
    rule's ``min_confidence``: a rule may ask for a lower threshold than the
    global one, but never raises the detector above it, because the
    behaviour engines (tripwire, loiter, ...) have no threshold of their own
    and rely on the global value.

    Without ``camera_settings`` this is the global floor across ALL cameras
    (used by status readouts / snapshot overlays). When a camera's settings are
    passed, only that camera's zones are scanned, so a low-threshold rule on
    one camera can no longer drag every camera's detector floor down. Motion
    and face rules are skipped (``_NON_OBJECT_RULE_LABELS``). The result
    is cached per camera (or globally for the no-camera form) for
    _MIN_RULE_CONFIDENCE_TTL seconds to avoid a database read on every
    detection frame (called at ~4 Hz per camera from the hot path).
    """
    global _min_rule_confidence_cache
    camera_key = ''
    settings_signature: tuple[Any, ...] | None = None
    if camera_settings is not None:
        camera_key = str(camera_settings.get('id') or camera_settings.get('name') or '').strip()
        settings_signature = _confidence_rules_signature(camera_settings)
    cached = _min_rule_confidence_cache if not camera_key else None
    if cached is not None:
        cached_value, cached_at, cached_signature = cached
        if (not camera_key or cached_signature == settings_signature) and time.time() - cached_at < _MIN_RULE_CONFIDENCE_TTL:
            return cached_value
    with _min_rule_confidence_lock:
        if camera_key:
            cached = _per_camera_min_rule_confidence_cache.get(camera_key)
        else:
            cached = _min_rule_confidence_cache
        if cached is not None:
            cached_value, cached_at, cached_signature = cached
            if (not camera_key or cached_signature == settings_signature) and time.time() - cached_at < _MIN_RULE_CONFIDENCE_TTL:
                return cached_value
        if fallback is None:
            # ``0`` is a legitimate persisted confidence (the ONNX slider's
            # floor) and must NOT fall through the ``or 0.45`` truthiness trap
            # -- only a genuinely absent value (None) or a non-numeric config
            # entry falls back to the 0.45 default.
            raw_conf = effective_ai_config().get('confidence')
            try:
                fallback = 0.45 if raw_conf is None else float(raw_conf)
            except (TypeError, ValueError):
                fallback = 0.45
        min_conf: float = fallback
        cameras = [camera_settings] if camera_settings is not None else effective_cameras_config()
        for camera in cameras:
            detection = camera.get('detection') or {}
            for zone in detection.get('zones') or []:
                if not isinstance(zone, dict) or zone.get('enabled', True) is False:
                    continue
                for rule in zone.get('object_rules') or []:
                    if not isinstance(rule, dict) or not rule.get('enabled', True):
                        continue
                    if str(rule.get('label') or '').strip().lower() in _NON_OBJECT_RULE_LABELS:
                        continue
                    try:
                        conf = float(rule.get('min_confidence', fallback))
                        if conf < min_conf:
                            min_conf = conf
                    except (TypeError, ValueError):
                        pass
        result = min_conf
        if camera_key:
            _per_camera_min_rule_confidence_cache[camera_key] = (result, time.time(), settings_signature or '')
        else:
            _min_rule_confidence_cache = (result, time.time(), None)
        return result


# ``_alert_datetime_prefs`` and ``_now_hm_in_admin_tz`` live canonically in
# ``app.alerts`` (the foundational alert-time module; the 30s cache lives
# there). Here in ``app.alert_dispatch`` we define LOCAL thin delegates so
# bare-name lookups in this module's namespace (``_alert_datetime_prefs()``
# inside ``_now_hm_in_admin_tz`` and ``_format_alert_datetime``,
# ``_now_hm_in_admin_tz()`` inside ``_rule_notify_active_now``) honor any
# ``monkeypatch.setattr('app.alert_dispatch._alert_datetime_prefs', ...)``
# by rebinding THIS module's name. The patch would otherwise bypass the
# cache in ``app.alerts`` (because that module's bare-name lookup resolves
# in its OWN namespace, unaffected by patches on a sibling module).
def _alert_datetime_prefs() -> tuple[str, str, str]:
    """Local delegate. Honors ``app.alert_dispatch._alert_datetime_prefs``
    monkeypatches (bare-name lookup resolves in this module's namespace).
    Falls through to the canonical cached implementation in ``app.alerts``.
    """
    from app.alerts import _alert_datetime_prefs as _alerts_impl
    return _alerts_impl()


def _now_hm_in_admin_tz() -> str:
    """Local delegate. Computes ``HH:MM`` for ``now`` in the admin's timezone.

    Honors ``app.alert_dispatch._alert_datetime_prefs`` monkeypatches
    because the timezone lookup uses the bare-name binding in this
    module's namespace, NOT the cached value in ``app.alerts``.

    Uses module-level ``datetime`` / ``ZoneInfo`` imports (not
    ``from datetime import datetime`` inline) so that tests can
    ``monkeypatch.setattr('app.alert_dispatch.datetime', _FakeDateTime)``
    and still pin the now-time to a deterministic value.
    """
    tz_name, _, _ = _alert_datetime_prefs()  # bare name in this module
    try:
        now_local = datetime.now(UTC).astimezone(ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        now_local = datetime.now(UTC)
    return now_local.strftime('%H:%M')


def _rule_notify_active_now(rule: dict[str, Any], at_hm: str | None = None) -> bool:
    """Return True if a rule's notify_start/notify_end window covers now, or
    ``at_hm`` (the ``HH:MM`` an alert was raised, see ``stamp_notify_time``).

    An empty or partial window means "notify any time". Uses
    ``_now_hm_in_admin_tz`` (defined alongside the cached admin prefs in
    ``app.alerts``) so the window is evaluated in the admin's timezone and
    matches the clock used by ``AlertEngine._is_active_now``.
    """
    start = str(rule.get('notify_start') or '').strip()
    end = str(rule.get('notify_end') or '').strip()
    if not start or not end or start == end:
        return True
    now_hm = at_hm or _now_hm_in_admin_tz()
    if start <= end:
        return start <= now_hm <= end
    return now_hm >= start or now_hm <= end


def _format_alert_datetime(iso_str: str) -> str:
    """Format a UTC ISO timestamp using the admin user's preferences."""
    tz_name, date_fmt, time_fmt = _alert_datetime_prefs()
    try:
        dt = datetime.fromisoformat(iso_str)
    except ValueError:
        return iso_str
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    try:
        dt = dt.astimezone(ZoneInfo(tz_name))
        tz_label = dt.strftime('%Z')
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        dt = dt.astimezone(UTC)
        tz_label = 'UTC'
    date_str = dt.strftime({'us': '%m/%d/%Y', 'au': '%d/%m/%Y'}.get(date_fmt, '%Y-%m-%d'))
    if time_fmt == '12h':
        hour = str(int(dt.strftime('%I')))
        time_str = f"{hour}{dt.strftime(':%M:%S %p')}"
    else:
        time_str = dt.strftime('%H:%M:%S')
    return f'{date_str} {time_str} {tz_label}'


def _all_triggered_labels(triggered: list[dict[str, Any]]) -> list[str]:
    """Sorted, de-duplicated labels across every triggered alert."""
    return sorted(
        {
            str(alert.get('label') or '').strip()
            for alert in triggered
            if str(alert.get('label') or '').strip()
        }
    )


def _event_for_channels(
    triggered: list[dict[str, Any]],
    event_id: int,
    *,
    email: bool,
    push: bool,
) -> dict[str, Any] | None:
    """Load the event once for the channels that will actually deliver.

    Email and push both read the same event row. Loading it here, and only when
    a requested channel is globally enabled, avoids one ``get_event`` per alert.
    Returns ``None`` when nothing needs it or the read fails, so each channel
    loads the event itself and keeps its own error handling.
    """
    if not triggered:
        return None
    email_on = email and bool(effective_email_alert_settings().get('enabled'))
    push_on = push and bool(effective_push_notification_settings().get('enabled'))
    if not (email_on or push_on):
        return None
    try:
        return _state.database.get_event(event_id) or {}
    except Exception as exc:  # noqa: BLE001 - each channel loads the event itself on a failed read
        logger.warning('Could not load event %s for alert delivery: %s', event_id, exc)
        return None


def wait_for_pending_alert_notifications(timeout: float = 10.0) -> None:
    """Wait until queued and in-flight alert email/push deliveries finish."""
    pool = notification_pool_if_created()
    if pool is not None:
        pool.wait_until_idle(timeout)


def notification_pool_if_created():
    """Return the current notification pool without creating idle workers."""
    import app.postprocess_pool as pools
    with pools._pool_lock:
        return pools._notification_pool


def stamp_notify_time(triggered: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Note the time each alert was raised, for its rule's notify window.

    The window asks when something happened, not when the message got through:
    an alert from the window's last minute must survive a slow AI check, a busy
    queue or a restart.
    """
    now_hm = _now_hm_in_admin_tz()
    return [{'notify_hm': now_hm, **alert} for alert in triggered]


def _submit_held(kind: str, delivery: Any, triggered: list[dict[str, Any]], event_id: int, rules: Any) -> bool:
    """Queue one delivery, recorded on disk until it has run (alert_outbox.hold)."""
    from app.postprocess_pool import notification_pool

    triggered = stamp_notify_time(triggered)
    held = alert_outbox.hold(
        kind, event_id, triggered, rules=[rules] if isinstance(rules, dict) else list(rules or []),
    )
    if notification_pool().submit(
        alert_outbox.run_held, held, delivery, triggered, event_id, rules, block=False,
        label=f'{kind}-event-{event_id}',
    ):
        return True
    if alert_outbox.hand_over(held):
        logger.warning('Alert notification queue full or shutting down; event %s will be notified later', event_id)
        return True
    logger.warning('Alert notification queue full or shutting down; dropping event %s notification', event_id)
    return False


def submit_alert_notification(
    delivery: Any,
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None,
) -> bool:
    """Queue one delivery without ever backpressuring the detection callback."""
    return _submit_held('alert', delivery, triggered, event_id, rules)


def submit_sound_alert_notification(
    delivery: Any,
    triggered: list[dict[str, Any]],
    event_id: int,
    rule: dict[str, Any],
) -> bool:
    """Queue a sound notification without blocking its detector callback."""
    return _submit_held('sound', delivery, triggered, event_id, dict(rule))


def deliver_alert_notifications(
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None,
) -> None:
    event = _event_for_channels(triggered, event_id, email=True, push=True)
    # Push first: it is the one meant to arrive at once, and a mail server that
    # does not answer takes half a minute to fail.
    try:
        deliver_push_notifications(triggered, event_id, rules=rules, event=event)
    except Exception as exc:  # noqa: BLE001 - a push failure must not stop the email
        logger.warning('Push notification delivery failed for event %s: %s', event_id, exc)
    try:
        deliver_email_alerts(triggered, event_id, rules=rules, event=event)
    except Exception as exc:  # noqa: BLE001 - delivery runs on a pool thread; never raise out of it
        logger.warning('Email alert delivery failed for event %s: %s', event_id, exc)


def _email_snapshot_bytes(event: dict[str, Any], event_id: int) -> bytes | None:
    """Annotated snapshot JPEG for an alert email, or None when unavailable.

    Shared with the delivery outbox, which re-renders it when it re-sends a
    queued alert and the event's image is still on disk.
    """
    snapshot_path = str(event.get('snapshot_path') or '')
    if not snapshot_path:
        return None
    try:
        snap_path = safe_storage_path(snapshot_path, roots=('snapshots_dir',))
        if snap_path is not None and snap_path.exists():
            raw_bytes = snap_path.read_bytes()
            db_detections = event.get('detections') or []
            _email_min_conf = compute_minimum_rule_confidence()
            overlay_detections = filter_object_priority_detections([
                {
                    'label': d.get('label'),
                    'confidence': d.get('confidence'),
                    'box': {
                        'x': d.get('x', 0),
                        'y': d.get('y', 0),
                        'width': d.get('width', 0),
                        'height': d.get('height', 0),
                    },
                    'motion_event': d.get('motion_event', False),
                }
                for d in db_detections
                if float(d.get('confidence') or 0) >= _email_min_conf
            ])
            return render_live_snapshot_jpeg_overlay(raw_bytes, overlay_detections)
    except Exception as exc:  # noqa: BLE001 - the snapshot is optional: send the alert as text
        logger.debug('Failed to annotate snapshot for email alert event %s: %s', event_id, exc)
    return None


def deliver_email_alerts(
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None = None,
    event: dict[str, Any] | None = None,
) -> None:
    if not triggered:
        return
    email_settings = effective_email_alert_settings()
    if not email_settings.get('enabled'):
        logger.debug('Email alerts disabled globally; skipping event %s', event_id)
        return
    if not (email_settings.get('host') and email_settings.get('from_address')):
        # ``EmailAlertService.send_alert`` returns without sending when the
        # SMTP host or From address is missing, and nothing used to record
        # why. A settings row restored from an older backup can be
        # ``enabled`` without them, so every alert then vanished without a
        # trace. The service still owns the decision; this only makes the
        # drop visible.
        logger.warning(
            'Email alerts are enabled but the SMTP host or From address is not configured; '
            'event %s is not being emailed',
            event_id,
        )
    if event is None:
        event = _state.database.get_event(event_id) or {}
    metadata = event.get('metadata') if isinstance(event.get('metadata'), dict) else {}
    camera_name = str(metadata.get('camera_name') or '').strip() or None
    created_at_raw = str(event.get('created_at') or '').strip()
    detected_at = _format_alert_datetime(created_at_raw) if created_at_raw else None
    rules_by_name = {str(rule.get('name')): rule for rule in rules or []}
    # Check if any triggered alerts have email enabled via zone rules.
    # A single-schedule rule keeps its plain name; multi-schedule rules use a
    # unique name per schedule and resolve delivery fields from that entry.
    any_email_enabled = any(
        (
            (rule := rules_by_name.get(str(alert.get('rule_name')), {})).get('email_enabled')
            and bool(rule.get('email_recipients'))
            and _rule_notify_active_now(rule.get('schedule') or rule, alert.get('notify_hm'))
        )
        for alert in triggered
    )
    # Unknown-face alerts (rule_name == 'Unknown face') are governed by the
    # ``_unknown`` system face-detection rule (Face Rules tab), which carries
    # its own email recipients.
    from app.face_detection_rules import (
        _coerce_bool,
        effective_face_detection_rules,
        face_rule_email_recipients,
        face_rule_notify_active_now as _face_rule_active,
    )
    # Face detection rules: per-person alerts with their own email recipients.
    _face_rules_list = effective_face_detection_rules().get('rules') or []
    _face_rules_by_id = {str(r.get('id')): r for r in _face_rules_list}

    def _resolve_face_rule(alert: dict) -> dict:
        """The rule whose id is stamped on the alert (zone-scoped rules can
        share a person name, so the id is the only reliable key)."""
        return _face_rules_by_id.get(str(alert.get('face_rule_id') or ''), {})

    def _face_rule_emails(rule: dict) -> bool:
        """A face rule emails only with its Email toggle on (mirroring the push
        path's ``push_enabled`` check) and inside its notify window; stored
        recipients alone must not re-enable a switched-off email."""
        return bool(rule) and _coerce_bool(rule.get('email_enabled'), False) and _face_rule_active(rule)

    def _unknown_email_recipients_for(alert: dict) -> list[str]:
        """Union the recipients of the scoped unknown rule(s) that fired, in
        configured order."""
        wanted = {str(rid) for rid in alert.get('face_rule_ids') or []}
        recips: list[str] = []
        for r in _face_rules_list:
            if str(r.get('id')) in wanted and _face_rule_emails(r):
                recips.extend(face_rule_email_recipients(r))
        return list(dict.fromkeys(recips))

    if any(
        _unknown_email_recipients_for(alert)
        for alert in triggered
        if str(alert.get('rule_name') or '') == 'Unknown face'
    ):
        any_email_enabled = True
    _has_face_rule_emails = any(
        _face_rule_emails(_resolve_face_rule(alert))
        and face_rule_email_recipients(_resolve_face_rule(alert))
        for alert in triggered
        if str(alert.get('label') or '').lower() == 'face'
        and str(alert.get('rule_name') or '') != 'Unknown face'
    )
    if _has_face_rule_emails:
        any_email_enabled = True
    snapshot_bytes = _email_snapshot_bytes(event, event_id) if any_email_enabled else None
    mailer = EmailAlertService(email_settings)

    def _send_rule_email(recipients: list[str], alert: dict[str, Any], kind: str) -> None:
        """Send one rule's email; per-recipient failures log and continue."""
        recipient_entries = recipients
        recipients = resolve_email_recipients(recipient_entries)
        if not recipients:
            logger.debug(
                'No email sent for event %s rule %r: none of its recipients has an active address',
                event_id, alert.get('rule_name'),
            )
            return
        try:
            alert_outbox.send_or_queue(
                'email', event_id, alert,
                lambda: mailer.send_alert(
                    alert,
                    event_id=event_id,
                    recipients=recipients,
                    camera_name=camera_name,
                    snapshot_bytes=snapshot_bytes,
                    triggered_labels=all_triggered_labels,
                    detected_at=detected_at,
                ),
                # The rule's own entries are kept so a retry resolves them
                # again and skips a user disabled in the meantime.
                targets=recipients, entries=recipient_entries,
                camera_name=camera_name, triggered_labels=all_triggered_labels,
                detected_at=detected_at,
            )
        except EmailAlertError as exc:
            logger.warning(
                'Failed to send %s email alert for event %s rule %s: %s',
                kind, event_id, alert.get('rule_name'), exc,
            )

    all_triggered_labels = _all_triggered_labels(triggered)
    for alert in triggered:
        rule_name_str = str(alert.get('rule_name') or '')
        rule = rules_by_name.get(rule_name_str)
        # Zone rules (object / motion / zone-face) first: a zone-face alert's
        # name is '<camera> / <zone> / face' and resolves here, BEFORE the
        # per-person face-rules branch below mistakes it for a missing person.
        if rule is not None:
            if not rule.get('email_enabled'):
                continue
            if not _rule_notify_active_now(rule.get('schedule') or rule, alert.get('notify_hm')):
                logger.debug(
                    'Email skipped for event %s rule %r: outside notify window %s-%s '
                    '(the detection still recorded; widen the rule notify window to email it)',
                    event_id,
                    alert.get('rule_name'),
                    rule.get('notify_start'),
                    rule.get('notify_end'),
                )
                continue
            if not rule.get('email_recipients'):
                continue
            _send_rule_email(list(rule.get('email_recipients') or []), alert, 'zone-rule')
            continue
        # Handle unknown face alerts with configured email addresses
        if rule_name_str == 'Unknown face':
            _recips = _unknown_email_recipients_for(alert)
            if _recips:
                _send_rule_email(_recips, alert, 'unknown-face')
            continue
        # Face detection rules: per-person email alerts triggered by the
        # face-rules pipeline (label == 'face', rule_name == person name).
        if str(alert.get('label') or '').lower() == 'face' and rule_name_str != 'Unknown face':
            _face_rule = _resolve_face_rule(alert)
            if _face_rule_emails(_face_rule):
                _face_recips = face_rule_email_recipients(_face_rule)
                if _face_recips:
                    _send_rule_email(_face_recips, alert, 'face-rule')


def deliver_push_notifications(
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None = None,
    event: dict[str, Any] | None = None,
) -> None:
    if not triggered:
        return
    push_settings = effective_push_notification_settings()
    if not push_settings.get('enabled'):
        logger.debug('Push notifications disabled globally; skipping event %s', event_id)
        return
    # ``send_alert`` returns early when the service is not configured
    # (``enabled`` without the server URL or topic the settings validator
    # requires -- a row restored from an older backup can carry that). The
    # per-rule log below used to claim a push that never left the host, so
    # report the outcome from this flag instead.
    push_configured = bool(push_settings.get('server_url') and push_settings.get('topic'))
    if event is None:
        event = _state.database.get_event(event_id) or {}
    metadata = event.get('metadata') if isinstance(event.get('metadata'), dict) else {}
    camera_name = str(metadata.get('camera_name') or '').strip() or None
    camera_id = str(metadata.get('camera_id') or '').strip() or None
    created_at_raw = str(event.get('created_at') or '').strip()
    detected_at = _format_alert_datetime(created_at_raw) if created_at_raw else None
    rules_by_name = {str(rule.get('name')): rule for rule in rules or []}
    notifier = PushNotificationService(push_settings)
    # Unknown-face alerts are not backed by a zone rule (they self-debounce
    # per stranger track); they are governed by the ``_unknown`` system
    # face-detection rule (Face Rules tab), mirroring the email-side special
    # case in ``deliver_email_alerts``.
    from app.face_detection_rules import (
        effective_face_detection_rules as _face_rules_fn,
        face_rule_notify_active_now as _face_rule_active,
    )
    _face_rules_list_push = _face_rules_fn().get('rules') or []
    _face_rules_by_id_push = {str(r.get('id')): r for r in _face_rules_list_push}

    def _resolve_face_rule_push(alert: dict) -> dict:
        return _face_rules_by_id_push.get(str(alert.get('face_rule_id') or ''), {})

    def _unknown_push_rules_for(alert: dict) -> list[dict]:
        """The fired scoped unknown rule(s) with push on and active now."""
        wanted = {str(rid) for rid in alert.get('face_rule_ids') or []}
        return [
            r for r in _face_rules_list_push
            if str(r.get('id')) in wanted and _face_rule_active(r) and r.get('push_enabled')
        ]
    all_triggered_labels = _all_triggered_labels(triggered)
    for alert in triggered:
        rule_name = str(alert.get('rule_name') or '')
        rule = rules_by_name.get(rule_name)
        # Users chosen to receive this push (``user:<id>``), resolved below to
        # their own ntfy topics. None chosen means the shared Settings topic.
        push_recipients: list[str] = []
        # Zone rules (object / motion / zone-face) first -- same ordering
        # rationale as the email path above.
        if rule is not None:
            if not rule.get('push_enabled'):
                logger.debug(
                    'Push skipped for event %s rule %r: push_enabled is False',
                    event_id,
                    rule_name,
                )
                continue
            if not _rule_notify_active_now(rule.get('schedule') or rule, alert.get('notify_hm')):
                logger.debug(
                    'Push skipped for event %s rule %r: outside notify window %s-%s '
                    '(the detection still recorded; widen the rule notify window to push it)',
                    event_id,
                    rule_name,
                    rule.get('notify_start'),
                    rule.get('notify_end'),
                )
                continue
            push_recipients = list(rule.get('push_recipients') or [])
        elif rule_name == 'Unknown face':
            _unknown_rules = _unknown_push_rules_for(alert)
            if not _unknown_rules:
                logger.debug(
                    'Push skipped for event %s rule %r: _unknown face rule push is off',
                    event_id,
                    rule_name,
                )
                continue
            push_recipients = [
                recipient for r in _unknown_rules for recipient in r.get('push_recipients') or []
            ]
        elif str(alert.get('label') or '').lower() == 'face' and rule_name != 'Unknown face':
            # Face detection rule: check the per-person rule's push_enabled
            _fr = _resolve_face_rule_push(alert)
            if not _face_rule_active(_fr) or not _fr.get('push_enabled'):
                logger.debug('Push skipped for event %s face-rule %r: push disabled', event_id, rule_name)
                continue
            push_recipients = list(_fr.get('push_recipients') or [])
        else:
            logger.debug('Push skipped for event %s: no rule found for %r', event_id, rule_name)
            continue
        topics = resolve_push_topics(push_recipients)
        if push_recipients and not topics:
            # Same as email: users were chosen but none can receive it now
            # (deactivated, deleted or no topic), so nobody is pushed rather
            # than falling back to the shared topic.
            logger.debug(
                'Push skipped for event %s rule %r: none of its users has an active push topic',
                event_id, rule_name,
            )
            continue
        try:
            sent = alert_outbox.send_or_queue(
                'push', event_id, alert,
                lambda alert=alert, topics=topics: notifier.send_alert(
                    alert,
                    event_id=event_id,
                    camera_name=camera_name,
                    camera_id=camera_id,
                    triggered_labels=all_triggered_labels,
                    detected_at=detected_at,
                    topics=topics,
                ),
                targets=topics, entries=push_recipients,
                camera_name=camera_name, camera_id=camera_id,
                triggered_labels=all_triggered_labels, detected_at=detected_at,
            )
            if not sent:
                logger.info('Push notification queued for event %s rule %r', event_id, rule_name)
            elif push_configured:
                logger.info('Push notification sent for event %s rule %r', event_id, rule_name)
            else:
                logger.warning(
                    'Push notification not sent for event %s rule %r: push is enabled but '
                    'the server URL or topic is not configured',
                    event_id,
                    rule_name,
                )
        except PushNotificationError as exc:
            logger.error(
                'Failed to send push notification for event %s rule %r: %s',
                event_id,
                rule_name,
                exc,
            )


def deliver_sound_alert_notifications(
    triggered: list[dict[str, Any]],
    event_id: int,
    rule: dict[str, Any],
) -> None:
    event = _event_for_channels(
        triggered,
        event_id,
        email=bool(rule.get('email_enabled')),
        push=bool(rule.get('push_enabled')),
    )
    # Push first, as in ``deliver_alert_notifications``.
    if rule.get('push_enabled'):
        try:
            deliver_push_notifications(triggered, event_id, rules=[rule], event=event)
        except Exception as exc:  # noqa: BLE001 - a push failure must not stop the email
            logger.warning(
                'Sound alert push delivery failed for event %s: %s', event_id, exc,
            )
    if rule.get('email_enabled'):
        try:
            deliver_email_alerts(triggered, event_id, rules=[rule], event=event)
        except Exception as exc:  # noqa: BLE001 - delivery runs on a pool thread; never raise out of it
            logger.warning(
                'Sound alert email delivery failed for event %s: %s', event_id, exc,
            )
