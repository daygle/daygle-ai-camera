"""Live-snapshot rendering helpers.

``render_live_snapshot_jpeg_overlay`` is pure: it takes JPEG bytes plus
detections and returns annotated JPEG bytes. It uses inline ``cv2`` /
``numpy`` imports and holds no module-level state.
"""

from __future__ import annotations

from typing import Any

from app.detection_status import GENERIC_TRIGGER_LABELS


def _box_overlap_ratio(outer: Any, inner: Any) -> float:
    """Return the intersection area as a fraction of ``outer``'s area."""
    if not isinstance(outer, dict) or not isinstance(inner, dict):
        return 0.0
    try:
        ox = float(outer.get('x') or 0)
        oy = float(outer.get('y') or 0)
        ow = max(0.0, float(outer.get('width') or 0))
        oh = max(0.0, float(outer.get('height') or 0))
        ix = float(inner.get('x') or 0)
        iy = float(inner.get('y') or 0)
        iw = max(0.0, float(inner.get('width') or 0))
        ih = max(0.0, float(inner.get('height') or 0))
    except (TypeError, ValueError):
        return 0.0
    outer_area = ow * oh
    if outer_area <= 0 or iw <= 0 or ih <= 0:
        return 0.0
    intersection = max(0.0, min(ox + ow, ix + iw) - max(ox, ix)) * max(0.0, min(oy + oh, iy + ih) - max(oy, iy))
    return intersection / outer_area


def filter_object_priority_detections(
    detections: list[dict[str, Any]],
    *,
    min_motion_overlap: float = 0.15,
) -> list[dict[str, Any]]:
    """Hide generic motion overlays when a concrete object explains them.

    Motion remains a useful fallback: a motion box is removed only when its
    changed-pixel region overlaps a concrete object box. Unrelated motion boxes
    remain visible, and this helper affects rendering only (not motion alerts or
    recording decisions).
    """
    if not detections:
        return detections
    try:
        threshold = min(1.0, max(0.0, float(min_motion_overlap)))
    except (TypeError, ValueError):
        threshold = 0.15
    object_boxes = [
        detection.get('box')
        for detection in detections
        if isinstance(detection, dict)
        and detection.get('box')
        and str(detection.get('label') or '').strip().lower() not in GENERIC_TRIGGER_LABELS
        and not detection.get('motion_event')
    ]
    if not object_boxes:
        return detections
    return [
        detection
        for detection in detections
        if not (
            isinstance(detection, dict)
            and (
                detection.get('motion_event')
                or str(detection.get('label') or '').strip().lower() == 'motion'
            )
            and any(_box_overlap_ratio(detection.get('box'), object_box) >= threshold for object_box in object_boxes)
        )
    ]


SNAPSHOT_THUMB_MAX_WIDTH = 416

# Overlay palette, written as RGB hex values to match the web overlay
# (web/overlay.js MOTION_OVERLAY_COLOR / OVERLAY_LABEL_BACKGROUND) but converted
# to BGR, because cv2 interprets color tuples as (blue, green, red) on the BGR
# frames this module draws on.
_OVERLAY_BOX_BGR = (163, 230, 73)  # #49e6a3 teal accent
_OVERLAY_LABEL_BG_BGR = (19, 11, 7)  # #070b13 dark navy
_OVERLAY_BASE_HEIGHT = 720  # the picture height the line and label sizes were chosen for


def _hex_to_bgr(color: Any) -> tuple[int, int, int] | None:
    """``#rrggbb`` -> cv2 ``(b, g, r)``; ``None`` for anything else."""
    text = str(color or '').strip()
    if len(text) != 7 or not text.startswith('#'):
        return None
    try:
        red, green, blue = (int(text[i:i + 2], 16) for i in (1, 3, 5))
    except ValueError:
        return None
    return (blue, green, red)


def _box_color_bgr(detection: dict[str, Any], box_colors: dict[str, str]) -> tuple[int, int, int]:
    """The BGR colour to draw ``detection`` in: the operator's per-label
    colour (Objects page) for an object, else the default teal. Motion boxes
    use the reserved ``motion`` entry (Objects page, Motion Box Colour); other
    generic trigger labels always keep the default."""
    label = str(detection.get('label') or '').strip().lower()
    if detection.get('motion_event') is True or label == 'motion':
        return _hex_to_bgr(box_colors.get('motion')) or _OVERLAY_BOX_BGR
    if not label or label in GENERIC_TRIGGER_LABELS:
        return _OVERLAY_BOX_BGR
    return _hex_to_bgr(box_colors.get(label)) or _OVERLAY_BOX_BGR


def _default_box_colors() -> dict[str, str]:
    # Imported lazily so this module stays importable (and its pure helpers
    # testable) without pulling in the settings/runtime-config stack.
    try:
        from app.object_settings import overlay_box_colors
        return overlay_box_colors()
    except Exception:  # noqa: BLE001  # pragma: no cover - settings unavailable mid-startup
        return {}


def overlay_detection_rows(detections: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Normalize detections into the shape the JPEG overlay draws.

    Accepts both payload shapes: capture-time detections (coordinates nested
    under ``box``) and the flat ``x``/``y``/``width``/``height`` columns the
    event API returns. Only label/confidence/box/motion_event survive, which is
    what makes a capture-time thumbnail and an on-the-fly render of the same
    event draw the exact same boxes - the alert_matched/alert_triggered flags
    carried by capture-time rows would otherwise make the two paths disagree.
    """
    rows: list[dict[str, Any]] = []
    for detection in detections or []:
        box = detection.get('box') or {}
        # ``box`` coordinates win; fall back to the flat columns. Inlined (no
        # per-detection closure) so this stays cheap on the per-frame path and
        # cannot late-bind the loop variables.
        coords = {}
        for name in ('x', 'y', 'width', 'height'):
            value = box.get(name)
            coords[name] = detection.get(name) if value is None else value
        rows.append({
            'label': detection.get('label'),
            'confidence': detection.get('confidence'),
            'box': coords,
            'motion_event': detection.get('motion_event', False),
        })
    return rows


def reclassified_snapshot_detections(detections: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Return the current display rows if capture-time labels have changed."""
    relabeled = [index for index, row in enumerate(detections) if row.get('ai_status') == 'reclassified']
    if not relabeled:
        return None

    # A verifier can see the already confirmed person in a crop around a
    # mislabeled feature of that person. Hide only the resulting duplicate
    # in the snapshot. Keep ordinary overlapping boxes and the saved verdicts.
    rows_with_boxes = overlay_detection_rows(detections)
    confirmed_with_boxes = [
        overlay for row, overlay in zip(detections, rows_with_boxes, strict=True)
        if row.get('ai_status') == 'confirmed'
    ]
    hidden = set()
    for index in relabeled:
        candidate = rows_with_boxes[index]
        for existing in confirmed_with_boxes:
            if candidate['label'] != existing['label']:
                continue
            coverage = _box_overlap_ratio(candidate['box'], existing['box'])
            reverse = _box_overlap_ratio(existing['box'], candidate['box'])
            if (coverage >= 0.55 and reverse <= 0.25) or (coverage >= 0.9 and reverse >= 0.9):
                hidden.add(index)
                break
    return [row for index, row in enumerate(detections) if index not in hidden]


def build_event_thumbnail(image_bytes: bytes, detections: list[dict[str, Any]] | None) -> bytes | None:
    """Render the gallery thumbnail for a captured frame, or ``None``.

    Called ONCE at capture time so ``GET /api/events/{id}/snapshot?thumb=1``
    can serve a stored file instead of decoding, annotating and re-encoding the
    full-resolution frame per gallery row. The pipeline is deliberately the
    same one the endpoint runs (same overlay rows, same box priority filter,
    same downscale), so a stored thumbnail is visually identical to what an
    on-the-fly render would have produced.

    Returns ``None`` when the frame cannot be rendered (no ``cv2``, undecodable
    bytes) so callers skip the file entirely - storing the untouched
    full-resolution frame as a "thumbnail" would only double the disk cost, and
    the endpoint still falls back to rendering on the fly.
    """
    thumb = render_live_snapshot_jpeg_overlay(
        image_bytes,
        filter_object_priority_detections(overlay_detection_rows(detections)),
        max_width=SNAPSHOT_THUMB_MAX_WIDTH,
    )
    return None if thumb is image_bytes else thumb


def render_live_snapshot_jpeg_overlay(
    image_bytes: bytes,
    detections: list[dict[str, Any]],
    *,
    max_width: int | None = None,
    box_colors: dict[str, str] | None = None,
) -> bytes:
    """Return the frame with detection boxes drawn on it.

    ``box_colors`` maps a label to a ``#rrggbb`` box colour; when omitted the
    operator's per-label colours from the Objects settings are used (motion
    boxes use the ``motion`` entry). Labels without a colour draw in the
    default teal.

    ``max_width`` downscales the frame before the boxes are drawn, so a
    thumbnail request decodes and encodes exactly once and ships a fraction of
    the bytes (the Snapshots gallery renders 208px-wide thumbs from
    full-resolution frames). Box coordinates are normalized, so the overlay
    lands correctly at any size. Callers that want the original frame pass
    nothing.
    """
    detections = filter_object_priority_detections(detections)
    # Nothing to draw AND nothing to resize: hand the original bytes back so
    # the common case never pays for a decode/encode round trip.
    if not detections and not max_width:
        return image_bytes
    import cv2
    import numpy as np
    data = np.frombuffer(image_bytes, dtype=np.uint8)
    try:
        image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    except cv2.error:
        # cv2 RAISES on an empty buffer and returns None on a malformed one;
        # either way there is no frame to draw on or shrink.
        return image_bytes
    if image is None:
        return image_bytes
    if box_colors is None:
        box_colors = _default_box_colors() if detections else {}
    height, width = image.shape[:2]
    if max_width and width > max_width:
        scale = max_width / width
        image = cv2.resize(
            image,
            (int(max_width), max(1, int(round(height * scale)))),
            interpolation=cv2.INTER_AREA,
        )
        height, width = image.shape[:2]
    # A 4K picture is shown shrunk, so a fixed line and label would all but
    # vanish on it. Pictures up to 720p keep the original size.
    size = max(1.0, min(width, height) / _OVERLAY_BASE_HEIGHT)
    line = max(2, round(2 * size))
    for detection in detections:
        if not isinstance(detection, dict):
            continue
        if detection.get('alert_matched') is False and detection.get('alert_triggered') is False:
            continue
        try:
            box = detection.get('box') or {}
            x = int(max(0, min(1, float(box.get('x') or 0))) * width)
            y = int(max(0, min(1, float(box.get('y') or 0))) * height)
            box_width = int(max(0.001, min(1, float(box.get('width') or 0))) * width)
            box_height = int(max(0.001, min(1, float(box.get('height') or 0))) * height)
            x2 = min(width - 1, x + box_width)
            y2 = min(height - 1, y + box_height)
            # Same underscore-strip as the SVG renderer so snapshot JPEG labels
            # match the email/push title case (``Cat_Meow`` -> ``Cat Meow``).
            label = str(detection.get('label') or 'object').replace('_', ' ').title()
            confidence = round(float(detection.get('confidence') or 0) * 100)
        except (AttributeError, TypeError, ValueError):
            # One malformed row (junk confidence, non-numeric box) must not turn
            # the whole snapshot render into a 500 - skip just that box.
            continue
        text = f'{label} {confidence}%'
        box_bgr = _box_color_bgr(detection, box_colors)
        cv2.rectangle(image, (x, y), (x2, y2), box_bgr, line)
        (text_width, text_height), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, 0.62 * size, line)
        text_y = max(round(22 * size), y - round(8 * size))
        # A box near the right edge keeps its whole label in the picture.
        text_x = max(0, min(x, width - 1 - text_width - round(10 * size)))
        cv2.rectangle(
            image, (text_x, text_y - text_height - round(8 * size)),
            (min(width - 1, text_x + text_width + round(10 * size)), text_y + round(4 * size)), _OVERLAY_LABEL_BG_BGR, -1,
        )
        cv2.putText(image, text, (text_x + round(5 * size), text_y), cv2.FONT_HERSHEY_SIMPLEX, 0.62 * size, box_bgr, line, cv2.LINE_AA)
    ok, encoded = cv2.imencode('.jpg', image, [int(cv2.IMWRITE_JPEG_QUALITY), 88])
    return encoded.tobytes() if ok else image_bytes
