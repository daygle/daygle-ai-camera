"""The live monitor's rolling detection history, and the clips sliced from it.

Extracted from ``app/detection_state.py``. Every monitor cycle appends one
compact sample per detection (label, confidence, box, motion/track evidence) to
the camera's deque in :mod:`app.state`, and a recording slices the sample window
back out as a clip-relative track. The caller imports the names back, so
``app.recording_extension``/``app.detection_state`` references keep working.
"""
from __future__ import annotations

import time
from bisect import bisect_left, bisect_right
from collections import deque
from itertools import islice
from typing import Any

import app.state as _state
from app.config_facades import effective_live_config


def _history_entry(detection: dict[str, Any]) -> dict[str, Any]:
    """The compact box record one detection keeps in the history."""
    return {
        'label': detection.get('label'),
        'confidence': detection.get('confidence'),
        'box': detection.get('box'),
        **({'motion_state': detection['motion_state']} if detection.get('motion_state') in ('moving', 'still') else {}),
        **({'track_id': detection['track_id']} if isinstance(detection.get('track_id'), int) and detection['track_id'] > 0 else {}),
        **({'motion_fraction': detection['motion_fraction']} if isinstance(detection.get('motion_fraction'), (int, float)) else {}),
        # A motion box has no track id. Its zone keeps playback from sliding
        # one zone's box across to another's.
        **({'zone_id': detection['zone_id']} if detection.get('motion_event') is True and isinstance(detection.get('zone_id'), str) else {}),
        # Why it was judged moving/still, and the tracker evidence behind
        # it, so a wrong verdict in a recording can be traced afterwards.
        **({'motion_basis': detection['motion_basis']} if isinstance(detection.get('motion_basis'), str) else {}),
        **({'track_age': detection['track_age']} if isinstance(detection.get('track_age'), int) else {}),
        **({'track_displacement': round(float(detection['track_displacement']), 4)} if isinstance(detection.get('track_displacement'), (int, float)) else {}),
        **({'confirmed_by': detection['confirmed_by']} if detection.get('confirmed_by') in ('confidence', 'group') else {}),
        **({'detector_pass': detection['detector_pass']}
           if detection.get('detector_pass') in ('full_frame', 'region_boost', 'tile') else {}),
        **{key: True for key in ('second_look', 'ai_near_miss', 'track_continued') if detection.get(key) is True},
        # Visible on playback but excluded from kept totals, clip labels and
        # the event span (for example, a still box or a continued weak track).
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
    try:
        history_minutes = max(1, int((live_config or effective_live_config()).get('detection_history_minutes', 10)))
    except (TypeError, ValueError, OverflowError):
        history_minutes = 10  # hand-edited or restored settings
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
