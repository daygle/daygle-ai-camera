"""The frame-motion engines: MOG2 background subtraction, or the diff fallback.

Extracted from ``app/detection_state.py``. ``detect_frame_motion`` is the single
entry point: it resolves the camera's tuning, picks the engine and fails closed
-- a frame that cannot be decoded or processed is never evidence of motion. Both
engines return ``(has_motion, confidence, diff_mask, raw_fraction)`` and keep
their per-camera models in :mod:`app.state` under a striped lock, so a camera's
Day/Night profile cannot resize another camera's model.
"""
from __future__ import annotations

import io
import logging
import time
from contextlib import ExitStack, contextmanager
from typing import Any

import cv2

import app.state as _state


logger = logging.getLogger('daygle.ai.detection')


_EXPECTED_MOTION_ERRORS = (ValueError, TypeError, MemoryError, OSError, cv2.error)

# Motion errors fail closed. A decode/processing failure is not evidence of
# movement: returning synthetic motion here lets a default motion rule pass and
# can create a recording of a static scene. The warning below identifies the
# bad-frame condition so the camera source can be repaired separately.

# Per-camera throttle for the motion-gate diagnostic line below (keeps a
# debug run from flooding the log at ~4 Hz per camera).
_motion_log_last_at: dict[str, float] = {}
_MOTION_LOG_INTERVAL = 5.0  # seconds


def clear_motion_log_throttle(camera_ids: set[str]) -> None:
    """Drop the per-camera motion-gate log throttle entries (camera removed)."""
    for camera_id in camera_ids:
        _motion_log_last_at.pop(camera_id, None)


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
        _state._frame_motion_earlier_frame.pop(camera_id, None)
        _state._frame_motion_last_gray.pop(camera_id, None)
        _state._frame_motion_mog2.pop(camera_id, None)
        _state._frame_motion_mog2_meta.pop(camera_id, None)
        _state._frame_motion_scene_streak.pop(camera_id, None)
        _state._frame_motion_shadow_mask.pop(camera_id, None)
        _state._animal_visits.pop(camera_id, None)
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


def current_and_background(camera_id: str, diff_mask: Any = None) -> tuple[Any, Any] | None:
    """The last motion thumbnail and the scene the engine expected, both as grey
    float arrays, or ``None`` when they are missing or do not fit ``diff_mask`` (if given)."""
    import numpy as np

    with frame_motion_lock(camera_id):
        current = _state._frame_motion_last_frame.get(camera_id)
        if current is None or (diff_mask is not None and current.shape[:2] != diff_mask.shape):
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
    return current.astype(np.float32, copy=False), background.astype(np.float32, copy=False)


# A detection's changed pixels are only light when the picture around its box
# changed as well (a beam is wider than what it falls on) and the box still shows
# the background's own pattern. A subject covers that pattern.
_LIGHT_SURROUND = 0.75           # how far around the box to look, in box sizes
_LIGHT_SURROUND_CHANGED = 0.1    # changed share of those surroundings
_LIGHT_SAME_PATTERN = 0.8        # correlation of the box with its background
_LIGHT_MIN_CELLS = 8
_LIGHT_MIN_CONTRAST = 2.0        # grey levels; a flat patch has no pattern to compare
_LIGHT_WHITE = 250.0             # a burnt-out pixel shows nothing


def mark_light_only_changes(camera_id: str, detections: list[dict[str, Any]], diff_mask: Any) -> list[dict[str, Any]]:
    """Stamp ``_light_only`` on detections whose changed pixels are only light.

    A headlight sweep changes nearly every pixel it crosses, so a parked car the
    detector briefly takes for a person or an animal would read as moving. Any
    doubt leaves the detection unstamped, so it is judged as before.
    """
    import numpy as np

    if not detections or diff_mask is None:
        return detections
    pictures = None
    height, width = diff_mask.shape

    def cells(box: dict[str, Any], pad: float) -> tuple[slice, slice]:
        x, y, w, h = (float(box.get(key) or 0.0) for key in ('x', 'y', 'width', 'height'))
        return (
            slice(max(0, round((y - pad * h) * height)), max(0, min(height, round((y + (1 + pad) * h) * height)))),
            slice(max(0, round((x - pad * w) * width)), max(0, min(width, round((x + (1 + pad) * w) * width)))),
        )

    for detection in detections:
        box = detection.get('box')
        if not isinstance(box, dict):
            continue
        try:
            inside, wider = diff_mask[cells(box, 0.0)], diff_mask[cells(box, _LIGHT_SURROUND)]
            changed, surround = int(inside.sum()), wider.size - inside.size
            if not changed or surround <= 0 or int(wider.sum()) - changed < surround * _LIGHT_SURROUND_CHANGED:
                continue
            if pictures is None:
                pictures = current_and_background(camera_id, diff_mask)
                if pictures is None:
                    return detections
            now, before = (picture[cells(box, 0.0)] for picture in pictures)
            shown = (now < _LIGHT_WHITE) & (before < _LIGHT_WHITE)
            now, before = now[shown], before[shown]
            if now.size < _LIGHT_MIN_CELLS or min(now.std(), before.std()) < _LIGHT_MIN_CONTRAST:
                continue
            if float(np.corrcoef(now, before)[0, 1]) >= _LIGHT_SAME_PATTERN:
                detection['_light_only'] = True
        except _EXPECTED_MOTION_ERRORS as exc:
            logger.debug('Could not compare a detection with its background for %s: %s', camera_id, exc)
    return detections


_LIGHT_WINDOW = 1 / 70           # how far around a pixel to compare, as a share of the picture width


def light_only_pixels(now: Any, before: Any) -> Any:
    """Where two grey pictures show the same pattern, however bright it is.

    Headlights and torches brighten what is already there, so the background's
    own pattern still shows around such a pixel. A subject covers that pattern.
    Where there is no pattern to compare, the pixel is not marked.
    """
    import numpy as np

    size = max(5, round(now.shape[1] * _LIGHT_WINDOW)) | 1

    def around(picture: Any) -> Any:
        return cv2.blur(picture, (size, size))

    # Deviations from one overall level keep the float32 variances exact.
    now, before = now - 128.0, before - 128.0
    now_mean, before_mean = around(now), around(before)
    now_var = np.maximum(around(now * now) - now_mean * now_mean, 0.0)
    before_var = np.maximum(around(before * before) - before_mean * before_mean, 0.0)
    shared = around(now * before) - now_mean * before_mean
    patterned = np.minimum(now_var, before_var) >= _LIGHT_MIN_CONTRAST ** 2
    return patterned & (shared >= _LIGHT_SAME_PATTERN * np.sqrt(now_var * before_var))


def motion_localization_mask(camera_id: str, diff_mask: Any) -> Any:
    """The raw motion mask without the pixels where only the light changed."""
    pictures = current_and_background(camera_id, diff_mask)
    if pictures is None:
        return None
    return _denoise_mask(diff_mask & ~light_only_pixels(*pictures))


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


# When a camera changes its own exposure or infrared level, nearly the whole
# picture gets brighter or darker together. Each brightness of the scene then maps
# to one new brightness, so a changed pixel that merely followed that mapping did
# not move. Headlights light only part of the picture and never get this far.
_EXPOSURE_MIN_STEP = 0.05        # relative brightness change of the typical block
_EXPOSURE_AGREEING_BLOCKS = 0.85  # share of blocks that changed the same way ...
_EXPOSURE_AGREEING_STEP = 0.25   # ... by at least this share of the typical change
_EXPOSURE_SAME_SCENE = 0.8        # correlation of the blocks before and after
_EXPOSURE_BLOCKS = (21, 16)
_EXPOSURE_LEVELS = 32
_EXPOSURE_TOLERANCE = (0.18, 8.0)  # share of the expected brightness, plus grey levels


def _exposure_changed(before: Any, now: Any) -> bool:
    """Whether the whole picture got brighter or darker between two frames, with
    the same scene still in view (a covered lens darkens everything too)."""
    import numpy as np

    before, now = (
        _grey(cv2.resize(picture, _EXPOSURE_BLOCKS, interpolation=cv2.INTER_AREA)) for picture in (before, now)
    )
    # Near-black blocks stay black and burnt-out ones stay white at any exposure.
    telling = (np.maximum(before, now) > 12) & (np.minimum(before, now) < 245)
    if telling.mean() < 0.3:
        return False
    before, now = before[telling], now[telling]
    change = np.log((now + 4) / (before + 4))
    typical = float(np.median(change))
    if abs(typical) < _EXPOSURE_MIN_STEP:
        return False
    # A subject in view changes its own blocks differently: judge by the rest.
    agreeing = change * np.sign(typical) > abs(typical) * _EXPOSURE_AGREEING_STEP
    if float(np.mean(agreeing)) < _EXPOSURE_AGREEING_BLOCKS:
        return False
    before, now = before[agreeing], now[agreeing]
    return min(before.std(), now.std()) >= 1 and float(np.corrcoef(before, now)[0, 1]) >= _EXPOSURE_SAME_SCENE


def _grey(picture: Any) -> Any:
    import numpy as np

    return (cv2.cvtColor(picture, cv2.COLOR_BGR2GRAY) if picture.ndim == 3 else picture).astype(np.float32, copy=False)


def _unlike_exposure_change(current: Any, previous: Any, background: Any) -> Any:
    """Where the picture did more than follow a camera-wide exposure change, as a
    boolean mask, or ``None`` when the exposure did not change.

    ``current`` is compared with the frame before it and with the learned
    ``background``: the model needs a few frames to accept the new brightness.
    What a subject covers does not follow the mapping, so it stays motion.
    """
    import numpy as np

    if background is None or background.shape != current.shape:
        return None
    if not _exposure_changed(background, current) and (
        previous is None or previous.shape != current.shape or not _exposure_changed(previous, current)
    ):
        return None
    current, background = _grey(current), _grey(background)
    level = np.clip(background * (_EXPOSURE_LEVELS / 256.0), 0, _EXPOSURE_LEVELS - 1).astype(np.uint8)
    enough = max(8, background.size // 1500)
    levels, mapped = [], []
    for index in range(_EXPOSURE_LEVELS):
        values = current[level == index]
        if values.size >= enough:
            levels.append((index + 0.5) * 256.0 / _EXPOSURE_LEVELS)
            mapped.append(float(np.median(values)))
    if len(levels) < 2:
        return None
    expected = np.interp(background, levels, mapped)
    share, floor = _EXPOSURE_TOLERANCE
    return np.abs(current - expected) > share * expected + floor


def _keep_earlier_frame(camera_id: str, previous_frame: Any) -> None:
    """Keep the check before the last one. Call with the camera's motion lock held."""
    if previous_frame is None:
        _state._frame_motion_earlier_frame.pop(camera_id, None)
    else:
        _state._frame_motion_earlier_frame[camera_id] = previous_frame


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
        _keep_earlier_frame(camera_id, previous_frame)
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
        moved = (
            _unlike_exposure_change(resized, previous_frame, subtractor.getBackgroundImage())
            if mask.any() else None
        )
        if moved is not None:
            mask &= moved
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
            shadow_inclusive = raw >= 127 if moved is None else (raw >= 127) & moved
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

    Threshold parameters left as ``None`` fall back to the ``_MOTION_*``
    constants in :mod:`app.state`. They are resolved at call time so operators
    can tune sensitivity without touching code.
    Callers that pass explicit kwargs (for example
    ``process_live_stream_alerts``) are unaffected. The ``None`` defaults are
    deliberate: they mark a parameter that the function body resolves.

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
            moved = _unlike_exposure_change(current, previous_frame, background) if diff_mask.any() else None
            if moved is not None:
                diff_mask &= moved
            changed_fraction = float(np.mean(diff_mask))
            _state._frame_motion_last_frame[camera_id] = current
            _keep_earlier_frame(camera_id, previous_frame)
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
