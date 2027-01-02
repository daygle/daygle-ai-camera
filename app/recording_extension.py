"""Recording extension and detection-track helpers.

This module owns three helpers:

* ``extend_active_rtsp_recording(*, camera_id, event_time,
  recording_config=None, detections=None) -> int | None`` - extends an
  in-flight RTSP recording's capture deadline by the configured
  ``extension_step_seconds`` post-event horizon and updates the recording row
  (timing, labels, trigger).
* ``write_recording_detection_track(file_path, track) -> None`` - atomic-ish
  write of the ``.track.json`` sidecar next to a recording file.
* ``load_recording_detection_track(file_path) -> list[dict] | None`` - reads
  and parses the sidecar, returning ``None`` for a missing, corrupt or
  non-detection shape.

In-flight state lives in :mod:`app.state`
(``active_rtsp_recordings`` and ``active_rtsp_recordings_lock``), as do the
database and recording-service singletons. ``effective_recording_config``
comes from :mod:`app.config_facades`, and ``detection_label_strings`` /
``detection_label_confidences`` from :mod:`app.detection_status`.

The generic-label set used here and in ``app.detection_status`` is the single
``GENERIC_TRIGGER_LABELS`` frozenset, which the recordings label backfill also
uses. Adding or removing a generic marker is a one-line edit there.

External callers: ``app/api/recordings_router.py`` (track loading) and the
recording and live-detection test suites. Inside the pipeline,
``extend_active_rtsp_recording`` makes the live-stream event-recording
decision, ``write_recording_detection_track`` persists the stream-loop track,
and ``load_recording_detection_track`` serves playback and recording-access
sites.
"""

from __future__ import annotations
import contextlib
import os
import tempfile

import json
import logging
import threading
import time
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any

import app.state as _state
from app.config_facades import effective_recording_config
from app.utils import utc_now
from app.detection_status import (
    GENERIC_TRIGGER_LABELS,
    detection_label_confidences,
    detection_label_strings,
    json_safe_detections,
)
from app.media_utils import probe_video_duration, safe_storage_path, schedule_playback_conversion
from app.recording_files import recording_track_sidecar_path

logger = logging.getLogger('daygle.ai.recording')

# How long a detection thread may park waiting for room in the post-process
# pool (Item 12). Short by design: this is called from the detection path, so
# a long wait would show up as a missed detection. Bounded rather than
# unlimited so a saturated recorder degrades by dropping the clip - after the
# event, its detections and its alert history are already committed - instead
# of stalling detection.
CLIP_SUBMIT_TIMEOUT_SECONDS = 2.0
# How long past its hard ``max_capture_deadline_ts`` an active capture session
# may linger before ``extend_active_rtsp_recording`` treats it as abandoned. A
# healthy capture retires its session once its clip is rendered, which can run
# a little past the deadline (queue wait, render, audio mux).
STALE_CAPTURE_SESSION_GRACE_SECONDS = 120.0
# Orders an extension's provisional timing write against the capture's final
# one. ``capture()`` sets the session's ``timing_written`` flag under this lock
# before writing the rendered timing; an extension checks the flag and writes
# under it too, so its write either lands first (and is then overwritten) or is
# skipped. Held only around one UPDATE, never across a render.
_recording_timing_write_lock = threading.Lock()


def _write_provisional_timing(
    session: dict[str, Any], recording_id: int, *, ended_at: str, duration_seconds: float,
) -> bool:
    """An extension's provisional timing write; False if skipped.

    Keeps a plausible duration on the row should the capture die. Skipped once
    the capture has marked its timing final (``_mark_capture_timing_final``):
    checking the flag and writing happen under one lock, so this write either
    lands before the capture's own write (which then overwrites it) or not at
    all - it can never win after the real timing.
    """
    with _recording_timing_write_lock:
        if session.get('timing_written'):
            return False
        _state.database.update_recording_timing(
            recording_id, ended_at=ended_at, duration_seconds=duration_seconds,
        )
        return True


def _mark_capture_timing_final(session: dict[str, Any]) -> None:
    """Called by the capture just before writing its rendered timing: from
    here no extension may write provisional timing to this recording. Waits
    for an extension write already in progress, which the capture's own write
    then overwrites. Marks the capture's OWN session record, which an
    extension that read it before a follow-on clip took the camera's slot may
    still hold."""
    with _recording_timing_write_lock:
        session['timing_written'] = True


# ── Extension markers ──────────────────────────────────────────────────────
# Each active clip records WHAT kept it going, so the playback bar can mark it:
# consecutive extensions with the same reason (an object, motion, or a still
# object) within ``EXTENSION_RUN_GAP_SECONDS`` of each other coalesce into one
# run. A clip extends on nearly every detection cycle while something is in
# view, so a marker per extension would be noise; one per run says "the car kept
# this going from 12s to 19s, then motion from 21s to 30s". The clip's original
# deadline (trigger + post-event) is kept too, so the bar can show where the clip
# would have ended without them.
EXTENSION_RUN_GAP_SECONDS = 3.0


def _note_extension(session: dict[str, Any], event_ts: float, reason: str, label: str | None) -> bool:
    """Fold one extension into the session's runs. True when a new run began.

    Call with ``_state.active_rtsp_recordings_lock`` held.
    """
    runs = session.setdefault('extension_runs', [])
    if runs:
        last = runs[-1]
        if last['reason'] == reason and event_ts - float(last['end']) <= EXTENSION_RUN_GAP_SECONDS:
            last['end'] = max(float(last['end']), event_ts)
            if label and not last.get('label'):
                last['label'] = label
            return False
    runs.append({'start': event_ts, 'end': event_ts, 'reason': reason, 'label': label})
    return True


def _extensions_payload(session: dict[str, Any]) -> dict[str, Any] | None:
    """The JSON stored on the recording row (``recordings.extensions``)."""
    with _state.active_rtsp_recordings_lock:
        runs = [dict(run) for run in session.get('extension_runs') or []]
        original = session.get('original_deadline_ts')
    if not runs:
        return None

    def iso(ts: float) -> str:
        return datetime.fromtimestamp(float(ts), tz=UTC).isoformat()

    return {
        'original_end': iso(original) if original is not None else None,
        'runs': [
            {'start': iso(run['start']), 'end': iso(run['end']), 'reason': run['reason'], 'label': run.get('label')}
            for run in runs
        ],
    }


def _persist_extensions(recording_id: int, session: dict[str, Any]) -> None:
    """Best effort: markers are a playback aid and must never fail a capture."""
    payload = _extensions_payload(session)
    if payload is None:
        return
    try:
        _state.database.update_recording_extensions(recording_id, payload)
    except Exception as exc:  # noqa: BLE001
        logger.debug('Could not store extension markers for recording %s: %s', recording_id, exc)


def _extension_reason(detections: list[dict[str, Any]] | None) -> tuple[str, str | None]:
    """``('object', label)`` when a concrete object extended the clip, else motion."""
    for detection in detections or []:
        label = str(detection.get('label') or '').strip().lower()
        if label and label not in GENERIC_TRIGGER_LABELS:
            return 'object', label
    return 'motion', 'motion'


def _object_track_ids(detections: list[dict[str, Any]] | None) -> set[int]:
    ids: set[int] = set()
    for detection in detections or []:
        label = str(detection.get('label') or '').strip().lower()
        track_id = detection.get('track_id')
        if label and label not in GENERIC_TRIGGER_LABELS and isinstance(track_id, int) and track_id > 0:
            ids.add(track_id)
    return ids


def extend_active_rtsp_recording(
    *,
    camera_id: str,
    event_time: str,
    recording_config: dict[str, Any] | None = None,
    detections: list[dict[str, Any]] | None = None,
    reason: str | None = None,
    label: str | None = None,
    step_seconds: float | None = None,
) -> int | None:
    """Extend the camera's in-flight clip to cover ``event_time``.

    ``reason``/``label`` name what extended it for the playback markers
    (derived from ``detections`` when omitted). ``step_seconds`` overrides the
    configured extension step: the continuation rules in
    :func:`continue_active_recording` use the shorter post-event time, and the
    live pipeline passes how long a sighting stays on record.
    """
    if reason is None:
        reason, derived_label = _extension_reason(detections)
        label = label or derived_label
    try:
        event_dt = datetime.fromisoformat(str(event_time))
    except ValueError:
        event_dt = datetime.now(UTC)
    if event_dt.tzinfo is None:
        event_dt = event_dt.replace(tzinfo=UTC)
    config = recording_config or effective_recording_config()
    if step_seconds is None:
        try:
            extension_step_seconds = max(
                0,
                int(config.get('extension_step_seconds', config.get('post_event_seconds', 10))),
            )
        except (TypeError, ValueError, OverflowError):
            extension_step_seconds = 10
    else:
        try:
            extension_step_seconds = max(0.0, float(step_seconds))
        except (TypeError, ValueError, OverflowError):
            extension_step_seconds = 0.0
    extend_until = event_dt.timestamp() + extension_step_seconds
    with _state.active_rtsp_recordings_lock:
        session = _state.active_rtsp_recordings.get(camera_id)
        if not session:
            # Routine when no clip is capturing (the suppressed-duplicate path
            # calls in every detection cycle), so log only the failure case: the
            # event falls inside footage an already-closed clip covered, i.e. it
            # landed in that clip's window yet could not extend it. That cannot
            # recur at cycle rate, because new detections arrive after the clip's end.
            previous_capture_end_ts = _state.last_rtsp_capture_end.get(camera_id)
            if previous_capture_end_ts is not None and event_dt.timestamp() < float(previous_capture_end_ts):
                logger.info(
                    'Recording extension skipped for camera %s at %s: reason=no_active_session '
                    'inside_closed_clip=True',
                    camera_id, event_time,
                )
            return None
        current_deadline = float(session.get('capture_deadline_ts') or 0)
        max_deadline = float(session.get('max_capture_deadline_ts') or current_deadline)
        if time.time() > max_deadline + STALE_CAPTURE_SESSION_GRACE_SECONDS:
            # Defence in depth: a session long past its hard deadline belongs
            # to a capture that never ran or never cleaned up (the capture
            # retires its own session when it finishes). Extending it would
            # attach this event to a clip that can no longer grow and block
            # every new recording for the camera, so retire it and let the
            # caller start a fresh capture.
            _state.active_rtsp_recordings.pop(camera_id, None)
            return None
        if session.get('deadline_frozen'):
            # The capture has stopped waiting on its deadline (see
            # ``wait_for_deadline``), so its window can no longer grow: an event
            # now would be linked to a clip that does not contain it, or contains
            # it without its post-roll. Refuse, so the caller starts a fresh
            # capture for it. The old capture keeps rendering and still owns
            # this slot only until the new session replaces it; every step of
            # the old capture checks its recording_id before touching the slot.
            return None
        new_deadline = min(max_deadline, max(current_deadline, extend_until))
        if reason == 'object':
            # The objects that keep this clip going, and when one last did: the
            # still-object continuation rule reads both.
            session.setdefault('track_ids', set()).update(_object_track_ids(detections))
            session['last_object_ts'] = max(float(session.get('last_object_ts') or 0.0), event_dt.timestamp())
        extended = new_deadline > current_deadline
        if not extended and extend_until > current_deadline:
            # The deadline already sits at the Max Clip Duration ceiling and
            # this event's horizon reaches past it: the clip contains the
            # moment but can never hold its post-roll. Refuse, so the caller
            # starts a follow-on clip (the split at Max Clip Duration the
            # pre-roll clamp in start_rtsp_recording_capture describes).
            # Only at the ceiling: below it the extension above still grows
            # the clip up to the ceiling, so refusing there would cut short
            # a clip that suppressed detections (which never start a
            # capture) are still extending.
            return None
        new_run = False
        if extended:
            session['capture_deadline_ts'] = new_deadline
            new_run = _note_extension(session, event_dt.timestamp(), reason, label)
            start_ts = float(session.get('start_capture_ts') or new_deadline)
            ended_at = datetime.fromtimestamp(new_deadline, tz=UTC).isoformat()
            duration_seconds = max(1.0, new_deadline - start_ts)
        recording_id = int(session.get('recording_id'))
    if extended:
        # Provisional timing so a clip whose capture dies still lists a
        # plausible duration; skipped once the capture has marked its real
        # timing final.
        _write_provisional_timing(
            session, recording_id, ended_at=ended_at, duration_seconds=duration_seconds,
        )
    if new_run:
        # Runs start rarely; storing each one keeps the markers on the row even
        # if the capture dies before it writes the final set.
        _persist_extensions(recording_id, session)
    # Re-check that this recording is still the active one for this camera before
    # writing labels - a new capture may have started between lock release
    # and here, in which case these updates belong to a now-closed recording.
    with _state.active_rtsp_recordings_lock:
        current_session = _state.active_rtsp_recordings.get(camera_id)
        still_active = current_session is not None and int(current_session.get('recording_id', -1)) == recording_id
    if detections and still_active:
        _record_extension_labels(session, recording_id, detections)
    return recording_id


def _record_extension_labels(
    session: dict[str, Any], recording_id: int, detections: list[dict[str, Any]],
) -> None:
    """Add new labels or higher confidences from an extension to the clip."""
    confidences = detection_label_confidences(detections)
    with _state.active_rtsp_recordings_lock:
        stored = session.setdefault('stored_labels', {})
        fresh = [
            name for name in detection_label_strings(detections)
            if name not in stored or confidences.get(name, 0.0) > stored[name]
        ]
    if fresh:
        _state.database.add_recording_labels(
            recording_id, fresh, source='extension',
            confidences={name: confidences[name] for name in fresh if name in confidences},
        )
        # Only once stored: a failed write is retried on the next extension.
        with _state.active_rtsp_recordings_lock:
            for name in fresh:
                stored[name] = max(stored.get(name, 0.0), confidences.get(name, 0.0))


def active_recording_id(camera_id: str) -> int | None:
    """The camera's capturing event clip, or ``None`` (no session, or a stale
    one whose capture never cleaned up)."""
    with _state.active_rtsp_recordings_lock:
        session = _state.active_rtsp_recordings.get(camera_id)
        if not session:
            return None
        max_deadline = float(session.get('max_capture_deadline_ts') or session.get('capture_deadline_ts') or 0)
        if time.time() > max_deadline + STALE_CAPTURE_SESSION_GRACE_SECONDS:
            return None
        try:
            return int(session.get('recording_id'))
        except (TypeError, ValueError):
            return None


def continue_active_recording(
    *,
    camera_id: str,
    frame_ts: float,
    motion_detections: list[dict[str, Any]] | None,
    still_detections: list[dict[str, Any]] | None,
    recording_config: dict[str, Any] | None = None,
) -> int | None:
    """Keep an active clip going on what follows its object.

    A clip used to end one extension step after the last detection that matched
    a recording rule, even with the scene plainly still active: a car that
    parks is classed *still* and dropped by Moving Only, and the motion that
    follows it (someone getting out, a door) extends nothing unless that zone's
    motion rule records. Continuing a clip is a different decision from
    starting one, so for a clip that is ALREADY recording:

    * a still object the clip has already followed (same track id) keeps it
      going for up to the post-event time after that object last moved, so the
      clip shows it come to rest without a parked car holding every clip open;
    * otherwise, motion keeps it going (motion alone still never STARTS a clip).

    Both extend by the post-event time, and Max Clip Duration caps the clip as
    always. Call only on cycles where no recordable object was detected.
    Returns the extended recording id, or None.
    """
    with _state.active_rtsp_recordings_lock:
        session = _state.active_rtsp_recordings.get(camera_id)
        if not session or session.get('deadline_frozen'):
            return None
        track_ids = set(session.get('track_ids') or ())
        last_object_ts = session.get('last_object_ts')
    config = recording_config or effective_recording_config()
    try:
        post_seconds = max(1, int(config.get('post_event_seconds', 15)))
    except (TypeError, ValueError, OverflowError):
        post_seconds = 15
    event_time = datetime.fromtimestamp(frame_ts, tz=UTC).isoformat()
    still = [
        detection for detection in still_detections or []
        if isinstance(detection.get('track_id'), int) and detection['track_id'] in track_ids
    ]
    if still and last_object_ts is not None and frame_ts - float(last_object_ts) <= post_seconds:
        return extend_active_rtsp_recording(
            camera_id=camera_id, event_time=event_time, recording_config=config,
            reason='still', label=str(still[0].get('label') or '').strip().lower() or None,
            step_seconds=post_seconds,
        )
    if motion_detections:
        return extend_active_rtsp_recording(
            camera_id=camera_id, event_time=event_time, recording_config=config,
            reason='motion', label='motion', step_seconds=post_seconds,
        )
    return None


def write_recording_detection_track(
    file_path: Path,
    track: list[dict[str, Any]],
) -> None:
    # Atomic write: dump to a ``.tmp`` sibling then ``os.replace`` into
    # the final path. If the writer process dies mid-dump, partially
    # written JSON never replaces the existing sidecar, so the reader
    # (``load_recording_detection_track``) keeps seeing the prior
    # well-formed file (or knows the sidecar doesn't exist). Without
    # this guard, a process-kill between ``open()`` and ``close()``
    # leaves a half-written sidecar that ``json.loads`` rejects and
    # the reader silently retries against ``None`` -- the prior
    # safe-fail contract still works, but operators lost an entire
    # detection run for that recording. Mirrors the same tmp+replace
    # pattern ``app.recordings.write_rtsp_clip`` uses for the clip
    # itself. OSError on tmp write or replace is allowed to propagate
    # (the caller already logs ``warning(... could not write
    # detection track)``).
    sidecar_path = recording_track_sidecar_path(file_path)
    fd, tmp_name = tempfile.mkstemp(prefix=f'.{sidecar_path.name}.', suffix='.tmp', dir=sidecar_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump(track, handle)
        os.replace(tmp_path, sidecar_path)
    except BaseException:
        # Best-effort cleanup of the orphan tmp file so a future
        # successful write is not blocked by the junk sitting next to
        # the sidecar.
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def load_recording_detection_track(
    file_path: Path,
) -> list[dict[str, Any]] | None:
    sidecar = recording_track_sidecar_path(file_path)
    if sidecar.is_symlink() or not sidecar.exists():
        return None
    try:
        data = json.loads(sidecar.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, list):
        return None
    # A diagnostic-only live track is still useful: it explains rejected
    # detections and PTZ decisions even when no box survived the live gates.
    # Preserve the existing marker-only fallback for truly empty tracks.
    if not any(
        isinstance(sample, dict) and (sample.get('detections') or sample.get('dropped') or sample.get('ptz'))
        for sample in data
    ):
        return None
    return data


def write_live_history_detection_track(
    recording_id: int | None,
    file_path: Path,
    camera_id: str | None,
    start_ts: float,
    end_ts: float,
) -> bool:
    """Persist the monitor's detections over the capture window as the clip's track."""
    from app.detection_state import build_track_from_live_history
    if not file_path.name:
        return False
    track = build_track_from_live_history(camera_id, start_ts, end_ts)
    if track is None:
        logger.debug('No live detection history covers the recording; no track written.')
        return False
    try:
        write_recording_detection_track(file_path, track)
    except OSError as exc:
        logger.warning(
            'Could not write detection track (error_type=%s).',
            type(exc).__name__,
        )
        return False
    localized = sum(1 for sample in track if sample.get('detections'))
    logger.debug(
        'Saved detection track from live history (%d samples, %d with detections).',
        len(track), localized,
    )
    return True


def _recording_capture_window(recording: dict[str, Any]) -> tuple[float, float] | None:
    """Return the recording's (start_ts, end_ts) from its stored timing."""
    try:
        started_at = datetime.fromisoformat(str(recording.get('started_at') or ''))
    except ValueError:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    start_ts = started_at.timestamp()
    try:
        ended_at = datetime.fromisoformat(str(recording.get('ended_at') or ''))
        if ended_at.tzinfo is None:
            ended_at = ended_at.replace(tzinfo=UTC)
        end_ts = ended_at.timestamp()
    except ValueError:
        end_ts = start_ts + max(1.0, float(recording.get('duration_seconds') or 0))
    if end_ts <= start_ts:
        return None
    return (start_ts, end_ts)


def delete_recording_files(recordings: list[dict[str, Any]]) -> None:
    """Delete recording media using this module's patchable path resolver.

    The implementation lives in ``app.recording_files`` so backup retention
    does not need to import this module. This compatibility wrapper preserves
    the historical import location and keeps its path resolver patchable for
    callers and tests.
    """
    from app.recording_files import delete_recording_files as _delete_recording_files

    _delete_recording_files(recordings, path_resolver=safe_storage_path)


def _safe_rmtree_no_follow(target: Path) -> int:
    """Recursively delete *target* without following any symbolic link at any depth.

    Symlinks encountered anywhere in the tree are unlinked AS LINKS - the
    target they point at is NOT touched. Regular files are unlinked. Real
    subdirectories (those that are not symlinks) are descended into and
    ``rmdir``-ed once emptied. ``os.walk(followlinks=False)`` (the default)
    ensures ``os.walk`` never recurses into a symlinked subdirectory, and the
    in-place ``dirs[:] = ...`` prune additionally unlinks any directory-symlink
    that surfaces at the current level.

    Returns the count of entries removed (best-effort). Catches ``OSError``
    per-entry so a single permission glitch on one file does not abort the
    wipe - matching the prior ``shutil.rmtree(ignore_errors=True)`` semantics
    for normal deletion while refusing to follow symlinks.
    """
    count = 0
    try:
        if target.is_symlink():
            # Top-level target itself is a symlink - just drop the link.
            target.unlink(missing_ok=True)
            return 1
        if not target.is_dir():
            return 0
        directories: list[Path] = []
        for root, dirs, files in os.walk(target, followlinks=False, topdown=True):
            root_path = Path(root)
            directories.append(root_path)
            # Prune symlinked directories: unlink the link, tell os.walk NOT
            # to descend into it (in-place list swap is how walk honours
            # the descent set).
            real_dirs: list[str] = []
            for d in list(dirs):
                p = root_path / d
                if p.is_symlink():
                    try:
                        p.unlink(missing_ok=True)
                        count += 1
                    except OSError:
                        pass
                else:
                    real_dirs.append(d)
            dirs[:] = real_dirs
            # Unlink every file at this level; cover both regular files and
            # file-symlinks (which os.walk surfaces in `files` even when
            # ``followlinks=False``).
            for f in files:
                p = root_path / f
                try:
                    if p.is_symlink() or p.is_file():
                        p.unlink(missing_ok=True)
                        count += 1
                except OSError:
                    continue
        # Tree is now empty of real entries; remove nested directories
        # deepest-first. Each rmdir only succeeds if empty.
        for directory in reversed(directories):
            try:
                directory.rmdir()
                count += 1
            except OSError:
                continue
    except OSError:
        # Mirrors prior ``shutil.rmtree(ignore_errors=True)`` policy:
        # tolerate per-entry failures, do not abort the whole wipe.
        pass
    return count


def _protected_runtime_paths() -> list[Path]:
    """Paths a media-directory wipe must never contain (or be)."""
    protected = [Path(__file__).resolve().parent.parent]  # application checkout
    database = getattr(getattr(_state, 'database', None), 'database_path', None)
    if database:
        protected.append(Path(str(database)).resolve())
    return protected


def clear_runtime_media_directory(path_value: str | None) -> int:
    if not path_value:
        return 0
    path = Path(str(path_value))
    if not path.exists() or not path.is_dir():
        return 0
    # Never wipe a directory that holds the database or the application itself
    # (a storage path saved before the envelope was tightened could point at
    # the data root or the app directory). Symlinked roots are handled below.
    if not path.is_symlink():
        resolved = path.resolve()
        for protected in _protected_runtime_paths():
            if protected == resolved or resolved in protected.parents:
                logger.warning(
                    'Refusing to clear %s: it contains %s. Point the media directory at '
                    'a dedicated subdirectory of the data directory.',
                    resolved, protected,
                )
                return 0
    # Refuse to descend into a symlinked storage root itself - an admin
    # setting ``snapshots_dir = /var/lib/foo`` where /var/lib/foo is a
    # planted symlink to /etc would otherwise let the M2 two-step delete
    # expand into an rm-rf of a privileged tree. ``_safe_rmtree_no_follow``
    # handles this case AND any descendant symlinks.
    if path.is_symlink():
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        return 1
    deleted = 0
    for child in path.iterdir():
        try:
            if child.is_file() or child.is_symlink():
                child.unlink(missing_ok=True)
                deleted += 1
            elif child.is_dir():
                deleted += _safe_rmtree_no_follow(child)
        except OSError:
            continue
    # Also remove the root directory itself if it is now empty.
    # ``test_real_directory_with_real_files_still_wiped`` counts the root
    # among the 4 items cleared (a.txt, b/c.txt, b, plus the root), so the
    # outer rmdir is part of the documented contract. Symlinks are handled
    # via the early return above and never reach this line.
    try:
        path.rmdir()
        deleted += 1
    except OSError:
        # Root was not empty (e.g. read-only mount, permission denied) or
        # already gone. Per-entry tolerance -- do not abort the wipe.
        pass
    return deleted


def recording_skip_reason(
    detections: list[dict[str, Any]],
    recording_config: dict[str, Any] | None = None,
) -> str:
    should_record, trigger_type, trigger_label = _state.recording_service.should_record(
        detections, recording_config,
    )
    if should_record:
        return (
            f"Recording policy matched {trigger_type}"
            f"{(f' {trigger_label}' if trigger_label else '')}, but no recording was linked."
        )
    labels = (
        ', '.join(str(d.get('label')) for d in detections if d.get('label')) or 'none'
    )
    return (
        f'Recording is waiting for an enabled alert rule to trigger for this camera.'
        f' Detected labels: {labels}.'
    )


def _parse_chunk_start_time(file_path: Path) -> datetime | None:
    stem = file_path.stem
    parts = stem.rsplit('_', 1)
    if len(parts) != 2:
        return None
    try:
        naive = datetime.strptime(parts[1], '%Y%m%dT%H%M%S')
    except ValueError:
        return None
    # ffmpeg's ``-strftime 1`` names each segment using the host's LOCAL wall
    # clock, so the parsed timestamp is a local time - interpret it as such and
    # convert to UTC. Stamping it as UTC (the previous behaviour) mis-placed the
    # clip on the timeline on any non-UTC host and, because the chunk duration
    # was derived as ``file_mtime_utc - this_value``, cancelled the real chunk
    # length by the tz offset (e.g. a 1-hour chunk on a UTC+1 host collapsed to
    # ~0s, flooring to the 1.0s minimum). ``astimezone`` on a naive datetime
    # treats it as system-local; UTC hosts are unaffected (local == UTC).
    return naive.astimezone(UTC)


def _make_continuous_chunk_callback(camera_id: str) -> Any:
    def on_chunk_complete(camera_key: str, file_path: Path) -> None:
        from app.backup import schedule_recordings_retention
        try:
            started_at_dt = _parse_chunk_start_time(file_path)
            stat = file_path.stat()
            mtime_dt = datetime.fromtimestamp(stat.st_mtime, tz=UTC)
            if started_at_dt is None:
                started_at_dt = mtime_dt - timedelta(
                    seconds=effective_recording_config().get('chunk_duration_seconds', 3600)
                )
            # Prefer the container's real duration: it's the ground truth for how
            # much footage the segment holds, robust to the host timezone and to
            # a partial final segment written on stop/restart. Fall back to the
            # wall-clock gap between the segment's start-of-chunk filename time
            # and its mtime only when ffprobe is unavailable or the probe fails.
            probed_duration = probe_video_duration(file_path)
            if probed_duration is not None and probed_duration > 0:
                duration_seconds = probed_duration
            else:
                duration_seconds = max(1.0, (mtime_dt - started_at_dt).total_seconds())
            # Anchor the end to start + true duration so ended_at and
            # duration_seconds never disagree (mtime can drift past the media's
            # real end when the file is touched after its last frame is written).
            ended_at_dt = started_at_dt + timedelta(seconds=duration_seconds)
            from app.detection_state import build_track_from_live_history
            chunk_track = build_track_from_live_history(
                camera_id, started_at_dt.timestamp(), ended_at_dt.timestamp(),
            )
            chunk_labels: list[str] = []
            chunk_confidences: dict[str, float] = {}
            if chunk_track:
                _seen: set[str] = set()
                for _sample in chunk_track:
                    for _det in _sample.get('detections') or []:
                        _lbl = str(_det.get('label') or '').strip().lower()
                        # A display-only box (a still object Moving Only
                        # dropped) is not what this footage is labelled by.
                        if not _lbl or _det.get('display_only'):
                            continue
                        if _lbl not in _seen:
                            _seen.add(_lbl)
                            chunk_labels.append(_lbl)
                        try:
                            _conf = float(_det.get('confidence'))
                        except (TypeError, ValueError):
                            _conf = None
                        if _conf is not None and (
                            _lbl not in chunk_confidences or _conf > chunk_confidences[_lbl]
                        ):
                            chunk_confidences[_lbl] = _conf
            recording_id = _state.database.add_recording(
                event_id=None, camera_id=camera_id,
                started_at=started_at_dt.isoformat(), ended_at=ended_at_dt.isoformat(),
                duration_seconds=duration_seconds, file_path=str(file_path),
                thumbnail_path=None, source='rtsp', created_at=utc_now(),
                trigger_type='continuous', trigger_label=None,
                labels=chunk_labels or None, label_confidences=chunk_confidences or None,
            )
            write_live_history_detection_track(
                recording_id, file_path, camera_id,
                started_at_dt.timestamp(), ended_at_dt.timestamp(),
            )
            schedule_recordings_retention()
        except Exception as exc:  # noqa: BLE001 - runs on the ingest callback; a lost row is logged, not raised
            logger.warning(
                'Failed to register continuous chunk %s for camera %s: %s',
                file_path.name, camera_id, exc,
            )
    return on_chunk_complete


def attach_event_recording(
    event_id: int,
    event_time: str,
    source: str,
    detections: list[dict[str, Any]],
    camera_id: str | None = None,
    recording_config: dict[str, Any] | None = None,
    hold_seconds: float | None = None,
) -> int | None:
    """Put an event on the camera's active clip, or start a clip for it.

    ``hold_seconds`` keeps the clip open at least that long after
    ``event_time``. The live pipeline passes how long the event's subject
    stays on record (app.event_presence): a sighting in that time is not a new
    event, so it needs this clip still open to be recorded at all.
    """
    from app.backup import schedule_recordings_retention
    from app.utils import build_stream_url
    from app.config_facades import get_camera_config
    stream_url = ''
    if source == 'rtsp' and camera_id:
        cam_config = get_camera_config(camera_id)
        stream_url = build_stream_url(cam_config)
        extended_recording_id = extend_active_rtsp_recording(
            camera_id=camera_id, event_time=event_time,
            recording_config=recording_config, detections=detections,
            step_seconds=hold_seconds,
        )
        if extended_recording_id is not None:
            # A recording spans many events: link this event to the active clip
            # so one continuous scene stays one recording carrying all its events.
            _state.database.set_event_recording(event_id, extended_recording_id)
            return extended_recording_id
    metadata = _state.recording_service.event_recording_metadata(
        event_id, event_time, source, detections,
        write_clip=not stream_url, recording_config=recording_config,
    )
    if metadata is None:
        return None
    if camera_id:
        metadata['camera_id'] = camera_id
    detection_labels = detection_label_strings(detections)
    recording_id = _state.database.add_recording(
        created_at=utc_now(),
        labels=detection_labels or None,
        label_confidences=detection_label_confidences(detections) or None,
        **metadata,
    )
    # Link the triggering event to the clip it opened (recording -> many events).
    _state.database.set_event_recording(event_id, recording_id)
    if stream_url:
        start_rtsp_recording_capture(
            stream_url, metadata, event_id, detections,
            recording_id=recording_id, camera_id=camera_id,
            event_time=event_time, recording_config=recording_config,
            hold_seconds=hold_seconds,
        )
    else:
        window = _recording_capture_window(metadata)
        if window:
            write_live_history_detection_track(
                recording_id, Path(str(metadata.get('file_path') or '')),
                camera_id, window[0], window[1],
            )
    schedule_recordings_retention()
    return recording_id


def start_rtsp_recording_capture(
    stream_url: str,
    metadata: dict[str, Any],
    event_id: int,
    detections: list[dict[str, Any]],
    *,
    recording_id: int,
    camera_id: str | None = None,
    event_time: str | None = None,
    recording_config: dict[str, Any] | None = None,
    hold_seconds: float | None = None,
) -> None:
    from app.diagnostics import log_camera_diagnostic
    file_path = Path(str(metadata.get('file_path') or ''))
    try:
        duration_seconds = float(metadata.get('duration_seconds') or 1)
    except (TypeError, ValueError, OverflowError):
        duration_seconds = 1.0
    trigger_type = str(metadata.get('trigger_type') or 'motion')
    trigger_label = metadata.get('trigger_label')
    active_config = recording_config if recording_config is not None else effective_recording_config()
    try:
        pre_seconds = max(0, int(active_config.get('pre_event_seconds', 0)))
    except (TypeError, ValueError, OverflowError):
        pre_seconds = 0
    try:
        post_seconds = max(0, int(active_config.get('post_event_seconds', 0)))
    except (TypeError, ValueError, OverflowError):
        post_seconds = 0
    try:
        triggered_at = datetime.fromisoformat(str(event_time or utc_now()))
    except ValueError:
        triggered_at = datetime.now(UTC)
    if triggered_at.tzinfo is None:
        triggered_at = triggered_at.replace(tzinfo=UTC)
    # Clamp the pre-roll so this clip does not reproduce footage the previous
    # clip for this camera already captured. Each event grabs pre_event_seconds
    # of buffered lead-in independently, so two clips close together (e.g. a long
    # event split at Max Clip Duration, or distinct object types back-to-back)
    # would otherwise overlap by up to pre_event_seconds. Trimming the pre-roll to
    # the previous clip's end butts the clips up against each other with no
    # duplicated footage and no lost coverage. Only trims when the requested
    # pre-roll actually reaches back before that end; well-separated events keep
    # their full pre-roll untouched.
    if camera_id and pre_seconds > 0:
        with _state.active_rtsp_recordings_lock:
            previous_capture_end_ts = _state.last_rtsp_capture_end.get(camera_id)
        if previous_capture_end_ts is not None:
            available_pre_seconds = triggered_at.timestamp() - float(previous_capture_end_ts)
            if available_pre_seconds < pre_seconds:
                pre_seconds = max(0, int(available_pre_seconds))
    start_capture_ts = triggered_at.timestamp() - pre_seconds
    # Minimum Post-Event, or longer when the caller holds the clip open (see
    # attach_event_recording).
    initial_deadline_ts = triggered_at.timestamp() + max(float(post_seconds), float(hold_seconds or 0.0))
    try:
        max_clip_seconds = max(1, int(active_config.get('max_clip_seconds', 60)))
    except (TypeError, ValueError, OverflowError):
        max_clip_seconds = 60
    max_deadline_ts = start_capture_ts + max(duration_seconds, float(max_clip_seconds))
    # This capture's own session record. Extensions update it through the
    # camera's slot; the capture keeps the reference so it can still read its
    # latest deadline after a follow-on clip takes the slot.
    capture_session: dict[str, Any] = {
        'recording_id': recording_id,
        'start_capture_ts': start_capture_ts,
        'capture_deadline_ts': min(max_deadline_ts, initial_deadline_ts),
        'max_capture_deadline_ts': max_deadline_ts,
        # Where the clip would end with no extension, and what it follows
        # (see continue_active_recording and the extension markers).
        'original_deadline_ts': min(max_deadline_ts, initial_deadline_ts),
        'track_ids': _object_track_ids(detections),
        'last_object_ts': triggered_at.timestamp() if _object_track_ids(detections) or any(
            str(d.get('label') or '').strip().lower() not in GENERIC_TRIGGER_LABELS for d in detections or []
        ) else None,
        'extension_runs': [],
        # What attach_event_recording stored on the row (see
        # _record_extension_labels): extensions write only what is new.
        'stored_labels': dict.fromkeys(detection_label_strings(detections), 0.0)
        | detection_label_confidences(detections),
    }
    if camera_id:
        with _state.active_rtsp_recordings_lock:
            _state.active_rtsp_recordings[camera_id] = capture_session

    def write_generated_fallback() -> None:
        # Strip internal ``_``-prefixed memo caches (see
        # detection_status.json_safe_detections): the metadata-fallback path
        # JSON-serialises these rows and a tuple-keyed memo crashed it.
        _state.recording_service.write_event_clip(
            file_path, event_id, json_safe_detections(detections), duration_seconds,
            trigger_type, str(trigger_label) if trigger_label else None,
        )

    # Holds the wall-clock end of the footage this capture actually wrote, so the
    # next clip for this camera can clamp its pre-roll against it (see the pre-roll
    # clamp above). Set in whichever branch runs; published to shared state in the
    # ``finally`` under the recordings lock.
    captured_end_ts_holder: dict[str, float] = {}

    # The capture deadline found by ``wait_for_deadline``, handed to ``render``.
    deadline_holder: dict[str, float] = {}

    def wait_for_deadline() -> float:
        """Sleep until the (possibly extended) capture deadline has passed and
        its footage is on disk."""
        final_deadline_ts = min(max_deadline_ts, initial_deadline_ts)
        if camera_id:
            # The deadline whose footage the buffer was last waited for.
            buffered_deadline_ts: float | None = None
            while True:
                with _state.active_rtsp_recordings_lock:
                    # Read this capture's own record, not whatever holds the
                    # camera's slot: a follow-on clip can take the slot before
                    # the deadline (a fresh event at the Max Clip Duration
                    # ceiling), possibly right after an extension moved this
                    # deadline. Keep waiting that deadline out rather than
                    # rendering now - the render would only sleep until it inside
                    # a clip-pool worker (see wait_then_render), and a stale
                    # deadline would drop the extension's footage. Extensions
                    # stop reaching this record once it loses the slot, so its
                    # deadline is final from then on.
                    final_deadline_ts = float(
                        capture_session.get('capture_deadline_ts') or final_deadline_ts
                    )
                    remaining = final_deadline_ts - time.time()
                    if remaining <= 0 and buffered_deadline_ts == final_deadline_ts:
                        # Freeze in the same lock hold as the last deadline
                        # read: from here the render's window is decided, so no
                        # later extension may claim this clip (it would be
                        # dropped or lose its post-roll).
                        # ``extend_active_rtsp_recording`` refuses a frozen
                        # session and the event gets its own clip.
                        capture_session['deadline_frozen'] = True
                        break
                if remaining > 0:
                    time.sleep(min(0.5, max(0.05, remaining)))
                    continue
                # The last seconds are still being written. Wait for them here,
                # not in a clip-pool worker, and before freezing: an extension
                # that arrives meanwhile still grows this clip. The render
                # rounds the post-event time to a whole second, hence the
                # extra half.
                wait_for_footage = getattr(_state.recording_service, 'wait_for_buffered_footage', None)
                if wait_for_footage is not None:
                    try:
                        wait_for_footage(camera_id, final_deadline_ts + 0.5)
                    except Exception as exc:  # noqa: BLE001 - render whatever the buffer holds
                        logger.debug('Waiting for buffered footage failed for %s: %s', camera_id, exc)
                buffered_deadline_ts = final_deadline_ts
        return final_deadline_ts

    def capture() -> None:
        # (start, end) of the real footage once it is on disk. Set the moment
        # the render returns, so a failure in a later step can never be mistaken
        # for a failed capture and overwrite the clip with the placeholder.
        captured_window: tuple[float, float] | None = None
        try:
            final_deadline_ts = deadline_holder.get('ts', min(max_deadline_ts, initial_deadline_ts))
            final_deadline_ts = min(final_deadline_ts, max_deadline_ts)
            # The clip ends at its deadline, however long the wait for its last
            # seconds or for a free clip worker took. Without a known deadline
            # (the wait failed) it ends now.
            actual_end_ts = final_deadline_ts if 'ts' in deadline_holder else min(
                max(time.time(), final_deadline_ts), max_deadline_ts,
            )
            final_duration_seconds = max(1.0, actual_end_ts - start_capture_ts)
            dynamic_post_seconds = max(0, int(round(actual_end_ts - triggered_at.timestamp())))
            # Every RTSP camera event renders from the rolling prebuffer, which
            # runs continuously for the camera and therefore holds footage
            # spanning the trigger -- even when ``pre_event_seconds`` is 0.
            # ``write_rtsp_clip_with_prebuffer`` floors the pre-roll
            # (``RTSP_EVENT_MIN_PRE_SECONDS``) so the trigger moment lands inside
            # the clip, and falls back to a live capture only when the buffer has
            # no usable segments. The bare ``write_rtsp_clip`` path remains only
            # for the (RTSP-camera-less) case with no per-camera ingest to draw
            # from.
            if camera_id:
                render_kwargs = {
                    'stream_url': stream_url,
                    'camera_id': camera_id,
                    'file_path': file_path,
                    'triggered_at': triggered_at,
                    'pre_seconds': pre_seconds,
                    'post_seconds': dynamic_post_seconds,
                    'max_duration_seconds': final_duration_seconds,
                    'buffer_seconds': _state.recording_service.prebuffer_window_seconds(
                        recording_config
                    ),
                }
                content_start_ts, content_seconds = (
                    _state.recording_service.write_rtsp_clip_with_prebuffer(**render_kwargs)
                )
            else:
                content_start_ts = time.time()
                _state.recording_service.write_rtsp_clip(stream_url, file_path, final_duration_seconds)
                content_seconds = final_duration_seconds
            captured_window = (content_start_ts, content_start_ts + content_seconds)
            captured_end_ts_holder['ts'] = captured_window[1]
            _mark_capture_timing_final(capture_session)
            _state.database.update_recording_timing(
                recording_id,
                started_at=datetime.fromtimestamp(content_start_ts, tz=UTC).isoformat(),
                ended_at=datetime.fromtimestamp(
                    content_start_ts + content_seconds, tz=UTC
                ).isoformat(),
                duration_seconds=content_seconds,
            )
            write_live_history_detection_track(
                recording_id, file_path, camera_id,
                *captured_window,
            )
            # An H.265/H.265+ clip gets its browser-playback copy now, in the
            # background, so opening it later does not wait for a conversion.
            schedule_playback_conversion(file_path)
            from app.ai_verification import submit_sound_descriptions

            submit_sound_descriptions(recording_id)
        except Exception as exc:  # noqa: BLE001 - any capture failure falls back to a generated clip
            if captured_window is not None:
                # The footage is safe; only its bookkeeping (stored timing,
                # detection track, playback copy) is incomplete.
                logger.warning(
                    'Recording for event %s was captured, but finishing it failed: %s',
                    event_id, exc, exc_info=True,
                )
                log_camera_diagnostic(
                    camera_id, 'capture_finalize_failed',
                    f'The clip was recorded, but a follow-up step failed: {exc}',
                    severity='warning', details={'event_id': event_id, 'recording_id': recording_id},
                )
                return
            logger.warning(
                'RTSP recording capture failed for event %s, writing generated fallback: %s',
                event_id, exc,
            )
            log_camera_diagnostic(
                camera_id, 'capture_failed',
                f'RTSP recording capture failed; wrote a generated placeholder clip instead: {exc}',
                severity='error', details={'event_id': event_id, 'recording_id': recording_id},
            )
            write_generated_fallback()
            # A sound is described from its clip, and this one shows nothing.
            for event in _state.database.recording_events(recording_id):
                if event['metadata'].get('source') == 'sound-detection':
                    _state.database.merge_event_metadata(int(event['id']), {'clip_placeholder': True})
            write_live_history_detection_track(
                recording_id, file_path, camera_id,
                start_capture_ts, start_capture_ts + duration_seconds,
            )
            captured_end_ts_holder['ts'] = start_capture_ts + duration_seconds
        finally:
            _persist_extensions(recording_id, capture_session)
            if camera_id:
                with _state.active_rtsp_recordings_lock:
                    session = _state.active_rtsp_recordings.get(camera_id)
                    if session and int(session.get('recording_id', -1)) == int(recording_id):
                        _state.active_rtsp_recordings.pop(camera_id, None)
                        deadline = float(session.get('capture_deadline_ts') or 0)
                        ceiling = float(session.get('max_capture_deadline_ts') or deadline)
                        _state.last_rtsp_capture_capped[camera_id] = deadline >= ceiling
                    captured_end_ts = captured_end_ts_holder.get('ts')
                    if captured_end_ts is not None:
                        # Monotonic: two captures for one camera can render at
                        # once (a late event opens a new clip while the frozen
                        # one finishes), and the older may finish last. Moving
                        # the boundary backwards would let the next clip's
                        # pre-roll clamp re-record footage already captured.
                        previous_end_ts = _state.last_rtsp_capture_end.get(camera_id)
                        _state.last_rtsp_capture_end[camera_id] = (
                            captured_end_ts if previous_end_ts is None
                            else max(float(previous_end_ts), captured_end_ts)
                        )

    def release_unqueued_capture() -> None:
        """Undo the capture registration for a clip that will never render."""
        logger.warning(
            'Event clip render for %s was not queued (post-process backlog full); '
            'the alert is recorded but this event has no clip.',
            event_id,
        )
        # ``capture`` will never run, so its ``finally`` cannot retire the
        # session registered above. Left in place, every later event on this
        # camera would be "extended" into this clip-less recording and no new
        # recording could start until a restart.
        if camera_id:
            with _state.active_rtsp_recordings_lock:
                session = _state.active_rtsp_recordings.get(camera_id)
                if session and int(session.get('recording_id', -1)) == int(recording_id):
                    _state.active_rtsp_recordings.pop(camera_id, None)
        # Drop the row too: it would never receive media and would list as a
        # permanently unplayable recording.
        try:
            _state.database.delete_recording(recording_id)
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - best-effort cleanup
            logger.debug('Could not remove unqueued recording %s: %s', recording_id, exc)

    # Bounded pool rather than a thread per render (Item 12): the render runs
    # ffmpeg - clip render, audio mux, sidecar and thumbnail writes - and a
    # burst of overlapping events would otherwise start one render each, all
    # competing for the same cores and disk the detection and
    # continuous-recording workers use. The pool applies a fixed concurrency
    # limit, absorbs the burst in a bounded backlog, and gives clips their own
    # queue so identity work can never delay a clip the user is waiting on.
    #
    # Only the RENDER goes through the pool. The wait for the capture deadline
    # (post-event time plus any extensions, up to max_clip_seconds) runs in a
    # sleeping waiter thread first: when that wait also held a pool worker,
    # two recording cameras occupied both clip workers for their whole clip
    # duration, and a third camera's clip queued so long that the rolling
    # prebuffer had pruned its pre-roll by the time it rendered.
    from app.postprocess_pool import PRIORITY_CLIP, clip_pool

    def wait_then_render() -> None:
        try:
            deadline_holder['ts'] = wait_for_deadline()
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive: still render
            logger.debug('Capture deadline wait failed for event %s: %s', event_id, exc)
        # Bounded submit with a short timeout: a clip that cannot be queued is
        # dropped rather than growing the backlog without limit - the event,
        # its detections and its alert history are already committed by this
        # point, so dropping costs the footage, not the alert.
        if not clip_pool().submit(
            capture,
            priority=PRIORITY_CLIP,
            label=f'rtsp-recording-{event_id}',
            block=True,
            timeout=CLIP_SUBMIT_TIMEOUT_SECONDS,
        ):
            release_unqueued_capture()

    threading.Thread(
        target=wait_then_render,
        name=f'rtsp-capture-wait-{event_id}',
        daemon=True,
    ).start()
