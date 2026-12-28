"""Motion pseudo-detections built from a zone's changed-pixel share.

Each enabled motion zone over its trigger becomes a detection carrying the
zone's id and name; ``levels`` reports every zone's share so the live page can
show how close each zone is to firing.
"""

from __future__ import annotations

import logging
from typing import Any

import app.state as _state
from app.zone_motion_pixels import (
    _zone_motion_pixel_box,
    _zone_pixel_motion_fraction,
    zone_motion_region,
    zone_motion_subject_box,
)
from app.zone_schema import zone_motion_confirm_cycles, zone_motion_trigger_fraction

logger = logging.getLogger('daygle.ai.detection')


def zone_motion_detections(
    settings: dict[str, Any],
    frame_motion_confidence: float = 0.5,
    *,
    diff_mask: Any = None,
    scale_fraction: float | None = None,
    frame_size: tuple[int, int] | None = None,
    levels: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Motion pseudo-detections for every motion zone over its trigger.

    ``levels``, when given, is filled with one entry per motion zone --
    ``{zone_id, zone_name, fraction, trigger}`` -- whether or not the zone
    fired, so the live page can show how close each zone is to its trigger
    in the same units the operator set it in. ``fraction`` is ``None`` when
    there is no usable diff mask this cycle.

    ``scale_fraction`` only converts a zone's changed-pixel share into the
    detection's 0-1 ``confidence``; firing is decided by the zone's trigger.
    """
    if scale_fraction is None:
        scale_fraction = _state._MOTION_SCALE_FRACTION
    expected_shape = None if frame_size is None else (int(frame_size[1]), int(frame_size[0]))
    detection_settings = settings.get('detection') or {}
    zones = [zone for zone in detection_settings.get('zones', []) if zone.get('enabled', True) and zone.get('monitor_motion', True)]
    if not zones:
        return []
    seen_zones: set[str] = set()
    result: list[dict[str, Any]] = []
    for zone in zones:
        zone_id = str(zone.get('id') or zone.get('name') or id(zone))
        if zone_id in seen_zones:
            continue
        # "Trigger when X% of this zone moves". A zone without an enabled
        # motion rule has no trigger and never fires.
        trigger = zone_motion_trigger_fraction(zone)
        if trigger is None:
            continue
        zone_fraction = -1.0
        if diff_mask is not None:
            zone_fraction = _zone_pixel_motion_fraction(diff_mask, zone, expected_shape=expected_shape)
        if levels is not None:
            levels.append({
                'zone_id': zone_id,
                'zone_name': zone.get('name') or zone_id,
                'fraction': round(zone_fraction, 6) if zone_fraction >= 0 else None,
                'trigger': round(trigger, 6),
            })
        if diff_mask is not None:
            if zone_fraction < trigger:
                continue
            zone_confidence = round(min(1.0, zone_fraction / max(scale_fraction, 1e-09)), 3)
        else:
            # Without a mask (first frame, fail-open, forced scan) there is
            # nothing zone-local to compare, so fall back to the frame-wide
            # confidence at 0.45 -- a forced scan's zero confidence never fires.
            zone_confidence = frame_motion_confidence
            if zone_confidence < 0.45:
                logger.debug(
                    'Motion zone %r: no diff mask and frame confidence %.3f below 0.45',
                    zone_id, zone_confidence,
                )
                continue
        seen_zones.add(zone_id)
        # Shrink the box to the changed-pixel region when the diff mask is
        # available so overlays point at where movement actually happened;
        # fall back to the zone rectangle (first frame, fail-open, forced
        # scan) exactly as before.
        box = None
        if diff_mask is not None:
            box = _zone_motion_pixel_box(diff_mask, zone)
        result.append({
            'confidence': zone_confidence,
            # The share of the zone's pixels that changed (0-1). Confidence
            # is this divided by the scale fraction and capped at 1, so it
            # reads 100% for most real movement; the raw share is what the
            # recordings and events pages show.
            **({'motion_fraction': round(zone_fraction, 6)} if zone_fraction >= 0 else {}),
            'zone_id': zone_id,
            'zone_name': zone.get('name') or zone_id,
            'box': box or {
                'x': float(zone.get('x', 0)),
                'y': float(zone.get('y', 0)),
                'width': float(zone.get('width', 1)),
                'height': float(zone.get('height', 1)),
            },
        })
    return result


def zone_motion_follow_detections(
    settings: dict[str, Any],
    diff_mask: Any,
    levels: list[dict[str, Any]],
    zone_ids: set[str],
    *,
    min_trigger_ratio: float,
    min_fraction: float = 0.0,
) -> list[dict[str, Any]]:
    """Motion boxes for ``zone_ids`` that still move but are under their trigger.

    ``levels`` is the list ``zone_motion_detections`` filled this cycle. A zone
    qualifies when its moving share is at least ``min_trigger_ratio`` of its
    trigger (and ``min_fraction``) but below the trigger itself: a zone over
    its trigger already produced its own detection. Each result carries
    ``motion_follow: True`` and is meant for the playback track only.
    """
    if diff_mask is None or not zone_ids or not levels:
        return []
    zones = {
        str(zone.get('id') or zone.get('name') or id(zone)): zone
        for zone in (settings.get('detection') or {}).get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }
    result: list[dict[str, Any]] = []
    for level in levels:
        zone_id = str(level.get('zone_id') or '')
        zone = zones.get(zone_id)
        fraction = level.get('fraction')
        trigger = level.get('trigger')
        if zone is None or zone_id not in zone_ids or fraction is None or not trigger:
            continue
        if fraction >= trigger or fraction < max(min_fraction, trigger * min_trigger_ratio):
            continue
        box = _zone_motion_pixel_box(diff_mask, zone)
        if box is None:
            continue
        result.append({
            'confidence': round(min(1.0, fraction / trigger), 3),
            'motion_fraction': round(float(fraction), 6),
            'zone_id': zone_id,
            'zone_name': zone.get('name') or zone_id,
            'box': box,
            'motion_follow': True,
        })
    return result


# Below this share of a zone's changed pixels, what is left without the light
# is specks rather than the subject, and all the changed pixels are boxed.
_SUBJECT_MIN_SHARE = 0.05


def localize_playback_motion(
    settings: dict[str, Any],
    detections: list[dict[str, Any]],
    detail_mask: Any,
    diff_mask: Any = None,
    vehicle_mask: Any = None,
) -> list[dict[str, Any]]:
    """Box what moved in each motion zone, for playback, snapshots and events.

    ``detail_mask`` is ``diff_mask`` without the pixels where only the light
    changed (see ``motion_localization_mask``), and ``vehicle_mask`` the vehicle
    in it while headlights light the scene (see ``headlight_subject_mask``). Only ``box`` changes; whether a
    zone fired was decided before.
    """
    zones = {
        str(zone.get('id') or zone.get('name') or id(zone)): zone
        for zone in (settings.get('detection') or {}).get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }
    result = []
    for detection in detections:
        zone = zones.get(detection.get('zone_id'))
        box = None
        if zone is not None and vehicle_mask is not None:
            box = zone_motion_subject_box(vehicle_mask, zone)
        if zone is not None and box is None and detail_mask is not None:
            changed = 0
            if diff_mask is not None and (found := zone_motion_region(diff_mask, zone)) is not None:
                changed = int(found[0].sum())
            box = zone_motion_subject_box(detail_mask, zone, min_pixels=changed * _SUBJECT_MIN_SHARE)
        if zone is not None and box is None and diff_mask is not None:
            box = zone_motion_subject_box(diff_mask, zone)
        result.append({**detection, 'box': box} if box is not None else detection)
    return result


def motion_zone_confirm_cycles(settings: dict[str, Any]) -> dict[str, int]:
    """Each enabled motion zone's "Must last: N checks", keyed the same way
    ``zone_motion_detections`` keys its detections."""
    detection_settings = settings.get('detection') or {}
    return {
        str(zone.get('id') or zone.get('name') or id(zone)): zone_motion_confirm_cycles(zone)
        for zone in detection_settings.get('zones', [])
        if zone.get('enabled', True) and zone.get('monitor_motion', True)
    }
