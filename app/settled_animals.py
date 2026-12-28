"""An animal that was seen moving and then sat down.

Moving Only drops an animal the moment it stops, so a cat seen walking on one
check and sitting on the next was never confirmed and never alerted. Letting
every still animal count is no answer: a detector also calls the corner of a
parked car a cat, night after night, in the same place.

What separates the two is the picture. The first time an animal is seen moving,
the scene behind it is kept. Once it reads still it goes on counting for
``SETTLED_SECONDS`` after it last moved, as long as its box still shows
something that was not there before, and shows the same as on the last check. The
parked car was there all along, so it does not count; what crosses it, a person or
a beam of light, is gone again by the next check.

A distant cat is often only recognised in a close-up, and Region Boost takes those
where something moves. ``spots_to_watch`` names where a cat now sits, so it goes on
getting them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

import app.state as _state
from app.box_geometry import box_tuple, extent_unstable
from app.detection_motion import current_and_background, frame_motion_lock
from app.object_tracking import is_animal
from app.zone_schema import canonical_label

logger = logging.getLogger('daygle.ai.detection')

SETTLED_SECONDS = 60.0
# How much of the box must differ from the kept scene, and by how many grey
# levels once the light around the box is allowed for.
_CHANGED_SHARE = 0.2
_CHANGED_LEVELS = 14.0
_MIN_CELLS = 8
# A box that still shows the kept scene's own pattern only changed in brightness.
_SAME_PATTERN = 0.8
_MIN_CONTRAST = 2.0
_SURROUND = 0.75       # how far around the box the light is measured, in box sizes
_SAME_PLACE_IOU = 0.3  # a sitting animal's box under a new track id
_MAX_VISITS = 8        # per camera; each keeps two small grey pictures
_MAX_WATCHED = 2       # close-ups of sitting animals in one check


def _same_place(box: tuple[float, float, float, float], other: tuple[float, float, float, float]) -> bool:
    ax, ay, aw, ah = box
    bx, by, bw, bh = other
    overlap = max(0.0, min(ax + aw, bx + bw) - max(ax, bx)) * max(0.0, min(ay + ah, by + bh) - max(ay, by))
    union = aw * ah + bw * bh - overlap
    return (union > 0 and overlap / union >= _SAME_PLACE_IOU) or extent_unstable(box, other)


def _cells(box: tuple[float, float, float, float], shape: tuple[int, int], pad: float = 0.0) -> tuple[slice, slice]:
    x, y, w, h = box
    height, width = shape
    return (
        slice(max(0, round((y - pad * h) * height)), max(0, min(height, round((y + (1 + pad) * h) * height)))),
        slice(max(0, round((x - pad * w) * width)), max(0, min(width, round((x + (1 + pad) * w) * width)))),
    )


def _differs(box: tuple[float, float, float, float], now: Any, before: Any) -> bool:
    """Whether ``box`` shows something else than it did in the picture ``before``."""
    import numpy as np

    if now.shape != before.shape:
        return False
    inside, wider = _cells(box, now.shape), _cells(box, now.shape, _SURROUND)
    seen, scene = now[inside], before[inside].astype(np.float32)
    if seen.size < _MIN_CELLS:
        return False
    # The light may have changed since: judge it by the ground around the box.
    light = float(np.median((now[wider] + 4.0) / (before[wider] + 4.0)))
    if float(np.mean(np.abs(seen - ((scene + 4.0) * light - 4.0)) > _CHANGED_LEVELS)) < _CHANGED_SHARE:
        return False
    if min(seen.std(), scene.std()) < _MIN_CONTRAST:
        return True
    return float(np.corrcoef(seen.ravel(), scene.ravel())[0, 1]) < _SAME_PATTERN


def spots_to_watch(
    camera_id: str, *, now: float, is_watched: Callable[[Any], bool],
) -> list[tuple[float, float, float, float]]:
    """Where an animal that was seen arriving was last found, newest first, as
    long as something is still there. ``is_watched`` tells whether any rule is
    after a label it was given: a distant cat may well be called a dog first."""
    with frame_motion_lock(camera_id):
        visits = [
            visit for visit in _state._animal_visits.get(camera_id, ())
            if 0 <= now - visit['moved_at'] <= SETTLED_SECONDS
        ]
    visits = [visit for visit in reversed(visits) if any(is_watched(label) for label in visit['labels'])]
    if not visits:
        return []
    try:
        pictures = current_and_background(camera_id)
        if pictures is None:
            return []
        return [visit['box'] for visit in visits if _differs(visit['box'], pictures[0], visit['before'])][:_MAX_WATCHED]
    except Exception as exc:  # noqa: BLE001 - only ever an extra look
        logger.debug('Could not look for settled animals on %s: %s', camera_id, exc)
        return []


def mark_settled_animals(camera_id: str, detections: list[dict[str, Any]], *, now: float) -> list[dict[str, Any]]:
    """Stamp ``_settled`` on still animals that were seen arriving.

    Needs ``motion_state`` on each detection (``annotate_motion_states``). Any
    doubt leaves a detection unstamped, so Moving Only judges it as before.
    """
    animals = [
        (detection, box) for detection in detections
        if detection.get('motion_state') in ('moving', 'still')
        and (box := box_tuple(detection.get('box'))) is not None
        and is_animal(canonical_label(detection.get('label')))
    ]
    with frame_motion_lock(camera_id):
        visits = [
            visit for visit in _state._animal_visits.get(camera_id, ())
            if 0 <= now - visit['moved_at'] <= SETTLED_SECONDS
        ]
    if animals or visits:
        try:
            visits = _follow(camera_id, animals, visits, now)
        except Exception as exc:  # noqa: BLE001 - never let this cost a detection
            logger.debug('Could not follow animals that settled on %s: %s', camera_id, exc)
    with frame_motion_lock(camera_id):
        if visits:
            _state._animal_visits[camera_id] = visits[-_MAX_VISITS:]
        else:
            _state._animal_visits.pop(camera_id, None)
    return detections


def _follow(camera_id: str, animals: list[Any], visits: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    import numpy as np

    if not visits and all(detection['motion_state'] == 'still' for detection, _box in animals):
        return visits
    pictures = current_and_background(camera_id)
    if pictures is None:
        return visits
    current, scene = pictures
    kept_scene, kept_now = None, np.clip(current, 0, 255).astype(np.uint8)
    for detection, box in animals:
        track = detection.get('track_id')
        visit = next((visit for visit in visits if track is not None and visit['track'] == track), None) or next(
            (visit for visit in reversed(visits) if _same_place(box, visit['box'])), None,
        )
        if detection['motion_state'] == 'moving':
            if visit is None:
                if kept_scene is None:
                    kept_scene = np.clip(scene, 0, 255).astype(np.uint8)
                visits.append({
                    'track': track, 'labels': {detection.get('label')}, 'box': box,
                    'before': kept_scene, 'last': kept_now, 'moved_at': now,
                })
            elif _differs(box, current, visit['before']):
                visit.update(track=track, box=box, moved_at=now, labels=visit['labels'] | {detection.get('label')})
        elif (
            visit is not None and _differs(box, current, visit['before'])
            and not _differs(box, current, visit['last'])
        ):
            visit.update(track=track, box=box, labels=visit['labels'] | {detection.get('label')})
            detection['_settled'] = True
            detection['motion_basis'] = 'settled'
    for visit in visits:
        visit['last'] = kept_now
    return visits
