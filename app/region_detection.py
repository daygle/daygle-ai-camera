"""Motion-region-guided high-resolution object detection.

Full-frame YOLO downscales the whole image to the model's input size (e.g.
640x640), so a person or car that is only a handful of pixels far from the
camera can vanish below the detector's resolution. This module recovers those:
it reads the motion ``diff_mask`` the gate already produced, crops the
full-resolution frame to the regions that actually moved, and re-runs the
detector on each crop. Because a small crop is letterboxed up to the full model
input, the distant subject is effectively detected at much higher resolution.
The crop detections are mapped back to full-frame coordinates and merged with
the full-frame pass, de-duplicated by class-aware IoU.

Cost scales with the number of motion regions (capped), so this is opt-in
(``object_detection_region_boost``) - most valuable on cameras watching a large
area where subjects appear small.
"""
from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterator
from typing import Any

from app.box_geometry import box_tuple
from app.detector import CONTAINMENT_THRESHOLD, is_column_part, is_farther_subject, is_small_part, is_stacked_split
from app.zone_schema import canonical_label


logger = logging.getLogger('daygle.ai.detection')

# Smallest moving area worth a zoomed-in look: this share of the motion mask,
# and never fewer than ``_MIN_REGION_CELLS`` mask cells, measured after the
# 3x3 dilation (a speck of up to 2x2 cells of noise is not a subject; a distant
# cat, ~4x4 cells of a 320x240 mask, is). The boost exists for subjects too small for the
# full-frame pass; the old 0.2% floor (about 48x36 px on a 1280x720 camera)
# skipped exactly those, so it never ran for a distant cat.
_MIN_REGION_AREA_FRAC = 0.0002
_MIN_REGION_CELLS = 20
# The share asks for no more than this many cells. On a fine mask (640x480) it
# came to 61, while an animal walking straight at the camera changes the picture
# only along its narrow outline: a few scattered patches, each smaller than
# that. A single 3x3 speck, the least the speckle clean-up leaves, is 25.
_MAX_REGION_FLOOR_CELLS = 30
# A crop is never narrower or shorter than this share of the frame, centred on
# its region. A tight crop around a 15-pixel subject, blown up to the model
# input, has no context left to recognise it by (the same floor Second Look
# uses for its re-check crops).
_MIN_CROP_FRACTION = 0.15
# Most zoomed-in looks in one check, largest moving area first. A quiet scene
# has one or two; with 3, a cat got none as soon as three bigger things moved
# too (bushes in the wind).
MAX_REGION_CROPS = 6
# A crop up to this wide and tall (share of the frame) still zooms in enough for
# a second, smaller moving area inside it: one look serves both.
_SHARED_CROP_MAX = 0.25
# A crop box this close to the crop's edge (share of the crop) was cut off by it.
_CUT_EDGE = 0.01
# A cut-off box is another view of a same-label box that covers this share of
# the smaller of the two.
_CUT_OVERLAP = 0.3


def _motion_region_boxes(
    diff_mask: Any,
    *,
    max_regions: int | None,
    min_area_frac: float,
    pad_frac: float,
) -> list[tuple[float, float, float, float]]:
    """Return up to ``max_regions`` padded, normalized ``(x, y, w, h)`` boxes
    around the connected motion blobs in ``diff_mask`` (largest first;
    ``None`` returns them all).

    Regions covering more than half the frame are skipped - they gain nothing
    from cropping (they are already ~full-frame) and would just double the cost.
    """
    import cv2
    import numpy as np

    mask = np.asarray(diff_mask)
    if mask.ndim != 2 or not mask.any():
        return []
    mask_h, mask_w = mask.shape
    mask_u8 = mask.astype(np.uint8) * 255
    # Dilate so a subject broken into a few blobs (limbs, gaps) merges into one
    # region instead of producing several tiny crops.
    kernel = np.ones((3, 3), np.uint8)
    mask_u8 = cv2.dilate(mask_u8, kernel, iterations=1)
    contours, _ = cv2.findContours(mask_u8, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    min_cells = max(_MIN_REGION_CELLS, min(min_area_frac * mask_w * mask_h, _MAX_REGION_FLOOR_CELLS))
    scored: list[tuple[float, float, float, float, float]] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        area_frac = (w * h) / float(mask_w * mask_h)
        if w * h < min_cells or area_frac > 0.5:
            continue
        scored.append((area_frac, x / mask_w, y / mask_h, w / mask_w, h / mask_h))
    scored.sort(reverse=True)

    boxes: list[tuple[float, float, float, float]] = []
    for _area, *region in scored[:max_regions]:
        px, py, pw, ph = _padded(tuple(region), pad_frac)
        if pw > 0 and ph > 0:
            boxes.append((px, py, pw, ph))
    return boxes


def _padded(box: tuple[float, float, float, float], pad_frac: float) -> tuple[float, float, float, float]:
    """A normalized box grown by ``pad_frac`` of itself on each side, within the frame."""
    x, y, w, h = box
    px, py = max(0.0, x - pad_frac * w), max(0.0, y - pad_frac * h)
    return px, py, min(1.0, x + w * (1.0 + pad_frac)) - px, min(1.0, y + h * (1.0 + pad_frac)) - py


def _dedup_by_iou(
    detections: list[dict[str, Any]],
    iou_threshold: float,
    containment_threshold: float = CONTAINMENT_THRESHOLD,
) -> list[dict[str, Any]]:
    """Class-aware greedy de-dup: keep the highest-confidence box, drop any
    later same-label box overlapping it by >= ``iou_threshold``, or nested
    in / around it (intersection over the smaller box's area >=
    ``containment_threshold``). The containment rule catches a crop or tile
    that only saw part of an object (e.g. a person's legs): its box sits
    inside the full-frame box with a low IoU and would otherwise survive as a
    second box on the same object. A same-label box that is the other half of
    a top/bottom split of the same object (``is_stacked_split``), or a narrow
    part of it poking out of its top or bottom (``is_column_part``), is
    dropped too. A confident small box standing further back is kept
    (``is_farther_subject``).

    The region/tile default remains 0.5 deliberately: it only suppresses boxes
    with substantial overlap (roughly duplicate views of one object), while
    nearby same-class objects whose boxes have less overlap remain separate.
    Lowering it would make duplicate crop/tile boxes more likely to leak into
    the event pipeline; changing it would require labeled evaluation.
    """
    def _is_duplicate(
        a: tuple[float, float, float, float], b: tuple[float, float, float, float], confidence: float,
    ) -> bool:
        ax1, ay1, aw, ah = a
        bx1, by1, bw, bh = b
        ax2, ay2 = ax1 + aw, ay1 + ah
        bx2, by2 = bx1 + bw, by1 + bh
        ix1, iy1, ix2, iy2 = max(ax1, bx1), max(ay1, by1), min(ax2, bx2), min(ay2, by2)
        iw, ih = ix2 - ix1, iy2 - iy1
        if iw <= 0 or ih <= 0:
            return False
        inter = iw * ih
        area_a = (ax2 - ax1) * (ay2 - ay1)
        area_b = (bx2 - bx1) * (by2 - by1)
        union = area_a + area_b - inter
        if union > 0 and inter / union >= iou_threshold:
            return True
        if is_stacked_split(iw, ih, ax2 - ax1, ay2 - ay1, bx2 - bx1, by2 - by1):
            return True
        if is_farther_subject(confidence, ay1, ay2, area_a, by1, by2, area_b):
            return False
        smaller = min(area_a, area_b)
        if smaller > 0 and inter / smaller >= containment_threshold:
            return True
        if is_column_part(iw, inter, ax2 - ax1, area_a, bx2 - bx1, area_b):
            return True
        return bool(is_small_part(inter, area_a, area_b))

    ordered = sorted(detections, key=lambda d: float(d.get("confidence") or 0.0), reverse=True)
    kept: list[dict[str, Any]] = []
    boxes_by_label: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    for det in ordered:
        label = str(det.get("label") or "").strip().lower()
        box = box_tuple(det.get("box"))
        if box is not None:
            same_label = boxes_by_label[label]
            confidence = float(det.get("confidence") or 0.0)
            if any(_is_duplicate(box, prior, confidence) for prior in same_label):
                continue
            same_label.append(box)
        kept.append(det)
    return kept


def _mapped_crop_boxes(
    detections: list[dict[str, Any]], region: tuple[float, float, float, float],
) -> Iterator[tuple[dict[str, Any], dict[str, float], bool]]:
    """Clip crop-local boxes and map them to the frame using the actual crop bounds.

    The third value tells whether the crop cut the object off: its box touches a
    crop edge that is not also the edge of the frame.
    """
    rx, ry, rw, rh = region
    for detection in detections or []:
        if not isinstance(detection, dict):
            continue
        try:
            confidence = float(detection.get('confidence') or 0.0)
        except (TypeError, ValueError, OverflowError):
            continue
        box = box_tuple(detection.get('box'))
        if not math.isfinite(confidence) or box is None or not all(math.isfinite(value) for value in box):
            continue
        x, y, width, height = box
        x1, y1 = max(0.0, x), max(0.0, y)
        x2, y2 = min(1.0, x + width), min(1.0, y + height)
        if x2 <= x1 or y2 <= y1:
            continue
        cut_off = (
            (x1 <= _CUT_EDGE and rx > 0) or (y1 <= _CUT_EDGE and ry > 0)
            or (x2 >= 1 - _CUT_EDGE and rx + rw < 1 - 1e-6) or (y2 >= 1 - _CUT_EDGE and ry + rh < 1 - 1e-6)
        )
        yield detection, {
            'x': rx + x1 * rw, 'y': ry + y1 * rh,
            'width': (x2 - x1) * rw, 'height': (y2 - y1) * rh,
        }, cut_off


def _covered_by_another(detection: dict[str, Any], others: list[dict[str, Any]]) -> bool:
    """Whether a same-label box overlaps ``_CUT_OVERLAP`` of either box."""
    box = box_tuple(detection.get('box'))
    label = str(detection.get('label') or '').strip().lower()
    if box is None:
        return False
    x, y, w, h = box
    for other in others:
        other_box = box_tuple(other.get('box'))
        if other_box is None or str(other.get('label') or '').strip().lower() != label:
            continue
        ox, oy, ow, oh = other_box
        overlap = max(0.0, min(x + w, ox + ow) - max(x, ox)) * max(0.0, min(y + h, oy + oh) - max(y, oy))
        if overlap > 0 and overlap >= _CUT_OVERLAP * min(w * h, ow * oh):
            return True
    return False


def _is_person(detection: dict[str, Any]) -> bool:
    return canonical_label(detection.get('label')) == 'person'


def _boxes_touch(a: dict[str, float], b: dict[str, float]) -> bool:
    return (
        a['x'] < b['x'] + b['width'] and b['x'] < a['x'] + a['width']
        and a['y'] < b['y'] + b['height'] and b['y'] < a['y'] + a['height']
    )


def _inside(inner: tuple[float, float, float, float], outer: tuple[float, float, float, float]) -> bool:
    """Whether a normalized ``(x, y, w, h)`` box lies completely within another."""
    return (
        inner[0] >= outer[0] and inner[1] >= outer[1]
        and inner[0] + inner[2] <= outer[0] + outer[2] and inner[1] + inner[3] <= outer[1] + outer[3]
    )


def _with_min_size(x: float, y: float, w: float, h: float, minimum: float) -> tuple[float, float, float, float]:
    """Grow a normalized box to at least ``minimum`` per axis, around its
    centre, shifted (not shrunk) to stay inside the frame."""
    if w < minimum:
        x = max(0.0, min(1.0 - minimum, x + w / 2.0 - minimum / 2.0))
        w = minimum
    if h < minimum:
        y = max(0.0, min(1.0 - minimum, y + h / 2.0 - minimum / 2.0))
        h = minimum
    return x, y, w, h


def detect_with_region_boost(
    detector: Any,
    frame: Any,
    diff_mask: Any,
    base_detections: list[dict[str, Any]],
    *,
    confidence: float | None = None,
    max_regions: int = MAX_REGION_CROPS,
    min_area_frac: float = _MIN_REGION_AREA_FRAC,
    pad_frac: float = 0.25,
    iou_dedup: float = 0.5,
    faint: list[dict[str, Any]] | None = None,
    faint_floor: float = 0.0,
    watch: list[tuple[float, float, float, float]] | None = None,
) -> list[dict[str, Any]]:
    """Augment ``base_detections`` (the full-frame pass) with detections from
    zoomed-in crops around motion, merged and de-duplicated.

    ``watch`` lists normalized boxes to look at even though nothing moves there:
    where an animal that walked in now sits (see ``app.settled_animals``).

    Falls back to ``base_detections`` unchanged when there is no usable mask,
    no detector ``detect_frame`` method, or no qualifying motion region - so it
    is always safe to call. Never raises out; a per-crop failure is skipped.

    ``faint``, when given, receives what the crops showed between
    ``faint_floor`` and ``confidence``, with a ``reason`` (diagnostics for the
    recording's detection log): for a distant animal the crop is often the only
    pass that sees anything."""
    if (diff_mask is None and not watch) or frame is None or not hasattr(detector, "detect_frame"):
        return base_detections
    if not (hasattr(frame, "shape") and getattr(frame, "ndim", 0) == 3):
        return base_detections

    try:
        regions = [_padded(box, pad_frac) for box in watch or ()]
        if diff_mask is not None:
            regions += _motion_region_boxes(
                diff_mask, max_regions=None, min_area_frac=min_area_frac, pad_frac=pad_frac,
            )
    except Exception:  # noqa: BLE001 - unusable motion data cannot discard the full-frame pass
        logger.debug('Region boost could not select motion crops', exc_info=True)
        return base_detections
    if not regions:
        return base_detections

    frame_h, frame_w = frame.shape[:2]
    merged = list(base_detections)
    cut_off_detections: list[dict[str, Any]] = []
    faint_detections: list[dict[str, Any]] = []
    crop_confidence = confidence
    if faint is not None and confidence is not None:
        crop_confidence = min(confidence, faint_floor)
    crops: list[tuple[float, float, float, float]] = []
    for rx, ry, rw, rh in regions:
        if len(crops) >= max_regions:
            break
        if any(cw <= _SHARED_CROP_MAX and ch <= _SHARED_CROP_MAX and _inside((rx, ry, rw, rh), (cx, cy, cw, ch))
               for cx, cy, cw, ch in crops):
            continue
        rx, ry, rw, rh = _with_min_size(rx, ry, rw, rh, _MIN_CROP_FRACTION)
        x1 = int(rx * frame_w)
        y1 = int(ry * frame_h)
        x2 = int((rx + rw) * frame_w)
        y2 = int((ry + rh) * frame_h)
        if x2 - x1 < 8 or y2 - y1 < 8:
            continue  # crop too small to help
        crop = frame[y1:y2, x1:x2]
        crops.append((rx, ry, rw, rh))
        # Use the actual integer crop bounds when mapping detections back.
        rx, ry = x1 / frame_w, y1 / frame_h
        rw, rh = (x2 - x1) / frame_w, (y2 - y1) / frame_h
        try:
            crop_detections = detector.detect_frame(crop, confidence=crop_confidence)
        except Exception:
            logger.debug(
                "Region-boost detector failed for crop "
                "normalized=(x=%.4f,y=%.4f,w=%.4f,h=%.4f) "
                "pixels=(x1=%d,y1=%d,x2=%d,y2=%d)",
                rx,
                ry,
                rw,
                rh,
                x1,
                y1,
                x2,
                y2,
                exc_info=True,
            )
            continue  # a bad crop must never break the whole detection cycle
        mapped = list(_mapped_crop_boxes(crop_detections, (rx, ry, rw, rh)))
        people = [(box, float(det.get("confidence") or 0.0)) for det, box, _cut in mapped if _is_person(det)]
        for det, box, cut_off in mapped:
            found = {
                **det,
                "box": {key: round(value, 4) for key, value in box.items()},
                "region_boost": True,
                "detector_pass": "region_boost",
            }
            if not _is_person(det):
                # How much of a person the same close-up saw there (see
                # ``overlap_suppression.covering_animal``).
                found["_zoomed_person"] = max((score for other, score in people if _boxes_touch(box, other)), default=0.0)
            score = float(det.get("confidence") or 0.0)
            if confidence is not None and crop_confidence != confidence and score < confidence:
                faint_detections.append({
                    **found, "reason": f"Below the detection minimum ({score:.2f} < {confidence:.2f})",
                })
            else:
                (cut_off_detections if cut_off else merged).append(found)
    result = _dedup_by_iou(merged, iou_dedup) if len(merged) > len(base_detections) else list(base_detections)
    # Crops do not overlap like tiles do, so half an object can be all there is
    # to see of it. Keep it unless another box already shows that object.
    for det in sorted(cut_off_detections, key=lambda item: float(item.get("confidence") or 0.0), reverse=True):
        if not _covered_by_another(det, result):
            result.append(det)
    if faint is not None:
        # Not a weaker view of something already found or already listed.
        for det in sorted(faint_detections, key=lambda item: float(item.get("confidence") or 0.0), reverse=True):
            if not _covered_by_another(det, result + faint):
                faint.append(det)
    return result if len(merged) > len(base_detections) or cut_off_detections else base_detections


def region_boost_enabled(live_settings: dict[str, Any]) -> bool:
    """Resolve the ``object_detection_region_boost`` toggle (default off)."""
    from app.utils import normalize_bool_setting
    return normalize_bool_setting(live_settings.get("object_detection_region_boost"), False)


# --- Tiled / sliced inference (SAHI-style) --------------------------------
# Overlap between adjacent tiles (fraction of a tile), so a subject straddling a
# tile boundary still lands whole inside at least one tile.
_TILE_OVERLAP = 0.2
# Tile detections larger than this fraction of the frame are dropped: tiling
# exists to recover SMALL subjects, and a large object is expected to be caught
# by the full-frame pass -- keeping big tile boxes would just fragment/duplicate
# it. This is intentionally unchanged pending labeled evidence: dropping a
# large tile box can be a false negative if the full-frame pass misses it, so
# detect_with_tiling logs every drop for diagnosis rather than changing recall
# speculatively.
_MAX_TILE_DET_AREA_FRAC = 0.1


def parse_tile_grid(value: Any) -> tuple[int, int] | None:
    """Parse the ``object_detection_tiling`` setting to ``(cols, rows)`` or None.

    Accepts ``'off'`` / '' / falsy -> None (disabled) and ``'CxR'`` (e.g.
    ``'3x3'``, ``'3x2'``) -> ``(C, R)`` within 1..6 with at least one axis > 1.
    Anything unrecognised -> None.
    """
    text = str(value if value is not None else "").strip().lower()
    if text in {"", "off", "false", "0", "none", "disabled"}:
        return None
    if "x" in text:
        try:
            cols_s, rows_s = text.split("x", 1)
            cols, rows = int(cols_s), int(rows_s)
        except ValueError:
            return None
        if 1 <= cols <= 6 and 1 <= rows <= 6 and (cols > 1 or rows > 1):
            return (cols, rows)
    return None


def tiling_grid(live_settings: dict[str, Any]) -> tuple[int, int] | None:
    """Resolve the configured tiling grid, or None when tiling is off."""
    return parse_tile_grid(live_settings.get("object_detection_tiling"))


def _tile_boxes(cols: int, rows: int, overlap: float) -> list[tuple[float, float, float, float]]:
    """Normalized ``(x, y, w, h)`` tiles covering the frame in a ``cols x rows``
    grid, each expanded by ``overlap`` on every side and clamped to [0, 1]."""
    tile_w = 1.0 / cols
    tile_h = 1.0 / rows
    over_x = tile_w * overlap
    over_y = tile_h * overlap
    boxes: list[tuple[float, float, float, float]] = []
    for row in range(rows):
        for col in range(cols):
            x = max(0.0, col * tile_w - over_x)
            y = max(0.0, row * tile_h - over_y)
            w = min(1.0, (col + 1) * tile_w + over_x) - x
            h = min(1.0, (row + 1) * tile_h + over_y) - y
            boxes.append((x, y, w, h))
    return boxes


def detect_with_tiling(
    detector: Any,
    frame: Any,
    base_detections: list[dict[str, Any]],
    *,
    cols: int,
    rows: int,
    confidence: float | None = None,
    overlap: float = _TILE_OVERLAP,
    max_det_area_frac: float = _MAX_TILE_DET_AREA_FRAC,
    iou_dedup: float = 0.5,
) -> list[dict[str, Any]]:
    """Run the detector on every tile of a ``cols x rows`` grid (regardless of
    motion) and merge the small-object detections back into ``base_detections``.

    Unlike the motion-region boost, this covers the WHOLE frame every cycle, so
    it recovers small subjects that are stationary (or wherever motion never
    fired). Large tile detections are dropped (see ``_MAX_TILE_DET_AREA_FRAC``)
    to avoid fragmenting an object the full-frame pass already caught, and so
    are objects cut off by a tile's edge. Safe to
    call unconditionally; a per-tile failure is skipped."""
    if frame is None or not hasattr(detector, "detect_frame"):
        return base_detections
    if not (hasattr(frame, "shape") and getattr(frame, "ndim", 0) == 3):
        return base_detections

    frame_h, frame_w = frame.shape[:2]
    merged = list(base_detections)
    for tx, ty, tw, th in _tile_boxes(cols, rows, overlap):
        x1 = int(tx * frame_w)
        y1 = int(ty * frame_h)
        x2 = int((tx + tw) * frame_w)
        y2 = int((ty + th) * frame_h)
        if x2 - x1 < 8 or y2 - y1 < 8:
            continue
        crop = frame[y1:y2, x1:x2]
        tx, ty = x1 / frame_w, y1 / frame_h
        tw, th = (x2 - x1) / frame_w, (y2 - y1) / frame_h
        try:
            tile_detections = detector.detect_frame(crop, confidence=confidence)
        except Exception:
            logger.debug(
                "Tiled detector failed for tile "
                "normalized=(x=%.4f,y=%.4f,w=%.4f,h=%.4f) "
                "pixels=(x1=%d,y1=%d,x2=%d,y2=%d)",
                tx,
                ty,
                tw,
                th,
                x1,
                y1,
                x2,
                y2,
                exc_info=True,
            )
            continue
        for det, box, cut_off in _mapped_crop_boxes(tile_detections, (tx, ty, tw, th)):
            tile_area_frac = box['width'] * box['height']
            if tile_area_frac > max_det_area_frac:
                logger.debug(
                    "Dropping large tiled detection "
                    "tile=(x=%.4f,y=%.4f,w=%.4f,h=%.4f) "
                    "detection_area_frac=%.4f threshold=%.4f",
                    tx,
                    ty,
                    tw,
                    th,
                    tile_area_frac,
                    max_det_area_frac,
                )
                continue  # large object -> leave it to the full-frame pass
            if cut_off:
                # Tiles overlap, so a small object cut by one tile's edge is
                # whole in its neighbour. The cut-off half is a poor box of it.
                continue
            merged.append({
                **det,
                "box": {key: round(value, 4) for key, value in box.items()},
                "tiled": True,
                "detector_pass": "tile",
            })
    return _dedup_by_iou(merged, iou_dedup) if len(merged) > len(base_detections) else base_detections
