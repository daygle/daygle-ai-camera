"""Live-detection state helpers extracted from ``app/main.py`` (Phase-26).

The four helpers shipped here cluster around the **live-detection monitor's
in-memory bookkeeping** that runs once per active camera:

- the per-camera detection-history deques (``live_detection_history`` +
  ``live_detection_history_lock``) under Phase-26 ownership,
- the per-camera adaptive-background motion model
  (``_frame_motion_prev`` + ``_frame_motion_last_frame`` + striped locks + ``_frame_motion_error_cameras``)
  + the four tuning constants (``_MOTION_PIXEL_THRESHOLD`` /
  ``_MOTION_GATE_FRACTION`` / ``_MOTION_SCALE_FRACTION`` /
  ``_MOTION_BACKGROUND_ALPHA``) and the two frame-size constants
  (``app.state._MOTION_FRAME_W`` / ``app.state._MOTION_FRAME_H``) as fallback-only
  defaults; live camera cycles pass an explicit camera-local size.

State PRIMITIVES themselves STAY on ``app.main`` (and continue to be
mutated there by the monitor loop + admin handlers); the new module
reaches them at call time via Pool C. This mirrors the precedent set
by :mod:`app.zone_schema` and :mod:`app.zone_detection` (both
``import app.main as main`` and dereference ``main.<attr>`` inside
their function bodies). It also keeps two cross-module consumers
working unchanged:

- :mod:`app.zone_detection` derives zone-pixel geometry from each returned
  mask's shape.
  The constants remain on ``app.state`` as defaults for standalone
  callers; live cycles carry the camera-local size into the engine.
- ``tests/test_api.py`` reaches ``main.live_detection_history`` /
  ``main.deque`` / ``main.build_track_from_live_history`` -
  Phase-26's Pool-A rebind wires these names onto main.py so the
  tests continue to work without import edits.

**Pool-A rebind (in ``app/main.py``):** ``detect_frame_motion``,
``record_live_detection_history`` and ``build_track_from_live_history``
are re-bound as ``main.<name>``.

**Pool-C reach into ``main`` (resolved at call time):**

- ``main.live_detection_history_lock`` -
  ``record_live_detection_history``, ``build_track_from_live_history``
- ``main.live_detection_history`` - same two
- ``app.state._frame_motion_locks`` - ``detect_frame_motion`` and maintenance locks
- ``main._frame_motion_prev`` - ``detect_frame_motion``
- ``main._frame_motion_last_frame`` - ``detect_frame_motion``
- ``main._frame_motion_last_gray`` - ``detect_frame_motion``
- ``main._frame_motion_error_cameras`` - ``detect_frame_motion``
- ``app.state._MOTION_FRAME_W`` / ``app.state._MOTION_FRAME_H`` -
  fallback dimensions when a standalone caller does not provide ``frame_size``
- ``main._MOTION_PIXEL_THRESHOLD`` / ``main._MOTION_GATE_FRACTION`` /
  ``main._MOTION_SCALE_FRACTION`` / ``main._MOTION_BACKGROUND_ALPHA`` -
  ``detect_frame_motion`` defaults (resolved at call time, not as
  default-arg expressions; see the note below)
- ``main.effective_live_config`` - ``record_live_detection_history``
  (sanity-resolves ``detection_history_minutes`` against the
  configured live settings; tests/callers pass ``live_config``
  kwargs explicitly so this fallback is purely defensive).

**Default-arg safety on ``detect_frame_motion``.** The original main.py
signature ``pixel_threshold=_MOTION_PIXEL_THRESHOLD`` (etc.) evaluated
the constant at function-DEFINITION time. Because ``detect_frame_motion``
is now defined inside ``app/detection_state.py`` which is imported during
the Phase-26 rebind loop - BEFORE main.py's body has executed the
``_MOTION_PIXEL_THRESHOLD`` constant assignment - the bare default
would resolve to ``NameError`` at import time. Following the
:mod:`app.zone_detection` precedent (``zone_motion_detections``) the
defaults become ``None`` and the function body resolves them against
``main._MOTION_*`` on each call. Real callers (``process_live_stream_alerts``)
already pass explicit kwargs, so behavior is unchanged for the hot path.
"""

from __future__ import annotations

import io
import logging
import time
from bisect import bisect_left, bisect_right
from contextlib import ExitStack, contextmanager
from collections import deque
from itertools import islice
from typing import Any

import app.state as _state
from app.box_geometry import box_tuple, extent_unstable
from app.config_facades import effective_live_config
from app.label_groups import cached_label_groups
from app.zone_schema import canonical_label


import cv2

_EXPECTED_MOTION_ERRORS = (ValueError, TypeError, MemoryError, OSError, cv2.error)

# Motion errors fail closed. A decode/processing failure is not evidence of
# movement: returning synthetic motion here lets a default motion rule pass and
# can create a recording of a static scene. The warning below identifies the
# bad-frame condition so the camera source can be repaired separately.


logger = logging.getLogger('daygle.ai.detection')
# Per-camera throttle for the motion-gate diagnostic line below (keeps a
# debug run from flooding the log at ~4 Hz per camera).
_motion_log_last_at: dict[str, float] = {}
_MOTION_LOG_INTERVAL = 5.0  # seconds


def clear_motion_log_throttle(camera_ids: set[str]) -> None:
    """Drop the per-camera motion-gate log throttle entries (camera removed)."""
    for camera_id in camera_ids:
        _motion_log_last_at.pop(camera_id, None)


def _history_entry(detection: dict[str, Any]) -> dict[str, Any]:
    """The compact box record one detection keeps in the history."""
    return {
        'label': detection.get('label'),
        'confidence': detection.get('confidence'),
        'box': detection.get('box'),
        **({'motion_state': detection['motion_state']} if detection.get('motion_state') in ('moving', 'still') else {}),
        **({'track_id': detection['track_id']} if isinstance(detection.get('track_id'), int) and detection['track_id'] > 0 else {}),
        **({'motion_fraction': detection['motion_fraction']} if isinstance(detection.get('motion_fraction'), (int, float)) else {}),
        # Why it was judged moving/still, and the tracker evidence behind
        # it, so a wrong verdict in a recording can be traced afterwards.
        **({'motion_basis': detection['motion_basis']} if isinstance(detection.get('motion_basis'), str) else {}),
        **({'track_age': detection['track_age']} if isinstance(detection.get('track_age'), int) else {}),
        **({'track_displacement': round(float(detection['track_displacement']), 4)} if isinstance(detection.get('track_displacement'), (int, float)) else {}),
        **({'confirmed_by': detection['confirmed_by']} if detection.get('confirmed_by') in ('confidence', 'group') else {}),
        **({'detector_pass': detection['detector_pass']}
           if detection.get('detector_pass') in ('full_frame', 'region_boost', 'tile') else {}),
        **{key: True for key in ('second_look', 'ai_near_miss') if detection.get(key) is True},
        # Drawn on playback only (a still object Moving Only dropped): never
        # counted as a kept detection, a clip label or the event's span.
        **({'display_only': True} if detection.get('display_only') else {}),
    }


def record_live_detection_history(
    camera_id: str,
    detections: list[dict[str, Any]],
    sample_ts: float | None = None,
    *,
    live_config: dict[str, Any] | None = None,
    dropped: list[dict[str, Any]] | None = None,
    ptz: dict[str, Any] | None = None,
) -> None:
    """Append one monitor cycle's detections to the camera's rolling history.

    ``sample_ts`` must be when the analyzed frame was CAPTURED, not when
    inference finished: tracks sliced from this history are replayed against
    the recorded video, and stamping at completion shifts every box late by
    the inference duration - the playback overlay then trails moving objects.

    Empty cycles are recorded too: a recording track sliced from the history
    needs "nothing in frame" samples so playback overlays clear when an object
    leaves instead of holding the last box.

    ``motion_state`` (when present) is preserved alongside label/confidence/box
    so tracks sliced from this history replay the moving/still tag on playback
    overlays. ``track_id`` rides along for the same reason: the overlay draws
    the stable id beside the label, so a person who walks through a group or a
    car that passes a parked one keeps its identity visible on playback.
    ``motion_fraction`` (a motion detection's changed-pixel share) rides along
    so playback reports it instead of the capped motion confidence.
    ``motion_basis``, ``track_age`` and ``track_displacement`` ride along as
    diagnostics: which evidence decided moving/still, and what it read.

    ``dropped`` are the detections this cycle's checks threw away, each with a
    ``reason``. They are kept apart from ``detections`` so playback overlays
    and every other consumer see exactly what they did before; the recording's
    detection log shows them, so a missed object can be explained.

    ``ptz`` is what PTZ auto-tracking decided this cycle (the status from
    ``app.ptz_tracking.update_auto_tracking``); the detection log shows it so
    an object left off centre can be explained too. Idle steps are not kept.
    Everything else is intentionally dropped -- the history is a compact box
    record, not a full detection dict."""
    sample = [_history_entry(detection) for detection in detections if isinstance(detection.get('box'), dict)]
    dropped_sample = [
        {**_history_entry(detection), 'reason': str(detection.get('reason') or 'Dropped')}
        for detection in dropped or []
        if isinstance(detection.get('box'), dict)
    ]
    if sample_ts is None:
        sample_ts = time.time()
    history_minutes = max(1, int((live_config or effective_live_config()).get('detection_history_minutes', 10)))
    history_maxlen = max(120, history_minutes * 120)
    with _state.live_detection_history_lock:
        history = _state.live_detection_history.get(camera_id)
        if history is None or history.maxlen != history_maxlen:
            history = deque(history or [], maxlen=history_maxlen)
            _state.live_detection_history[camera_id] = history
        ptz_note = _ptz_history_entry(ptz)
        if ptz_note:
            entry = (sample_ts, sample, dropped_sample, ptz_note)
        elif dropped_sample:
            entry = (sample_ts, sample, dropped_sample)
        else:
            entry = (sample_ts, sample)
        if history and sample_ts < history[-1][0]:
            # Capture timestamps can move backwards, for example when the
            # ingest clock is recalibrated. Keep the bisected history ordered.
            entries = list(history)
            entries.insert(bisect_right(entries, sample_ts, key=_history_sample_ts), entry)
            history = deque(entries, maxlen=history_maxlen)
            _state.live_detection_history[camera_id] = history
        else:
            history.append(entry)


_PTZ_HISTORY_KEYS = (
    'state', 'event', 'label', 'track_id', 'error', 'move', 'boost',
    'acquired', 'switched_from', 'lost_label', 'lost_track_id',
)


def _ptz_history_entry(status: Any) -> dict[str, Any] | None:
    """The compact auto-tracking record one cycle keeps, or None when idle."""
    if not isinstance(status, dict):
        return None
    if status.get('state') in (None, 'idle') and not status.get('event'):
        return None
    return {key: status[key] for key in _PTZ_HISTORY_KEYS if status.get(key) is not None}


def build_track_from_live_history(camera_id: str | None, start_ts: float, end_ts: float) -> list[dict[str, Any]] | None:
    """Slice the monitor's detection history into a clip-relative track.

    Returns ``[{"t": seconds_from_start, "detections": [...]}]`` or ``None``
    when the history has no samples inside the window (camera idle, monitor
    disabled, or the clip predates the in-memory history). A sample whose cycle
    threw detections away also carries ``"dropped": [...]`` (each with a
    ``reason``) for the recording's detection log, and one where PTZ
    auto-tracking was active carries ``"ptz": {...}`` (its decision).

    The history is append-ordered by capture timestamp, so the window is found
    with a bisect and only the matching slice is walked. The previous version
    copied the whole deque -- up to ``detection_history_minutes`` x 120 samples
    per camera -- on every playback request and then threw almost all of it
    away; a 15s clip needs a couple of dozen entries out of a couple of
    thousand."""
    if not camera_id or end_ts <= start_ts:
        return None
    with _state.live_detection_history_lock:
        history = _state.live_detection_history.get(str(camera_id))
        if not history:
            return None
        # bisect with a key avoids comparing the sample lists themselves. The
        # deque is mutated under this same lock by the monitor, so the bounds
        # cannot move between the two searches.
        first = bisect_left(history, start_ts, key=_history_sample_ts)
        last = bisect_right(history, end_ts, key=_history_sample_ts)
        track = [
            {
                't': round(item[0] - start_ts, 3),
                'detections': item[1],
                **({'dropped': item[2]} if len(item) > 2 and item[2] else {}),
                **({'ptz': item[3]} if len(item) > 3 and item[3] else {}),
            }
            for item in islice(history, first, last)
        ]
    return track or None


def _history_sample_ts(item: tuple[float, Any]) -> float:
    return item[0]


# A high fraction of changed pixels across the whole thumbnail is a useful,
# cheap PTZ signal: a pan/tilt moves the entire scene, unlike an ordinary
# subject. It is deliberately conservative and *always* requires persistence
# (``_CAMERA_MOTION_REQUIRED_FRAMES`` consecutive high-change frames) before it
# suppresses anything: a single ultra-high frame -- a truck passing close, an
# IR/exposure jump, a lightning flash -- is indistinguishable from ego-motion on
# one frame, and suppressing object alerts on it is the false positive to avoid.
# A genuine pan spans several frames and clears the threshold easily. Auto
# detection is also gated to PTZ/auto-track cameras at the call site; a fixed
# camera never pans, so a high-change frame there is a real subject or a
# lighting shift, and must never gate its object alerts.
_CAMERA_MOTION_FRACTION = 0.35
_CAMERA_MOTION_REQUIRED_FRAMES = 2
_CAMERA_MOTION_HOLD_SECONDS = 0.75
# The hold must also reach the NEXT analysed frame, or a pan seen on a slow
# cadence flickers: with frames 1 s apart a 0.75 s hold had always expired by
# the next frame, so a continuous pan was suppressed on every other frame only
# (and the background was re-learned mid-pan each time). The hold is therefore
# stretched to 1.5x the last gap between frames, up to this cap.
_CAMERA_MOTION_HOLD_GAP_FACTOR = 1.5
_CAMERA_MOTION_MAX_HOLD_SECONDS = 5.0
_CAMERA_MOTION_SETTLE_SECONDS = 1.5

def mark_camera_motion(camera_id: str, duration_seconds: float, *, reason: str = 'ptz_command') -> None:
    """Mark a camera as moving for an application-issued PTZ command.

    The extra settle interval covers frames arriving just after the motor stops;
    it also makes a dropped explicit ``stop`` harmless. Auto-tracking cameras
    are covered separately by :func:`update_camera_motion`.
    """
    try:
        duration = max(0.1, min(30.0, float(duration_seconds)))
    except (TypeError, ValueError):
        duration = 0.4
    until = time.monotonic() + duration + _CAMERA_MOTION_SETTLE_SECONDS
    with _state._camera_motion_lock:
        current = _state._camera_motion_state.setdefault(str(camera_id), {})
        # A new PTZ suppression window must not inherit stale frame-wide
        # evidence from before the command. Otherwise the first high-fraction
        # frame after the hold expires can immediately satisfy the persistence
        # threshold and re-trigger suppression.
        current['high_fraction_streak'] = 0
        current['command_until'] = max(float(current.get('command_until', 0.0)), until)
        current['reason'] = reason


def clear_camera_motion(camera_id: str) -> None:
    """End an application-issued PTZ motion command while retaining settle time."""
    with _state._camera_motion_lock:
        current = _state._camera_motion_state.setdefault(str(camera_id), {})
        current['command_until'] = time.monotonic() + _CAMERA_MOTION_SETTLE_SECONDS
        current['reason'] = 'ptz_settling'


def update_camera_motion(
    camera_id: str,
    raw_motion_fraction: float,
    *,
    allow_auto_detection: bool = True,
) -> dict[str, Any]:
    """Update and return the PTZ/camera-motion state for one analyzed frame.

    This is a suppression signal, not geometric compensation. When active,
    object movement is reported as ``unknown`` because image-space displacement
    cannot distinguish a moving object from a moving camera.

    ``allow_auto_detection`` gates the frame-wide global-motion heuristic: it is
    meaningful only for cameras that can move outside an app-issued command
    (PTZ / auto-track). Pass ``False`` for a fixed camera so a large close
    subject or a lighting shift never activates ego-motion suppression there;
    an app-issued ``mark_camera_motion`` window (``command_until``) is always
    honoured regardless, since that is a known commanded move.
    """
    try:
        fraction = float(raw_motion_fraction)
    except (TypeError, ValueError):
        fraction = 0.0
    now = time.monotonic()
    with _state._camera_motion_lock:
        current = _state._camera_motion_state.setdefault(str(camera_id), {})
        auto_was_active = now < float(current.get('auto_until', 0.0))
        was_active = now < float(current.get('command_until', 0.0)) or auto_was_active
        last_frame = current.get('last_frame_ts')
        current['last_frame_ts'] = now
        gap = now - float(last_frame) if last_frame is not None else 0.0
        hold = max(
            _CAMERA_MOTION_HOLD_SECONDS,
            min(_CAMERA_MOTION_MAX_HOLD_SECONDS, gap * _CAMERA_MOTION_HOLD_GAP_FACTOR),
        )
        if allow_auto_detection and fraction >= _CAMERA_MOTION_FRACTION:
            current['high_fraction_streak'] = int(current.get('high_fraction_streak', 0)) + 1
            # Always require persistence to START: a single high-change frame
            # is not distinguishable from a real subject, so only a run of
            # ``_CAMERA_MOTION_REQUIRED_FRAMES`` consecutive frames activates.
            # An active window is extended by every further high frame.
            if current['high_fraction_streak'] >= _CAMERA_MOTION_REQUIRED_FRAMES or auto_was_active:
                current['auto_until'] = now + hold
                current['reason'] = 'global_motion'
        else:
            current['high_fraction_streak'] = 0
        command_until = float(current.get('command_until', 0.0))
        auto_until = float(current.get('auto_until', 0.0))
        active = now < command_until or now < auto_until
        if active and not was_active:
            # The frame that activates suppression belongs to the camera-motion
            # window; do not carry its qualifying streak into the next window.
            current['high_fraction_streak'] = 0
        # A window that was active on the previous analysed frame and is not
        # now has just ended: the camera points somewhere new.
        ended = bool(current.get('last_active')) and not active
        current['last_active'] = active
        reason = current.get('reason')
        if not active and reason == 'global_motion':
            current['reason'] = None
        if not ended:
            return {
                'active': active,
                'reason': current.get('reason') if active else None,
                'motion_fraction': round(max(0.0, min(1.0, fraction)), 6),
            }
    # The window just ended. The motion background still describes the old
    # view and would take ~1/background_alpha frames to fade: re-learn it from
    # the next frame (the reconnect path), and treat this boundary frame, which
    # was diffed against the old view, as still moving. Cleared outside the
    # camera-motion lock so the two locks are never nested.
    clear_frame_motion_state(str(camera_id))
    return {
        'active': True,
        'reason': reason or 'camera_moved',
        'motion_fraction': round(max(0.0, min(1.0, fraction)), 6),
        'ended': True,
    }


def _box_iou(box_a: Any, box_b: Any) -> float:
    """Intersection-over-union of two normalized ``{x,y,width,height}`` boxes.

    Returns ``0.0`` when either box is missing/degenerate. Kept local to the
    confirmation gate so it stays self-contained; it mirrors the tracker's IoU
    but does not depend on the object-tracking module.
    """
    if not isinstance(box_a, dict) or not isinstance(box_b, dict):
        return 0.0
    try:
        ax1 = float(box_a.get('x') or 0.0)
        ay1 = float(box_a.get('y') or 0.0)
        ax2 = ax1 + max(0.0, float(box_a.get('width') or 0.0))
        ay2 = ay1 + max(0.0, float(box_a.get('height') or 0.0))
        bx1 = float(box_b.get('x') or 0.0)
        by1 = float(box_b.get('y') or 0.0)
        bx2 = bx1 + max(0.0, float(box_b.get('width') or 0.0))
        by2 = by1 + max(0.0, float(box_b.get('height') or 0.0))
    except (TypeError, ValueError):
        return 0.0
    ix1 = max(ax1, bx1)
    iy1 = max(ay1, by1)
    ix2 = min(ax2, bx2)
    iy2 = min(ay2, by2)
    iw = ix2 - ix1
    ih = iy2 - iy1
    if iw <= 0 or ih <= 0:
        return 0.0
    intersection = iw * ih
    union = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - intersection
    return intersection / union if union > 0 else 0.0


# How much a sighting under a different label of the same group (``animal``)
# must overlap a box to count as the same object for confirmation. Different
# labels never share a tracker id, so overlap is the only evidence; it is
# required even when the spatial lever is off, so a bird in one corner never
# confirms a dog in another.
GROUP_MATE_MIN_IOU = 0.3


def _group_mates(label: str) -> frozenset[str]:
    """Labels sharing a label group with ``label`` (``cat`` -> dog, bird...)."""
    mates: set[str] = set()
    for members in cached_label_groups().values():
        if label in members:
            mates.update(members)
    mates.discard(label)
    return frozenset(mates)


def confirm_object_detections(
    camera_id: str,
    detections: list[dict[str, Any]],
    *,
    required_frames: Any,
    window_frames: Any,
    location_iou: Any = 0.0,
    skip_confidence: Any = 0.0,
) -> list[dict[str, Any]]:
    """Temporal N-of-M confirmation gate for object detections.

    Suppresses a detection until its label has appeared in at least
    ``required_frames`` of the last ``window_frames`` detection *cycles* for
    this camera. This filters transient single-frame false positives (a
    flicker misread as a ``cat``) while letting a genuinely present object -- of
    any label -- through once it has persisted, so it applies uniformly to
    ``person``, ``car``, ``cat``, and every other class.

    The gate passes detections through when ``required_frames <= 1`` (the
    default), clearing any old confirmation history for this camera. The
    window counts detection cycles that actually ran inference (a
    quiet frame with no motion is skipped upstream and never reaches here), not
    wall-clock frames.

    Labels are compared case-insensitively on the raw detector label, matching
    what the downstream zone/alert pipeline consumes.

    ``location_iou`` (0.0 = off, the default) adds an optional *spatial*
    persistence requirement on top of the label count. When set above zero a
    detection is confirmed only if a same-label box overlapping its own box by
    at least this IoU has appeared in ``required_frames`` of the last
    ``window_frames`` cycles -- i.e. the object has to persist in roughly the
    *same place*, not merely produce the same label somewhere in frame. This
    targets noise sources whose false detections jump around the frame between
    cycles (rain and snow streaks, IR/low-light sensor noise, wind-blown
    foliage): a genuine cat/person barely moves at the 2-4 Hz detection cadence
    and clears the overlap easily, while a rain-ghost ``cat`` that lands in a
    different spot each cycle never accrues the spatial streak. A detection with
    no usable box, and the ``face`` label, bypass the spatial test and fall back
    to label-only confirmation.

    ``skip_confidence`` (0.0 = off, the default) lets a detection scoring at
    least this confidence through on first sight: false detections are almost
    always borderline, so a clear sighting need not wait a cycle (or be lost
    when the object is only in view for one). It is still recorded in the
    history, and borderline detections are gated as before. A detection let
    through only by it is marked ``confirmed_by: 'confidence'`` for the log.

    Sightings of the same object under another label of one of its label
    groups count too: at night an IR-lit cat can read as ``person``, then
    ``bird``, then ``dog`` on successive cycles, and no single label repeats.
    Such a sighting counts only when its box overlaps this one by
    ``GROUP_MATE_MIN_IOU`` (or ``location_iou`` if higher) or is the same
    object drawn at another extent. The detection keeps its own label, and
    one confirmed only this way is marked ``confirmed_by: 'group'``.
    """
    try:
        skip_at = float(skip_confidence or 0.0)
    except (TypeError, ValueError):
        skip_at = 0.0
    try:
        required = int(required_frames)
    except (TypeError, ValueError):
        required = 1
    if required <= 1:
        # Do not reuse sightings from before confirmation was disabled.
        with _state.live_detection_confirm_lock:
            _state.live_detection_confirm_history.pop(camera_id, None)
        return detections
    try:
        window = int(window_frames)
    except (TypeError, ValueError):
        window = required
    # A window smaller than the requirement can never confirm anything; clamp it
    # up so ``required`` of ``window`` is always satisfiable.
    window = max(required, window)
    try:
        loc_iou = float(location_iou)
    except (TypeError, ValueError):
        loc_iou = 0.0
    # Clamp to the same band the settings validator enforces. An IoU of exactly
    # 1.0 would demand a pixel-perfect box match every cycle (nothing would ever
    # confirm), so the spatial lever is capped well below that.
    loc_iou = min(0.9, max(0.0, loc_iou))

    # Each cycle stores ``label -> [boxes seen this cycle]``. The set of keys is
    # exactly the old per-cycle label set (so the label-count logic below is
    # unchanged), while the box lists power the optional spatial check.
    cycle_boxes: dict[str, list[dict[str, Any]]] = {}
    for detection in detections:
        label = canonical_label(detection.get('label'))
        if not label:
            continue
        boxes = cycle_boxes.setdefault(label, [])
        box = detection.get('box')
        if isinstance(box, dict):
            # The tracker id rides along so a moving object can confirm on
            # identity rather than overlap (see ``_spatially_confirmed``).
            track_id = detection.get('track_id')
            boxes.append({**box, '_track_id': track_id} if isinstance(track_id, int) and track_id > 0 else box)
    labels_now = set(cycle_boxes.keys())
    with _state.live_detection_confirm_lock:
        history = _state.live_detection_confirm_history.get(camera_id)
        if history is None or history.maxlen != window:
            # Preserve recent cycles when the operator resizes the window so a
            # setting change doesn't reset every camera's confirmation state.
            history = deque(history or [], maxlen=window)
            _state.live_detection_confirm_history[camera_id] = history
        history.append(cycle_boxes)
        history_cycles = list(history)
    counts: dict[str, int] = {}
    for cycle_labels in history_cycles:
        for label in cycle_labels:
            counts[label] = counts.get(label, 0) + 1
    confirmed = {label for label, count in counts.items() if count >= required}
    if labels_now and not confirmed:
        logger.debug(
            'Confirmation gate for camera %s holding %d detection(s) '
            '(need %d of last %d cycles): %s',
            camera_id, len(detections), required, window, sorted(labels_now),
        )

    def _spatially_confirmed(label: str, box: Any, track_id: Any = None) -> bool:
        """How many recent cycles hold a same-label box overlapping ``box``.

        A cycle also counts when its box is the same object drawn at a
        different EXTENT -- a roof-only box nested inside a whole-vehicle box
        scores IoU 0.163 even though nothing moved, so a spatial gate would
        reject the object every cycle and it would never confirm at all.

        It also counts when the tracker matched the same object there (same
        ``track_id``): a person or car crossing the frame moves further than
        its own width between cycles a couple of seconds apart, so its boxes
        never overlap and it could never confirm (recordings 23753 / 23755).
        Noise the spatial gate exists for (rain, snow, IR speckle) does not
        keep a tracker identity, so this does not let it through.
        """
        current = box_tuple(box)
        tracked = track_id if isinstance(track_id, int) and track_id > 0 else None
        streak = 0
        for cycle_labels in history_cycles:
            cycle_label_boxes = cycle_labels.get(label)
            if not cycle_label_boxes:
                continue
            for prior in cycle_label_boxes:
                if tracked is not None and prior.get('_track_id') == tracked:
                    streak += 1
                    break
                if _box_iou(box, prior) >= loc_iou:
                    streak += 1
                    break
                if current is not None:
                    previous = box_tuple(prior)
                    if previous is not None and extent_unstable(current, previous):
                        streak += 1
                        break
        return streak >= required

    def _confirmed_with_mates(label: str, box: Any) -> bool:
        """How many recent cycles hold this object under its own label or
        an overlapping one of a label that shares a group with it."""
        if not isinstance(box, dict):
            return False
        mates = _group_mates(label)
        if not mates:
            return False
        current = box_tuple(box)
        mate_iou = max(loc_iou, GROUP_MATE_MIN_IOU)
        streak = 0
        for cycle_labels in history_cycles:
            matched = False
            for name, prior_boxes in cycle_labels.items():
                if name != label and name not in mates:
                    continue
                need = loc_iou if name == label else mate_iou
                for prior in prior_boxes:
                    previous = box_tuple(prior) if current is not None else None
                    if _box_iou(box, prior) >= need or (
                        previous is not None and extent_unstable(current, previous)
                    ):
                        matched = True
                        break
                if matched:
                    break
            if matched:
                streak += 1
        return streak >= required

    def _keep(detection: dict[str, Any]) -> bool:
        if _gate(detection):
            return True
        label = canonical_label(detection.get('label'))
        if label != 'face' and _confirmed_with_mates(label, detection.get('box')):
            detection['confirmed_by'] = 'group'
            return True
        if skip_at > 0.0:
            try:
                confidence = float(detection.get('confidence') or 0.0)
            except (TypeError, ValueError):
                confidence = 0.0
            if confidence >= skip_at:
                detection['confirmed_by'] = 'confidence'
                return True
        return False

    def _gate(detection: dict[str, Any]) -> bool:
        # Canonicalize the same way the ``cycle_boxes`` keys and ``confirmed``
        # set above do, so an aliased detector label (``human`` / ``people`` /
        # ``pedestrian`` -> ``person``) is looked up under the same key it was
        # counted under. A raw-lowercase lookup here would never find its
        # canonical entry and would silently drop every aliased detection.
        label = canonical_label(detection.get('label'))
        # ``face`` is exempt from the persistence gate: faces flicker far more
        # than objects (small targets, pose changes), so 2-of-3 confirmation
        # dropped a disproportionate share of them and delayed every face alert
        # by a full window. Face noise is already bounded downstream (Face
        # Confidence threshold, per-rule minimums, cooldowns, one-alert-per-track).
        if label == 'face':
            return True
        # The tracker has already seen this object on ``required`` cycles.
        # Its earlier sightings may never have reached this gate - a fast
        # car's first box judged still and dropped by the Moving Only filter
        # (recording 24085) - but they prove it is really there just the same.
        # Noise does not hold a tracker identity across cycles.
        track_age = detection.get('track_age')
        if isinstance(track_age, int) and track_age >= required and isinstance(detection.get('track_id'), int):
            return True
        if label not in confirmed:
            return False
        if loc_iou <= 0.0:
            return True
        box = detection.get('box')
        if not isinstance(box, dict):
            # No usable geometry to evaluate spatially: fall back to the
            # label-only confirmation already satisfied above.
            return True
        return _spatially_confirmed(label, box, detection.get('track_id'))

    return [detection for detection in detections if _keep(detection)]


def confirm_motion_detections(
    camera_id: str,
    detections: list[dict[str, Any]],
    *,
    required_frames: int = 2,
    required_by_zone: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Require each motion zone to persist across consecutive frames.

    Motion is sampled independently from object inference and can be raised by
    a one-frame decoder or exposure artifact. Keeping the streak per zone means
    a genuine subject moving through a zone is confirmed on the second sample,
    while a transient zone diff never reaches the event/recording path.

    ``required_by_zone`` carries each zone's own "Must last: N checks" value;
    zones missing from it use ``required_frames``.
    """
    try:
        required = max(1, int(required_frames))
    except (TypeError, ValueError):
        required = 2

    def _required_for(zone_id: str) -> int:
        if required_by_zone and zone_id in required_by_zone:
            try:
                return max(1, int(required_by_zone[zone_id]))
            except (TypeError, ValueError):
                return required
        return required

    if required <= 1 and not any(_required_for(key) > 1 for key in (required_by_zone or {})):
        return detections

    current_zone_ids = {
        str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
        for detection in detections
        if str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
    }
    with _state._motion_confirm_lock:
        previous = _state._motion_confirm_streaks.get(camera_id, {})
        current = {
            zone_id: min(_required_for(zone_id), int(previous.get(zone_id, 0)) + 1)
            for zone_id in current_zone_ids
        }
        _state._motion_confirm_streaks[camera_id] = current

    if detections and not current_zone_ids:
        return []
    confirmed_zone_ids = {
        zone_id for zone_id, streak in current.items() if streak >= _required_for(zone_id)
    }
    if detections and not confirmed_zone_ids:
        logger.debug(
            'Motion confirmation for camera %s holding %d zone(s) until the next frame',
            camera_id,
            len(current_zone_ids),
        )
    return [
        detection
        for detection in detections
        if str(detection.get('zone_id') or detection.get('zone_name') or '').strip()
        in confirmed_zone_ids
    ]


def _mog2_available() -> bool:
    """Return True when the installed OpenCV build exposes MOG2.

    Cached on the module after the first probe. When False (a headless build
    compiled without ``bgsegm``/video), ``detect_frame_motion`` transparently
    falls back to the adaptive-diff engine so motion never goes dark.
    """
    global _MOG2_AVAILABLE
    if _MOG2_AVAILABLE is not None:
        return _MOG2_AVAILABLE
    try:
        import cv2
        _MOG2_AVAILABLE = hasattr(cv2, 'createBackgroundSubtractorMOG2')
    except Exception:  # noqa: BLE001 - a broken cv2 build means no MOG2
        _MOG2_AVAILABLE = False
    return _MOG2_AVAILABLE


_MOG2_AVAILABLE: bool | None = None


def frame_motion_lock(camera_id: str) -> Any:
    """Return a stable striped lock for one camera's temporal motion state."""
    locks = _state._frame_motion_locks
    return locks[hash(str(camera_id)) % len(locks)]


@contextmanager
def frame_motion_locks():
    """Acquire every stripe for maintenance that must inspect all cameras."""
    with ExitStack() as stack:
        for lock in _state._frame_motion_locks:
            stack.enter_context(lock)
        yield


def clear_frame_motion_state(camera_id: str) -> None:
    """Clear both motion engines' per-camera state under its stripe lock."""
    with frame_motion_lock(camera_id):
        _state._frame_motion_prev.pop(camera_id, None)
        _state._frame_motion_last_frame.pop(camera_id, None)
        _state._frame_motion_last_gray.pop(camera_id, None)
        _state._frame_motion_mog2.pop(camera_id, None)
        _state._frame_motion_mog2_meta.pop(camera_id, None)
        _state._frame_motion_scene_streak.pop(camera_id, None)
        _state._frame_motion_shadow_mask.pop(camera_id, None)
        _state._frame_motion_error_cameras.discard(camera_id)


def shadow_inclusive_motion_mask(camera_id: str) -> Any:
    """The last frame's MOG2 mask with shadow-class pixels kept, or ``None``.

    Only set when shadow suppression dropped pixels from that frame's mask, so
    ``None`` means the regular diff mask already is the whole signal.
    """
    with frame_motion_lock(camera_id):
        return _state._frame_motion_shadow_mask.get(camera_id)


# MOG2 varThreshold is expressed on the squared Mahalanobis distance; keep it in
# a sane band so an out-of-range pixel threshold cannot make the model match
# everything (too high) or nothing (too low).
_MOG2_VAR_THRESHOLD_MIN = 4.0
_MOG2_VAR_THRESHOLD_MAX = 255.0


def _resolve_motion_frame_size(frame_size: tuple[int, int] | None) -> tuple[int, int]:
    """Resolve a caller-supplied thumbnail size without consulting shared state.

    Live cameras may have different Day/Night motion profiles.  The
    ``_MOTION_FRAME_W/H`` values remain the fallback for standalone callers and
    benchmarks, but a live cycle passes its camera-local size explicitly so
    concurrent camera profiles cannot resize one another's models or masks.
    """
    if frame_size is None:
        return (int(_state._MOTION_FRAME_W), int(_state._MOTION_FRAME_H))
    return (max(1, int(frame_size[0])), max(1, int(frame_size[1])))


def _to_motion_thumbnail_bgr(image: Any, frame_size: tuple[int, int] | None = None) -> Any:
    """Decode ``image`` (BGR numpy array or JPEG/PNG bytes) to a BGR thumbnail
    at the configured motion-frame size, using area interpolation so thin
    features survive the downscale. Colour is preserved (not converted to
    grayscale) because MOG2 shadow detection needs the chroma channels."""
    import cv2
    import numpy as np
    if hasattr(image, 'shape') and hasattr(image, 'dtype'):
        frame = image
        if frame.ndim == 2:  # grayscale array -> promote to BGR
            frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
    else:
        from PIL import Image as _Image
        pil = _Image.open(io.BytesIO(image)).convert('RGB')
        frame = cv2.cvtColor(np.array(pil, dtype=np.uint8), cv2.COLOR_RGB2BGR)
    return cv2.resize(frame, _resolve_motion_frame_size(frame_size), interpolation=cv2.INTER_AREA)


def _denoise_mask(mask: Any) -> Any:
    """Morphologically open then close a boolean foreground mask.

    Opening (erode->dilate) deletes isolated speckle -- single-pixel sensor
    noise and JPEG blocking that the raw subtractor flags as motion -- while
    closing (dilate->erode) refills the small interior gaps opening leaves in a
    real subject, so a genuine blob stays connected. Returns a boolean array of
    the same shape."""
    import cv2
    import numpy as np
    kernel = np.ones((3, 3), np.uint8)
    m = mask.astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, kernel)
    m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, kernel)
    return m.astype(bool)


def motion_localization_mask(camera_id: str, diff_mask: Any) -> Any:
    """Find changed scene detail for playback boxes within the raw motion mask."""
    import numpy as np

    with frame_motion_lock(camera_id):
        current = _state._frame_motion_last_frame.get(camera_id)
        if current is None or current.shape[:2] != diff_mask.shape:
            return None
        try:
            if current.ndim == 3:
                model = _state._frame_motion_mog2.get(camera_id)
                background = model.getBackgroundImage() if model is not None else None
            else:
                background = _state._frame_motion_prev.get(camera_id)
        except cv2.error:
            return None
    if background is None or background.shape != current.shape:
        return None
    if current.ndim == 3:
        current = cv2.cvtColor(current, cv2.COLOR_BGR2GRAY)
        background = cv2.cvtColor(background, cv2.COLOR_BGR2GRAY)
    current = current.astype(np.float32, copy=False)
    background = background.astype(np.float32, copy=False)
    neighborhood = cv2.GaussianBlur(current, (0, 0), 3)
    background_neighborhood = cv2.GaussianBlur(background, (0, 0), 3)
    # Headlights raise local brightness and can amplify existing road texture.
    # Compare the detail around each pixel after allowing for that local gain.
    # The offset makes the gain stable in near-black areas.
    gain = np.maximum(1.0, (neighborhood + 8.0) / (background_neighborhood + 8.0))
    detail_change = (current - neighborhood) - (background - background_neighborhood) * gain
    return _denoise_mask(diff_mask & (np.abs(detail_change) > 14.0))


def _resolve_shadow_suppression(value: Any, thumbnail: Any) -> bool:
    """Resolve the tri-state shadow setting to a concrete on/off for one frame.

    - ``'auto'`` -> reject shadows only while the scene is bright (day). The
      decision uses the mean brightness of the BGR ``thumbnail`` against
      ``_MOTION_NIGHT_BRIGHTNESS``; a dark (night/IR) frame disables shadow
      rejection so MOG2's shadow class does not swallow a genuine subject.
    - ``'on'`` / ``'off'`` (or ``True`` / ``False``) -> honoured directly.
    """
    if isinstance(value, str) and value.strip().lower() == 'auto':
        try:
            import numpy as np
            brightness = float(np.asarray(thumbnail).mean())
        except Exception:  # noqa: BLE001 - brightness unavailable: keep rejecting shadows
            return True  # brightness unavailable -> default to rejecting shadows
        return brightness >= float(getattr(_state, '_MOTION_NIGHT_BRIGHTNESS', 50.0))
    from app.utils import normalize_bool_setting
    return normalize_bool_setting(value, True)


def _is_global_luminance_shift(previous: Any, current: Any) -> bool:
    """Identify a near-uniform brightness jump that preserves scene detail."""
    import cv2
    import numpy as np

    if previous is None or previous.shape != current.shape:
        return False
    if current.ndim == 3:
        previous = cv2.cvtColor(previous, cv2.COLOR_BGR2GRAY)
        current = cv2.cvtColor(current, cv2.COLOR_BGR2GRAY)
    # A plain field turning into another plain field could be a close
    # subject filling the lens. Require scene detail to remain visible.
    if previous.std() < 8 or current.std() < 8:
        return False
    delta = current.astype(np.float32) - previous
    offset = float(np.median(delta))
    return abs(offset) >= 8 and float(np.mean(np.abs(delta - offset) <= 6)) >= 0.95


def _detect_frame_motion_mog2(
    camera_id: str,
    image: Any,
    *,
    pixel_threshold: float,
    gate_fraction: float,
    scale_fraction: float,
    background_alpha: float,
    denoise: bool,
    shadow_suppression: Any,
    frame_size: tuple[int, int] | None = None,
) -> tuple[bool, float, Any, float]:
    """MOG2 (Gaussian-mixture) background-subtraction motion gate.

    Returns ``(has_motion, confidence, diff_mask, raw_fraction)`` with exactly
    the same contract as the diff engine, so every downstream consumer (zone
    pixel fraction, zone motion box, the confirmation gate) is unchanged.

    Key behaviours shared with the diff engine:

    - **Background adaptation.** The model learns each frame gradually so a
      stopped subject can become part of the background.
    - **Scene-reset guard.** A nearly full-frame brightness jump that preserves
      scene detail is suppressed immediately. Other large changes must persist
      before the model is rebuilt, allowing a close passing object to trigger.
    - **Fail-closed.** Handled by the caller's ``except`` wrapper.

    Improvements over the diff engine: multi-modal backgrounds (swaying
    foliage, flickering screens) are modelled instead of smeared into one mean,
    gradual illumination drift is tracked, and cast shadows are rejected when
    ``shadow_suppression`` is set."""
    import cv2
    import numpy as np

    frame_w, frame_h = _resolve_motion_frame_size(frame_size)
    resized = _to_motion_thumbnail_bgr(image, (frame_w, frame_h))
    # Resolve the tri-state shadow setting to a concrete on/off for this frame.
    # 'auto' rejects shadows only while the scene is bright (day); once the frame
    # darkens (night/IR) it stops, because MOG2's shadow class then swallows real
    # subjects. 'on'/'off' (or True/False) are honoured directly.
    shadow_on = _resolve_shadow_suppression(shadow_suppression, resized)
    var_threshold = float(
        max(_MOG2_VAR_THRESHOLD_MIN, min(_MOG2_VAR_THRESHOLD_MAX, pixel_threshold))
    )
    history = max(1, int(getattr(_state, '_MOTION_MOG2_HISTORY', 250)))
    # The parameters baked into a subtractor; a live change to any of them (frame
    # size, sensitivity, resolved shadow state) must rebuild it rather than
    # silently keep the stale model. Using the RESOLVED shadow bool means an
    # 'auto' day->night transition rebuilds the model with detectShadows flipped.
    signature = (
        frame_w,
        frame_h,
        round(var_threshold, 3),
        bool(shadow_on),
        history,
    )

    def _new_subtractor() -> Any:
        subtractor = cv2.createBackgroundSubtractorMOG2(
            history=history,
            varThreshold=var_threshold,
            detectShadows=bool(shadow_on),
        )
        # Seed the model with the current frame so the first real comparison has
        # a background to diff against instead of flagging the whole frame.
        subtractor.apply(resized, learningRate=1.0)
        return subtractor

    with frame_motion_lock(camera_id):
        subtractor = _state._frame_motion_mog2.get(camera_id)
        meta = _state._frame_motion_mog2_meta.get(camera_id)
        previous_frame = _state._frame_motion_last_frame.get(camera_id)
        _state._frame_motion_last_frame[camera_id] = resized
        _state._frame_motion_shadow_mask.pop(camera_id, None)
        if subtractor is None or meta != signature:
            # First frame for this camera, or a tuning/size change: (re)build the
            # model and report no motion for this seed frame (the same
            # first-frame contract as the diff engine).
            _state._frame_motion_mog2[camera_id] = _new_subtractor()
            _state._frame_motion_mog2_meta[camera_id] = signature
            _state._frame_motion_error_cameras.discard(camera_id)
            return (False, 0.0, None, 0.0)

        # Compute the foreground AND adapt the model at background_alpha every
        # frame. MOG2 keeps a genuinely MOVING subject as foreground (it lands on
        # new pixels each frame, so no single pixel is ever learned) while
        # gradually absorbing one that has STOPPED: a car that parks fades back
        # into the background over ~1/background_alpha frames instead of pinning
        # the motion signal to its silhouette forever. The previous
        # learningRate=0 "freeze during motion" is exactly what left a parked car
        # stuck at ~30% motion indefinitely; recording continuity for a subject
        # that stops is handled by the post-event / keep-recording-after-motion
        # settings, not by freezing the motion signal.
        raw = subtractor.apply(resized, learningRate=background_alpha)
        # MOG2 marks foreground as 255 and (when detectShadows) shadow as 127.
        # Dropping 127 rejects cast shadows; including it treats them as motion.
        mask = raw == 255 if shadow_on else raw >= 127
        if denoise:
            mask = _denoise_mask(mask)
        changed_fraction = float(np.mean(mask))
        if changed_fraction >= 0.95 and _is_global_luminance_shift(previous_frame, resized):
            _state._frame_motion_mog2[camera_id] = _new_subtractor()
            _state._frame_motion_scene_streak.pop(camera_id, None)
            _state._frame_motion_error_cameras.discard(camera_id)
            logger.debug('Motion scene reset for camera %s after a uniform luminance shift', camera_id)
            return (False, 0.0, None, 0.0)
        # The shadow test also matches a dark subject over a lighter background
        # (a dark-blue car on grey concrete), so suppression can erase a car
        # that is plainly moving. Keep the shadow-inclusive mask beside the
        # regular one: it may continue a clip already recording, never start one.
        shadow_inclusive = None
        if shadow_on:
            shadow_inclusive = raw >= 127
            if denoise:
                shadow_inclusive = _denoise_mask(shadow_inclusive)

        # A single >=50% frame is AMBIGUOUS: it could be a camera-wide light
        # change (exposure jump / IR cut / reconnect) OR a large object sweeping
        # close past the camera (a passing car). The former persists; the latter
        # is transient. Only treat it as a scene reset once the >=50% change has
        # held for several consecutive frames -- otherwise report it as the real
        # motion it is, so a big/close car is no longer silently dropped.
        scene_reset_frames = max(1, int(getattr(_state, '_MOTION_SCENE_RESET_FRAMES', 4)))
        if changed_fraction >= 0.5:
            streak = _state._frame_motion_scene_streak.get(camera_id, 0) + 1
            _state._frame_motion_scene_streak[camera_id] = streak
            if streak >= scene_reset_frames:
                # Sustained camera-wide change: rebuild against the new scene and
                # suppress, so a real light change cannot become a persistent
                # 100%-motion recording.
                _state._frame_motion_mog2[camera_id] = _new_subtractor()
                _state._frame_motion_mog2_meta[camera_id] = signature
                _state._frame_motion_scene_streak[camera_id] = 0
                _state._frame_motion_error_cameras.discard(camera_id)
                logger.debug(
                    'Motion scene reset for camera %s: changed=%.4f sustained %d frames; rebuilding MOG2 model',
                    camera_id, changed_fraction, streak,
                )
                return (False, 0.0, None, 0.0)
            # Transient large change -> a big moving object; fall through and
            # report it as the motion it is. It is not learned into the
            # background in a frame or two because it is moving across pixels.
        else:
            _state._frame_motion_scene_streak[camera_id] = 0
        if shadow_inclusive is not None:
            _state._frame_motion_shadow_mask[camera_id] = shadow_inclusive
        _state._frame_motion_error_cameras.discard(camera_id)

    _now = time.monotonic()
    _last = _motion_log_last_at.get(camera_id, 0.0)
    if _now - _last >= _MOTION_LOG_INTERVAL:
        _motion_log_last_at[camera_id] = _now
        logger.debug(
            'Motion gate %s (mog2): changed=%.4f gate=%.4f var=%.1f shadow=%s(%s) denoise=%s WxH=%dx%d',
            camera_id, changed_fraction, gate_fraction, var_threshold,
            shadow_suppression, 'on' if shadow_on else 'off', denoise,
            frame_w, frame_h,
        )

    confidence = round(min(1.0, changed_fraction / max(scale_fraction, 1e-9)), 3)
    if changed_fraction < gate_fraction:
        return (False, 0.0, mask, round(changed_fraction, 6))
    return (True, confidence, mask, round(changed_fraction, 6))


def detect_frame_motion(
    camera_id: str,
    image: Any,
    *,
    pixel_threshold: float | None = None,
    gate_fraction: float | None = None,
    scale_fraction: float | None = None,
    background_alpha: float | None = None,
    algorithm: str | None = None,
    denoise: bool | None = None,
    shadow_suppression: Any = None,
    frame_size: tuple[int, int] | None = None,
) -> tuple[bool, float, Any, float]:
    """Per-camera motion gate. Returns ``(has_motion, confidence, diff_mask, raw_fraction)``.

    Dispatches to the MOG2 (Gaussian-mixture) engine by default and to the
    adaptive-diff engine when ``algorithm='diff'`` or the OpenCV build
    lacks MOG2. All tuning parameters default to the module-level ``_MOTION_*``
    constants on :mod:`app.state`, resolved at call time (the same lazy-default
    pattern the diff engine uses), so callers that pass explicit kwargs -- the
    live monitor -- are unaffected.

    ``frame_size`` is camera-local when supplied by the live monitor.  Standalone
    callers and the benchmark use the global defaults.  On any
    decode/processing error the gate fails closed -- a broken frame is not evidence
    of motion and must not satisfy a motion rule."""
    if pixel_threshold is None:
        pixel_threshold = _state._MOTION_PIXEL_THRESHOLD
    if gate_fraction is None:
        gate_fraction = _state._MOTION_GATE_FRACTION
    if scale_fraction is None:
        scale_fraction = _state._MOTION_SCALE_FRACTION
    if background_alpha is None:
        background_alpha = _state._MOTION_BACKGROUND_ALPHA
    if algorithm is None:
        algorithm = getattr(_state, '_MOTION_ALGORITHM', 'mog2')
    if denoise is None:
        denoise = getattr(_state, '_MOTION_DENOISE', True)
    if shadow_suppression is None:
        shadow_suppression = getattr(_state, '_MOTION_SHADOW_SUPPRESSION', 'on')

    # Cleared every frame: only a MOG2 frame with shadow suppression sets it,
    # so a seed, reset, error or diff-engine frame never leaves a stale mask.
    with frame_motion_lock(camera_id):
        _state._frame_motion_shadow_mask.pop(camera_id, None)
    use_mog2 = str(algorithm or 'mog2').strip().lower() != 'diff' and _mog2_available()
    if use_mog2:
        try:
            return _detect_frame_motion_mog2(
                camera_id,
                image,
                pixel_threshold=pixel_threshold,
                gate_fraction=gate_fraction,
                scale_fraction=scale_fraction,
                background_alpha=background_alpha,
                denoise=bool(denoise),
                shadow_suppression=shadow_suppression,
                frame_size=frame_size,
            )
        except _EXPECTED_MOTION_ERRORS as exc:
            with frame_motion_lock(camera_id):
                if camera_id not in _state._frame_motion_error_cameras:
                    logger.warning(
                        'MOG2 motion gate unavailable for camera %s: %s; suppressing motion until a valid frame is available',
                        camera_id, exc,
                    )
                    _state._frame_motion_error_cameras.add(camera_id)
            return (False, 0.0, None, 0.0)
        except Exception:
            with frame_motion_lock(camera_id):
                if camera_id not in _state._frame_motion_error_cameras:
                    logger.exception(
                        'Unexpected MOG2 motion gate failure for camera %s; suppressing motion until a valid frame is available',
                        camera_id,
                    )
                    _state._frame_motion_error_cameras.add(camera_id)
            return (False, 0.0, None, 0.0)

    return _detect_frame_motion_diff(
        camera_id,
        image,
        pixel_threshold=pixel_threshold,
        gate_fraction=gate_fraction,
        scale_fraction=scale_fraction,
        background_alpha=background_alpha,
        frame_size=frame_size,
    )


def _detect_frame_motion_diff(camera_id: str, image: Any, *, pixel_threshold: float | None=None, gate_fraction: float | None=None, scale_fraction: float | None=None, background_alpha: float | None=None, frame_size: tuple[int, int] | None = None) -> tuple[bool, float, Any, float]:
    """Single-frame adaptive-background motion gate (``motion_algorithm='diff'``). Returns (has_motion, confidence 0-1, diff_mask).

    ``image`` may be a BGR numpy array (from ``read_frame``) or JPEG bytes.  When a numpy array is provided the PIL decode is
    skipped, saving ~5-15 ms per cycle.

    Threshold parameters default to module-level constants on ``app.main``
    (resolved at call time) so operators can tune sensitivity without
    touching code. Callers that already pass explicit kwargs
    (e.g. ``process_live_stream_alerts``) are unaffected - this is the
    same lazy-default pattern :mod:`app.zone_detection` uses for
    ``zone_motion_detections``.

    Note: the four tuning parameters are typed ``float | None`` rather
    than ``float`` because the ``None`` default is resolved against
    ``main._MOTION_*`` at call time, not at function-definition time.
    Evaluating ``main._MOTION_PIXEL_THRESHOLD`` (or the bare-name
    ``_MOTION_PIXEL_THRESHOLD``) as the function-default would fire
    when ``app/detection_state.py`` is imported during main.py's
    Phase-26 rebind loop, BEFORE the state-primitive block at
    L376-396 has executed ``_MOTION_PIXEL_THRESHOLD = 30`` on
    ``app.main``. The ``None`` default is deliberate, matching
    :mod:`app.zone_detection`'s ``zone_motion_detections`` signature.

    Returns ``(has_motion, frame_confidence, diff_mask, raw_fraction)`` where
    ``diff_mask`` is a boolean (H×W) numpy array indicating which thumbnail
    pixels changed by more than ``pixel_threshold``. The mask combines change
    against the adaptive background with change since the previous analyzed
    frame, so a moving subject is not lost merely because it is small or the
    ingest repeated a frame. Callers can slice ``diff_mask`` to compute
    per-zone confidence scores instead of using the frame-wide value.
    ``diff_mask`` is ``None`` on the first frame or when an error occurs.
    ``frame_confidence`` is gated to ``0.0`` below ``gate_fraction`` (so alert
    logic ignores noise). ``raw_fraction`` is the ungated changed-pixel
    fraction (0.0-1.0) for UI diagnostics.
    """
    if pixel_threshold is None:
        pixel_threshold = _state._MOTION_PIXEL_THRESHOLD
    if gate_fraction is None:
        gate_fraction = _state._MOTION_GATE_FRACTION
    if scale_fraction is None:
        scale_fraction = _state._MOTION_SCALE_FRACTION
    if background_alpha is None:
        background_alpha = _state._MOTION_BACKGROUND_ALPHA
    try:
        import cv2
        import numpy as np
        frame_w, frame_h = _resolve_motion_frame_size(frame_size)
        if hasattr(image, 'shape') and hasattr(image, 'dtype'):
            full_gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
            resized = cv2.resize(full_gray, (frame_w, frame_h), interpolation=cv2.INTER_NEAREST)
            current = resized.astype(np.float32)
        else:
            from PIL import Image as _Image
            full_image = _Image.open(io.BytesIO(image)).convert('L')
            full_gray = np.array(full_image, dtype=np.uint8)
            resized = full_image.resize((frame_w, frame_h), _Image.NEAREST)
            current = np.array(resized, dtype=np.float32)
        with frame_motion_lock(camera_id):
            background = _state._frame_motion_prev.get(camera_id)
            previous_frame = _state._frame_motion_last_frame.get(camera_id)
            previous_gray = _state._frame_motion_last_gray.get(camera_id)
            # Reset on a first frame OR a shape mismatch.  A camera may switch
            # between Day/Night motion profiles while another camera continues at
            # its own size; treating the mismatch like a first frame self-heals
            # the affected camera without touching any other camera's state.
            if (
                background is None
                or background.shape != current.shape
                or (previous_frame is not None and previous_frame.shape != current.shape)
                or (previous_gray is not None and previous_gray.shape != full_gray.shape)
            ):
                _state._frame_motion_prev[camera_id] = current
                _state._frame_motion_last_frame[camera_id] = current
                _state._frame_motion_last_gray[camera_id] = full_gray
                _state._frame_motion_error_cameras.discard(camera_id)
                return (False, 0.0, None, 0.0)
            background_diff = np.abs(current - background) > pixel_threshold
            # A subject can move only a small distance between sampled frames.
            # In that case its per-frame silhouette may be below the global gate
            # even though it is genuinely moving. Unioning the temporal diff
            # with the background diff catches both first appearance and motion
            # while leaving the object detector and its filtering untouched.
            temporal_diff = (
                np.abs(current - previous_frame) > pixel_threshold
                if previous_frame is not None
                else False
            )
            # Preserve fine movement before thumbnail reduction. A single leaf
            # or wire can disappear when nearest-neighbour resizing selects a
            # different source pixel; reducing a full-resolution binary mask
            # with area interpolation retains those changed regions in the
            # motion thumbnail without changing the ONNX input or detections.
            if previous_gray is not None:
                full_temporal_diff = (
                    np.abs(full_gray.astype(np.int16) - previous_gray.astype(np.int16))
                    > pixel_threshold
                ).astype(np.uint8)
                fine_temporal_diff = cv2.resize(
                    full_temporal_diff,
                    (frame_w, frame_h),
                    interpolation=cv2.INTER_AREA,
                ) > 0
            else:
                fine_temporal_diff = False
            diff_mask = background_diff | temporal_diff | fine_temporal_diff
            changed_fraction = float(np.mean(diff_mask))
            _state._frame_motion_last_frame[camera_id] = current
            _state._frame_motion_last_gray[camera_id] = full_gray
            if changed_fraction >= 0.95 and _is_global_luminance_shift(previous_frame, current):
                _state._frame_motion_prev[camera_id] = current
                _state._frame_motion_scene_streak.pop(camera_id, None)
                _state._frame_motion_error_cameras.discard(camera_id)
                logger.debug('Motion scene reset for camera %s after a uniform luminance shift', camera_id)
                return (False, 0.0, None, 0.0)
            # A large fraction changing at once is AMBIGUOUS: a camera-wide light
            # change (exposure jump / reconnect) OR a large object sweeping close
            # past the camera (a passing car). The former persists; the latter is
            # transient. Only reseed + suppress once the >=50% change has held for
            # several consecutive frames, so a big/close car is reported as the
            # real motion it is instead of being silently dropped. A genuine light
            # change still persists and reseeds after the short delay, so a static
            # scene cannot become a persistent 100% motion recording.
            scene_reset_frames = max(1, int(getattr(_state, '_MOTION_SCENE_RESET_FRAMES', 4)))
            if changed_fraction >= 0.5:
                streak = _state._frame_motion_scene_streak.get(camera_id, 0) + 1
                _state._frame_motion_scene_streak[camera_id] = streak
                if streak >= scene_reset_frames:
                    _state._frame_motion_prev[camera_id] = current
                    _state._frame_motion_scene_streak[camera_id] = 0
                    _state._frame_motion_error_cameras.discard(camera_id)
                    logger.debug(
                        'Motion scene reset for camera %s: changed=%.4f sustained %d frames; suppressing camera-wide transition',
                        camera_id, changed_fraction, streak,
                    )
                    return (False, 0.0, None, 0.0)
                # Transient large change -> a big moving object; report it as
                # motion. The background is NOT updated below (change is above the
                # gate), so the object is not learned in while it is still moving.
            else:
                _state._frame_motion_scene_streak[camera_id] = 0
            _now = time.monotonic()
            _last = _motion_log_last_at.get(camera_id, 0.0)
            # Threshold-tuning diagnostic (changed vs gate + pixel threshold):
            # originally a debug line promoted to INFO, it just floods the
            # application log in steady state, so it lives at DEBUG again and
            # only appears when the root logger is lowered below INFO.
            if _now - _last >= _MOTION_LOG_INTERVAL:
                _motion_log_last_at[camera_id] = _now
                logger.debug(
                    'Motion gate %s: changed=%.4f gate=%.4f px_thresh=%d WxH=%dx%d',
                    camera_id, changed_fraction, gate_fraction, pixel_threshold,
                    frame_w, frame_h,
                )
            # Only adapt the background when no motion is detected. Freezing the
            # background during motion keeps moving subjects visible indefinitely
            # instead of being absorbed into the background model within seconds.
            if changed_fraction < gate_fraction:
                updated_bg = (1.0 - background_alpha) * background + background_alpha * current
                _state._frame_motion_prev[camera_id] = updated_bg
            _state._frame_motion_error_cameras.discard(camera_id)
        # Scaled 0-1 motion value. When the change is below the alert gate the
        # returned confidence is forced to 0.0; otherwise it equals this value.
        confidence = round(min(1.0, changed_fraction / max(scale_fraction, 1e-9)), 3)
        if changed_fraction < gate_fraction:
            return (False, 0.0, diff_mask, round(changed_fraction, 6))
        return (True, confidence, diff_mask, round(changed_fraction, 6))
    except _EXPECTED_MOTION_ERRORS as exc:
        with frame_motion_lock(camera_id):
            if camera_id not in _state._frame_motion_error_cameras:
                logger.warning(
                    'Motion gate unavailable for camera %s: %s; suppressing motion until a valid frame is available',
                    camera_id,
                    exc,
                )
                _state._frame_motion_error_cameras.add(camera_id)
        # A failed decode or motion calculation cannot establish that pixels
        # changed. Fail closed so a broken/stale frame cannot satisfy a motion
        # rule and create a recording of a static scene.
        return (False, 0.0, None, 0.0)
    except Exception:
        with frame_motion_lock(camera_id):
            if camera_id not in _state._frame_motion_error_cameras:
                logger.exception(
                    'Unexpected motion gate failure for camera %s; suppressing motion until a valid frame is available',
                    camera_id,
                )
                _state._frame_motion_error_cameras.add(camera_id)
        return (False, 0.0, None, 0.0)
