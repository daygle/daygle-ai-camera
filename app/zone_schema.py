"""Zone / schema normalization helpers extracted from ``app/main.py`` (Phase-21).

The 7 helpers shipped here (plus the ``_LABEL_ALIASES`` label-canonicalization
dict used by the public ``normalize_label_list`` helper) cluster around the
**monitoring-zone schema**: per-zone geometry (point / rectangle / bounds),
per-zone object-detection rules (label + per-rule min_confidence +
e-mail / push notification enablement), and the multi-zone
orchestrator that bundles ``detection.zones`` back into the canonical shape.

Like the prior-cluster extractions (``app/auth_gates.py`` Phase-16,
``app/config_facades.py`` Phase-17, ``app/camera_config.py`` Phase-18,
``app/recording_settings.py`` Phase-19, ``app/ai_settings.py`` Phase-20),
these are extracted using the **hybrid-pattern template**:

- Cluster functions reach ``main.<attr>`` at *call time* (NOT import
  time) for their cross-module dependencies, so they continue to work
  seamlessly when ``app/main.py`` is partially loaded during the
  Pool A rebind loop.
- The Pool A from-import rebinds live at the TOP of ``app/main.py``
  (alphabetically sorted, in the existing rebind section) so that the
  eager-evaluation order at module load has ``main.<name>`` wired
  correctly before any sibling body references it as a bare name.

Cluster membership:

- ``_LABEL_ALIASES`` -- module-private dict (e.g. ``{'human': 'person'}``)
  used exclusively by ``normalize_label_list``. Moved alongside the
  helper to eliminate a cross-module Pool C reach; main.py's Pool A
  rebind keeps main.py-internal usages (e.g.
  ``filter_detections_for_camera_zones``) resolving via a bare-name.

- ``normalize_label_list`` -- accepts a string (comma-separated), a
  list, or other (returns ``[]``). Splits, lowercases + strips, applies
  ``_LABEL_ALIASES`` for label canonicalization ("human" -> "person"),
  deduplicates, returns the sorted-unique label list.

- ``normalize_zone_object_rules`` -- per-zone object-detection rules
  builder. Reads ``zone.object_rules`` (anything else yields no
  rules). For each rule: parses min_confidence
  (float [0,1]) + the optional object size /
  shape limits (``min_box_area`` ... ``max_aspect_ratio``, checked by
  ``detection_within_box_limits``), composes the canonical
  shape with normalized en-/disable flags, the rule's detect window
  (``active_start`` / ``active_end``, gating recording and alerts) and
  ``alert_schedules`` (each carrying its e-mail / push flags and alert
  window).

- ``normalize_zone_point`` -- single zone-coordinate sanitizer.
  Coerces ``{'x': fx, 'y': fy}`` into ``{'x': round(fx,4), 'y': round(fy,4)}``
  clamped to [0.0, 1.0]. Returns ``None`` on non-dict input or
  TypeError/ValueError.

- ``rectangle_zone_points`` -- trivial helper; produces 4-corner points
  for the rectangle case from a (x, y, width, height) tuple.

- ``zone_bounds`` -- inverse: bounding rect (left, top, right, bottom)
  from a list of points with a 0.01 minimum width / height.

- ``zone_motion_trigger_fraction`` -- the enabled motion rule's
  "trigger when X% moves" share (default 0.02), or ``None`` without one.

- ``normalize_monitoring_zones`` -- orchestrator. Walks the input zone
  list (non-list returns ``[]``); for each zone sanitizes x/y/width/
  height to [0.0, 1.0]; picks 3+ points from ``zone.points`` OR falls
  back to ``rectangle_zone_points`` (a zone given only as
  x/y/width/height); re-derives (x, y, width, height) via ``zone_bounds``;
  rebuilds ``object_rules`` via ``normalize_zone_object_rules``; returns
  the canonical normalized zone list with ``monitor_motion`` /
  ``object_labels`` derived from ``object_rules`` (input values for those
  two flags are ignored).

Pool C reach sites (resolved via ``main.<attr>`` at call time):

- ``main.normalize_bool_setting`` (called 4-6 times in
  ``normalize_zone_object_rules``)
- ``main.normalize_email_recipients`` (called once in
  ``normalize_zone_object_rules``)
- ``main.normalize_camera_id`` (called once in
  ``normalize_monitoring_zones`` -- reached via Phase-18's
  camera_config rebind)
"""

from __future__ import annotations

import math
import re
from typing import Any

from app.camera_id import normalize_camera_id
from app.label_groups import cached_label_groups
from app.utils import normalize_bool_setting, normalize_email_recipients, normalize_push_recipients, normalize_hhmm


# ``HH:MM`` normalisation lives in ``app.utils`` (canonical home for the
# ``normalize_*`` settings helpers) so the zone-rule and sound-rule settings
# paths share one implementation. Kept under the original module-private name
# for the four call sites below.
_normalize_hhmm = normalize_hhmm


# Module-private label canonicalization: maps alternative spellings of the
# same detection label to a single canonical form. Used exclusively by
# ``normalize_label_list`` below. main.py keeps a Pool A rebind so its
# bare-name references still resolve to this dict after the Phase-21 splice.
_LABEL_ALIASES: dict[str, str] = {
    'human': 'person',
    'people': 'person',
    'pedestrian': 'person',
}


# Umbrella / group labels: a single configurable label that matches ANY of a
# set of concrete detector labels. Unlike ``_LABEL_ALIASES`` (a one-to-one
# canonicalization that rewrites a label to its single canonical form), a group
# is one-to-many *expansion* used only when the label appears on the CONFIGURED
# side (a zone's ``object_labels`` allow-list or an object rule's label).
#
# This keeps every individual label working exactly as before: a rule or
# allow-list for ``cat`` still matches only ``cat``. A user who instead
# configures ``animal`` (or ``pet``) opts into the umbrella -- e.g. at night an
# IR-lit cat is frequently misclassified as ``dog``, so an ``animal``/``pet``
# rule still fires.
#
# The group *definitions* are user-managed and live in ``app.label_groups``
# (``animal`` / ``pet`` are only first-run defaults). The two matching helpers
# below read them through ``cached_label_groups()``, so an operator-created
# group works exactly like the built-ins without touching this module.


def _optional_fraction(value: Any, low: float, high: float) -> float | None:
    """Coerce ``value`` to a float clamped to ``[low, high]``, or ``None``.

    ``None`` / ``''`` / non-numeric input all resolve to ``None`` ("inherit the
    camera/global value") so an unset per-zone override never forces a value.
    Used for the optional per-zone fractions (motion trigger, box limits).
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return round(max(low, min(high, float(value))), 6)
    except (TypeError, ValueError, OverflowError):
        return None


# Per-zone motion trigger bounds (a fraction of the zone's pixels) and the
# "must last N checks" confirmation window. Two checks was the hard-coded rule
# before it became a per-zone setting, so it stays the default.
MOTION_TRIGGER_MIN = 0.0005
MOTION_TRIGGER_MAX = 0.5
# A motion rule without a trigger starts on "Normal" (matches the Zones page).
DEFAULT_MOTION_TRIGGER = 0.02
DEFAULT_MOTION_CONFIRM_CYCLES = 2
MAX_MOTION_CONFIRM_CYCLES = 5


def _motion_confirm_cycles(value: Any) -> int:
    try:
        cycles = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_MOTION_CONFIRM_CYCLES
    return max(1, min(MAX_MOTION_CONFIRM_CYCLES, cycles))


# Per-rule object size / shape limits. Area is the box's share of the frame
# (0.0001 = 0.01%); aspect is the box's width divided by its height in real
# pixels, so a standing person reads ~0.3-0.6 and a car side-on ~1.5-3.
BOX_AREA_MIN = 0.0001
BOX_AREA_MAX = 1.0
BOX_ASPECT_MIN = 0.05
BOX_ASPECT_MAX = 20.0
BOX_LIMIT_KEYS = ('min_box_area', 'max_box_area', 'min_aspect_ratio', 'max_aspect_ratio')


def _object_box_limits(rule: dict[str, Any]) -> dict[str, float | None]:
    """Normalize a rule's optional size / shape limits (``None`` = no limit).

    A max below its min would define a window nothing can match, so the max is
    raised to the min - the same rule ``max_confidence`` follows.
    """
    min_area = _optional_fraction(rule.get('min_box_area'), BOX_AREA_MIN, BOX_AREA_MAX)
    max_area = _optional_fraction(rule.get('max_box_area'), BOX_AREA_MIN, BOX_AREA_MAX)
    if min_area is not None and max_area is not None:
        max_area = max(min_area, max_area)
    min_aspect = _optional_fraction(rule.get('min_aspect_ratio'), BOX_ASPECT_MIN, BOX_ASPECT_MAX)
    max_aspect = _optional_fraction(rule.get('max_aspect_ratio'), BOX_ASPECT_MIN, BOX_ASPECT_MAX)
    if min_aspect is not None and max_aspect is not None:
        max_aspect = max(min_aspect, max_aspect)
    return {
        'min_box_area': min_area,
        'max_box_area': max_area,
        'min_aspect_ratio': min_aspect,
        'max_aspect_ratio': max_aspect,
    }


def detection_within_box_limits(detection: dict[str, Any], rule: dict[str, Any]) -> bool:
    """True when ``detection``'s box satisfies ``rule``'s size / shape limits.

    A rule with no limits, or a detection without a usable box, always passes,
    so rules that never set a limit behave exactly as before. Boxes are
    normalized to the frame; the live pipeline stamps ``_frame_aspect`` (frame
    width / height) so the aspect check compares real pixel proportions. Without
    it the normalized proportions are used.
    """
    limits = [rule.get(key) for key in BOX_LIMIT_KEYS]
    if all(limit is None for limit in limits):
        return True
    box = detection.get('box') if isinstance(detection, dict) else None
    if not isinstance(box, dict):
        return True
    try:
        width = float(box.get('width') or 0)
        height = float(box.get('height') or 0)
    except (TypeError, ValueError, OverflowError):
        return True
    if width <= 0 or height <= 0:
        return True
    min_area, max_area, min_aspect, max_aspect = limits
    area = width * height
    if min_area is not None and area < float(min_area):
        return False
    if max_area is not None and area > float(max_area):
        return False
    if min_aspect is not None or max_aspect is not None:
        try:
            frame_aspect = float(detection.get('_frame_aspect') or 1.0)
        except (TypeError, ValueError, OverflowError):
            frame_aspect = 1.0
        aspect = (width / height) * (frame_aspect if frame_aspect > 0 else 1.0)
        if min_aspect is not None and aspect < float(min_aspect):
            return False
        if max_aspect is not None and aspect > float(max_aspect):
            return False
    return True


def canonical_label(value: Any) -> str:
    """Lowercase, strip, and apply ``_LABEL_ALIASES`` to a single label."""
    text = str(value or '').strip().lower()
    return _LABEL_ALIASES.get(text, text)


def label_matches(detection_label: Any, configured_label: Any) -> bool:
    """Return True when a detection label satisfies a configured label.

    ``detection_label`` is what the detector produced (always a concrete label
    such as ``cat``); ``configured_label`` is what an operator set on a zone
    allow-list or object rule and MAY be an umbrella group name (``animal`` /
    ``pet``). The match succeeds when the two canonicalize to the same label OR
    the configured label is a group whose members include the detection label.
    Group expansion is intentionally one-directional -- a rule for ``cat`` never
    matches ``dog`` -- so non-group labels behave exactly as before.
    """
    detection = canonical_label(detection_label)
    configured = canonical_label(configured_label)
    if not detection or not configured:
        return False
    if detection == configured:
        return True
    members = cached_label_groups().get(configured)
    return bool(members and detection in members)


def detection_label_in_allowed(detection_label: Any, allowed_labels: set[str]) -> bool:
    """Return True when a detection label is covered by an allow-list.

    ``allowed_labels`` is a set of already-canonicalized configured labels
    (from ``normalize_label_list``) that may contain umbrella group names. A
    detection matches when its canonical label is listed directly or falls
    inside any configured group's member set.
    """
    detection = canonical_label(detection_label)
    if not detection:
        return False
    if detection in allowed_labels:
        return True
    groups = cached_label_groups()
    return any(
        detection in members
        for members in (groups.get(label) for label in allowed_labels)
        if members
    )


def normalize_label_list(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_labels = value.split(',')
    elif isinstance(value, list):
        raw_labels = value
    else:
        return []
    labels: list[str] = []
    seen: set[str] = set()
    for raw_label in raw_labels:
        label = _LABEL_ALIASES.get(
            str(raw_label).strip().lower(),
            str(raw_label).strip().lower(),
        )
        if label and label not in seen:
            labels.append(label)
            seen.add(label)
    return labels


_MINUTES_PER_DAY = 24 * 60


def _window_minutes(start: str | None, end: str | None) -> set[int] | None:
    """The minutes of the day an inclusive ``HH:MM`` window covers.

    ``None`` means "any time" (an empty, partial or equal window, as every
    backend gate reads it) or a value that is not ``HH:MM``.
    """
    if not start or not end or start == end:
        return None
    try:
        first = int(start[:2]) * 60 + int(start[3:])
        last = int(end[:2]) * 60 + int(end[3:])
    except ValueError:
        return None
    if first <= last:
        return set(range(first, last + 1))
    return set(range(first, _MINUTES_PER_DAY)) | set(range(0, last + 1))


def _minutes_window(minutes: set[int]) -> tuple[str, str] | None:
    """The single ``HH:MM`` window covering exactly ``minutes``, if one does."""
    starts = [minute for minute in minutes if (minute - 1) % _MINUTES_PER_DAY not in minutes]
    if len(starts) != 1:
        return None
    end = starts[0]
    while (end + 1) % _MINUTES_PER_DAY in minutes:
        end = (end + 1) % _MINUTES_PER_DAY
    return f'{starts[0] // 60:02d}:{starts[0] % 60:02d}', f'{end // 60:02d}:{end % 60:02d}'


def _fold_detect_window_into_alert(schedule: dict[str, Any], start: str | None, end: str | None) -> None:
    """Narrow ``schedule``'s alert window to a legacy per-schedule detect window.

    Alerts used to need both windows to cover now, so the alert window becomes
    their overlap. An overlap that is empty or not one window keeps the alert
    window as it was.
    """
    detect = _window_minutes(start, end)
    if detect is None:
        return
    alert = _window_minutes(schedule['notify_start'], schedule['notify_end'])
    if alert is None:
        schedule['notify_start'], schedule['notify_end'] = start, end
        return
    overlap = _minutes_window(detect & alert)
    if overlap:
        schedule['notify_start'], schedule['notify_end'] = overlap


def normalize_zone_rule_detect_window(rule: dict[str, Any], schedules: list[dict[str, Any]]) -> tuple[str | None, str | None]:
    """Resolve a zone rule's detect window (``active_start`` / ``active_end``).

    The detect window belongs to the rule (set on the Zones page) and gates
    both recording and alerts. Older configs kept it on each alert schedule:
    when every schedule shares one window it moves up to the rule, otherwise
    each schedule's window is folded into its alert window so alerts keep
    their timing. ``schedules`` are the normalized schedules, updated in place.
    """
    start = _normalize_hhmm(rule.get('active_start'))
    end = _normalize_hhmm(rule.get('active_end'))
    raw_schedules = rule.get('alert_schedules')
    legacy = [
        (_normalize_hhmm(raw.get('active_start')), _normalize_hhmm(raw.get('active_end')))
        for raw in (raw_schedules if isinstance(raw_schedules, list) else [])
        if isinstance(raw, dict)
    ]
    if len(legacy) != len(schedules) or not any(_window_minutes(*window) for window in legacy):
        return start, end
    if _window_minutes(start, end) is None and len(set(legacy)) == 1:
        return legacy[0]
    for schedule, window in zip(schedules, legacy):
        _fold_detect_window_into_alert(schedule, *window)
    return start, end


def normalize_zone_alert_schedules(rule: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize an object's alert schedules (delivery and alert window).

    A rule without an ``alert_schedules`` list gets one empty schedule (no
    delivery, no window). The detect window lives on the rule; see
    ``normalize_zone_rule_detect_window``.
    """
    raw_schedules = rule.get('alert_schedules')
    source = raw_schedules if isinstance(raw_schedules, list) else []
    schedules: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for index, raw in enumerate(source, start=1):
        if not isinstance(raw, dict):
            continue
        raw_id = raw.get('id')
        schedule_id = str(raw_id or f'schedule-{index}').strip() or f'schedule-{index}'
        base_id = schedule_id
        duplicate = 2
        while schedule_id in seen_ids:
            schedule_id = f'{base_id}-{duplicate}'
            duplicate += 1
        seen_ids.add(schedule_id)
        schedules.append({
            'id': schedule_id,
            'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
            'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
            'email_recipients': normalize_email_recipients(raw.get('email_recipients', [])),
            'push_recipients': normalize_push_recipients(raw.get('push_recipients', [])),
            'notify_start': _normalize_hhmm(raw.get('notify_start')),
            'notify_end': _normalize_hhmm(raw.get('notify_end')),
        })
    if not schedules:
        schedules.append({
            'id': 'schedule-1',
            'email_enabled': False,
            'push_enabled': False,
            'email_recipients': [],
            'push_recipients': [],
            'notify_start': None,
            'notify_end': None,
        })
    return schedules


def normalize_zone_object_rules(zone: dict[str, Any]) -> list[dict[str, Any]]:
    raw_rules = zone.get('object_rules')
    source_rules = raw_rules if isinstance(raw_rules, list) else []
    rules: list[dict[str, Any]] = []
    for rule in source_rules:
        if not isinstance(rule, dict):
            continue
        labels = normalize_label_list(rule.get('label') or '')
        if not labels:
            continue
        label = labels[0]
        raw_rule_id = str(rule.get('id') or '').strip()
        # Faces are a non-object-class axis, so their canonical confidence
        # default is 0.45 (matching the global Face Confidence default / the
        # frontend's defaultObjectRule) rather than the 0.5 object-class
        # default. A persisted rule that omits min_confidence must gate at the
        # same value the detection / recording / alerting axes fall back to.
        non_object_default = 0.45 if label == 'face' else 0.5
        try:
            min_confidence = float(rule.get('min_confidence', non_object_default))
        except (TypeError, ValueError, OverflowError):
            min_confidence = non_object_default
        min_confidence = max(0.0, min(1.0, min_confidence))
        # ``max_confidence`` is the inclusive upper bound of the per-rule
        # confidence window: a detection fires the rule only when
        # ``min_confidence <= confidence <= max_confidence``. It defaults to
        # 1.0 (no upper limit) so pre-existing rules keep their behavior. A
        # value below ``min_confidence`` would define an empty window that can
        # never match, so we clamp it up to ``min_confidence`` -- the window is
        # always non-empty and ``max`` is never below ``min``.
        try:
            max_confidence = float(rule.get('max_confidence', 1.0))
        except (TypeError, ValueError, OverflowError):
            max_confidence = 1.0
        max_confidence = max(min_confidence, min(1.0, max_confidence))
        # Motion fires on its plain-language trigger: "trigger when X% of this
        # zone moves". The zone already gated on that share of its pixels, so
        # the confidence window is opened fully -- the alert / record axes must
        # not re-gate on a scaled confidence the operator never sees.
        trigger_fraction = None
        if label == 'motion':
            trigger_fraction = _optional_fraction(
                rule.get('trigger_fraction'), MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX,
            )
            if trigger_fraction is None:
                trigger_fraction = DEFAULT_MOTION_TRIGGER
            min_confidence = 0.0
            max_confidence = 1.0
        confirm_cycles = _motion_confirm_cycles(rule.get('confirm_cycles')) if label == 'motion' else None
        # Size / shape limits only make sense for an object box: motion boxes
        # are pixel-diff extents and faces have their own confidence gate.
        box_limits = (
            _object_box_limits(rule) if label not in ('motion', 'face')
            else dict.fromkeys(BOX_LIMIT_KEYS)
        )
        # Per-rule AI alert verification (app.ai_verification): the vision
        # model double-checks this rule's alerts before they notify, and
        # alerts at or above ``ai_verify_skip_above`` are sent unchecked (1.0 =
        # check every alert). Motion and face rules have no object to check.
        ai_verify = label not in ('motion', 'face') and normalize_bool_setting(rule.get('ai_verify'), False)
        try:
            ai_verify_skip_above = float(rule.get('ai_verify_skip_above', 1.0))
        except (TypeError, ValueError, OverflowError):
            ai_verify_skip_above = 1.0
        ai_verify_skip_above = max(0.0, min(1.0, ai_verify_skip_above))
        schedules = normalize_zone_alert_schedules(rule)
        active_start, active_end = normalize_zone_rule_detect_window(rule, schedules)
        rules.append({
            **({'id': raw_rule_id} if raw_rule_id else {}),
            'label': label,
            'enabled': normalize_bool_setting(rule.get('enabled'), True),
            'record_on_detect': normalize_bool_setting(rule.get('record_on_detect'), True),
            'min_confidence': min_confidence,
            'max_confidence': max_confidence,
            'trigger_fraction': trigger_fraction,
            'confirm_cycles': confirm_cycles,
            **box_limits,
            'ai_verify': ai_verify,
            'ai_verify_skip_above': ai_verify_skip_above,
            # The detect window gates recording and alerts; delivery and the
            # alert window live on the schedules, which
            # zone_object_alert_rules flattens one alert rule each.
            'active_start': active_start,
            'active_end': active_end,
            'alert_schedules': schedules,
        })
    return rules


def normalize_zone_point(point: Any) -> dict[str, float] | None:
    if not isinstance(point, dict):
        return None
    try:
        x = max(0.0, min(1.0, float(point.get('x') or 0)))
        y = max(0.0, min(1.0, float(point.get('y') or 0)))
    except (TypeError, ValueError, OverflowError):
        return None
    return {'x': round(x, 4), 'y': round(y, 4)}


def rectangle_zone_points(
    x: float,
    y: float,
    width: float,
    height: float,
) -> list[dict[str, float]]:
    return [
        {'x': round(x, 4), 'y': round(y, 4)},
        {'x': round(x + width, 4), 'y': round(y, 4)},
        {'x': round(x + width, 4), 'y': round(y + height, 4)},
        {'x': round(x, 4), 'y': round(y + height, 4)},
    ]


def zone_bounds(points: list[dict[str, float]]) -> tuple[float, float, float, float]:
    xs = [point['x'] for point in points]
    ys = [point['y'] for point in points]
    left = min(xs)
    top = min(ys)
    right = max(xs)
    bottom = max(ys)
    return (left, top, max(0.01, right - left), max(0.01, bottom - top))


def _enabled_motion_rule(zone: dict[str, Any]) -> dict[str, Any] | None:
    for rule in zone.get('object_rules') or []:
        if (
            isinstance(rule, dict)
            and str(rule.get('label') or '').strip().lower() == 'motion'
            and rule.get('enabled', True)
        ):
            return rule
    return None


def zone_motion_trigger_fraction(zone: dict[str, Any]) -> float | None:
    """The share of the zone's pixels that must change for its motion to count
    ("trigger when X% moves"), or ``None`` when the zone has no enabled motion
    rule."""
    rule = _enabled_motion_rule(zone)
    if rule is None:
        return None
    trigger = _optional_fraction(rule.get('trigger_fraction'), MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX)
    return DEFAULT_MOTION_TRIGGER if trigger is None else trigger


def zone_motion_confirm_cycles(zone: dict[str, Any]) -> int:
    """How many consecutive motion checks must see the zone above its
    trigger before it counts ("Must last: N checks")."""
    rule = _enabled_motion_rule(zone)
    if rule is None:
        return DEFAULT_MOTION_CONFIRM_CYCLES
    return _motion_confirm_cycles(rule.get('confirm_cycles', DEFAULT_MOTION_CONFIRM_CYCLES))


def normalize_zone_tripwire(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone behavioural **tripwire** (a directed
    line-crossing counter). Returns ``None`` when no valid tripwire is
    configured, so zones without one keep their canonical shape.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "a": {"x": float, "y": float},   # line endpoints, normalized 0..1
            "b": {"x": float, "y": float},
            "direction": "forward" | "backward" | "both",
            "labels": [str, ...],            # object labels that count ([] = any)
            "cooldown_seconds": int,
            "record_on_detect": bool,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
        }

    A degenerate line (both endpoints coincident) is rejected.
    """
    raw = zone.get('tripwire')
    if not isinstance(raw, dict):
        return None
    point_a = normalize_zone_point(raw.get('a'))
    point_b = normalize_zone_point(raw.get('b'))
    if point_a is None or point_b is None:
        return None
    if abs(point_a['x'] - point_b['x']) < 1e-6 and abs(point_a['y'] - point_b['y']) < 1e-6:
        return None
    direction = str(raw.get('direction') or 'both').strip().lower()
    if direction not in ('forward', 'backward', 'both'):
        direction = 'both'
    try:
        cooldown = max(0, int(raw.get('cooldown_seconds') if raw.get('cooldown_seconds') is not None else 30))
    except (TypeError, ValueError, OverflowError):
        cooldown = 30
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'Tripwire').strip() or 'Tripwire',
        'a': point_a,
        'b': point_b,
        'direction': direction,
        'labels': normalize_label_list(raw.get('labels')),
        'cooldown_seconds': cooldown,
        'record_on_detect': normalize_bool_setting(raw.get('record_on_detect'), True),
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        # Optional quiet-hours window for notifications (HH:MM, lexically
        # compared by _rule_notify_active_now). None = notify any time. The
        # crossing itself is always detected/recorded when enabled; this only
        # gates email/push, matching the object/sound alert schedule.
        'notify_start': normalize_hhmm(raw.get('notify_start')),
        'notify_end': normalize_hhmm(raw.get('notify_end')),
    }


# Co-presence: how recent a sighting still counts as "there at the same time".
# Wide enough to ride out a still object dropping out of a Moving Only cycle (a
# sitting cat) or a box flickering for a frame, and narrow enough that an animal
# which left minutes ago is not still "with" the person walking past.
CO_PRESENCE_DEFAULT_WINDOW_SECONDS = 15
CO_PRESENCE_MAX_WINDOW_SECONDS = 300
CO_PRESENCE_DEFAULT_COOLDOWN_SECONDS = 60


def normalize_zone_co_presence(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone **co-presence** rule (multi-object alert).

    Fires when every label in ``all_of`` AND at least one label in ``any_of``
    (when that list is non-empty) has been seen inside the zone within
    ``window_seconds``. Labels may be group names (``pet``), which the monitor
    expands to their concrete members. Motion and face are separate detection
    axes, not object classes, so they never appear here.

    Both label lists may be empty: the Zones card seeds an empty rule so an
    operator can turn it on before choosing the objects, and a rule with no
    requirements simply never fires.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "all_of": [str, ...],          # every one must be present
            "any_of": [str, ...],          # at least one ([] = no extra need)
            "window_seconds": int,         # recent-sighting window
            "cooldown_seconds": int,
            "record_on_detect": bool,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
            "notify_start": str | None,    # HH:MM quiet-hours (notify only)
            "notify_end": str | None,
            "suppress_object_alerts": bool,  # skip ordinary single-object alerts
        }
    """
    raw = zone.get('co_presence')
    if not isinstance(raw, dict):
        return None
    excluded = {'motion', 'face'}
    all_of = [label for label in normalize_label_list(raw.get('all_of')) if label not in excluded]
    any_of = [
        label for label in normalize_label_list(raw.get('any_of'))
        if label not in excluded and label not in all_of
    ]
    try:
        window = int(
            raw.get('window_seconds')
            if raw.get('window_seconds') is not None
            else CO_PRESENCE_DEFAULT_WINDOW_SECONDS
        )
    except (TypeError, ValueError, OverflowError):
        window = CO_PRESENCE_DEFAULT_WINDOW_SECONDS
    window = max(1, min(CO_PRESENCE_MAX_WINDOW_SECONDS, window))
    try:
        cooldown = max(0, int(
            raw.get('cooldown_seconds')
            if raw.get('cooldown_seconds') is not None
            else CO_PRESENCE_DEFAULT_COOLDOWN_SECONDS
        ))
    except (TypeError, ValueError, OverflowError):
        cooldown = CO_PRESENCE_DEFAULT_COOLDOWN_SECONDS
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'Co-presence').strip() or 'Co-presence',
        'all_of': all_of,
        'any_of': any_of,
        'window_seconds': window,
        'cooldown_seconds': cooldown,
        'record_on_detect': normalize_bool_setting(raw.get('record_on_detect'), True),
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        'notify_start': normalize_hhmm(raw.get('notify_start')),
        'notify_end': normalize_hhmm(raw.get('notify_end')),
        'suppress_object_alerts': normalize_bool_setting(raw.get('suppress_object_alerts'), False),
    }


def normalize_zone_loiter(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone behavioural **loiter** rule (Tier 2:
    statistical long-dwell / loitering detection). Returns ``None`` when no
    loiter rule is configured, so zones without one keep their canonical shape.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "labels": [str, ...],         # object labels that count ([] = any)
            "min_dwell_seconds": int,     # absolute floor before "loitering"
            "sensitivity": float,         # std multiplier k in mean + k*std
            "cooldown_seconds": int,
            "record_on_detect": bool,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
            "notify_start": str | None,   # HH:MM quiet-hours window (notify only)
            "notify_end": str | None,
        }

    The learned per-(zone, label) dwell baseline is NOT stored here -- this is
    only the user-facing policy; the running statistics live with the behaviour
    monitor (a later phase).
    """
    raw = zone.get('loiter')
    if not isinstance(raw, dict):
        return None
    try:
        min_dwell = max(1, int(raw.get('min_dwell_seconds') if raw.get('min_dwell_seconds') is not None else 30))
    except (TypeError, ValueError, OverflowError):
        min_dwell = 30
    try:
        sensitivity = float(raw.get('sensitivity') if raw.get('sensitivity') is not None else 3.0)
    except (TypeError, ValueError, OverflowError):
        sensitivity = 3.0
    # ``float('nan')``/``float('inf')`` parse without error but must not slip
    # through the clamp (min/max with NaN is order-dependent), so fall back.
    if not math.isfinite(sensitivity):
        sensitivity = 3.0
    # Keep sensitivity in a sane band: 0 means "floor only" (ignore the learned
    # spread), and a very large k would never fire.
    sensitivity = max(0.0, min(10.0, sensitivity))
    try:
        cooldown = max(0, int(raw.get('cooldown_seconds') if raw.get('cooldown_seconds') is not None else 120))
    except (TypeError, ValueError, OverflowError):
        cooldown = 120
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'Loitering').strip() or 'Loitering',
        'labels': normalize_label_list(raw.get('labels')),
        'min_dwell_seconds': min_dwell,
        'sensitivity': round(sensitivity, 3),
        'cooldown_seconds': cooldown,
        'record_on_detect': normalize_bool_setting(raw.get('record_on_detect'), True),
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        # Optional quiet-hours window for notifications (HH:MM, gates email/push
        # only; the anomaly is still detected/recorded when enabled), matching
        # the tripwire and object/sound alert schedules.
        'notify_start': normalize_hhmm(raw.get('notify_start')),
        'notify_end': normalize_hhmm(raw.get('notify_end')),
    }


def normalize_zone_time(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone behavioural **unusual time-of-day** rule
    (Tier 2). Returns ``None`` when none is configured, so zones without one keep
    their canonical shape.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "labels": [str, ...],       # object labels that count ([] = any)
            "threshold": float,         # hour active on <= this fraction of days = unusual
            "cooldown_seconds": int,
            "record_on_detect": bool,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
            "notify_start": str | None, # HH:MM quiet-hours window (notify only)
            "notify_end": str | None,
        }

    The learned per-(zone, label) hour-of-day baseline is NOT stored here -- this
    is only the user-facing policy; the running statistics live with the
    behaviour monitor.
    """
    raw = zone.get('time_of_day')
    if not isinstance(raw, dict):
        return None
    try:
        threshold = float(raw.get('threshold') if raw.get('threshold') is not None else 0.15)
    except (TypeError, ValueError, OverflowError):
        threshold = 0.15
    if not math.isfinite(threshold):
        threshold = 0.15
    # An hour whose activity probability is at or below this fraction of active
    # days counts as "unusual". Clamp to a sane 0..1 band.
    threshold = max(0.0, min(1.0, threshold))
    try:
        cooldown = max(0, int(raw.get('cooldown_seconds') if raw.get('cooldown_seconds') is not None else 1800))
    except (TypeError, ValueError, OverflowError):
        cooldown = 1800
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'Unusual Time').strip() or 'Unusual Time',
        'labels': normalize_label_list(raw.get('labels')),
        'threshold': round(threshold, 4),
        'cooldown_seconds': cooldown,
        'record_on_detect': normalize_bool_setting(raw.get('record_on_detect'), True),
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        'notify_start': normalize_hhmm(raw.get('notify_start')),
        'notify_end': normalize_hhmm(raw.get('notify_end')),
    }


def normalize_zone_activity(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone behavioural **activity spike** rule
    (Tier 2). Returns ``None`` when none is configured.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "labels": [str, ...],       # object labels that count ([] = any)
            "min_count": int,           # absolute floor before a burst can fire
            "sensitivity": float,       # std multiplier k in mean + k*std
            "cooldown_seconds": int,
            "record_on_detect": bool,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
            "notify_start": str | None, # HH:MM quiet-hours window (notify only)
            "notify_end": str | None,
        }

    The learned per-(zone, label, hour) count baseline is NOT stored here -- this
    is only the user-facing policy; the running statistics live with the monitor.
    """
    raw = zone.get('activity_spike')
    if not isinstance(raw, dict):
        return None
    try:
        min_count = max(1, int(raw.get('min_count') if raw.get('min_count') is not None else 5))
    except (TypeError, ValueError, OverflowError):
        min_count = 5
    try:
        sensitivity = float(raw.get('sensitivity') if raw.get('sensitivity') is not None else 3.0)
    except (TypeError, ValueError, OverflowError):
        sensitivity = 3.0
    if not math.isfinite(sensitivity):
        sensitivity = 3.0
    sensitivity = max(0.0, min(10.0, sensitivity))
    try:
        cooldown = max(0, int(raw.get('cooldown_seconds') if raw.get('cooldown_seconds') is not None else 900))
    except (TypeError, ValueError, OverflowError):
        cooldown = 900
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'Activity Spike').strip() or 'Activity Spike',
        'labels': normalize_label_list(raw.get('labels')),
        'min_count': min_count,
        'sensitivity': round(sensitivity, 3),
        'cooldown_seconds': cooldown,
        'record_on_detect': normalize_bool_setting(raw.get('record_on_detect'), True),
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        'notify_start': normalize_hhmm(raw.get('notify_start')),
        'notify_end': normalize_hhmm(raw.get('notify_end')),
    }


AI_TAG_MATCH_MODES = ('tags', 'description', 'both')
_AI_TAG_TERM_RE = re.compile(r'^[a-z][a-z0-9\- ]{1,29}$')
MAX_AI_TAG_RULE_TERMS = 20


def normalize_zone_ai_tags(zone: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize an optional per-zone **AI tag alert** rule.

    Fires when the local vision model's description of an event in this zone
    (app.ai_verification) names one of ``tags``: in its tag list, its
    sentence, or either, per ``match``. Returns ``None`` when not configured.

    Shape::

        {
            "enabled": bool,
            "name": str,
            "tags": [str, ...],           # lowercase, 1-3 words each
            "match": "tags" | "description" | "both",
            "cooldown_seconds": int,
            "email_enabled": bool,
            "email_recipients": [str, ...],
            "push_recipients": ["user:<id>", ...],
            "push_enabled": bool,
            "notify_start": str | None,   # HH:MM quiet-hours window
            "notify_end": str | None,
        }
    """
    raw = zone.get('ai_tags')
    if not isinstance(raw, dict):
        return None
    raw_tags = raw.get('tags')
    if isinstance(raw_tags, str):
        raw_tags = raw_tags.split(',')
    tags: list[str] = []
    for item in raw_tags if isinstance(raw_tags, list) else []:
        if not isinstance(item, str):
            continue
        tag = ' '.join(item.strip().lower().replace('_', ' ').split())
        if _AI_TAG_TERM_RE.match(tag) and len(tag.split()) <= 3 and tag not in tags:
            tags.append(tag)
        if len(tags) >= MAX_AI_TAG_RULE_TERMS:
            break
    match = str(raw.get('match') or 'both').strip().lower()
    if match not in AI_TAG_MATCH_MODES:
        match = 'both'
    try:
        cooldown = max(0, min(86400, int(raw.get('cooldown_seconds') if raw.get('cooldown_seconds') is not None else 300)))
    except (TypeError, ValueError, OverflowError):
        cooldown = 300
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), True),
        'name': str(raw.get('name') or 'AI tag alert').strip()[:60] or 'AI tag alert',
        'tags': tags,
        'match': match,
        'cooldown_seconds': cooldown,
        'email_enabled': normalize_bool_setting(raw.get('email_enabled'), False),
        'email_recipients': normalize_email_recipients(raw.get('email_recipients')),
        'push_recipients': normalize_push_recipients(raw.get('push_recipients')),
        'push_enabled': normalize_bool_setting(raw.get('push_enabled'), False),
        'notify_start': _strict_hhmm(raw.get('notify_start')),
        'notify_end': _strict_hhmm(raw.get('notify_end')),
    }


def _strict_hhmm(value: Any) -> str | None:
    """``normalize_hhmm`` but an unparseable value means "no window"."""
    text = normalize_hhmm(value)
    return text if text and re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d', text) else None


# Areas inside a zone where one label is ignored (app.ai_insights suggests
# them where the AI keeps rejecting that label, e.g. a bush read as a dog).
MAX_IGNORE_AREAS_PER_ZONE = 20


def normalize_zone_ignore_areas(zone: dict[str, Any]) -> list[dict[str, Any]]:
    """``[{label, x, y, width, height}]`` from ``zone.ignore_areas``:
    a label (lowercase) and a normalized rectangle clipped to the frame.
    Malformed entries are dropped."""
    raw = zone.get('ignore_areas')
    if not isinstance(raw, list):
        return []
    areas: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        label = str(item.get('label') or '').strip().lower()
        try:
            x, y, width, height = (float(item[key]) for key in ('x', 'y', 'width', 'height'))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if not label or not all(math.isfinite(v) for v in (x, y, width, height)) or width <= 0 or height <= 0:
            continue
        x = round(max(0.0, x), 4)
        y = round(max(0.0, y), 4)
        if x >= 1 or y >= 1:
            continue
        width = round(min(1.0 - x, max(0.01, width)), 4)
        height = round(min(1.0 - y, max(0.01, height)), 4)
        areas.append({'label': label, 'x': x, 'y': y, 'width': width, 'height': height})
        if len(areas) >= MAX_IGNORE_AREAS_PER_ZONE:
            break
    return areas


def normalize_monitoring_zones(zones: Any) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    if not isinstance(zones, list):
        return normalized
    for index, zone in enumerate(zones, start=1):
        if not isinstance(zone, dict):
            continue
        try:
            x = max(0.0, min(1.0, float(zone.get('x') or 0)))
        except (TypeError, ValueError, OverflowError):
            x = 0.0
        try:
            y = max(0.0, min(1.0, float(zone.get('y') or 0)))
        except (TypeError, ValueError, OverflowError):
            y = 0.0
        try:
            width = max(0.01, min(1.0 - x, float(zone.get('width') or 0)))
        except (TypeError, ValueError, OverflowError):
            width = 0.01
        try:
            height = max(0.01, min(1.0 - y, float(zone.get('height') or 0)))
        except (TypeError, ValueError, OverflowError):
            height = 0.01
        raw_points = zone.get('points')
        if not isinstance(raw_points, (list, tuple)):
            # A malformed ``points`` value falls back to the rectangle below,
            # like any other unusable geometry, instead of raising a 500.
            raw_points = []
        points = [
            point
            for point in (
                normalize_zone_point(point) for point in raw_points
            )
            if point is not None
        ]
        if len(points) < 3:
            points = rectangle_zone_points(x, y, width, height)
        x, y, width, height = zone_bounds(points)
        object_rules = normalize_zone_object_rules(zone)
        monitor_motion = any(
            str(r.get('label') or '').strip().lower() == 'motion'
            and r.get('enabled', True)
            for r in object_rules
        )
        entry = {
            'id': normalize_camera_id(zone.get('id'), f'zone-{index}'),
            'name': str(zone.get('name') or f'Zone {index}').strip() or f'Zone {index}',
            'x': round(x, 4),
            'y': round(y, 4),
            'width': round(width, 4),
            'height': round(height, 4),
            'points': points,
            'enabled': normalize_bool_setting(zone.get('enabled'), True),
            'monitor_motion': monitor_motion,
            'monitor_objects': normalize_bool_setting(zone.get('monitor_objects'), True),
            # ``object_labels`` feeds OBJECT allow-lists only -- motion and
            # face are their own detection axes, not object classes, so they
            # never belong in the allow-list derivation.
            'object_labels': list(dict.fromkeys(
                rule['label']
                for rule in object_rules
                if str(rule.get('label') or '').strip().lower() not in ('motion', 'face')
            )),
            # Faces axis flag: True when the zone carries an enabled ``face``
            # rule. Consumed by the live pipeline to scope face processing to
            # these zones (faces detected elsewhere are dropped BEFORE the
            # expensive recognition pass).
            'monitor_faces': any(
                str(r.get('label') or '').strip().lower() == 'face'
                and r.get('enabled', True)
                for r in object_rules
            ),
            'object_rules': object_rules,
        }
        # Optional Tier-1 behavioural tripwire (directional line-crossing).
        # Only attached when a valid line is configured, so zones without one
        # keep their existing shape.
        tripwire = normalize_zone_tripwire(zone)
        if tripwire is not None:
            entry['tripwire'] = tripwire
        # Optional multi-object co-presence rule (alert when, for example, a cat
        # and a person are in the area together).
        co_presence = normalize_zone_co_presence(zone)
        if co_presence is not None:
            entry['co_presence'] = co_presence
        # Optional Tier-2 behavioural loiter rule (statistical long-dwell).
        # Attached only when configured, so zones without one keep their shape.
        loiter = normalize_zone_loiter(zone)
        if loiter is not None:
            entry['loiter'] = loiter
        # Optional Tier-2 unusual time-of-day rule.
        time_rule = normalize_zone_time(zone)
        if time_rule is not None:
            entry['time_of_day'] = time_rule
        # Optional Tier-2 activity-spike rule.
        activity = normalize_zone_activity(zone)
        if activity is not None:
            entry['activity_spike'] = activity
        # Optional AI tag alert rule (app.ai_tag_alerts).
        ai_tags = normalize_zone_ai_tags(zone)
        if ai_tags is not None:
            entry['ai_tags'] = ai_tags
        # Optional areas where one label is ignored (app.ai_insights).
        ignore_areas = normalize_zone_ignore_areas(zone)
        if ignore_areas:
            entry['ignore_areas'] = ignore_areas
        normalized.append(entry)
    return normalized
