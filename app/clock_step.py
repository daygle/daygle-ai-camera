"""Recovery when the system clock is set back while the app is running.

Detection intervals, retry times, cooldowns and the age of every ingest file
are measured on the wall clock, because they are compared with file times and
stored timestamps. After the clock is set back (a time server correcting a
clock that ran ahead, a virtual machine resuming, a manual change) those stamps
lie in the future: every check reads as "just done" and every new frame as
older than its ingest, so detection used to stop until the clock had caught up.

The live monitor asks ``ClockStepWatch`` on every pass and calls
``recover_from_clock_step`` when the clock went back. A forward step needs
nothing: everything is simply due.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

import app.state as _state

logger = logging.getLogger('daygle.ai.cameras')

# Smaller corrections only delay a check by that much.
MIN_STEP_SECONDS = 5.0


class ClockStepWatch:
    """Notices the wall clock falling behind the monotonic one."""

    def __init__(self) -> None:
        self._offset = time.time() - time.monotonic()

    def seconds_set_back(self) -> float:
        """How far the clock was set back since the last call; 0 when it was not."""
        offset = time.time() - time.monotonic()
        step, self._offset = self._offset - offset, offset
        return step if step >= MIN_STEP_SECONDS else 0.0


def _shift_timers(seconds: float) -> None:
    """Move the stamps that keep their meaning onto the new clock."""
    with _state.live_detection_worker_lock:
        _state.live_detection_last_checked.clear()
        _state.face_detection_last_checked.clear()
    with _state._live_backoff_lock:
        # Shifted, not cleared: clearing would report an offline camera as back.
        for camera_id, retry_after in list(_state.live_detection_retry_after.items()):
            _state.live_detection_retry_after[camera_id] = retry_after - seconds
    with _state._camera_health_lock:
        for health in _state._camera_health_state.values():
            if health.get('offline_since') is not None:
                health['offline_since'] -= seconds
    with _state.live_event_presence_lock:
        # Kept, so an object still in view does not alert a second time.
        for scope in _state.live_event_presence.values():
            for entry in scope.values():
                for key in ('last_seen', 'boxes_seen'):
                    if entry.get(key) is not None:
                        entry[key] -= seconds


def _finish_active_clips() -> None:
    """Let running event clips end now instead of when the old clock says so."""
    now = time.time()
    with _state.active_rtsp_recordings_lock:
        for session in _state.active_rtsp_recordings.values():
            session['capture_deadline_ts'] = min(float(session.get('capture_deadline_ts') or now), now)
        _state.last_rtsp_capture_end.clear()
        _state.last_rtsp_capture_capped.clear()


def _reset_scene_state() -> None:
    """Start motion, tracking and dwell state afresh, as after an ingest reconnect."""
    from app.behaviour_monitor import reset_behavioural_state
    from app.detection_state import clear_frame_motion_state
    from app.motion_follow import forget_camera as forget_motion_follow
    from app.motion_levels import forget_camera as forget_motion_levels

    for camera in list(_state.cameras_config):
        camera_id = str(camera.get('id') or '')
        clear_frame_motion_state(camera_id)
        forget_motion_follow(camera_id)
        forget_motion_levels(camera_id)
        _state.motion_object_arbiter.clear_camera(camera_id)
        reset_behavioural_state(camera_id)
        _state._periodic_scan_last_ts.pop(camera_id, None)
        with _state._object_tracks_lock:
            tracked = _state._object_tracks.get(camera_id)
            if tracked:
                # ``next_id`` stays: track ids must never repeat.
                tracked['tracks'] = []
                tracked['retired'] = []
        with _state._still_dwell_lock:
            _state._still_dwell.pop(camera_id, None)


def _restart_media() -> None:
    """Reconnect every camera so new files carry the new time."""
    from app.sound_monitor import apply_sound_settings, stop_sound_monitor

    service = _state.recording_service
    if service is not None:
        service.restart_ingest_after_clock_step()
    stop_sound_monitor()
    apply_sound_settings()


def _drop_cached_settings() -> None:
    import app.alerts as alerts
    from app.alert_dispatch import invalidate_min_rule_confidence_cache

    alerts._alert_datetime_prefs_cache = None
    invalidate_min_rule_confidence_cache()


def _requeue_alerts() -> None:
    from app.alert_outbox import retry_all_now

    retry_all_now()


def recover_from_clock_step(seconds: float) -> None:
    """Make detection, recording and alerts carry on after a step back."""
    logger.warning(
        'The system clock was set back by %.0f seconds. Reconnecting the cameras so detection and '
        'recording carry on with the new time.', seconds,
    )
    steps: tuple[Callable[[], None], ...] = (
        lambda: _shift_timers(seconds), _finish_active_clips, _reset_scene_state,
        _restart_media, _drop_cached_settings, _requeue_alerts,
    )
    for step in steps:
        try:
            step()
        except Exception:  # noqa: BLE001 - one part failing must not leave the others stuck
            logger.warning('Clock change recovery step failed', exc_info=True)
