"""Finds the vehicle behind its own headlights, for the motion box.

Headlights light up the road, walls and plants far around a vehicle, and all of
that differs from the learned background. Where it still shows the background's
pattern, ``motion_localization_mask`` already drops it. What is left is burnt out
or too evenly lit to compare, and used to be boxed together with the vehicle.

Only which pixels are *boxed* changes here, never whether motion was found.
"""

from __future__ import annotations

import logging
from typing import Any

import app.state as _state
from app.detection_motion import (
    _EXPECTED_MOTION_ERRORS,
    _denoise_mask,
    _grey,
    current_and_background,
    frame_motion_lock,
    light_only_pixels,
)
from app.zone_motion_pixels import _subject_bounds

logger = logging.getLogger('daygle.ai.detection')

# Light only ever adds light, while a vehicle's body also darkens what it covers.
_LIT_MIN_LIGHT_SHARE = 0.1      # changed pixels that are the background, only lit differently
_LIT_BRIGHTER_SHARE = 0.6       # of the pixels to box, how many became brighter
_LIT_WIDE = 0.25                # a box this wide or high, as a share of the picture, holds more than the vehicle

# Rain and insects close to the lens light up too, as streaks a few pixels thin.
# A lamp turns a dark spot glaring white, and its beam is broad.
_LAMP_MIN_RISE = 140.0          # grey levels
_LAMP_MIN_LEVEL = 190.0
_BEAM_THICKNESS = 1 / 71        # of the picture width
_BEAM_MIN_THICK_SHARE = 0.2     # of the pixels to box

# Lit ground stays lit from one check to the next while the vehicle moves on.
_MOVED_MIN_STEP = 30.0          # grey levels
_MOVED_MIN_SHARE = 0.05

# The beam itself is still sweeping: only the lamps say where the vehicle is.
_BEAM_WIDE = 0.3
_BEAM_BRIGHTER_SHARE = 0.75
_LAMP_EDGE = 0.9                # of the strongest brightening
_LAMP_MARGIN = 0.5              # of the lamps' size
_LAMP_MIN_SIZE = 1 / 80         # of the picture width


def _is_wide(mask: Any, limit: float) -> bool:
    bounds = _subject_bounds(mask)
    if bounds is None:
        return False
    height, width = mask.shape
    return max((bounds[2] - bounds[0]) / width, (bounds[3] - bounds[1]) / height) > limit


def _find_lamps(now: Any, before: Any) -> Any:
    """Mask of the spot that brightened the most, or ``None`` when that is no lamp."""
    import cv2
    import numpy as np

    sigma = now.shape[1] / 213
    lit = cv2.GaussianBlur(now, (0, 0), sigma)
    rise = lit - cv2.GaussianBlur(before, (0, 0), sigma)
    row, column = np.unravel_index(int(rise.argmax()), rise.shape)
    if rise[row, column] < _LAMP_MIN_RISE or lit[row, column] < _LAMP_MIN_LEVEL:
        return None
    _count, labels = cv2.connectedComponents((rise >= _LAMP_EDGE * rise[row, column]).astype(np.uint8), connectivity=8)
    return labels == labels[row, column]


def _is_beam(mask: Any) -> bool:
    """Whether the changes in ``mask`` are broad rather than thin streaks."""
    import cv2
    import numpy as np

    size = max(3, round(mask.shape[1] * _BEAM_THICKNESS)) | 1
    broad = cv2.morphologyEx(mask.astype(np.uint8), cv2.MORPH_OPEN, np.ones((size, size), np.uint8))
    return int(broad.sum()) >= int(mask.sum()) * _BEAM_MIN_THICK_SHARE


def _boxed_with(lamps: Any, moved: Any) -> bool:
    """Whether the box around ``moved`` reaches the lamps.

    It does not when it surrounds the road a dark car has just left, which is
    lit again and so changes more than the car itself.
    """
    import cv2
    import numpy as np

    bounds = _subject_bounds(moved)
    if bounds is None:
        return False
    left, top, wide, high = cv2.boundingRect(lamps.astype(np.uint8))
    margin = lamps.shape[1] * _LAMP_MIN_SIZE
    return (
        left <= bounds[2] + margin and left + wide >= bounds[0] - margin
        and top <= bounds[3] + margin and top + high >= bounds[1] - margin
    )


def _around_lamps(lamps: Any, moved: Any) -> Any:
    """The lamps and what moved right beside them."""
    import cv2
    import numpy as np

    left, top, wide, high = cv2.boundingRect(lamps.astype(np.uint8))
    margin = round(_LAMP_MARGIN * max(wide, high, lamps.shape[1] * _LAMP_MIN_SIZE))
    near = (slice(max(0, top - margin), top + high + margin), slice(max(0, left - margin), left + wide + margin))
    result = lamps.copy()
    result[near] |= moved[near]
    return result


def headlight_subject_mask(camera_id: str, diff_mask: Any, detail_mask: Any) -> Any:
    """The part of ``detail_mask`` that is the vehicle rather than what it lights up.

    ``None`` when no headlights are in view, or when nothing better than
    ``detail_mask`` can be told apart.
    """
    import cv2
    import numpy as np

    if diff_mask is None or detail_mask is None:
        return None
    try:
        changed = int(diff_mask.sum())
        if not changed or detail_mask.sum() < changed * _MOVED_MIN_SHARE or not _is_wide(detail_mask, _LIT_WIDE):
            return None
        pictures = current_and_background(camera_id, diff_mask)
        with frame_motion_lock(camera_id):
            earlier = _state._frame_motion_earlier_frame.get(camera_id)
        if pictures is None or earlier is None or earlier.shape[:2] != diff_mask.shape:
            return None
        now, before = pictures
        if (
            float((now > before)[detail_mask].mean()) < _LIT_BRIGHTER_SHARE
            or not _is_beam(detail_mask)
            or (lamps := _find_lamps(now, before)) is None
            or int((diff_mask & light_only_pixels(now, before)).sum()) < changed * _LIT_MIN_LIGHT_SHARE
        ):
            return None
        earlier = _grey(earlier)
        size = max(3, round(now.shape[1] / 128)) | 1
        step = np.abs(cv2.blur(now, (size, size)) - cv2.blur(earlier, (size, size)))
        moved = _denoise_mask(detail_mask & (step > _MOVED_MIN_STEP) & ~light_only_pixels(now, earlier))
        if moved.sum() < detail_mask.sum() * _MOVED_MIN_SHARE:
            return None
        sweeping = _is_wide(moved, _BEAM_WIDE) and float((now > earlier)[moved].mean()) >= _BEAM_BRIGHTER_SHARE
        if sweeping or not _boxed_with(lamps, moved):
            return _around_lamps(lamps, moved)
        return moved
    except _EXPECTED_MOTION_ERRORS as exc:
        logger.debug('Could not tell a vehicle from its headlights for %s: %s', camera_id, exc)
        return None
