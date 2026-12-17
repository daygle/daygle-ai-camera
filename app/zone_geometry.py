"""Polygon and rectangle geometry for zone membership tests.

A detection matches a zone when its box centre falls inside the zone polygon
(or rectangle), unless the centre sits in one of the zone's per-label ignore
areas. These helpers are pure: no settings and no runtime state.
"""

from __future__ import annotations

import math
from typing import Any



def point_in_polygon(x: float, y: float, points: list[dict[str, Any]]) -> bool:
    if len(points) < 3:
        return False
    inside = False
    previous = points[-1]
    for current in points:
        try:
            current_x = float(current.get('x') or 0)
            current_y = float(current.get('y') or 0)
            previous_x = float(previous.get('x') or 0)
            previous_y = float(previous.get('y') or 0)
        except (TypeError, ValueError):
            previous = current
            continue
        if point_on_segment(x, y, previous_x, previous_y, current_x, current_y):
            return True
        intersects = (current_y > y) != (previous_y > y)
        if intersects:
            slope_x = (previous_x - current_x) * (y - current_y) / (previous_y - current_y or 1e-12) + current_x
            if x < slope_x:
                inside = not inside
        previous = current
    return inside


def point_on_segment(x: float, y: float, x1: float, y1: float, x2: float, y2: float) -> bool:
    cross = (y - y1) * (x2 - x1) - (x - x1) * (y2 - y1)
    if abs(cross) > 1e-09:
        return False
    return min(x1, x2) - 1e-09 <= x <= max(x1, x2) + 1e-09 and min(y1, y2) - 1e-09 <= y <= max(y1, y2) + 1e-09


def detection_center_in_zone(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    box = detection.get('box') if isinstance(detection, dict) else None
    if not isinstance(box, dict):
        return False
    try:
        x, y = float(box['x']), float(box['y'])
        width, height = float(box['width']), float(box['height'])
    except (KeyError, TypeError, ValueError):
        return False
    if not all(math.isfinite(value) for value in (x, y, width, height)) or width <= 0 or height <= 0:
        return False
    center_x = x + width / 2
    center_y = y + height / 2
    points = zone.get('points') or []
    if isinstance(points, list) and len(points) >= 3:
        return point_in_polygon(center_x, center_y, points)
    return float(zone.get('x') or 0) <= center_x <= float(zone.get('x') or 0) + float(zone.get('width') or 0) and float(zone.get('y') or 0) <= center_y <= float(zone.get('y') or 0) + float(zone.get('height') or 0)


def _in_ignore_area(detection: dict[str, Any], zone: dict[str, Any]) -> bool:
    """Whether the detection's centre is in one of the zone's ignore areas
    for its label (``zone.ignore_areas``, see app.zone_schema): that label is
    not watched there, e.g. a bush the detector keeps reading as a dog."""
    areas = zone.get('ignore_areas')
    if not areas:
        return False
    from app.zone_schema import canonical_label

    label = canonical_label(detection.get('label'))
    box = detection.get('box') if isinstance(detection, dict) else None
    if not label or not isinstance(box, dict):
        return False
    try:
        cx = float(box['x']) + float(box['width']) / 2
        cy = float(box['y']) + float(box['height']) / 2
    except (KeyError, TypeError, ValueError):
        return False
    for area in areas:
        if canonical_label(area.get('label')) != label:
            continue
        try:
            x, y = float(area['x']), float(area['y'])
            if x <= cx <= x + float(area['width']) and y <= cy <= y + float(area['height']):
                return True
        except (KeyError, TypeError, ValueError):
            continue
    return False
