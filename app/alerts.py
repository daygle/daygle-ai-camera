from __future__ import annotations

import threading
import time
from datetime import datetime, UTC
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import app.state as _state
from app.label_groups import cached_label_groups
from app.zone_schema import canonical_label, detection_within_box_limits, label_matches

ALERT_DATETIME_PREFS_TTL_SECONDS = 30.0
_alert_datetime_prefs_cache: tuple[tuple[str, str, str], float] | None = None
_alert_datetime_prefs_lock = threading.Lock()


def _alert_datetime_prefs() -> tuple[str, str, str]:
    """Return (timezone_name, date_format, time_format) from the primary admin user.

    Result is cached for ``ALERT_DATETIME_PREFS_TTL_SECONDS`` to avoid hitting
    the auth store (a SQLite SELECT) on every alert-dispatch call. ``deliver_email_alerts``
    and ``deliver_push_notifications`` invoke ``_rule_notify_active_now`` once per
    triggered alert × matched rule, so uncached this read could fire dozens of
    SELECTs per multi-object event.
    """
    global _alert_datetime_prefs_cache
    cached = _alert_datetime_prefs_cache
    if cached is not None:
        cached_value, cached_at = cached
        if time.time() - cached_at < ALERT_DATETIME_PREFS_TTL_SECONDS:
            return cached_value
    with _alert_datetime_prefs_lock:
        cached = _alert_datetime_prefs_cache
        if cached is not None:
            cached_value, cached_at = cached
            if time.time() - cached_at < ALERT_DATETIME_PREFS_TTL_SECONDS:
                return cached_value
        try:
            users = _state.auth.list_users()
            admin = None
            for entry in users:
                if entry.get('role') == 'admin' and entry.get('is_active'):
                    admin = entry
                    break
            if admin is None:
                admin = next(iter(users), None)
            if admin:
                value = (
                    str(admin.get('timezone') or 'UTC'),
                    str(admin.get('date_format') or 'iso'),
                    str(admin.get('time_format') or '24h'),
                )
            else:
                value = ('UTC', 'iso', '24h')
        except Exception:  # noqa: BLE001 - no auth store or users yet: format in UTC
            value = ('UTC', 'iso', '24h')
        _alert_datetime_prefs_cache = (value, time.time())
        return value


def _now_hm_in_admin_tz() -> str:
    """Return ``HH:MM`` for the current time evaluated in the admin's timezone.

    Used by both ``AlertEngine._is_active_now`` (the rule's active_start /
    active_end detection window) and ``_rule_notify_active_now`` in
    ``alert_dispatch`` (the rule's notify_start / notify_end delivery
    window) so both gates use a single admin-local clock instead of mixing
    server-local time with admin-local time.
    """
    tz_name, _, _ = _alert_datetime_prefs()
    try:
        now_local = datetime.now(UTC).astimezone(ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        now_local = datetime.now(UTC)
    return now_local.strftime('%H:%M')


class AlertEngine:
    def __init__(self, rules: list[dict[str, Any]]) -> None:
        self.rules = rules

    def process(self, detections: list[dict[str, Any]], rules: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        effective_rules = rules if rules is not None else self.rules
        alerts: list[dict[str, Any]] = []
        # Concrete object detections are more informative than the generic
        # motion signal. Process them first so the primary alert, notification
        # title, and alert-history ordering identify the object when both
        # detectors fire for the same frame. Motion remains an independent
        # fallback and is appended below when it is not explained by an object.
        for detection in detections:
            label = detection.get('label')
            if not isinstance(label, str) or not label:
                continue
            # PTZ/ego-motion makes image-space object movement unknowable. Such
            # detections may remain visible in the live overlay, but must never
            # satisfy an object alert rule as moving or still.
            if detection.get('motion_state') == 'unknown' and not detection.get('allow_camera_motion_alert'):
                continue
            label_key = self._normalize_object_label(label)
            # ``or 0`` (not a default arg): an explicitly-None confidence must
            # not reach float(None) and raise TypeError mid-dispatch.
            confidence = float(detection.get('confidence') or 0)

            for rule in effective_rules:
                if not rule.get('enabled', True):
                    continue

                if self._is_motion_rule(rule):
                    continue

                if not self._is_active_now(rule):
                    continue

                # ``label_matches`` expands an umbrella group rule
                # (``animal``/``pet``) to its member labels while still
                # honouring the ``human``->``person`` aliases, so a group rule
                # fires the alert for a matching concrete detection. A concrete
                # rule (``cat``) continues to match only its own label.
                if not label_matches(label_key, rule.get('object')):
                    continue
                # A detection checked as this label only on the model's word
                # (``ai_required``) cannot alert through a rule that never asks.
                if detection.get('ai_required') and not rule.get('ai_verify'):
                    continue

                rule_zone_id = str(rule.get('zone_id') or '').strip()
                detection_zone_id = str(detection.get('zone_id') or '').strip()
                if rule_zone_id and rule_zone_id != detection_zone_id:
                    continue

                # Per-rule confidence window (min/max). ``max_confidence``
                # defaults to 1.0 so rules without an upper bound are unchanged.
                # This window overrides the global ONNX slider: a detection is
                # only alerted when it lands inside the rule's own band.
                if confidence < float(rule.get('min_confidence', 0.5)):
                    continue
                if confidence > float(rule.get('max_confidence', 1.0)):
                    continue
                if not detection_within_box_limits(detection, rule):
                    continue

                # No cooldown: this reports every rule the cycle matches. The
                # live pipeline's presence gate (app.event_presence) decides
                # which of them are new and keeps only those.
                rule_name = str(rule.get('name') or label)

                state = detection.get('motion_state')
                alert_entry: dict[str, Any] = {
                    'rule_name': rule_name,
                    'label': label,
                    'confidence': confidence,
                    'message': f'Alert triggered: {label} detected ({confidence:.2%})'
                }
                # A group rule (``animal``) names itself on the notification's
                # Rule line; the alert keeps the detector's label (``bird``).
                rule_label = canonical_label(rule.get('object'))
                if rule_label != label_key and rule_label in cached_label_groups():
                    alert_entry['rule_label'] = rule_label
                # Carry the moving/still classification onto the alert so email
                # and push notifications can report it (see app.alert_formatting).
                if state in ('moving', 'still'):
                    alert_entry['motion_state'] = state
                # The rule asks the vision model to double-check this alert
                # before it notifies (app.ai_verification).
                if rule.get('ai_verify'):
                    alert_entry['ai_verify'] = True
                    alert_entry['ai_verify_skip_above'] = float(rule.get('ai_verify_skip_above', 1.0))
                    if detection.get('ai_required'):
                        # Checked as this label only because the detector
                        # read it as another (see ai_check_rule_label): it
                        # alerts only on the model's confirmation, never on
                        # a high score or when the model cannot answer.
                        alert_entry['ai_required'] = True
                        alert_entry['ai_verify_skip_above'] = 1.0
                        alert_entry['detector_label'] = detection.get('detector_label')
                        alert_entry['message'] = (
                            f'Alert triggered: {label} detected ({confidence:.2%}, '
                            f"the detector reported {detection.get('detector_label')})"
                        )
                    # A group rule (``animal``) asks the model about the group,
                    # not the detector's label: an IR-lit cat read as ``bird``
                    # is a real animal but not a real bird, and must not be
                    # filtered for the detector's mistake.
                    if 'rule_label' in alert_entry:
                        alert_entry['ai_verify_label'] = alert_entry['rule_label']
                alerts.append(alert_entry)

        # Evaluate generic motion after all concrete object detections. This
        # keeps motion-only rules working while ensuring object alerts win the
        # primary position whenever both are present.
        for motion_detection in (detection for detection in detections if detection.get('motion_event')):
            self._append_motion_alerts(alerts, motion_detection, effective_rules)

        return alerts

    def _append_motion_alerts(self, alerts: list[dict[str, Any]], detection: dict[str, Any], rules: list[dict[str, Any]] | None = None) -> None:
        # Same None-guard rationale as ``process``.
        confidence = float(detection.get('confidence') or 0)
        detection_zone_id = str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
        for rule in (rules if rules is not None else self.rules):
            if not rule.get('enabled', True) or not self._is_motion_rule(rule):
                continue
            if not self._is_active_now(rule):
                continue
            # Normalized motion rules carry min_confidence 0 (they fire on
            # their zone trigger); 0.45 only guards a hand-built rule that
            # omits the field.
            if confidence < float(rule.get('min_confidence', 0.45)):
                continue
            if confidence > float(rule.get('max_confidence', 1.0)):
                continue
            # Mirror the zone-id check used for object rules (line 43-46) so
            # a motion rule scoped to Zone A doesn't fire when motion is only
            # in Zone B.
            rule_zone_id = str(rule.get('zone_id') or '').strip()
            if rule_zone_id and rule_zone_id != detection_zone_id:
                continue

            rule_name = str(rule.get('name') or 'Motion')
            alerts.append({
                'rule_name': rule_name,
                'label': 'motion',
                'zone_id': detection_zone_id,
                'confidence': confidence,
                'message': f'Alert triggered: motion detected ({confidence:.2%})',
            })

    @staticmethod
    def _is_motion_rule(rule: dict[str, Any]) -> bool:
        return AlertEngine._normalize_object_label(rule.get('object')) == 'motion'

    @staticmethod
    def _normalize_object_label(value: Any) -> str:
        """Delegate to ``zone_schema.canonical_label`` -- the same lowercase /
        strip / alias canonicalization used by every other matching axis, so
        the alert engine can never disagree with zone/rule matching about what
        e.g. ``human`` means."""
        return canonical_label(value)

    @staticmethod
    def _is_active_now(rule: dict[str, Any]) -> bool:
        """Return True when the rule's detection/active window covers now.

        This gates whether the rule raises an alert at all (in-app, email and
        push). The separate email/push notification window (notify_start /
        notify_end) is applied later, only to email and push delivery.

        Evaluated in the admin's timezone (via ``_now_hm_in_admin_tz``) so the
        active window matches the admin's local clock. Previously this used
        ``datetime.now``, which is the host's local time -- a server running
        in UTC and an admin in ``America/Los_Angeles`` would suppress alerts
        during the admin's local night even when UTC is daytime.
        """
        start = rule.get('active_start')
        end = rule.get('active_end')
        start_text = str(start or '')
        end_text = str(end or '')
        if not start_text or not end_text or start_text == end_text:
            return True
        now = _now_hm_in_admin_tz()
        if start_text <= end_text:
            return start_text <= now <= end_text
        return now >= start_text or now <= end_text
