"""AlertEngine rule rows and rule names built from a camera's zones.

``zone_object_alert_rules`` flattens every enabled, delivering zone rule into
one row per alert schedule; ``zone_rule_name`` builds the
"camera / zone / label" name those rows share.
"""

from __future__ import annotations

from typing import Any

from app.utils import normalize_email_recipients, normalize_push_recipients
from app.zone_schema import BOX_LIMIT_KEYS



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
