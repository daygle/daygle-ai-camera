"""Class-aware NMS and same-class duplicate rules for the ONNX detector.

Extracted from ``app/detector.py``. After a detector head produces boxes, this
module drops the ones that are the same object seen twice: plain IoU overlap,
nested boxes, one object split top/bottom, a narrow part-of-body box, and a small
box poking out of a bigger one. The caller imports the names back, so
``app.detector.non_max_suppression`` -- and the rules ``app.region_detection``
imports from ``app.detector`` -- still resolve.
"""
from __future__ import annotations

from typing import Any

import numpy as np


# A lower-confidence same-class box with at least this fraction of its own
# area inside a stronger box is treated as a duplicate of it, whatever the IoU.
# Plain IoU cannot see a part-of-body box nested inside a full-body box: a
# "legs" box covering a third of the "person" box has IoU ~0.33 and survives a
# 0.45 IoU threshold, so one person renders as several stacked "Person" boxes.
# 0.8 leaves room for two genuinely distinct same-class objects that merely
# overlap (people walking side by side, cars in a row) to stay separate.
CONTAINMENT_THRESHOLD = 0.8

# Stacked-split duplicates: the head can also split one object into an upper
# and a lower box (head-to-waist plus chest-to-feet on a person in a doorway).
# Neither box is nested in the other (~60% containment) and the IoU is ~0.4,
# so both rules above miss it. Such a pair shares one column: the boxes cover
# nearly the same horizontal span, have similar widths and overlap heavily top
# to bottom. Two people side by side fail the column test; a second person
# standing further back fails it unless at least half of them is hidden
# behind the first, in which case one box is all an operator can act on.
STACKED_COLUMN_THRESHOLD = 0.85   # x-overlap / narrower width
STACKED_WIDTH_RATIO = 0.75        # narrower width / wider width
STACKED_VERTICAL_THRESHOLD = 0.5  # y-overlap / shorter height


def is_stacked_split(
    inter_w: Any, inter_h: Any, w_a: Any, h_a: Any, w_b: Any, h_b: Any,
) -> Any:
    """True where two same-class boxes look like one object split top/bottom.

    Works on scalars or numpy arrays (elementwise). ``inter_w`` / ``inter_h``
    are the clipped (non-negative) intersection extents.
    """
    narrower = np.minimum(w_a, w_b)
    wider = np.maximum(w_a, w_b)
    shorter = np.minimum(h_a, h_b)
    return (
        (inter_w >= STACKED_COLUMN_THRESHOLD * narrower)
        & (narrower >= STACKED_WIDTH_RATIO * wider)
        & (inter_h >= STACKED_VERTICAL_THRESHOLD * shorter)
        & (narrower > 0)
        & (shorter > 0)
    )


# Column-part duplicates: a narrow part-of-body box (legs, torso) that sits
# entirely within a wider box's left-right span but pokes out above or below
# it. The reported night-IR frame: a wide head-to-knee box (it takes in a
# backpack) plus a narrow knee-to-feet "legs" box whose feet hang below it.
# Containment is only ~0.75 because the feet stick out, so the 0.8 rule
# misses it, and the widths differ too much (~0.45) for the stacked rule.
# When the smaller box's whole width is inside the other box, a lower
# containment bar is safe: two people side by side, or a child beside an
# adult, only partly share a column; a person further back in the same
# column shows mostly above the nearer one, so little of their box is inside.
COLUMN_PART_COLUMN_THRESHOLD = 0.85       # x-overlap / smaller box's width
COLUMN_PART_CONTAINMENT_THRESHOLD = 0.6   # intersection / smaller box's area


def is_column_part(
    inter_w: Any, intersection: Any, w_a: Any, area_a: Any, w_b: Any, area_b: Any,
) -> Any:
    """True where the smaller of two same-class boxes is a part of the other
    that lies within its column (see ``COLUMN_PART_*``).

    Works on scalars or numpy arrays (elementwise).
    """
    a_smaller = area_a <= area_b
    small_w = np.where(a_smaller, w_a, w_b)
    small_area = np.minimum(area_a, area_b)
    return (
        (small_w > 0)
        & (small_area > 0)
        & (inter_w >= COLUMN_PART_COLUMN_THRESHOLD * small_w)
        & (intersection >= COLUMN_PART_CONTAINMENT_THRESHOLD * small_area)
    )


# Small-part duplicates: a box a fraction of the size of a stronger same-class
# box, mostly inside it but poking out of its side - a person's hands and the
# leaf blower they hold, boxed as a second "person" (the blower sticks out past
# the body, so containment is ~0.76 and the box is too wide a share of the
# column for the column-part rule). Two real people that overlap this much,
# with one this much smaller, means one is mostly hidden behind the other.
# A second box like that also raised a "second person" alert.
SMALL_PART_CONTAINMENT_THRESHOLD = 0.6   # intersection / smaller box's area
SMALL_PART_AREA_RATIO = 0.25             # smaller area / larger area


def is_small_part(intersection: Any, area_a: Any, area_b: Any) -> Any:
    """True where the smaller of two same-class boxes is a small part of the
    larger (see ``SMALL_PART_*``). Works on scalars or numpy arrays."""
    small_area = np.minimum(area_a, area_b)
    large_area = np.maximum(area_a, area_b)
    return (
        (small_area > 0)
        & (small_area <= SMALL_PART_AREA_RATIO * large_area)
        & (intersection >= SMALL_PART_CONTAINMENT_THRESHOLD * small_area)
    )


# A subject further back: standing behind the nearer one, so its whole box can
# lie inside the nearer box. The containment and part rules above took it for a
# part of the nearer subject: on 1300 labelled COCO photos they dropped 95
# separate subjects (mostly people) to remove 16 false boxes. Perspective tells
# the two apart: someone further back is drawn much smaller and their feet end
# above the nearer subject's, while a "legs" box reaches down to the feet. The
# score bar keeps out unsure part boxes such as the hands and leaf blower (53%).
# With these limits 39-46 of those subjects are kept, for 2-3 false boxes.
FARTHER_MIN_CONFIDENCE = 0.6
FARTHER_AREA_RATIO = 0.25   # smaller area / larger area
FARTHER_FEET_RATIO = 0.85   # small box's bottom, as a share of the large box's height


def is_farther_subject(
    weaker_score: Any, top_a: Any, bottom_a: Any, area_a: Any, top_b: Any, bottom_b: Any, area_b: Any,
) -> Any:
    """True where the smaller of two overlapping same-class boxes looks like a
    separate subject further back (see ``FARTHER_*``), not a part of the larger.

    ``weaker_score`` is the lower of the two scores. Works on scalars or numpy
    arrays (elementwise).
    """
    a_smaller = area_a <= area_b
    small_bottom = np.where(a_smaller, bottom_a, bottom_b)
    large_top = np.where(a_smaller, top_b, top_a)
    large_bottom = np.where(a_smaller, bottom_b, bottom_a)
    return (
        (weaker_score >= FARTHER_MIN_CONFIDENCE)
        & (np.minimum(area_a, area_b) <= FARTHER_AREA_RATIO * np.maximum(area_a, area_b))
        & (small_bottom - large_top <= FARTHER_FEET_RATIO * (large_bottom - large_top))
    )


def non_max_suppression(
    boxes: np.ndarray,
    scores: np.ndarray,
    classes: np.ndarray,
    iou_threshold: float,
    containment_threshold: float = CONTAINMENT_THRESHOLD,
    suppress_stacked: bool = True,
    suppress_column_parts: bool = True,
) -> list[int]:
    """Class-aware greedy NMS with nested- and stacked-box suppression.

    Keeps the highest-scoring box of each class and drops any remaining box of
    that class that either overlaps it by more than ``iou_threshold`` (IoU),
    lies mostly inside it / mostly contains it -- intersection over the
    smaller of the two areas >= ``containment_threshold`` -- or is the other
    half of a top/bottom split of the same object (see ``is_stacked_split``),
    or is a narrow part of it poking out of its top or bottom (see
    ``is_column_part``), or a small part of it poking out of a side (see
    ``is_small_part``). A confident small box standing further back is kept
    (see ``is_farther_subject``). Pass a ``containment_threshold`` above 1 to disable
    the containment rule, ``suppress_stacked=False`` to disable the stacked
    rule and ``suppress_column_parts=False`` to disable both part rules.
    """
    if boxes.size == 0:
        return []

    # Precompute each candidate's area once. The previous implementation
    # called ``box_iou`` per greedy step, which recomputed every remaining
    # box's area on every iteration -- O(n^2) area work for what is a few
    # multiplications when hoisted out of the loop.
    widths = np.maximum(0, boxes[:, 2] - boxes[:, 0]).astype(np.float32)
    heights = np.maximum(0, boxes[:, 3] - boxes[:, 1]).astype(np.float32)
    areas = widths * heights

    keep: list[int] = []
    for class_id in np.unique(classes):
        indexes = np.where(classes == class_id)[0]
        ordered = indexes[np.argsort(scores[indexes])[::-1]]
        class_areas = areas[ordered]
        while ordered.size > 0:
            current = int(ordered[0])
            keep.append(current)
            if ordered.size == 1:
                break
            rest = ordered[1:]
            rest_areas = class_areas[1:]
            xx1 = np.maximum(boxes[current, 0], boxes[rest, 0])
            yy1 = np.maximum(boxes[current, 1], boxes[rest, 1])
            xx2 = np.minimum(boxes[current, 2], boxes[rest, 2])
            yy2 = np.minimum(boxes[current, 3], boxes[rest, 3])
            inter_w = np.maximum(0, xx2 - xx1)
            inter_h = np.maximum(0, yy2 - yy1)
            intersection = inter_w * inter_h
            current_area = max(0.0, float(areas[current]))
            union = current_area + rest_areas - intersection
            ious = intersection / np.maximum(union, 1e-9)
            smaller_area = np.minimum(current_area, rest_areas)
            containment = intersection / np.maximum(smaller_area, 1e-9)
            part = containment >= containment_threshold
            if suppress_column_parts:
                part |= is_column_part(
                    inter_w, intersection,
                    widths[current], current_area, widths[rest], rest_areas,
                )
                part |= is_small_part(intersection, current_area, rest_areas)
            part &= ~is_farther_subject(
                scores[rest], boxes[current, 1], boxes[current, 3], current_area,
                boxes[rest, 1], boxes[rest, 3], rest_areas,
            )
            survivors = (ious <= iou_threshold) & ~part
            if suppress_stacked:
                survivors &= ~is_stacked_split(
                    inter_w, inter_h,
                    widths[current], heights[current], widths[rest], heights[rest],
                )
            ordered = rest[survivors]
            class_areas = rest_areas[survivors]
    return keep
