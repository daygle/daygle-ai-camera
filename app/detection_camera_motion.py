"""The camera-motion window: is the camera itself moving right now?

Extracted from ``app/detection_state.py``. A PTZ command or a sustained
frame-wide change marks the camera as moving, and object movement is reported as
``unknown`` for that window because image-space displacement cannot tell a
moving object from a moving camera. The caller imports the names back, so
``app.api.cameras_router``, ``app.ptz_tracking`` and the live monitor keep
working, and ``app.detection_state.mark_camera_motion`` stays a patch point.
"""
from __future__ import annotations

import time
from typing import Any

import app.state as _state

from app.detection_motion import clear_frame_motion_state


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
