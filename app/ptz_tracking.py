"""PTZ auto-tracking: keep a chosen kind of object (a cat, a person) in view.

Once per detection cycle the live monitor hands this module the cycle's
detections. On a camera with auto-tracking on, it:

1. **Acquires** a target: the largest detection of a followed label (``cat``,
   or a group such as ``animal``) that has passed the camera's zone and
   confirmation gates and has been tracked for ``ACQUIRE_MIN_AGE`` cycles, so a
   one-frame false detection never swings the camera.
2. **Follows** it: the same track id, or failing that the same label nearest
   to where the target was last seen. Following deliberately ignores zones -
   the moment the camera pans, zone outlines no longer line up with the scene.
3. **Steers** with velocity pulses. When the target's centre is outside the
   dead zone (a box around the middle of the frame), the camera pans/tilts
   towards it at a speed proportional to how far off centre it is. The pulse
   is longer the further off centre the target is (``pulse_seconds``): short
   nudges for small corrections, up to ``MAX_PULSE_SECONDS`` for a target near
   the edge, so a person walking across the frame is not outrun. The next
   pulse waits for the picture itself: the video lags the motor, and steering
   on frames that predate the last pulse is what makes trackers overshoot and
   hunt back and forth. A fixed wait was shorter than many streams' delay, so
   after a pulse the tracker compares consecutive frames (a tiny grey
   thumbnail, ``picture_change``) and steers again only once the picture has
   moved and then held still (``_picture_settled``). Waits are capped, and
   without frames to compare it falls back to ``SETTLE_SECONDS``.
   A target that keeps walking away is chased harder: when a pan pulse did
   not gain on it (it is still as far off centre, on the same side), the next
   pulse is faster and longer (``BOOST_STEP`` up to
   ``MAX_BOOST``). The boost resets once the target is centred or the camera
   overshoots, so a person who stops is not swung past.
   A target that vanishes at the frame edge (half out of the picture, so the
   detector misses it) is followed off the edge with up to
   ``MAX_EDGE_PUSHES`` pulses in that direction instead of freezing.
4. **Lets go** when the target has not been seen for ``lost_seconds``, and
   after ``return_home_seconds`` with nothing to follow sends the camera back to
   its home position (or a chosen preset). A return-home the camera did not
   carry out is retried with increasing waits.

Optional zoom (``zoom``): while the target is centred, the camera zooms in
until the target's box is about ``target_size`` of the frame height, and
zooms out when it is much bigger. A target drifting towards the frame edge
triggers an immediate zoom out so it is not lost. When the target is lost the
tracker undoes its own zoom-in straight away (roughly - zoom pulses are timed,
not measured); return-home later restores the exact home zoom.

Manual PTZ use always wins: a command from the Live page pauses tracking for
``MANUAL_PAUSE_SECONDS`` and cancels any pending return-home, so a camera a
person deliberately aimed is not pulled back home later.

Camera commands run on a small worker pool, never on the detection thread, and
a camera with a command still in flight is skipped rather than queued, so a
slow or offline camera can never stall detection. Each pulse also marks the
camera as moving (``mark_camera_motion``) so the existing camera-motion guard
treats the pan as camera movement rather than objects moving.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from collections.abc import Callable

import app.state as _state
from app.diagnostics import log_camera_diagnostic
from app.utils import normalize_bool_setting

logger = logging.getLogger('daygle.ai.ptz')

# Control loop timing (seconds). Pan/tilt pulses run from MIN_PULSE_SECONDS
# (just outside the dead zone) to MAX_PULSE_SECONDS (target at the frame
# edge); zoom-only pulses use PULSE_SECONDS. A test at 0.4 s fixed pulses
# could not keep a walking person in view; the camera stops after every pulse
# (app.ptz.ptz_move), so a longer pulse is bounded, not a runaway.
PULSE_SECONDS = 0.4
MIN_PULSE_SECONDS = 0.3
MAX_PULSE_SECONDS = 1.5
SETTLE_SECONDS = 0.5

# Waiting for the picture after a pulse (see module docstring, step 3). The
# change is the median grey-level difference (0-255) across the blocks of the
# thumbnails of two consecutive analysed frames: a pan shifts the whole scene
# and reads far above PICTURE_MOVING_DIFF (9-25 on a real pan), while a still
# scene stays under PICTURE_STILL_DIFF even with a person walking close to the
# camera - the median ignores the part of the picture they cover, where the
# mean read up to 4.4 and kept the tracker waiting. A picture that never showed the move (a nudge too
# small to register) stops being waited for PICTURE_NO_MOVE_WAIT after the
# pulse ends; nothing waits longer than PICTURE_MAX_WAIT.
PICTURE_MOVING_DIFF = 6.0
PICTURE_STILL_DIFF = 3.0
PICTURE_NO_MOVE_WAIT = 1.5
PICTURE_MAX_WAIT = 4.0
THUMBNAIL_SHAPE = (36, 64)

# Tilt is scaled to the picture's shape: a 16:9 frame is far shorter than it
# is wide, so the same motor turn moves the picture about 16/9 times as far
# (as a share of the frame) vertically as horizontally. Steering both axes
# alike made tilt overshoot - a distant person at the top edge got the camera
# tilted past them into the sky. Uses the frame aspect the live pipeline
# stamps on each detection (``_frame_aspect``), 16:9 when it is missing.
DEFAULT_FRAME_ASPECT = 16 / 9


def tilt_scale(frame_aspect: Any) -> float:
    """Tilt velocity relative to pan for a frame of ``frame_aspect`` (w / h)."""
    try:
        aspect = float(frame_aspect or DEFAULT_FRAME_ASPECT)
    except (TypeError, ValueError):
        aspect = DEFAULT_FRAME_ASPECT
    if aspect <= 0:
        aspect = DEFAULT_FRAME_ASPECT
    return max(0.3, min(1.0, 1.0 / aspect))


def _scale_tilt(tilt: float, scale: float, speed: int) -> float:
    """Scale a tilt velocity, keeping it above the motor dead-band floor."""
    if not tilt:
        return 0.0
    magnitude = max(MIN_VELOCITY * max(1, min(8, speed)) / 8.0, abs(tilt) * scale)
    return magnitude if tilt > 0 else -magnitude


# Catch-up boost for a target that keeps moving away (see module docstring).
# Pan only: someone walking across the frame is the case it exists for, and a
# boosted tilt pulse was what carried the camera past a target into the sky.
# A pulse "gained" when the error shrank below BOOST_PROGRESS of what it was
# at the previous pulse; otherwise that axis's boost grows by BOOST_STEP.
BOOST_STEP = 1.5
MAX_BOOST = 2.5
BOOST_PROGRESS = 0.8
MAX_BOOSTED_PULSE_SECONDS = 2.5

# Follow a target off the frame edge: when it was last seen at least this far
# from centre and then disappeared, keep turning that way for a few pulses.
EDGE_ERROR = 0.35
MAX_EDGE_PUSHES = 2
MANUAL_PAUSE_SECONDS = 30.0
# A queued pulse older than this was computed from a frame the subject has long
# left: sending it would steer at a stale offset, so it is dropped and the next
# detection cycle re-decides from fresh geometry.
STALE_COMMAND_SECONDS = 5.0
HOME_MOVE_SECONDS = 4.0
# Waits before retrying a failed return-home: doubled after each failure.
HOME_RETRY_SECONDS = 15.0
MAX_HOME_RETRY_SECONDS = 120.0

# A track must have been seen this many cycles before the camera moves for it.
ACQUIRE_MIN_AGE = 2
# Without a matching track id, the target is the same label nearest its last
# position, but only within this distance (fraction of the frame).
MAX_FOLLOW_JUMP = 0.35
# After a pan/tilt pulse the whole picture shifts (0.3-0.45 of the frame on a
# fast camera), so the target comes back under a new track id far from where
# it was. Until it is seen again it is looked for around where the pulse
# should have put it - REFIND_TOWARD_CENTRE of the way from its last position
# to the centre - within REFIND_MAX_JUMP. Losing it here meant holding still
# for ``lost_seconds`` and re-acquiring from scratch after every pulse.
REFIND_TOWARD_CENTRE = 0.75
REFIND_MAX_JUMP = 0.6
# Zoom: zoom in below ZOOM_IN_RATIO * target_size, out above ZOOM_OUT_RATIO *
# target_size, and always out when the target is this far from centre.
ZOOM_IN_RATIO = 0.7
ZOOM_OUT_RATIO = 1.4
ZOOM_EDGE_ERROR = 0.35
ZOOM_VELOCITY = 0.5
# Zoom in only once the target has been centred, with no pan/tilt pulse, for
# this long - never on someone just passing through the middle mid-walk.
ZOOM_SETTLED_SECONDS = 2.0
# While zoomed in by the tracker, the same pan moves the picture further, so
# pan/tilt pulses are scaled down by this and the catch-up boost is off.
ZOOMED_PULSE_SCALE = 0.5
# Velocity = error * GAIN (clamped), scaled by the tracking speed; never below
# MIN_VELOCITY so small corrections still overcome motor dead-band.
GAIN = 2.0
MIN_VELOCITY = 0.15

DEFAULTS: dict[str, Any] = {
    'enabled': False,
    'labels': ['person'],
    'dead_zone': 0.15,
    'speed': 4,
    'lost_seconds': 3.0,
    'return_home_seconds': 30.0,
    'home_preset': '',
    'zoom': False,
    'target_size': 0.3,
}


def normalize_auto_track_settings(raw: Any) -> dict[str, Any]:
    """Canonical ``ptz.auto_track`` settings (see ``DEFAULTS``)."""
    from app.zone_schema import normalize_label_list

    raw = raw if isinstance(raw, dict) else {}

    def _float(key: str, low: float, high: float) -> float:
        try:
            value = float(raw.get(key, DEFAULTS[key]))
        except (TypeError, ValueError, OverflowError):
            # OverflowError: a JSON integer too large for a float (or ``inf``
            # from a restored backup) is malformed input, not a server error.
            value = DEFAULTS[key]
        if value != value:  # NaN
            value = DEFAULTS[key]
        return round(max(low, min(high, value)), 3)

    try:
        speed = int(raw.get('speed', DEFAULTS['speed']))
    except (TypeError, ValueError, OverflowError):
        # int(inf) raises OverflowError; keep the documented default.
        speed = DEFAULTS['speed']
    labels = normalize_label_list(raw['labels']) if 'labels' in raw else list(DEFAULTS['labels'])
    return {
        'enabled': normalize_bool_setting(raw.get('enabled'), False),
        'labels': labels,
        'dead_zone': _float('dead_zone', 0.05, 0.4),
        'speed': max(1, min(8, speed)),
        'lost_seconds': _float('lost_seconds', 1.0, 30.0),
        'return_home_seconds': _float('return_home_seconds', 0.0, 3600.0),
        'home_preset': str(raw.get('home_preset') or '').strip()[:64],
        'zoom': normalize_bool_setting(raw.get('zoom'), False),
        'target_size': _float('target_size', 0.05, 0.8),
    }


def axis_velocity(error: float, dead_zone: float, speed: int) -> float:
    """Velocity (-1..1) for one axis given the target's offset from centre."""
    if abs(error) <= dead_zone:
        return 0.0
    magnitude = max(MIN_VELOCITY, min(1.0, abs(error) * GAIN)) * (max(1, min(8, speed)) / 8.0)
    return magnitude if error > 0 else -magnitude


def pulse_seconds(error: float, dead_zone: float) -> float:
    """Pan/tilt pulse length for the target's largest offset from centre."""
    span = max(1e-6, 0.5 - dead_zone)
    fraction = max(0.0, min(1.0, (abs(error) - dead_zone) / span))
    return round(MIN_PULSE_SECONDS + fraction * (MAX_PULSE_SECONDS - MIN_PULSE_SECONDS), 3)


def zoom_velocity(error_x: float, error_y: float, box_height: float, target_size: float, centred: bool) -> float:
    """Zoom velocity (+in / -out) for the target's offset and size."""
    if max(abs(error_x), abs(error_y)) > ZOOM_EDGE_ERROR:
        return -ZOOM_VELOCITY
    if box_height > target_size * ZOOM_OUT_RATIO:
        return -ZOOM_VELOCITY
    if centred and box_height < target_size * ZOOM_IN_RATIO:
        return ZOOM_VELOCITY
    return 0.0


def scaled_zoom(zoom: float, duration: float) -> float:
    """Zoom velocity for a pulse of ``duration`` that changes the lens by one
    standard step (PULSE_SECONDS at ZOOM_VELOCITY), whatever the pulse length."""
    if not zoom or duration <= 0:
        return 0.0
    magnitude = min(abs(zoom), ZOOM_VELOCITY * PULSE_SECONDS / duration)
    return magnitude if zoom > 0 else -magnitude


def zoom_amount(zoom: float, duration: float) -> float:
    """Signed zoom applied by a pulse, in seconds at ZOOM_VELOCITY."""
    return zoom * duration / ZOOM_VELOCITY if zoom else 0.0


def picture_thumbnail(image: Any) -> Any:
    """A small grey thumbnail of a decoded frame (``THUMBNAIL_SHAPE``), or None.

    Block means over a strided sample: cheap on a full HD frame, and averaged
    enough that sensor noise does not read as the picture moving.
    """
    try:
        import numpy as np

        if not hasattr(image, 'shape') or len(image.shape) < 2:
            return None
        rows, cols = THUMBNAIL_SHAPE
        height, width = int(image.shape[0]), int(image.shape[1])
        if height < rows or width < cols:
            return None
        step = max(1, min(height // (rows * 4), width // (cols * 4)))
        sample = np.asarray(image[::step, ::step], dtype=np.float32)
        if sample.ndim == 3:
            sample = sample.mean(axis=2)
        block_r, block_c = sample.shape[0] // rows, sample.shape[1] // cols
        if block_r < 1 or block_c < 1:
            return None
        sample = sample[:rows * block_r, :cols * block_c]
        return sample.reshape(rows, block_r, cols, block_c).mean(axis=(1, 3))
    except Exception:  # noqa: BLE001 - a bad frame just means no picture signal
        return None


def picture_change(previous: Any, current: Any) -> float | None:
    """Median per-block grey-level difference between two thumbnails, or None."""
    if previous is None or current is None:
        return None
    try:
        if previous.shape != current.shape:
            return None
        import numpy as np

        return float(np.median(abs(current - previous)))
    except Exception:  # noqa: BLE001
        return None


def _center(detection: dict[str, Any]) -> tuple[float, float] | None:
    box = detection.get('box')
    if not isinstance(box, dict):
        return None
    try:
        return (
            float(box.get('x') or 0) + float(box.get('width') or 0) / 2.0,
            float(box.get('y') or 0) + float(box.get('height') or 0) / 2.0,
        )
    except (TypeError, ValueError):
        return None


def _area(detection: dict[str, Any]) -> float:
    box = detection.get('box') or {}
    try:
        return float(box.get('width') or 0) * float(box.get('height') or 0)
    except (TypeError, ValueError):
        return 0.0


class _CameraState:
    __slots__ = (
        'target_label', 'target_group', 'target_track_id', 'last_center', 'last_seen',
        'next_command_at', 'paused_until', 'moved_since_home', 'busy', 'state',
        'zoom_in_seconds', 'boost', 'last_error', 'edge_pushes', 'last_steer_at',
        'frame_aspect', 'thumbnail', 'settle', 'steered_since_seen',
        'home_failures', 'next_home_at',
    )

    def __init__(self) -> None:
        self.target_label: str | None = None
        # The followed group (``animal``) the target was picked through, if
        # any: an IR-lit cat read as ``bird`` and then ``dog`` is one target.
        self.target_group: str | None = None
        self.target_track_id: Any = None
        self.last_center: tuple[float, float] | None = None
        self.last_seen = 0.0
        # Earliest time the next command may go out (pulse end + settle).
        self.next_command_at = 0.0
        self.paused_until = 0.0
        self.moved_since_home = False
        # Return-home commands that failed in a row, and when to try again.
        self.home_failures = 0
        self.next_home_at = 0.0
        self.busy = False
        self.state = 'idle'
        # Net zoom this tracker has applied, in seconds at ZOOM_VELOCITY,
        # undone on loss.
        self.zoom_in_seconds = 0.0
        # When the last pan/tilt pulse went out (zoom-in waits for calm).
        self.last_steer_at = 0.0
        # Frame width / height from the last sighting (tilt scaling).
        self.frame_aspect: float | None = None
        # Thumbnail of the last analysed frame, and the wait after the last
        # pulse: {'pulse_end', 'seen_moving'} until the picture settles.
        self.thumbnail: Any = None
        self.settle: dict[str, Any] | None = None
        # A pan/tilt pulse went out since the target was last seen.
        self.steered_since_seen = False
        self.reset_steering()

    def reset_steering(self) -> None:
        # Per axis (pan, tilt): the catch-up multiplier, and the signed error
        # at the last pulse on that axis (None = no pulse since centring).
        self.boost = [1.0, 1.0]
        self.last_error: list[float | None] = [None, None]
        self.edge_pushes = 0

    def drop_target(self) -> None:
        self.target_label = None
        self.target_group = None
        self.target_track_id = None
        self.last_center = None
        self.steered_since_seen = False
        self.reset_steering()


# Re-entrant: a dispatched job clears its busy flag under this lock, and a
# job may run inline on the calling thread (tests, a saturated pool).
_lock = threading.RLock()
_states: dict[str, _CameraState] = {}

# Cameras this tracker has moved and not yet returned home. Persisted so a
# restart does not leave a camera pointing wherever the last pulse left it: the
# in-memory ``moved_since_home`` flag dies with the process. Loaded lazily (one
# KV read), written only when a camera actually enters or leaves the set.
_OFF_HOME_KEY = 'ptz_off_home'
_off_home: set[str] | None = None
# Changes made while the stored set could not be read. They are applied to it
# once it can be: writing them alone would erase every other camera's mark.
_off_home_pending: dict[str, bool] = {}
# Only the entries that existed when this process first loaded the set: those
# are the cameras a PREVIOUS process left away from home. Cameras this process
# moves are tracked in ``_off_home`` too, but they already have their own live
# ``moved_since_home`` timer and must not be pulled home early.
_startup_recovery: set[str] = set()


def _load_off_home_locked() -> set[str]:
    """The cameras away from home; read again next time if the read fails."""
    global _off_home
    if _off_home is not None:
        return _off_home
    try:
        raw = _state.database.get_setting(_OFF_HOME_KEY)
    except Exception as exc:  # noqa: BLE001 - no DB yet / locked: tried again on the next call
        logger.debug('PTZ off-home state load failed: %s', exc)
        return {camera_id for camera_id, away in _off_home_pending.items() if away}
    stored = {str(camera_id) for camera_id in raw if str(camera_id)} if isinstance(raw, list) else set()
    _startup_recovery.update(stored - _off_home_pending.keys())
    _off_home = set(stored)
    for camera_id, away in _off_home_pending.items():
        (_off_home.add if away else _off_home.discard)(camera_id)
    _off_home_pending.clear()
    if _off_home != stored:
        _save_off_home_locked(_off_home)
    return _off_home


def _save_off_home_locked(known: set[str]) -> None:
    try:
        _state.database.set_setting(
            _OFF_HOME_KEY, sorted(known),
            time.strftime('%Y-%m-%dT%H:%M:%S+00:00', time.gmtime()),
        )
    except Exception as exc:  # noqa: BLE001 - recovery is best-effort
        logger.debug('PTZ off-home state save failed: %s', exc)


def _set_off_home_locked(camera_id: str, off_home: bool) -> None:
    """Record (and persist) whether ``camera_id`` is away from home."""
    known = _load_off_home_locked()
    # Either way start-up recovery is over: the camera is home, or this process
    # moved it and its own return-home timer now decides.
    _startup_recovery.discard(camera_id)
    if _off_home is None:
        _off_home_pending[camera_id] = off_home
        return
    if (camera_id in known) == off_home:
        return
    if off_home:
        known.add(camera_id)
    else:
        known.discard(camera_id)
    _save_off_home_locked(known)


def _recover_off_home_locked(
    camera_id: str,
    state: _CameraState,
    settings: dict[str, Any],
    conn: Any,
    now: float,
    mover: Callable[..., None],
) -> bool:
    """Return a camera a previous process left away from home.

    Called only when there is nothing to follow, so a restart cannot pull the
    camera home while a subject is actually in view.
    """
    _load_off_home_locked()  # populates _startup_recovery on the first call
    if camera_id not in _startup_recovery or now < state.next_command_at:
        return False
    if settings['return_home_seconds'] <= 0:
        # Homing is disabled now: respect that instead of retrying on every
        # restart for ever.
        _set_off_home_locked(camera_id, False)
        return False
    return _send_home_locked(camera_id, state, settings, conn, now, mover, 'startup home')


def _send_home_locked(
    camera_id: str,
    state: _CameraState,
    settings: dict[str, Any],
    conn: Any,
    now: float,
    mover: Callable[..., None],
    what: str,
) -> bool:
    """Send the camera home; it counts as home only once the command succeeds.

    Until then ``moved_since_home`` and the persisted off-home mark stay set, so
    a failed command is sent again later, also after a restart. Manual PTZ use
    clears both, which cancels the retry.
    """
    if now < state.next_home_at:
        return False
    preset = settings['home_preset']

    def _finished(succeeded: bool | None) -> None:
        if succeeded is None:
            return  # never sent: the next cycle sends a fresh one
        if not succeeded:
            if camera_id not in _load_off_home_locked():
                return  # aimed by hand meanwhile: nothing left to retry
            delay = min(MAX_HOME_RETRY_SECONDS, HOME_RETRY_SECONDS * 2 ** min(state.home_failures, 10))
            state.home_failures += 1
            state.next_home_at = now + delay
            return
        state.home_failures = 0
        state.next_home_at = 0.0
        state.moved_since_home = False
        state.zoom_in_seconds = 0.0
        current = _states.get(camera_id)
        if current is None or not current.moved_since_home:
            # Not when tracking was reset meanwhile and has moved it again.
            _set_off_home_locked(camera_id, False)

    if not _dispatch(
        camera_id, state, lambda: mover('home', camera_id, conn, preset), what,
        on_finished=_finished,
        # One camera-log entry per outage, not one per retry.
        log_failure=not state.home_failures,
    ):
        return False
    state.next_command_at = now + HOME_MOVE_SECONDS
    state.settle = None
    state.state = 'returning'
    return True


_executor: ThreadPoolExecutor | None = None
_executor_workers = 0
# A shared pool sized to the cameras that actually track. With a fixed four
# workers, five or more pulsing cameras queued behind each other and each pulse
# ran seconds after the frame it was computed from. The pool is grown (never
# shrunk) when another camera starts tracking; the previous pool keeps its own
# pending jobs and stops accepting new ones.
MAX_TRACK_WORKERS = 32


def _get_executor() -> ThreadPoolExecutor:
    global _executor, _executor_workers
    with _lock:
        wanted = max(4, min(MAX_TRACK_WORKERS, len(_states)))
        if _executor is None or wanted > _executor_workers:
            previous = _executor
            _executor = ThreadPoolExecutor(max_workers=wanted, thread_name_prefix='ptz-track')
            _executor_workers = wanted
            if previous is not None:
                previous.shutdown(wait=False)
        return _executor


def _state_for(camera_id: str) -> _CameraState:
    state = _states.get(camera_id)
    if state is None:
        state = _states[camera_id] = _CameraState()
    return state


def reset_auto_tracking(camera_id: str | None = None) -> None:
    """Forget tracking state for one camera (or all of them)."""
    with _lock:
        if camera_id is None:
            _states.clear()
        else:
            _states.pop(str(camera_id), None)


def note_manual_ptz(camera_id: str, *, now: float | None = None) -> None:
    """A person used the PTZ controls: pause tracking and drop the target."""
    now = time.monotonic() if now is None else now
    with _lock:
        state = _state_for(str(camera_id))
        state.paused_until = now + MANUAL_PAUSE_SECONDS
        state.drop_target()
        state.moved_since_home = False
        state.home_failures = 0
        state.next_home_at = 0.0
        # A manual aim is the operator's end state: forget the persisted
        # "away from home" mark too, or the next restart would undo it.
        _set_off_home_locked(str(camera_id), False)
        # (moved_since_home was cleared just above, which also cancels a
        # pending return-home; a later tracking pulse arms it again.)
        state.last_seen = now
        # The operator may have zoomed: the tracker's own zoom accounting no
        # longer describes the lens, so it must not "undo" their zoom later.
        state.zoom_in_seconds = 0.0


def _dispatch(
    camera_id: str,
    state: _CameraState,
    job: Callable[[], None],
    what: str,
    *,
    on_finished: Callable[[bool | None], None] | None = None,
    log_failure: bool = True,
) -> bool:
    """Run ``job`` on the worker pool unless this camera is still busy.

    ``on_finished`` is called under the lock with whether the job succeeded, or
    None when it was dropped as stale without running.
    """
    if state.busy:
        return False
    state.busy = True
    submitted_at = time.monotonic()

    def _run() -> None:
        succeeded: bool | None = None
        try:
            waited = time.monotonic() - submitted_at
            if waited > STALE_COMMAND_SECONDS:
                # The pool was saturated by other cameras long enough for this
                # pulse to describe the past. Move nothing and let the next
                # cycle steer from a current frame instead.
                logger.debug(
                    'Dropping a stale %s command for %s after %.1fs in the queue',
                    what, camera_id, waited,
                )
                return
            succeeded = False
            job()
            succeeded = True
        except Exception as exc:  # noqa: BLE001 - a camera error must not kill the worker
            if not log_failure:
                logger.debug('Auto-track %s failed again for %s: %s', what, camera_id, exc)
                return
            # Command failures are per-camera ground truths: they belong in
            # the camera log (warning severity), alongside the transitions.
            log_camera_diagnostic(
                camera_id, 'ptz_move_failed', f'Auto-track {what} failed: {exc}',
                severity='warning', details={'action': what, 'error': str(exc)},
            )
        finally:
            with _lock:
                state.busy = False
                if on_finished is not None:
                    on_finished(succeeded)

    try:
        _get_executor().submit(_run)
    except Exception:  # noqa: BLE001 - reset the busy flag before propagating
        with _lock:
            state.busy = False
        raise
    return True


def _pick_new_target(
    candidates: list[dict[str, Any]], labels: list[str],
) -> dict[str, Any] | None:
    from app.zone_schema import label_matches

    # Only something moving is worth following. Picking the largest box let a
    # parked car - always bigger than a person - win, and a parked car never
    # leaves, so the camera stayed on it. ``still`` objects are never picked,
    # nor ``unknown`` ones (judged while the camera itself moves, when a parked
    # car cannot be told from a walking person). A detection with no motion
    # state at all (no motion classifier ran) stays eligible.
    eligible = [
        det for det in candidates
        if isinstance(det, dict)
        and int(det.get('track_age') or 0) >= ACQUIRE_MIN_AGE
        and _center(det) is not None
        and det.get('motion_state', 'moving') == 'moving'
        and any(label_matches(det.get('label'), label) for label in labels)
    ]
    # The largest box is usually the closest subject - the one worth following.
    return max(eligible, key=_area) if eligible else None


def _update_boost(state: _CameraState, axis: int, error: float, dead_zone: float) -> float:
    """Catch-up multiplier for one axis at a pulse (see BOOST_STEP)."""
    if abs(error) <= dead_zone:
        state.boost[axis] = 1.0
        state.last_error[axis] = None
        return 1.0
    previous = state.last_error[axis]
    if previous is not None:
        if (previous > 0) != (error > 0):
            # Overshot: the target is now on the other side. Start gentle.
            state.boost[axis] = 1.0
        elif abs(error) >= abs(previous) * BOOST_PROGRESS:
            # The last pulse did not gain on it: it is moving away.
            state.boost[axis] = min(MAX_BOOST, state.boost[axis] * BOOST_STEP)
    return state.boost[axis]


def _begin_settle(state: _CameraState, now: float, duration: float) -> None:
    """A pulse went out: wait for the picture to show it before steering again."""
    state.settle = {'pulse_end': now + duration, 'seen_moving': False}


def _picture_settled(state: _CameraState, now: float, change: float | None) -> bool:
    """Whether the picture has caught up with the last pulse.

    Settled once a frame showed the move (``PICTURE_MOVING_DIFF``) and a later
    pair of frames after the pulse ended agree (``PICTURE_STILL_DIFF``). With
    no picture signal this cycle, the fixed ``next_command_at`` wait decides.
    """
    wait = state.settle
    if wait is None:
        return True
    if change is None:
        state.settle = None
        return True
    elapsed = now - wait['pulse_end']
    if change >= PICTURE_MOVING_DIFF:
        wait['seen_moving'] = True
    elif wait['seen_moving'] and change < PICTURE_STILL_DIFF and elapsed >= 0:
        state.settle = None
        return True
    if elapsed >= PICTURE_MAX_WAIT or (not wait['seen_moving'] and elapsed >= PICTURE_NO_MOVE_WAIT):
        state.settle = None
        return True
    return False


def _move_note(pan: float, tilt: float, zoom: float, duration: float) -> dict[str, Any]:
    return {'pan': round(pan, 3), 'tilt': round(tilt, 3), 'zoom': round(zoom, 3), 'seconds': round(duration, 2)}


def _follow_group(label: str, labels: list[str]) -> str | None:
    """The followed group (``animal``) that covers ``label``, if any."""
    from app.label_groups import cached_label_groups
    from app.zone_schema import canonical_label

    groups = cached_label_groups()
    for configured in labels:
        group = canonical_label(configured)
        if group != label and label in groups.get(group, ()):
            return group
    return None


def _set_target_label(state: _CameraState, target: dict[str, Any], labels: list[str]) -> None:
    from app.zone_schema import canonical_label

    state.target_label = canonical_label(target.get('label'))
    state.target_group = _follow_group(state.target_label, labels)


def _follow(state: _CameraState, visible: list[dict[str, Any]], *, max_jump: float = MAX_FOLLOW_JUMP) -> dict[str, Any] | None:
    from app.zone_schema import canonical_label, label_matches

    # The target's own label, or any label of the group it was picked
    # through: the detector's label for one animal can change every cycle.
    same_label = [
        det for det in visible
        if isinstance(det, dict)
        and (canonical_label(det.get('label')) == state.target_label
             or (state.target_group is not None and label_matches(det.get('label'), state.target_group)))
        and _center(det) is not None
    ]
    if state.target_track_id is not None:
        for det in same_label:
            if det.get('track_id') == state.target_track_id:
                return det
    if state.last_center is None or not same_label:
        return None
    lx, ly = state.last_center
    if state.steered_since_seen and not state.edge_pushes:
        # The camera turned towards the target: look where that put it.
        lx += (0.5 - lx) * REFIND_TOWARD_CENTRE
        ly += (0.5 - ly) * REFIND_TOWARD_CENTRE
        max_jump = max(max_jump, REFIND_MAX_JUMP)

    def _distance(det: dict[str, Any]) -> float:
        cx, cy = _center(det)  # type: ignore[misc]
        return ((cx - lx) ** 2 + (cy - ly) ** 2) ** 0.5

    nearest = min(same_label, key=_distance)
    return nearest if _distance(nearest) <= max_jump else None


def update_auto_tracking(
    camera_id: str,
    camera_settings: dict[str, Any],
    *,
    candidates: list[dict[str, Any]],
    visible: list[dict[str, Any]],
    image: Any = None,
    now: float | None = None,
    mover: Callable[..., None] | None = None,
) -> dict[str, Any] | None:
    """Run one control step; return a status dict, or None when tracking is off.

    ``candidates`` are this cycle's confirmed, zone-scoped object detections
    (eligible to start a track); ``visible`` is every tracked detection this
    cycle (used to keep following once the camera has moved). ``image`` is the
    decoded frame, used only to tell when the picture has settled after a
    pulse. ``mover`` is a test seam; by default commands go to the camera
    through ``app.ptz``.

    The status says what this step decided, for the live page and the
    recording's detection log: ``event`` is ``move`` (a pulse went out, see
    ``move``), ``edge_push``, ``wait_picture`` (waiting for the picture to
    settle), ``wait_move`` (the last command is still running), ``centred``,
    ``holding`` (target not seen), ``lost``, ``zoom_out`` or ``home``.
    ``error`` is the target's offset from centre (x right, y down).
    """
    from app.ptz import ptz_connection

    camera_id = str(camera_id)
    ptz_config = camera_settings.get('ptz') if isinstance(camera_settings.get('ptz'), dict) else {}
    settings = normalize_auto_track_settings(ptz_config.get('auto_track'))
    if not settings['enabled'] or not settings['labels']:
        with _lock:
            _states.pop(camera_id, None)
        return None
    conn = ptz_connection(camera_settings)
    if conn is None:
        return None
    now = time.monotonic() if now is None else now
    mover = mover or _default_mover
    thumbnail = picture_thumbnail(image) if image is not None else None

    with _lock:
        state = _state_for(camera_id)
        change = picture_change(state.thumbnail, thumbnail)
        state.thumbnail = thumbnail
        settled = _picture_settled(state, now, change)
        if now < state.paused_until:
            state.state = 'paused'
            return _status(state, now)
        note: dict[str, Any] = {}
        if not candidates and not visible and _recover_off_home_locked(
            camera_id, state, settings, conn, now, mover,
        ):
            # A previous process moved this camera and never brought it back.
            return _status(state, now, {'event': 'home', 'recovered': True})

        # After pushing the camera off the edge after a lost target, the
        # target reappears somewhere else in the frame: accept the nearest
        # same-label box anywhere.
        max_jump = 1.5 if state.edge_pushes else MAX_FOLLOW_JUMP
        target = _follow(state, visible, max_jump=max_jump) if state.target_label else None
        if target is None and state.target_label and now - state.last_seen > settings['lost_seconds']:
            # Track transitions belong in the per-camera log (camera-log page),
            # not the application logger that carried them before.
            log_camera_diagnostic(
                camera_id, 'ptz_track_lost',
                f'Lost the {state.target_label}',
                details={'label': state.target_label, 'track_id': state.target_track_id},
            )
            note.update(event='lost', lost_label=state.target_label, lost_track_id=state.target_track_id)
            state.drop_target()
        if target is None and state.target_label is None:
            target = _pick_new_target(candidates, settings['labels'])
            if target is not None:
                _set_target_label(state, target, settings['labels'])
                note['acquired'] = True
                log_camera_diagnostic(
                    camera_id, 'ptz_track_acquired',
                    f'Following {state.target_label} (track {target.get("track_id")})',
                    details={'label': state.target_label, 'track_id': target.get('track_id')},
                )
        elif target is not None and target.get('motion_state') == 'still':
            # The target has stopped (or was a parked object all along) and
            # something else worth following is moving: follow that instead.
            mover_target = _pick_new_target(
                [det for det in candidates if det.get('track_id') != target.get('track_id')],
                settings['labels'],
            )
            if mover_target is not None:
                _set_target_label(state, mover_target, settings['labels'])
                state.reset_steering()
                note['acquired'] = True
                log_camera_diagnostic(
                    camera_id, 'ptz_track_switched',
                    f'Switched from the still {target.get("label")} to the moving {state.target_label}'
                    f' (track {mover_target.get("track_id")})',
                    details={
                        'from_label': target.get('label'), 'from_track_id': target.get('track_id'),
                        'to_label': state.target_label, 'track_id': mover_target.get('track_id'),
                    },
                )
                target = mover_target

        if target is not None:
            if state.target_track_id is not None and target.get('track_id') != state.target_track_id:
                # Followed by position, not identity: a different track id
                # (the same object re-identified, or another one nearby).
                note['switched_from'] = state.target_track_id
            state.target_track_id = target.get('track_id')
            if state.target_group is not None:
                # Its latest label, so status and the loss log name what it was last seen as.
                from app.zone_schema import canonical_label
                state.target_label = canonical_label(target.get('label'))
            state.last_center = _center(target)
            state.last_seen = now
            state.state = 'tracking'
            state.edge_pushes = 0
            state.steered_since_seen = False
            cx, cy = state.last_center  # type: ignore[misc]
            note['error'] = [round(cx - 0.5, 3), round(cy - 0.5, 3)]
            pan = axis_velocity(cx - 0.5, settings['dead_zone'], settings['speed'])
            # Image y grows downwards; ONVIF/Pelco-D tilt is positive upwards.
            tilt = -axis_velocity(cy - 0.5, settings['dead_zone'], settings['speed'])
            state.frame_aspect = target.get('_frame_aspect') or state.frame_aspect
            tilt = _scale_tilt(tilt, tilt_scale(state.frame_aspect), settings['speed'])
            boost = 1.0
            zoom = 0.0
            if settings['zoom']:
                try:
                    box_height = float((target.get('box') or {}).get('height') or 0)
                except (TypeError, ValueError):
                    box_height = 0.0
                zoom = zoom_velocity(
                    cx - 0.5, cy - 0.5, box_height, settings['target_size'],
                    centred=not (pan or tilt) and now - state.last_steer_at >= ZOOM_SETTLED_SECONDS,
                )
                if zoom < 0 and state.zoom_in_seconds <= 0 and box_height <= settings['target_size'] * ZOOM_OUT_RATIO:
                    # An edge zoom-out only undoes our own zoom-in; it never
                    # widens past where tracking started.
                    zoom = 0.0
            ready = now >= state.next_command_at and not state.busy and settled
            zoomed_in = state.zoom_in_seconds > 0
            if ready and (pan or tilt) and zoomed_in:
                # Zoomed in, a pulse moves the picture further: no catch-up
                # boost (and shorter pulses below), or it overshoots.
                state.reset_steering()
            elif ready and (pan or tilt):
                # Boost is judged only when a pulse can actually go out, so a
                # cycle that is still settling does not count as "no gain".
                pan_boost = _update_boost(state, 0, cx - 0.5, settings['dead_zone'])
                pan = max(-1.0, min(1.0, pan * pan_boost))
                boost = pan_boost if pan else 1.0
            elif ready:
                state.reset_steering()
            if pan or tilt:
                duration = min(
                    MAX_BOOSTED_PULSE_SECONDS,
                    pulse_seconds(max(abs(cx - 0.5), abs(cy - 0.5)), settings['dead_zone']) * boost,
                )
                if zoomed_in:
                    duration = max(MIN_PULSE_SECONDS, duration * ZOOMED_PULSE_SCALE)
            else:
                duration = PULSE_SECONDS
            # One command carries pan, tilt and zoom for the same duration, so
            # a zoom riding on a long pan pulse is slowed to change the lens by
            # one standard zoom step (PULSE_SECONDS at ZOOM_VELOCITY).
            zoom = scaled_zoom(zoom, duration)
            if zoom and (pan or tilt) and conn.protocol == 'tcp_pelcod':
                # Pelco-D zoom has no speed byte, so it cannot be slowed to fit
                # a long pan pulse: zoom only in its own short pulses there.
                zoom = 0.0
            if not (pan or tilt or zoom):
                note['event'] = 'centred'
            elif not ready:
                note['event'] = 'wait_move' if state.busy or now < state.next_command_at else 'wait_picture'
            elif _dispatch(camera_id, state, lambda: mover('move', camera_id, conn, pan, tilt, zoom, duration), 'move'):
                if pan:
                    state.last_error[0] = cx - 0.5
                if tilt:
                    state.last_error[1] = cy - 0.5
                if pan or tilt:
                    state.last_steer_at = now
                    state.steered_since_seen = True
                state.next_command_at = now + duration + SETTLE_SECONDS
                _begin_settle(state, now, duration)
                state.moved_since_home = True
                _set_off_home_locked(camera_id, True)
                state.zoom_in_seconds += zoom_amount(zoom, duration)
                note.update(event='move', move=_move_note(pan, tilt, zoom, duration))
                if boost > 1.0:
                    note['boost'] = round(boost, 2)
            else:
                note['event'] = 'wait_move'
            return _status(state, now, note)

        if state.target_label is not None:
            state.state = 'tracking'
            note['event'] = 'holding'
            lx, ly = state.last_center or (0.5, 0.5)
            if (
                max(abs(lx - 0.5), abs(ly - 0.5)) >= EDGE_ERROR
                and state.edge_pushes < MAX_EDGE_PUSHES
                and now >= state.next_command_at
                and settled
            ):
                # Last seen at the edge: it has most likely walked out of the
                # picture (half out, so the detector misses it). Keep turning
                # after it instead of freezing until it is lost.
                pan = axis_velocity(lx - 0.5, EDGE_ERROR - 0.01, settings['speed'])
                tilt = -axis_velocity(ly - 0.5, EDGE_ERROR - 0.01, settings['speed'])
                tilt = _scale_tilt(tilt, tilt_scale(state.frame_aspect), settings['speed'])
                duration = MAX_PULSE_SECONDS
                zoom = 0.0
                if state.zoom_in_seconds > 0:
                    # Zoomed in: a shorter push, and widen out at the same time
                    # (not on Pelco-D, whose zoom cannot be slowed) so the
                    # target is easier to find again.
                    duration = MAX_PULSE_SECONDS * ZOOMED_PULSE_SCALE
                    if conn.protocol != 'tcp_pelcod':
                        zoom = scaled_zoom(-ZOOM_VELOCITY, duration)
                if _dispatch(camera_id, state, lambda: mover('move', camera_id, conn, pan, tilt, zoom, duration), 'edge follow'):
                    state.edge_pushes += 1
                    state.moved_since_home = True
                    _set_off_home_locked(camera_id, True)
                    state.last_steer_at = now
                    state.zoom_in_seconds = max(0.0, state.zoom_in_seconds + zoom_amount(zoom, duration))
                    state.next_command_at = now + duration + SETTLE_SECONDS
                    _begin_settle(state, now, duration)
                    note.update(event='edge_push', move=_move_note(pan, tilt, zoom, duration))
            # Otherwise briefly out of view (a missed detection, behind a
            # bush): hold still and keep the target until ``lost_seconds``.
            return _status(state, now, note)

        state.state = 'idle'
        if (
            state.zoom_in_seconds > 0
            and now >= state.next_command_at
            and settled
        ):
            # Lost the target while zoomed in: widen back out, one pulse a
            # cycle, so the next subject can be found without waiting for the
            # return-home delay.
            if _dispatch(camera_id, state, lambda: mover('move', camera_id, conn, 0.0, 0.0, -ZOOM_VELOCITY, PULSE_SECONDS), 'zoom out'):
                state.zoom_in_seconds = max(0.0, state.zoom_in_seconds - PULSE_SECONDS)
                state.next_command_at = now + PULSE_SECONDS + SETTLE_SECONDS
                _begin_settle(state, now, PULSE_SECONDS)
                note.setdefault('event', 'zoom_out')
            return _status(state, now, note)
        if (
            state.moved_since_home
            and settings['return_home_seconds'] > 0
            and now - state.last_seen >= settings['return_home_seconds']
            and now >= state.next_command_at
        ):
            if _send_home_locked(camera_id, state, settings, conn, now, mover, 'return home'):
                note.setdefault('event', 'home')
        return _status(state, now, note)


def _default_mover(action: str, camera_id: str, conn: Any, *args: Any) -> None:
    from app.detection_state import mark_camera_motion
    from app.ptz import ptz_goto_home, ptz_move

    if action == 'move':
        pan, tilt, zoom, duration = args
        mark_camera_motion(camera_id, duration, reason='auto_track')
        ptz_move(conn, pan, tilt, duration, zoom=zoom)
    elif action == 'home':
        (preset,) = args
        mark_camera_motion(camera_id, HOME_MOVE_SECONDS, reason='auto_track_home')
        if not ptz_goto_home(conn, preset):
            log_camera_diagnostic(
                camera_id, 'ptz_no_home_preset',
                'No home preset set for this protocol; staying put',
                severity='warning',
            )


def _status(state: _CameraState, now: float, note: dict[str, Any] | None = None) -> dict[str, Any]:
    status: dict[str, Any] = {'state': state.state, **(note or {})}
    if state.state == 'tracking':
        status['label'] = state.target_label
        status['track_id'] = state.target_track_id
    elif state.state == 'paused':
        status['resumes_in'] = round(max(0.0, state.paused_until - now), 1)
    return status
