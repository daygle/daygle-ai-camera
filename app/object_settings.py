"""Per-label still / moving object-detection filtering.

The ONNX detector (Layer 2) reports any object it can recognise, whether the
subject is walking down the drive or parked in it. This module lets an
operator say, per object label, whether detections should count for **moving**
subjects only, **still** subjects only, or both.

How "moving" is decided
-----------------------
Every detection cycle already computes the Layer-1 motion diff mask
(background subtraction, ~320x240 thumbnail). A detection whose bounding box
overlaps a meaningful fraction of changed pixels is classified ``moving``;
one that does not is ``still``. A subject that has stopped is absorbed into
the background model over ``1 / motion_background_alpha`` frames, so a parked
car naturally reads as *still*; a subject that keeps moving lands on fresh
pixels every frame and stays *moving*.

The mask alone is not the whole story: a large stationary box contains lots of
non-subject pixels (road, fence, foliage behind the car), so unrelated
background change inside the box can cross the moving threshold and make a
parked car read as *moving* for stretches. When the object tracker has enough
history on a track, its **net box displacement across recent cycles overrides
the mask**: a track whose box has stayed put is ``still`` regardless of what
the pixels inside it are doing, and a track that has swept across the frame is
``moving`` even when the mask is quiet or unavailable. The mask remains the
sole signal until the track has accumulated enough cycles
(``_TRACK_DISPLACEMENT_MIN_AGE``), so brand-new tracks and single-frame
detections behave exactly as before.

When no diff mask is available (periodic scan on a quiet frame, first frame
after a camera (re)connect, or a motion-gate error) the detection is
classified ``still``: no pixel change was measured, so treating it as a still
subject is the correct semantic. The one-frame transient on a brand-new
camera self-corrects on the next cycle.

Scope
-----
The filter applies to **object** detections only (Layer 2 / YOLO output).
Per-zone **motion** rules (Layer 3) are a separate pixel-diff axis and are
never filtered here, so a "car moving only" setting does not silence a
"motion in the driveway" zone rule.

Settings are stored in the database (setting key ``objects``) as::

    {
        "default_mode": "moving",               # moving | any | still
        "labels": {"person": "still"},         # optional per-label overrides
        "group_modes": {"animal": "moving"},   # optional per-group overrides
        "still_alerts": {"package": 10},       # label -> minutes (0/absent = off)
        "box_colors": {"person": "#ff5a5f"},   # label -> overlay box colour
        "group_box_colors": {"animal": "#fbbf24"},  # group -> overlay box colour
    }

A label without an override falls back to ``default_mode``; the default for
``default_mode`` is ``moving`` so a fresh install only counts moving subjects
(choose ``any`` to restore the historical moving-or-still behaviour).

Still-dwell alerts
------------------
``still_alerts`` adds a second, independent axis: alert when a label has been
detected **continuously still** for at least N minutes -- a package left in
view, a pet that has settled down, a car parked in the frame. The signal is the
same Layer-1 background-absorption classification the filter uses: once a
subject stops moving, its pixels stop changing and it reads as ``still`` every
cycle. The dwell tracker watches that classification across cycles; when the
streak reaches the threshold it emits a dwell alert (event + recording + in-app
alert), once per streak. If the subject moves again or leaves the frame, the
streak resets and a fresh streak can alert again later.
"""

from __future__ import annotations

import logging
import math
import re
import time
from typing import Any

import app.state as _state
from app.label_groups import cached_label_groups
# Shared rather than copied: the tuning constants above are duplicated per
# module on purpose, but this is logic with real branches and two copies of it
# would drift. app.box_geometry is deliberately free of app dependencies.
from app.box_geometry import EXTENT_CONTAINMENT, extent_unstable as _extent_unstable
from app.object_tracking import TRACK_DISPLACEMENT_HISTORY
from app.runtime_config import cached_snapshot
from app.zone_schema import canonical_label

logger = logging.getLogger('daygle.ai.detection')

# Detection-behavior modes.
MODE_ANY = 'any'      # moving and still
MODE_MOVING = 'moving'  # only when the object's pixels are changing (default)
MODE_STILL = 'still'    # only when the object's pixels are not changing

VALID_MODES: frozenset[str] = frozenset({MODE_ANY, MODE_MOVING, MODE_STILL})

# Per-label overlay box colours are stored as lowercase ``#rrggbb`` - the
# value an ``<input type="color">`` produces, and one both the canvas overlay
# and the cv2 snapshot renderer can draw without further parsing.
_BOX_COLOR_RE = re.compile(r'^#[0-9a-f]{6}$')

# Still-dwell alert bounds (minutes). A value below the floor is treated as
# off; the cap keeps a silly 10,000-minute streak from being persisted.
_STILL_ALERT_MIN_MINUTES = 1
_STILL_ALERT_MAX_MINUTES = 1440

# A detection counts as "moving" when at least this fraction of its box's
# pixels are flagged as changed in the motion thumbnail. The box is tight
# around the subject, so a genuinely moving subject fills a large share of it;
# a still subject (absorbed into the background) has ~0. The absolute-pixel
# floor below keeps a lone noise pixel from flipping a huge box.
_MOVING_BOX_FRACTION = 0.01
_MOVING_MIN_CHANGED_PIXELS = 2
# Noise floor for SMALL boxes. 1% of a small box is under one pixel, so the
# 2-pixel floor alone let two stray changed pixels (a swaying branch, night
# sensor noise) call a distant parked car "moving" and pass a Moving Only rule
# (event 62053: a ~17x6-cell car box flipped while its box never moved). A
# genuinely moving subject changes most of its box, so a small box needs
# ``_MOVING_SMALL_BOX_PIXELS`` changed pixels - or, for a box too tiny to hold
# that many, ``_MOVING_TINY_BOX_FRACTION`` of it. Boxes large enough that 1%
# already exceeds the floor are unaffected.
_MOVING_SMALL_BOX_PIXELS = 6
_MOVING_TINY_BOX_FRACTION = 0.25


def _moving_pixels_required(region_cells: int) -> int:
    """Changed pixels a box of ``region_cells`` mask cells needs to read moving."""
    small_box_floor = min(_MOVING_SMALL_BOX_PIXELS, math.ceil(region_cells * _MOVING_TINY_BOX_FRACTION))
    return max(_MOVING_MIN_CHANGED_PIXELS, small_box_floor, math.ceil(region_cells * _MOVING_BOX_FRACTION))


# Track-displacement override of the mask verdict (see module docstring). The
# tracker annotates each detection with ``track_displacement``: the net
# normalized box motion (center translation OR the box's own growth/shrink)
# across its recent history, or ``None`` while
# the track is too young to trust. A displacement of a hundredth of the frame
# (~13 px at 720p, ~6 px at 320-wide detector input) is well above detector
# box jitter for a parked subject and far below any real traverse, so the
# override only fires on clear-cut cases and the mask keeps everything else.
_TRACK_DISPLACEMENT_STILL = 0.01
# A single cycle-to-cycle box step -- center move or growth -- that cannot be
# detector jitter on a stationary box (that wobble is well under 1% of the
# frame). Used only for age-2 tracks, before the windowed displacement is
# available.
_TRACK_STEP_MOVING = 0.03
_TRACK_DISPLACEMENT_MIN_AGE = 3
# Until a track has a full history window (``TRACK_DISPLACEMENT_HISTORY``
# sightings) its displacement compares only a few boxes - at age 3, one against
# two - so a single box redrawn a little differently reads as motion (recording
# 65902: the corner of a parked van, taken for a person, one box ~20% shorter,
# displacement 0.028, not one changed pixel in the box). A young track that
# moved less than this share of its own larger side is therefore moving only if
# pixels in its box changed too. Further than that is no redraw: a distant cat
# walks its own length in a few cycles while changing too few pixels to count.
_TRACK_YOUNG_MOVE_BOX_SHARE = 0.5
# A young track's one-cycle step below this is detector jitter on a
# stationary box (that wobble is well under 1% of the frame, see
# ``_TRACK_STEP_MOVING``); at or above it the box really moved, and the mask
# says whether the subject did.
_TRACK_STEP_MIN_MOVE = _TRACK_DISPLACEMENT_STILL
# ...but never more than this share of the box's own smaller side. Detector
# jitter is a few source pixels - 5-9% of a 45 px box - while a distant cat
# that size walking 10 px a cycle moves over a fifth of its own width (a real
# yolo11n run: 3.5%-wide cat, 0.8% steps, read still on its second sighting
# under the plain 1% floor). Boxes 5% of the frame or larger keep the floor.
_TRACK_STEP_MIN_MOVE_BOX_SHARE = 0.2
# A subject stepping out from behind something (see ``_emerging``): its box
# must have grown by this factor, and this share of the newly covered area must
# be changed pixels. A real subject changes most of what it uncovers; a parked
# car's box redrawn larger over its unchanged body changes next to none.
_EMERGING_MIN_GROWTH = 1.2
_EMERGING_CHANGED_SHARE = 0.25
# Detector box-size jitter as a fraction of the box's own larger side. Edge
# jitter grows with the box, so a fixed threshold on an absolute size change is
# size-dependent: a large parked box (a car close to the lens) crosses it while
# a small one does not. A real depth-axis subject and the detector noise both
# scale with the box, so the scale term is measured and thresholded in RELATIVE
# units. Mirrors ``TRACK_SIZE_JITTER_FRACTION`` in app/object_tracking.py.
_TRACK_SIZE_JITTER_FRACTION = 0.05
# Converts a RELATIVE size change into the units ``_TRACK_STEP_MOVING`` uses, so
# ``_TRACK_SIZE_JITTER_FRACTION`` of growth in one cycle is exactly one step
# threshold. This is the same conversion the windowed path applies, at that
# path's own (3x more conservative) threshold, preserving the deliberate
# difference: one cycle of measurement is noisier than eight.
_TRACK_SIZE_REFERENCE = _TRACK_STEP_MOVING / _TRACK_SIZE_JITTER_FRACTION
# Edge jitter is a few source pixels whatever the box size, so on a SMALL box it
# is a large relative change: a distant parked car's box (5% of the frame wide)
# wobbled 0.0539 -> 0.0514, ~5% "growth" that read as an approaching subject on
# its second sighting (event 62053). A one-cycle size change below this many
# frame units is jitter, not a subject approaching or receding.
_TRACK_MIN_SIZE_STEP = 0.005


def normalize_mode(value: Any, default: str = MODE_ANY) -> str:
    """Coerce a raw mode to one of ``any`` / ``moving`` / ``still``."""
    text = str(value or '').strip().lower()
    return text if text in VALID_MODES else default


def _explicit_mode(value: Any) -> str | None:
    """A raw mode kept only when it is one of the valid modes, else ``None``.

    Unlike ``normalize_mode`` this does NOT coerce junk to a default: an
    empty/unparseable/unknown mode yields ``None`` so the caller can drop the
    entry entirely rather than persist a spurious default-valued override.
    """
    text = str(value or '').strip().lower()
    return text if text in VALID_MODES else None


def normalize_object_settings(value: Any) -> dict[str, Any]:
    """Validate + canonicalise a raw ``objects`` setting dict.

    Tolerates ``None`` (returns the defaults), a partial dict, unknown mode
    strings, and junk labels; every returned mode is one of ``any`` /
    ``moving`` / ``still``.
    """
    if not isinstance(value, dict):
        return {
            'default_mode': MODE_MOVING,
            'labels': {},
            'group_modes': {},
            'still_alerts': {},
            'box_colors': {},
            'group_box_colors': {},
        }
    default_mode = normalize_mode(value.get('default_mode'), MODE_MOVING)
    labels: dict[str, str] = {}
    raw_labels = value.get('labels')
    if isinstance(raw_labels, dict):
        for raw_label, raw_mode in raw_labels.items():
            label = canonical_label(raw_label)
            mode = _explicit_mode(raw_mode)
            # Keep every explicit, valid override -- INCLUDING one that equals
            # the default. With group modes sitting between the per-label and
            # default layers, an explicit mode that matches the default is not
            # redundant: it overrides a covering group's non-default mode back
            # to that value (e.g. default=moving, animal=still, then an
            # explicit cat=moving to keep cats moving). Only invalid/empty
            # modes are dropped, so they never become a spurious override.
            if label and mode is not None:
                labels[label] = mode
    group_modes: dict[str, str] = {}
    raw_group_modes = value.get('group_modes')
    if isinstance(raw_group_modes, dict):
        for raw_group, raw_mode in raw_group_modes.items():
            group = canonical_label(raw_group)
            mode = _explicit_mode(raw_mode)
            # Keep explicit group modes even when equal to the default: a more
            # specific group overriding a broader one back to the default value
            # (animal=still + pet=moving) is the whole point of overlapping
            # groups, so collapsing pet=moving would defeat it.
            if group and mode is not None:
                group_modes[group] = mode
    still_alerts: dict[str, int] = {}
    raw_still = value.get('still_alerts')
    if isinstance(raw_still, dict):
        for raw_label, raw_minutes in raw_still.items():
            label = canonical_label(raw_label)
            if not label:
                continue
            minutes = _normalize_still_alert_minutes(raw_minutes)
            if minutes is not None:
                still_alerts[label] = minutes
    box_colors: dict[str, str] = {}
    raw_colors = value.get('box_colors')
    if isinstance(raw_colors, dict):
        for raw_label, raw_color in raw_colors.items():
            label = canonical_label(raw_label)
            color = normalize_box_color(raw_color)
            if label and color is not None:
                box_colors[label] = color
    group_box_colors: dict[str, str] = {}
    raw_group_colors = value.get('group_box_colors')
    if isinstance(raw_group_colors, dict):
        for raw_group, raw_color in raw_group_colors.items():
            group = canonical_label(raw_group)
            color = normalize_box_color(raw_color)
            if group and color is not None:
                group_box_colors[group] = color
    normalized = {
        'default_mode': default_mode,
        'labels': labels,
        'group_modes': group_modes,
        'still_alerts': still_alerts,
        'box_colors': box_colors,
        'group_box_colors': group_box_colors,
    }
    return normalized


def normalize_box_color(value: Any) -> str | None:
    """Return ``value`` as a lowercase ``#rrggbb`` colour, or ``None``.

    Accepts the 3-digit shorthand (``#f00``) and a missing ``#``; anything
    else (names, ``rgb()``, junk) is rejected so it never reaches a renderer.
    """
    text = str(value or '').strip().lower()
    if text and not text.startswith('#'):
        text = '#' + text
    if re.fullmatch(r'#[0-9a-f]{3}', text):
        text = '#' + ''.join(ch * 2 for ch in text[1:])
    return text if _BOX_COLOR_RE.match(text) else None


def overlay_box_colors(
    settings: dict[str, Any] | None = None,
    groups: dict[str, Any] | None = None,
) -> dict[str, str]:
    """The effective per-label overlay box colours (``label -> #rrggbb``).

    Same precedence as detection modes: a label's own colour wins; otherwise
    the colour of the most specific object group containing it (fewest
    members, ties alphabetical); otherwise no entry, so the renderer uses its
    built-in default. Group colours are expanded to their member labels here,
    so renderers only ever look a detection's label up in one flat map.
    Never raises: a settings lookup failure yields no overrides.
    """
    if settings is None:
        try:
            settings = effective_object_settings()
        except Exception:  # noqa: BLE001  # pragma: no cover - defensive; DB may be mid-startup
            return {}
    if not isinstance(settings, dict):
        return {}
    resolved: dict[str, str] = {}
    group_colors = settings.get('group_box_colors')
    if isinstance(group_colors, dict) and group_colors:
        if groups is None:
            try:
                groups = cached_label_groups()
            except Exception:  # noqa: BLE001  # pragma: no cover - defensive
                groups = {}
        covering: list[tuple[int, str, str]] = []
        for group, color in group_colors.items():
            members = groups.get(group)
            if members:
                covering.append((len(members), group, color))
        # Apply the broadest groups first so a more specific group's colour
        # overwrites them for shared members.
        covering.sort(key=lambda item: (item[0], item[1]), reverse=True)
        for _size, group, color in covering:
            for member in groups[group]:
                resolved[str(member)] = color
    colors = settings.get('box_colors')
    if isinstance(colors, dict):
        resolved.update(colors)
    return resolved


def _normalize_still_alert_minutes(value: Any) -> int | None:
    """Coerce a raw still-alert threshold to whole minutes, or ``None`` if off."""
    try:
        minutes = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(minutes) or minutes < _STILL_ALERT_MIN_MINUTES:
        return None
    minutes = int(round(minutes))
    return max(_STILL_ALERT_MIN_MINUTES, min(_STILL_ALERT_MAX_MINUTES, minutes))


def effective_object_settings() -> dict[str, Any]:
    """The runtime ``objects`` settings (database override + defaults)."""
    return cached_snapshot(_state.database, 'objects', _build_effective_object_settings)


def _build_effective_object_settings() -> dict[str, Any]:
    raw = None
    db = _state.database
    if db is not None:
        try:
            raw = db.get_setting('objects')
        except Exception:  # noqa: BLE001  # pragma: no cover - defensive; DB may be mid-startup
            raw = None
    return normalize_object_settings(raw)


_MODE_LABELS = {MODE_ANY: 'Moving & Still', MODE_MOVING: 'Moving Only', MODE_STILL: 'Still Only'}


def motion_mode_label(mode: str) -> str:
    """The Objects page's name for a detection mode (for diagnostics text)."""
    return _MODE_LABELS.get(mode, str(mode))


def motion_mode_for_label(
    label: Any,
    settings: dict[str, Any] | None = None,
) -> str:
    """Resolve the effective detection mode for one detection label.

    Precedence: an explicit per-label override wins; otherwise the most
    specific covering object group's mode (see ``_group_mode_for_label``);
    otherwise the global ``default_mode`` applies; anything unset resolves to
    ``moving`` (the default).
    """
    resolved = settings if settings is not None else effective_object_settings()
    default_mode = normalize_mode(resolved.get('default_mode'), MODE_MOVING)
    canonical = canonical_label(label)
    # Faces default to "moving and still": someone standing still facing a
    # camera is exactly the case face detection/recognition exists for, yet
    # under the global moving-only default their background-absorbed pixels
    # classify as "still" and every face would be silently dropped. An
    # explicit per-label override (Face Recognition page) still wins.
    if canonical == 'face':
        labels = resolved.get('labels')
        if isinstance(labels, dict) and 'face' in labels:
            return normalize_mode(labels['face'], MODE_ANY)
        return MODE_ANY
    labels = resolved.get('labels')
    if isinstance(labels, dict) and canonical and canonical in labels:
        return normalize_mode(labels[canonical], default_mode)
    # Group overrides are independent of the per-label map. Partial settings
    # supplied by API callers commonly omit ``labels`` entirely; that must not
    # disable a valid group mode.
    group_mode = _group_mode_for_label(canonical, resolved, default_mode) if canonical else None
    if group_mode is not None:
        return group_mode
    return default_mode


def _group_mode_for_label(
    label: str,
    resolved: dict[str, Any],
    default_mode: str,
) -> str | None:
    """Resolve a detection label's mode via the groups that contain it.

    Returns ``None`` when no covering group has an explicit mode (the caller
    falls back to the default). A label inside several groups with different
    modes resolves to the most specific group (fewest members - the tightest
    umbrella); ties break alphabetically so the result is deterministic.
    """
    group_modes = resolved.get('group_modes')
    if not isinstance(group_modes, dict) or not group_modes:
        return None
    groups = cached_label_groups()
    covering: list[tuple[int, str, str]] = []
    for group, raw_mode in group_modes.items():
        members = groups.get(group)
        if members is None or label not in members:
            continue
        covering.append((len(members), group, raw_mode))
    if not covering:
        return None
    covering.sort(key=lambda item: (item[0], item[1]))
    return normalize_mode(covering[0][2], default_mode)


def _normalize_threshold_map(value: Any) -> dict[str, int]:
    """Normalize a raw ``{label: minutes}`` still-alert map."""
    if not isinstance(value, dict):
        return {}
    thresholds: dict[str, int] = {}
    for raw_label, raw_minutes in value.items():
        label = canonical_label(raw_label)
        if not label:
            continue
        minutes = _normalize_still_alert_minutes(raw_minutes)
        if minutes is not None:
            thresholds[label] = minutes
    return thresholds


def object_detection_allowed_during_camera_motion(
    detection: dict[str, Any],
    settings: dict[str, Any] | None = None,
) -> bool:
    """Return whether a recognized object may alert while PTZ is active.

    PTZ invalidates image-space moving/still evidence, so only labels configured
    for both states (``any``) are safe to alert. This preserves object
    recognition during a pan without pretending a Moving Only or Still Only
    rule can be classified from a moving camera.
    """
    return motion_mode_for_label(detection.get('label'), settings) == MODE_ANY


def still_alert_thresholds(settings: dict[str, Any] | None = None) -> dict[str, int]:
    """The effective per-label still-alert thresholds (``label -> minutes``).

    Only labels with a real threshold are included; everything else has no
    still-alert and never participates in dwell tracking. Accepts either a
    full ``objects`` settings dict (reads its ``still_alerts`` key) or a raw
    ``{label: minutes}`` map, so callers on the hot path can pass the already
    resolved thresholds back in.
    """
    resolved = settings if settings is not None else effective_object_settings()
    raw = resolved.get('still_alerts') if isinstance(resolved, dict) else None
    return _normalize_threshold_map(raw)


def update_still_dwell_alerts(
    camera_id: str,
    detections: list[dict[str, Any]],
    still_alerts: dict[str, Any] | None = None,
    *,
    now: float | None = None,
    camera_motion: bool = False,
) -> list[dict[str, Any]]:
    """Advance still-dwell streaks and return detections that just crossed theirs.

    A label with a threshold in ``still_alerts`` starts a streak the first
    cycle it is detected **still** (``motion_state == 'still'`` -- its pixels
    have stopped changing, i.e. it has been absorbed into the background
    model). Every later cycle that still detects the label as still extends the
    streak; the cycle that first exceeds ``N`` minutes emits one dwell alert
    detection (with ``still_alert`` / ``still_alert_minutes`` flags). The
    streak is dropped as soon as a cycle no longer reports the label as still
    (it moved, left the frame, or fell below the detector), so the next still
    run starts from zero and can alert again.

    ``camera_motion=True`` (PTZ/ego-motion) turns the whole update into a
    pause: the camera cannot see the subject, so no streak can cross its
    threshold -- and, crucially, the absence of still detections is NOT
    evidence that any streak broke (the subject did not move; the camera
    did). Streaks are preserved untouched for that cycle and resume on the
    first clear one, with elapsed wall-clock time counting through the pause.
    A subject that genuinely left during the motion still resets on the first
    clear empty cycle, exactly like the no-motion path.

    Dwell alerts are **label-level**: two still packages of the same class
    share one streak, so the first to cross the threshold fires the alert.
    Per-streak fire-once semantics are enforced with an ``alerted`` flag, so a
    subject that stays still for an hour alerts once, not every cycle.

    Returns the newly-crossed dwell detections (usually zero or one per label),
    copied from the underlying detection so the box/confidence still describe
    the object at alert time.
    """
    if still_alerts is None:
        thresholds = still_alert_thresholds()
    else:
        thresholds = _normalize_threshold_map(still_alerts)
    if not thresholds:
        return []
    if camera_motion:
        # PTZ/ego-motion: the camera cannot see the subject, so this cycle is
        # neither evidence that a streak crossed its threshold nor that it
        # broke. Preserve every streak untouched and resume on the first clear
        # cycle; a subject that really left or moved resets then (the clear
        # cycle no longer reports it still). Without this pause, a 0.4s PTZ
        # nudge or one auto-tracking pan wiped every long-dwell streak to
        # zero because the empty candidate list hit the reset loop.
        return []
    ts = time.time() if now is None else float(now)
    with _state._still_dwell_lock:
        per_camera = _state._still_dwell.setdefault(str(camera_id), {})
        # An empty cycle (no still detections at all -- the subject moved or
        # left an otherwise-empty frame) must still drop every existing streak,
        # so ``detections`` being empty falls through to the reset loop below
        # rather than short-circuiting and preserving a stale streak.
        if not detections and not per_camera:
            return []
        still_now: set[str] = set()
        emitted: list[dict[str, Any]] = []
        for detection in detections:
            if detection.get('motion_state') != MODE_STILL:
                continue
            label = canonical_label(detection.get('label'))
            if not label or label not in thresholds:
                continue
            minutes = thresholds[label]
            still_now.add(label)
            entry = per_camera.get(label)
            if entry is None:
                per_camera[label] = {'still_since': ts, 'alerted': False}
                continue
            if entry.get('alerted'):
                continue
            if ts - entry['still_since'] >= minutes * 60:
                entry['alerted'] = True
                emitted.append({
                    **detection,
                    'still_alert': True,
                    'still_alert_minutes': minutes,
                })
        # Any label whose still streak broke (absent this cycle, or detected
        # moving) starts over next time it is still again.
        for label in list(per_camera):
            if label not in still_now:
                del per_camera[label]
        return emitted


def _step_components(detection: dict[str, Any]) -> tuple[float, float] | None:
    """``(center_step, size_step)`` between a track's last two sightings.

    Both in normalized frame units comparable to ``_TRACK_STEP_MOVING``: the
    larger-axis box-center move, and the box's own growth/shrink in relative
    units (see ``_TRACK_SIZE_REFERENCE``). ``(0.0, 0.0)`` when the two
    sightings disagree about box shape while one sits inside the other -- the
    same object drawn at two extents, not motion. None without two centers.

    The scale half is what catches a subject walking toward the camera (or a
    car driving away from it) between its first and second sighting: such a box
    translates almost not at all, so a center-only step reads as no step at
    all and the age-2 bias would call a plainly approaching person still."""
    current, previous = detection.get('track_center'), detection.get('track_prev_center')
    try:
        center_step = max(abs(float(current[0]) - float(previous[0])), abs(float(current[1]) - float(previous[1])))
    except (TypeError, ValueError, IndexError):
        return None
    current_box, previous_box = detection.get('track_box'), detection.get('track_prev_box')
    if current_box is None or previous_box is None:
        return center_step, 0.0
    try:
        current_size = max(float(current_box[2]), float(current_box[3]))
        previous_size = max(float(previous_box[2]), float(previous_box[3]))
    except (TypeError, ValueError, IndexError):
        return center_step, 0.0
    # The same object drawn at two extents is not motion: a roof-only box
    # inside a whole-vehicle box moves the centre by far more than the step
    # threshold, so without this a parked car is read as moving on its second
    # sighting and survives a Moving Only rule.
    if _extent_unstable(tuple(current_box[:4]), tuple(previous_box[:4])):
        return 0.0, 0.0
    mean_size = (current_size + previous_size) / 2.0
    # Thresholded in RELATIVE units, so a small object's identical relative
    # growth is not silently discarded and a large parked box cannot clear an
    # absolute bar on detector drift alone.
    size_change = abs(current_size - previous_size)
    if mean_size <= 0.0 or size_change < _TRACK_MIN_SIZE_STEP:
        return center_step, 0.0
    return center_step, (size_change / mean_size) * _TRACK_SIZE_REFERENCE


def _size_step(detection: dict[str, Any]) -> float:
    """How much a track's larger side changed since its last sighting, in frame units."""
    current, previous = detection.get('track_box'), detection.get('track_prev_box')
    try:
        return abs(max(float(current[2]), float(current[3])) - max(float(previous[2]), float(previous[3])))
    except (TypeError, ValueError, IndexError):
        return 0.0


def _step_floor(detection: dict[str, Any]) -> float:
    """The one-cycle step below which a young track has not moved (see
    ``_TRACK_STEP_MIN_MOVE``), scaled down for a small box."""
    box = detection.get('track_box')
    try:
        # The smaller side: on a 16:9 frame a 45x54 px cat is 0.035 wide but
        # 0.075 tall in normalized units, and a sideways step is measured
        # against the width.
        size = min(float(box[2]), float(box[3]))
    except (TypeError, ValueError, IndexError):
        return _TRACK_STEP_MIN_MOVE
    return min(_TRACK_STEP_MIN_MOVE, max(0.0, size) * _TRACK_STEP_MIN_MOVE_BOX_SHARE) if size > 0 else _TRACK_STEP_MIN_MOVE


def _emerging(detection: dict[str, Any], diff_mask: Any) -> bool:
    """Whether a tracked box grew out of its previous outline into changed pixels.

    A subject stepping out from behind a bush or a car is drawn as a growing
    box anchored to the occluder's edge: the old box nested inside the new
    one, which is exactly the "same object at another extent" shape that
    reads still (a parked car redrawn roof-only, then whole). What separates
    them is the newly covered area: the emerging subject has just changed
    those pixels, while a redrawn parked car's extra body is background. So
    a box that grew within an extent pair is moving when that new area alone
    holds enough changed pixels.
    """
    current, previous = detection.get('track_box'), detection.get('track_prev_box')
    if diff_mask is None or current is None or previous is None or detection.get('_light_only'):
        return False
    try:
        cx, cy, cw, ch = (float(value) for value in current[:4])
        px, py, pw, ph = (float(value) for value in previous[:4])
    except (TypeError, ValueError, IndexError):
        return False
    if pw <= 0 or ph <= 0 or cw * ch <= pw * ph * _EMERGING_MIN_GROWTH:
        return False
    # The old box must sit (almost) inside the new one: it grew out of its
    # outline rather than moving somewhere else.
    overlap = (max(0.0, min(cx + cw, px + pw) - max(cx, px))
               * max(0.0, min(cy + ch, py + ph) - max(cy, py)))
    if overlap < pw * ph * EXTENT_CONTAINMENT:
        return False
    try:
        import numpy as np
        mask = np.asarray(diff_mask)
        if mask.ndim != 2 or mask.size == 0:
            return False
        height, width = mask.shape

        def cells(x: float, y: float, w: float, h: float) -> tuple[int, int, int, int]:
            return (int(round(max(0.0, min(1.0, x)) * width)), int(round(max(0.0, min(1.0, y)) * height)),
                    int(round(max(0.0, min(1.0, x + w)) * width)), int(round(max(0.0, min(1.0, y + h)) * height)))

        x1, y1, x2, y2 = cells(cx, cy, cw, ch)
        if x2 <= x1 or y2 <= y1:
            return False
        grown = np.ones((y2 - y1, x2 - x1), dtype=bool)
        ox1, oy1, ox2, oy2 = cells(px, py, pw, ph)
        grown[max(0, oy1 - y1):max(0, oy2 - y1), max(0, ox1 - x1):max(0, ox2 - x1)] = False
        new_cells = int(grown.sum())
        if new_cells == 0:
            return False
        changed = int((mask[y1:y2, x1:x2] & grown).sum())
        return changed >= max(_moving_pixels_required(new_cells), math.ceil(new_cells * _EMERGING_CHANGED_SHARE))
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - unexpected mask/box shapes
        logger.debug('Unexpected error checking an emerging box: %s', exc)
        return False


def _could_be_redraw(detection: dict[str, Any], displacement: float) -> bool:
    """Whether a moving-sized displacement may just be a still box redrawn: a
    track without a full history window yet, moved by little for its size (see
    ``_TRACK_YOUNG_MOVE_BOX_SHARE``). While light passes over it, any track: the
    detector redraws a parked object as the light changes."""
    box = detection.get('track_box')
    try:
        # Sightings the displacement was measured over: not ``track_age``, which
        # carries on through a camera pan while the box history starts again.
        sightings = int(detection.get('_track_history') or TRACK_DISPLACEMENT_HISTORY)
        size = max(float(box[2]), float(box[3]))
        # The displacement scores growth relative to the box, so a small box
        # redrawn a few pixels shorter exceeds any share of its own size: the
        # corner of a parked car, taken for a cat, alerted that way.
        moved = min(displacement, float(detection.get('_track_shift', displacement)))
    except (TypeError, ValueError, IndexError):
        return False
    young = sightings < TRACK_DISPLACEMENT_HISTORY or bool(detection.get('_light_only'))
    return young and moved < size * _TRACK_YOUNG_MOVE_BOX_SHARE


def classify_motion_state(
    detection: dict[str, Any],
    diff_mask: Any,
    track_displacement: float | None = None,
) -> tuple[str, str]:
    """Classify one detection as ``moving`` or ``still``, and say on what basis.

    Returns ``(state, basis)``; ``basis`` names the evidence that decided it:
    ``displacement`` (the tracker's box history), ``track_step`` (a young
    track's last step), ``mask`` (changed pixels in the box), ``emerging`` (a
    box that grew out of its last outline into changed pixels, see
    ``_emerging``), ``light`` (the pixels changed, but only because light fell on
    them) or ``no_mask`` (no pixel change measured). It is stamped on detections as
    ``motion_basis`` so a wrong verdict can be traced afterwards.

    ``diff_mask`` is the boolean (HxW) changed-pixel thumbnail from
    ``detect_frame_motion`` (or ``None`` when no change was measured / the
    mask is unavailable). ``None`` maps to ``still``: no pixel change was
    measured, so the subject is treated as still (see module docstring).

    ``track_displacement`` is the tracker's net normalized box motion
    for this detection's track -- the larger of box-center translation and box
    growth, so a subject approaching the camera (whose center barely moves while
    its box grows) counts as moving too (``None`` while the track is too young
    to trust). When the tracker has enough history it OVERRIDES the mask verdict:
    a stationary track is ``still`` even if background change inside its large
    box crosses the mask threshold (the parked-car flap), and a traversing
    track is ``moving`` even when the mask reads quiet - except a short move of
    a young track, which the mask must back up (see ``_could_be_redraw``). The
    mask is the sole signal for a first-seen detection.
    """
    if detection.get('track_id') is not None and _emerging(detection, diff_mask):
        return MODE_MOVING, 'emerging'
    if track_displacement is not None:
        try:
            if float(track_displacement) <= _TRACK_DISPLACEMENT_STILL:
                return MODE_STILL, 'displacement'
            if diff_mask is not None and _could_be_redraw(detection, float(track_displacement)):
                return _mask_motion_state(detection, diff_mask)
            return MODE_MOVING, 'displacement'
        except (TypeError, ValueError):
            pass  # corrupt annotation -> fall through to mask classification
    else:
        # A track that has PERSISTED (seen 2+ cycles) but is not yet old enough
        # for a trustworthy displacement: bias it to STILL rather than trust the
        # very sensitive pixel mask (``moving`` on ~1% of the box changing).
        # Otherwise a parked car whose large box catches a passing car's pixels
        # reads ``moving`` during the maturity window and a Moving Only rule
        # alerts on it. Once the track accrues ``_TRACK_DISPLACEMENT_MIN_AGE``
        # cycles the displacement override above takes over and genuine motion
        # is classified normally.
        #
        # The age>=2 floor is essential: a brand-new detection (age 1) has no
        # temporal evidence, and a FAST car opens a new age-1 track every cycle
        # (it moves too far to IoU-match its own prior box), so biasing age-1 to
        # still would drop a fast car under Moving Only forever. Age-1 (and
        # untracked) detections therefore keep the mask verdict -- a fast car's
        # box is full of changed pixels and reads moving, exactly as before.
        try:
            track_age = int(detection.get('track_age') or 0)
        except (TypeError, ValueError):
            track_age = 0
        if detection.get('track_id') is not None and 2 <= track_age < _TRACK_DISPLACEMENT_MIN_AGE:
            # Exception: a track whose box clearly changed since its first
            # sighting is not a flapping parked car. The tracker matches a
            # walking subject by its motion once its box no longer overlaps the
            # previous one, so without this the second sighting of every walker
            # would be dropped under Moving Only.
            components = _step_components(detection)
            # Below the jitter floor the box has not moved: still, whatever
            # the mask says (the parked-car flap). Between the floor and the
            # step threshold it has plainly moved, just slowly - a cat walking
            # at 2% of the frame per cycle - so the mask decides, as it did on
            # the first sighting. Holding it still dropped a slow subject on
            # its second sighting under Moving Only: its box blinked off the
            # live view and a confirmation window had to wait for age 3.
            if components is None or max(components) < _step_floor(detection):
                return MODE_STILL, 'track_step'
            if max(components) < _TRACK_STEP_MOVING:
                return _mask_motion_state(detection, diff_mask)
            # A box that GREW or shrank (a subject approaching or receding) is
            # moving, whether or not it also translated. A box that only
            # TRANSLATED is not proof on its own: an id swapped between two
            # adjacent parked cars translates too (event 47935), so the mask
            # decides it as it would a first sighting - a walker's box is full
            # of changed pixels, a parked car's is not.
            # Growth is relative to the box, so on a small one a redraw of a
            # few pixels gets here too (see ``_TRACK_YOUNG_MOVE_BOX_SHARE``):
            # unless the box moved or changed size by a full step of the
            # frame, the mask decides that as well when there is one.
            if components[1] >= _TRACK_STEP_MOVING and (
                diff_mask is None or components[0] >= _TRACK_STEP_MOVING
                or _size_step(detection) >= _TRACK_STEP_MOVING
            ):
                return MODE_MOVING, 'track_step'
    return _mask_motion_state(detection, diff_mask)


def _mask_motion_state(detection: dict[str, Any], diff_mask: Any) -> tuple[str, str]:
    """Moving or still from the changed pixels inside the box (see
    ``classify_motion_state``); ``no_mask`` when no change was measured, ``light``
    when a passing light explains it."""
    if diff_mask is None:
        return MODE_STILL, 'no_mask'
    if detection.get('_light_only'):  # see detection_motion.mark_light_only_changes
        return MODE_STILL, 'light'
    box = detection.get('box')
    if not isinstance(box, dict):
        return MODE_STILL, 'mask'
    try:
        import numpy as np
        mask = np.asarray(diff_mask)
        if mask.ndim != 2 or mask.size == 0:
            return MODE_STILL, 'mask'
        height, width = mask.shape
        try:
            x = float(box.get('x') or 0.0)
            y = float(box.get('y') or 0.0)
            w = float(box.get('width') or 0.0)
            h = float(box.get('height') or 0.0)
        except (TypeError, ValueError):
            return MODE_STILL, 'mask'
        # Map the normalised box onto the thumbnail grid. Clamp so a
        # degenerate box can never produce an empty/NaN slice.
        x1 = int(round(max(0.0, min(1.0, x)) * width))
        y1 = int(round(max(0.0, min(1.0, y)) * height))
        x2 = int(round(max(0.0, min(1.0, x + max(0.0, w))) * width))
        y2 = int(round(max(0.0, min(1.0, y + max(0.0, h))) * height))
        x1, x2 = min(x1, width), max(min(x2, width), min(x1, width))
        y1, y2 = min(y1, height), max(min(y2, height), min(y1, height))
        if x2 <= x1 or y2 <= y1:
            return MODE_STILL, 'mask'
        region = mask[y1:y2, x1:x2]
        if region.size == 0:
            return MODE_STILL, 'mask'
        changed = int(region.sum())
        return (MODE_MOVING if changed >= _moving_pixels_required(int(region.size)) else MODE_STILL), 'mask'
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - unexpected mask/box shapes
        logger.debug('Unexpected error classifying detection motion state: %s', exc)
        return MODE_STILL, 'mask'


def detection_has_changed_pixels(detection: dict[str, Any], diff_mask: Any) -> bool:
    """Whether enough of the picture changed inside the detection's box to call it moving."""
    return _mask_motion_state(detection, diff_mask)[0] == MODE_MOVING


def detection_motion_state(
    detection: dict[str, Any],
    diff_mask: Any,
    track_displacement: float | None = None,
) -> str:
    """Classify one detection as ``moving`` or ``still`` (see
    :func:`classify_motion_state`, which also reports the basis)."""
    return classify_motion_state(detection, diff_mask, track_displacement)[0]


def _resolved_motion_state(detection: dict[str, Any], diff_mask: Any) -> str:
    """Reuse a detection's already-stamped ``motion_state`` or classify it.

    The moving/still verdict is a pure function of the box, the diff mask, and
    the track displacement, so once ``annotate_motion_states`` has stamped it we
    return the stamp instead of repeating the per-box numpy work. Detections
    that reach these helpers without a stamp (standalone/test callers) classify
    exactly as before.
    """
    existing = detection.get('motion_state')
    if existing in (MODE_MOVING, MODE_STILL, 'unknown'):
        return existing
    return detection_motion_state(detection, diff_mask, detection.get('track_displacement'))


def annotate_motion_states(
    detections: list[dict[str, Any]],
    diff_mask: Any,
    *,
    camera_motion: bool = False,
) -> list[dict[str, Any]]:
    """Classify and stamp ``motion_state`` on each detection ONCE per cycle.

    ``filter_detections_by_motion_mode`` and ``still_dwell_candidates`` both need
    the moving/still verdict, and both run on the same pre-filter list. Calling
    this first lets each read the stamp (via ``_resolved_motion_state``) instead
    of re-running the mask classification, so the per-box numpy work happens a
    single time. It drops nothing and returns annotated copies; during camera
    motion every detection is stamped ``unknown`` (matching the filter's own
    PTZ branch), which needs no classification at all.
    """
    if not detections:
        return detections
    if camera_motion:
        return [{**detection, 'motion_state': 'unknown', 'camera_motion': True} for detection in detections]
    annotated = []
    for detection in detections:
        state, basis = classify_motion_state(detection, diff_mask, detection.get('track_displacement'))
        annotated.append({**detection, 'motion_state': state, 'motion_basis': basis})
    return annotated


def filter_detections_by_motion_mode(
    detections: list[dict[str, Any]],
    diff_mask: Any,
    settings: dict[str, Any] | None = None,
    *,
    camera_motion: bool = False,
) -> list[dict[str, Any]]:
    """Drop detections whose label's mode does not allow their motion state.

    Each surviving detection is annotated with ``motion_state`` (``moving`` /
    ``still``) so overlays and status payloads can tag how it was classified.
    The annotation is applied even when no label is restricted -- an ``any``
    configuration returns everything, but every detection still carries its
    classification so the live view and timeline can show it. Motion-zone
    detections never pass through this filter and stay untagged.

    The filter reads the tracker's per-detection ``track_displacement``
    annotation when it is present (the production pipeline stamps it by
    running tracking before this filter): a stationary track's history
    overrides the mask verdict, and detections without the annotation classify
    from the mask exactly as before.

    Fast path: when no label is restricted and there is no diff mask, no pixel
    change was measured so every detection is ``still`` by definition; the
    annotation is stamped without per-box numpy work. The fast path also
    honours a displacement override, since a track that has swept the frame is
    ``moving`` even with no mask available this cycle.
    """
    if not detections:
        return detections
    # During PTZ/ego-motion, image-space displacement and local pixel masks are
    # not evidence of object movement. Keep detections visible for diagnostics,
    # but mark their state unknown so the alert/record path can reject them.
    if camera_motion:
        return [{**detection, 'motion_state': 'unknown', 'camera_motion': True} for detection in detections]
    resolved = settings if settings is not None else effective_object_settings()
    restricted_labels: set[str] = set()
    for detection in detections:
        label = canonical_label(detection.get('label'))
        if not label:
            continue
        # ``face`` resolves to "moving and still" unless the Faces page sets an
        # explicit mode (see motion_mode_for_label): a person sitting still
        # facing the camera is the primary face-alert case, so the global
        # moving-only default must not drop it.
        if motion_mode_for_label(label, resolved) != MODE_ANY:
            restricted_labels.add(label)
    if not restricted_labels and diff_mask is None:
        return [
            {**detection, 'motion_state': _resolved_motion_state(detection, None)}
            for detection in detections
        ]

    filtered: list[dict[str, Any]] = []
    for detection in detections:
        label = canonical_label(detection.get('label'))
        mode = motion_mode_for_label(label, resolved) if label else MODE_ANY
        state = _resolved_motion_state(detection, diff_mask)
        # ``_settled``: an animal seen walking in, now sitting (app.settled_animals).
        if mode == MODE_ANY or mode == state or (mode == MODE_MOVING and detection.get('_settled')):
            filtered.append({**detection, 'motion_state': state})
    return filtered


def still_dwell_candidates(
    detections: list[dict[str, Any]],
    diff_mask: Any,
    settings: dict[str, Any] | None = None,
    *,
    camera_motion: bool = False,
) -> list[dict[str, Any]]:
    """Still detections for still-alert labels, ignoring the moving/still filter.

    The dwell tracker (``update_still_dwell_alerts``) can only advance a streak
    for a label it sees classified ``still`` this cycle. But
    ``filter_detections_by_motion_mode`` runs first and, under the default
    ``moving`` mode, DROPS every still detection -- so a label left on the
    default would never accrue a streak and its configured "still for N minutes"
    alert would silently never fire. Still-dwell alerts are an independent axis
    (see the module docstring), so this selects the still detections for labels
    that actually have a threshold, straight from the pre-filter detection list,
    annotated ``motion_state='still'``. The caller feeds these to the dwell
    tracker so the alert works regardless of the label's detection mode, while
    the normal alert/record pipeline keeps honouring "Moving Only".

    The tracker's ``track_displacement`` annotation is honoured here too, so a
    parked car accrues its dwell streak from the track history even when the
    mask inside its large box misreads background motion as "moving".

    Returns an empty list when nothing has a still-alert threshold, so the hot
    path skips all per-box classification work in the common case.
    """
    if not detections or camera_motion:
        return []
    resolved = settings if settings is not None else effective_object_settings()
    thresholds = still_alert_thresholds(resolved)
    if not thresholds:
        return []
    candidates: list[dict[str, Any]] = []
    for detection in detections:
        label = canonical_label(detection.get('label'))
        if not label or label not in thresholds:
            continue
        if _resolved_motion_state(detection, diff_mask) == MODE_STILL:
            candidates.append({**detection, 'motion_state': MODE_STILL})
    return candidates
