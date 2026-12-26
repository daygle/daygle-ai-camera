"""Zone detection pipeline used by the live-stream alert monitor.

This module keeps the per-camera zone scope filter, the memoised
detection-box / zone and detection / rule matchers, and the rule diagnostics
that explain a drop. The clearly separate helpers live in their own modules and
are re-exported here, so ``app.zone_detection.<name>`` stays a valid attribute
and test patch point:

- :mod:`app.zone_geometry` -- polygon / rectangle centre tests, ignore areas.
- :mod:`app.zone_motion_pixels` -- changed-pixel shares and blob boxes.
- :mod:`app.zone_motion_detections` -- per-zone motion pseudo-detections.
- :mod:`app.zone_alert_rules` -- zone rule names and AlertEngine rule rows.
- :mod:`app.detection_boxes` -- box normalisation and motion / object overlap.

``get_camera_instance`` resolves a camera id to a live camera instance and
raises ``HTTPException(404)`` when it is missing. Camera configuration comes
from :mod:`app.config_facades`; runtime state from :mod:`app.state`.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

import app.state as _state
from app.alerts import AlertEngine
from app.camera_policy import camera_policy
from app.config_facades import get_camera_config
from app.detection_boxes import (
    filter_motion_detections_by_objects,  # noqa: F401 -- re-exported: patch point
    normalize_detection_boxes_for_frame,  # noqa: F401 -- re-exported: patch point
    stamp_frame_aspect,  # noqa: F401 -- re-exported: patch point
)
from app.label_groups import cached_label_groups
from app.zone_alert_rules import (
    _has_enabled_face_rule,
    _rule_schedules,
    _schedule_delivers,
    zone_object_alert_rules,  # noqa: F401 -- re-exported: patch point
    zone_rule_name,
)
from app.zone_geometry import (
    _in_ignore_area,
    detection_center_in_zone,
    point_in_polygon,  # noqa: F401 -- re-exported: patch point
    point_on_segment,  # noqa: F401 -- re-exported: patch point
)
from app.zone_motion_detections import (
    localize_playback_motion,  # noqa: F401 -- re-exported: patch point
    motion_zone_confirm_cycles,  # noqa: F401 -- re-exported: patch point
    zone_motion_detections,  # noqa: F401 -- re-exported: patch point
    zone_motion_follow_detections,  # noqa: F401 -- re-exported: patch point
)
from app.zone_motion_pixels import (
    _largest_motion_blob,  # noqa: F401 -- re-exported: patch point
    _zone_motion_pixel_box,  # noqa: F401 -- re-exported: patch point
    _zone_pixel_bounds,  # noqa: F401 -- re-exported: patch point
    _zone_pixel_motion_errors,  # noqa: F401 -- re-exported: patch point
    _zone_pixel_motion_fraction,  # noqa: F401 -- re-exported: patch point
)
from app.zone_schema import (
    canonical_label,
    detection_label_in_allowed,
    detection_within_box_limits,
    label_matches,
)

logger = logging.getLogger('daygle.ai.detection')


def get_camera_instance(camera_id: str | None = None):
    configured = get_camera_config(camera_id)
    # ``configured`` is empty while no camera is set up.
    instance = _state.camera_instances.get(str(configured.get('id') or ''))
    if instance is None:
        raise HTTPException(status_code=404, detail='Camera not found')
    return instance


def _detection_matches_compiled_zone(detection: dict[str, Any], compiled_zone: Any) -> bool:
    """Broad-phase bounds check followed by the exact polygon/rectangle test."""
    box = detection.get('box') or {}
    try:
        dx, dy = float(box.get('x') or 0), float(box.get('y') or 0)
        dw, dh = float(box.get('width') or 0), float(box.get('height') or 0)
        left, top, width, height = compiled_zone.bounds
        if dx + max(0.0, dw) < left or dx > left + width or dy + max(0.0, dh) < top or dy > top + height:
            return False
    except (TypeError, ValueError):
        pass
    return detection_matches_zone(detection, compiled_zone.zone)


def _detection_matches_zone_uncached(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    return detection_center_in_zone(detection, zone) and not _in_ignore_area(detection, zone)


_MEMO_OWNER = '__memo_owner__'


def _memo_for(detection: dict[str, Any], field: str, owner: Any) -> dict[Any, Any]:
    """Return the detection's memo for ``field``, reset unless it was built for ``owner``."""
    memo = detection.get(field)
    if memo is None or memo.get(_MEMO_OWNER) is not owner:
        memo = {_MEMO_OWNER: owner}
        detection[field] = memo
    return memo


def detection_matches_zone(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    """Whether a detection's box centre falls inside a zone.

    The same (detection, zone) pair is tested several times per cycle -- the
    camera/zone filter, alert-rule matching, the record-on-detect check, and the
    zone-name stamping for playback all ask independently. The verdict is a pure
    function of the detection box and the zone geometry, so it is memoised on the
    detection: the result is cached under a key of (zone id, box) so a ``{**det}``
    copy that keeps its box reuses the answer while one that changes its box
    recomputes. The ``_zone_match_memo`` field is internal -- history
    and event serialisation both whitelist detection fields, so it never leaves
    the process.
    """
    zone_id = zone.get('id') or zone.get('name')
    box = detection.get('box')
    if zone_id is None or not isinstance(detection, dict) or not isinstance(box, dict):
        return _detection_matches_zone_uncached(detection, zone)
    # The label is part of the key: a zone's ignore areas apply to one label,
    # and a relabelled copy of a detection keeps its box (and this memo).
    key = (zone_id, detection.get('label'), box.get('x'), box.get('y'), box.get('width'), box.get('height'))
    # Anchored to the zone object itself: a zone edited under the same id has
    # new geometry, and an ``id()`` could be reused after the old zone is freed.
    memo = _memo_for(detection, '_zone_match_memo', zone)
    cached = memo.get(key)
    if cached is not None:
        return cached
    result = _detection_matches_zone_uncached(detection, zone)
    memo[key] = result
    return result


def filter_detections_for_camera_zones(
    detections: list[dict[str, Any]],
    settings: dict[str, Any],
    *,
    zone_monitor_key: str,
    require_zones: bool = False,
) -> list[dict[str, Any]]:
    policy = camera_policy(settings)
    compiled_zones = tuple(
        zone
        for zone in (policy.object_zones if zone_monitor_key == 'monitor_objects' else policy.motion_zones)
        if zone.zone.get(zone_monitor_key, True)
    )
    camera_labels = set(policy.camera_labels)
    # Track-id preservation: the live overlay renders each box's stable track
    # id beside its label so operators can verify tracker/classifier behavior
    # (and two same-label objects never look like one). Detection dicts pass
    # through this filter on the ~4 Hz hot path, so the id rides along with the
    # dict itself -- no reconstruction needed.
    # Face scoping: when the camera defines zones carrying an enabled ``face``
    # rule (including face-only zones with ``monitor_objects`` off), a ``face``
    # detection must land geometrically inside one of them -- its confidence
    # window is enforced later by the matching rule. When no zone carries a
    # face rule, faces follow the same path as every other label below.
    face_scope_zones = tuple(policy.face_zones) if zone_monitor_key == 'monitor_objects' else ()

    def _face_allowed(detection: dict[str, Any]) -> bool | None:
        """None = no face scoping configured; True/False = scoped."""
        if not face_scope_zones or canonical_label(detection.get('label')) != 'face':
            return None
        return any(_detection_matches_compiled_zone(detection, zone) for zone in face_scope_zones)

    if not compiled_zones:
        if not require_zones and face_scope_zones:
            # Every zone is face-only: the object axis has no zones, but
            # face scoping must still bite while non-face detections keep
            # the camera-label / accept-all fallbacks.
            kept: list[dict[str, Any]] = []
            for detection in detections:
                verdict = _face_allowed(detection)
                if verdict is False:
                    continue
                if (
                    verdict is None
                    and camera_labels
                    and not detection_label_in_allowed(detection.get('label'), camera_labels)
                ):
                    continue
                kept.append(detection)
            return kept
        if zone_monitor_key == 'monitor_objects' and camera_labels and (not require_zones):
            # Canonicalise the detection label through ``_LABEL_ALIASES`` exactly
            # like the zones path below does.
            # ``camera_labels`` was already aliased by ``normalize_label_list``
            # ('human' -> 'person'), so a raw comparison here would silently drop
            # a 'human' detection that the same camera accepts once a zone is
            # configured -- the two paths must agree on what 'person' means.
            return [
                detection
                for detection in detections
                if detection_label_in_allowed(detection.get('label'), camera_labels)
            ]  # dict pass-through carries track_id
        # No zones and no camera labels: accept everything so a
        # camera with object detection enabled but unconfigured still records
        # and alerts. Log the fallback once per call to aid debugging.
        if not camera_labels and not require_zones:
            logger.debug('filter_detections_for_camera_zones: no zones or camera labels configured; returning %d detections unfiltered', len(detections))
        return [] if require_zones else detections
    # Pre-compute each zone's allow-list once instead of re-parsing
    # ``zone['object_labels']`` for every (detection, zone) pair on the ~4 Hz
    # hot path. Empty sets keep the "no allow-list anywhere ->
    # accept all" behavior of ``detection_label_allowed_for_zone``.
    need_labels = zone_monitor_key == 'monitor_objects'
    zones_with_labels = [
        (zone, frozenset(zone.object_labels) or frozenset(camera_labels)) if need_labels else (zone, None)
        for zone in compiled_zones
    ]
    matched: list[dict[str, Any]] = []
    for detection in detections:
        verdict = _face_allowed(detection)
        if verdict is not None:
            if verdict:
                matched.append(detection)
            continue
        if any(
            _detection_matches_compiled_zone(detection, zone)
            and (
                not need_labels
                or not labels
                or detection_label_in_allowed(detection.get('label'), labels)
            )
            for zone, labels in zones_with_labels
        ):
            matched.append(detection)
    # Detection dicts (with their track_id annotation) pass through unchanged.
    return matched


def filter_detections_for_camera(detections: list[dict[str, Any]], settings: dict[str, Any]) -> list[dict[str, Any]]:
    detection_settings = settings.get('detection') or {}
    if not detection_settings.get('object_detection_enabled', True):
        return []
    return filter_detections_for_camera_zones(detections, settings, zone_monitor_key='monitor_objects')


def zone_object_rule_matches(settings: dict[str, Any], detection: dict[str, Any], *, action: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Zone/rule pairs a detection matches for ``action`` (``alert``/``record``).

    The same detection is asked this several times per cycle -- ``zone_alert_detections``,
    ``zone_record_on_detect`` (called ~3x), ``zone_name_for_detection`` and
    ``zone_detection_alert_rule_names`` all funnel through here. The result is a
    pure function of the settings, the action, and the detection's label /
    confidence / box, so it is memoised on the detection under those exact keys.
    The memo is anchored to the (per-cycle stable) settings object, so a different
    settings dict resets it; the ``_rule_match_memo`` field is internal and
    dropped by history / event serialisation. Callers only read the returned
    list, so returning the cached list is safe.
    """
    if action not in ('alert', 'record'):
        raise ValueError(f"action must be 'alert' or 'record', got {action!r}")
    box = detection.get('box') if isinstance(detection, dict) else None
    if not isinstance(box, dict):
        return _zone_object_rule_matches_uncached(settings, detection, action)
    # Rule results also depend on frame aspect and the current detect window.
    # Include time only when a rule has a window, avoiding a clock lookup for
    # the common unrestricted case.
    timed = any(
        rule.get('active_start') and rule.get('active_end')
        for zone in camera_policy(settings).zones for rule in zone.rules
    )
    if timed:
        from app.alerts import _now_hm_in_admin_tz
        minute = _now_hm_in_admin_tz()
    else:
        minute = None
    key = (
        action, canonical_label(detection.get('label')),
        float(detection.get('confidence') or 0), float(detection.get('_frame_aspect') or 1.0), minute,
        box.get('x'), box.get('y'), box.get('width'), box.get('height'),
    )
    memo = _memo_for(detection, '_rule_match_memo', settings)
    if key in memo:
        return memo[key]
    result = _zone_object_rule_matches_uncached(settings, detection, action)
    memo[key] = result
    return result


def _zone_object_rule_matches_uncached(settings: dict[str, Any], detection: dict[str, Any], action: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    label = canonical_label(detection.get('label'))
    if not label:
        return []
    # Face rules are independent of the object axis. A face rule in a
    # face-only zone must not activate its other object rules, even when an
    # overlapping object-monitoring zone admitted the same detection.
    compiled_zones = [
        compiled_zone for compiled_zone in camera_policy(settings).zones
        if compiled_zone.zone.get('monitor_objects', True)
        or (label == 'face' and _has_enabled_face_rule(compiled_zone.zone))
    ]
    # Hoisted out of the zone/rule loop: one coercion per detection, not one
    # per matched rule.
    confidence = float(detection.get('confidence') or 0)
    matches: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for compiled_zone in compiled_zones:
        zone = compiled_zone.zone
        if not _detection_matches_compiled_zone(detection, compiled_zone):
            continue
        for rule in compiled_zone.rules:
            if not rule.get('enabled', True):
                continue
            if action == 'alert':
                if not any(_schedule_delivers(schedule) for schedule in _rule_schedules(rule)):
                    continue
            if action == 'record' and (not rule.get('record_on_detect', True)):
                continue
            # The rule's detect window gates recording and alerting alike.
            if not AlertEngine._is_active_now(rule):
                continue
            # ``label_matches`` canonicalizes the rule label the same way the
            # detection label is (so ``human``/``people``/``pedestrian`` all
            # match a ``person`` detection) AND expands umbrella group rules
            # (an ``animal``/``pet`` rule matches a ``cat`` detection). The
            # AlertEngine applies the same matcher, and recording goes through
            # this function with ``action='record'``, so they all agree.
            if not label_matches(label, rule.get('label')):
                continue
            # Per-rule confidence window (confidence hoisted above): the
            # detection must sit inside
            # ``[min_confidence, max_confidence]``. ``max_confidence`` defaults
            # to 1.0 (no upper limit) so rules that never configured it behave
            # exactly as before. This window is authoritative over the global
            # ONNX confidence slider -- a higher ``min`` gates here even though
            # the detector floor is lower, and a ``max`` below 1.0 drops
            # over-confident detections the global slider would otherwise pass.
            if confidence < float(rule.get('min_confidence', 0.5)):
                continue
            if confidence > float(rule.get('max_confidence', 1.0)):
                continue
            # Optional object size / shape limits (e.g. a "person" covering
            # most of the frame, or one wider than it is tall).
            if not detection_within_box_limits(detection, rule):
                continue
            matches.append((zone, rule))
    return matches


def camera_watches_label(settings: dict[str, Any], label: Any) -> bool:
    """Whether this camera cares about ``label`` at all (diagnostics).

    True when an enabled zone rule matches it, or a camera / zone label list
    allows it; a camera with no rules and no label lists accepts everything.
    The recording detection log uses this so it only explains drops of
    objects the camera watches, not every bench and potted plant the
    detector also recognises.
    """
    if not canonical_label(label):
        return False
    policy = camera_policy(settings)
    rule_labels = [
        rule.get('label') for zone in policy.zones for rule in zone.rules
        if rule.get('enabled', True) and str(rule.get('label') or '').strip()
    ]
    if any(label_matches(label, rule_label) for rule_label in rule_labels):
        return True
    allowed = set(policy.camera_labels).union(*(zone.object_labels for zone in policy.zones))
    if allowed:
        return detection_label_in_allowed(label, allowed)
    return not rule_labels


def ai_check_rule_label(settings: dict[str, Any], detection: dict[str, Any]) -> str | None:
    """The rule label an unwatched detection should be AI-checked as, or None.

    The detector can read one animal as another every cycle - a cat it calls
    ``dog`` - and a camera with only a ``cat`` rule then never alerted, nor
    asked the vision model. When no rule or allow-list watches the detection's
    label, and a zone containing it has an enabled, delivering ``cat`` rule
    with AI verification on whose label shares a label group with it, the
    detection is checked as that label: it alerts only if the model confirms
    one is there (see ``ai_required``). A ``pet``/``animal`` rule needs none of
    this - it already watches every member.
    """
    label = canonical_label(detection.get('label'))
    if not label or label == 'face' or camera_watches_label(settings, label):
        return None
    mates = {
        member for members in cached_label_groups().values() if label in members for member in members
    } - {label}
    if not mates:
        return None
    for compiled_zone in camera_policy(settings).zones:
        if not compiled_zone.zone.get('monitor_objects', True) or not _detection_matches_compiled_zone(detection, compiled_zone):
            continue
        for rule in compiled_zone.rules:
            rule_label = canonical_label(rule.get('label'))
            if (
                rule_label in mates
                and rule.get('enabled', True)
                and bool(rule.get('ai_verify'))
                and any(_schedule_delivers(schedule) for schedule in _rule_schedules(rule))
                and AlertEngine._is_active_now(rule)
            ):
                return rule_label
    return None


def rule_rejection_reason(settings: dict[str, Any], detection: dict[str, Any]) -> str:
    """Plain-language reason no zone rule accepted ``detection`` (alert or record).

    Diagnostic only: it mirrors the checks in ``_zone_object_rule_matches_uncached``
    in order and names the first one every candidate rule failed, so a recording's
    detection log can say "below the person rule's minimum (0.65)" rather than
    just "dropped".
    """
    label = canonical_label(detection.get('label'))
    if not label:
        return 'No label'
    compiled_zones = [
        compiled_zone for compiled_zone in camera_policy(settings).zones
        if compiled_zone.zone.get('monitor_objects', True)
        or (label == 'face' and _has_enabled_face_rule(compiled_zone.zone))
    ]
    containing = [cz for cz in compiled_zones if _detection_matches_compiled_zone(detection, cz)]
    if not containing:
        return 'Outside every zone'
    rules = [
        rule for cz in containing for rule in cz.rules
        if rule.get('enabled', True) and label_matches(label, rule.get('label'))
    ]
    if not rules:
        return f'No enabled {label} rule in this zone'
    confidence = float(detection.get('confidence') or 0)
    minimums = [float(rule.get('min_confidence', 0.5)) for rule in rules]
    if all(confidence < minimum for minimum in minimums):
        return f'Below the {label} rule minimum ({min(minimums):.2f})'
    maximums = [float(rule.get('max_confidence', 1.0)) for rule in rules]
    if all(confidence > maximum for maximum in maximums):
        return f'Above the {label} rule maximum ({max(maximums):.2f})'
    if not any(detection_within_box_limits(detection, rule) for rule in rules):
        return f'Outside the {label} rule size/shape limits'
    if not any(AlertEngine._is_active_now(rule) for rule in rules):
        return f'Outside the {label} rule detect window'
    return f'The {label} rule neither alerts nor records'


def zone_alert_detections(settings: dict[str, Any], detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matched: list[dict[str, Any]] = []
    seen: set[tuple[int, str]] = set()
    for index, detection in enumerate(detections):
        for zone, _rule in zone_object_rule_matches(settings, detection, action='alert'):
            zone_id = str(zone.get('id') or zone.get('name') or 'zone')
            key = (index, zone_id)
            if key in seen:
                continue
            seen.add(key)
            matched.append({**detection, 'zone_id': zone_id, 'zone_name': zone.get('name') or zone_id})
    return matched


def zone_name_for_detection(settings: dict[str, Any], detection: dict[str, Any]) -> str | None:
    for action in ('alert', 'record'):
        matches = zone_object_rule_matches(settings, detection, action=action)
        if matches:
            zone = matches[0][0]
            zone_name = str(zone.get('name') or zone.get('id') or '').strip()
            return zone_name or None
    return None


def zone_record_on_detect(detection: dict[str, Any], settings: dict[str, Any]) -> bool:
    return bool(zone_object_rule_matches(settings, detection, action='record'))


def zone_motion_record_on_detect(settings: dict[str, Any], zone_id: str) -> bool:
    """Return True if the motion rule covering ``zone_id`` has record_on_detect=True.

    zone_record_on_detect / zone_object_rule_matches filter by monitor_objects=True and therefore
    skip motion-only zones (monitor_objects=False, monitor_motion=True). This helper checks the
    correct monitor_motion axis so motion-only zones are not silently excluded from recording.

    Only ``zone_id`` is considered, so the recording decision is per-zone:
    motion in a record-off zone cannot piggyback on a record-on rule in a
    different zone.
    """
    detection_settings = settings.get('detection') or {}
    for zone in detection_settings.get('zones', []):
        if not zone.get('enabled', True) or not zone.get('monitor_motion', True):
            continue
        zone_key = str(zone.get('id') or zone.get('name') or id(zone))
        if zone_key != str(zone_id):
            continue
        for rule in zone.get('object_rules') or []:
            if not rule.get('enabled', True):
                continue
            if (
                str(rule.get('label') or '').strip().lower() == 'motion'
                and rule.get('record_on_detect', True)
                and AlertEngine._is_active_now(rule)
            ):
                return True
    return False


def zone_detection_alert_rule_names(settings: dict[str, Any], detection: dict[str, Any]) -> set[str]:
    matched = zone_object_rule_matches(settings, detection, action='alert')
    names: set[str] = set()
    for zone, rule in matched:
        label = str(rule.get('label') or '').strip().lower()
        same_label_rules = [
            candidate for candidate in zone.get('object_rules') or []
            if candidate.get('enabled', True)
            and str(candidate.get('label') or '').strip().lower() == label
            and any(_schedule_delivers(schedule) for schedule in _rule_schedules(candidate))
        ]
        if len(same_label_rules) > 1:
            rule_position = next((index for index, candidate in enumerate(same_label_rules, start=1) if candidate is rule), 1)
            suffix = f" [{rule.get('id') or rule_position}]"
        else:
            suffix = ''
        base_name = zone_rule_name(settings, zone, rule) + suffix
        schedules = _rule_schedules(rule)
        for schedule_index, schedule in enumerate(schedules, start=1):
            if not _schedule_delivers(schedule):
                continue
            names.add(f'{base_name} [Schedule {schedule_index}]' if len(schedules) > 1 else base_name)
    return names
