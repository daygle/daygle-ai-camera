from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any
from collections.abc import Callable

import app.state as _state
from app.camera_id import camera_storage_key
from app.detection_status import GENERIC_TRIGGER_LABELS, json_safe_detections
from app.media_utils import _recording_input_options, hevc_mp4_tag_args, newest_video_file
from app.rtsp_broker import RtspBrokerError, camera_input_url, start_camera_broker
from app.utils import camera_stream_input_options
from app.frame_capture_clock import (
    FrameCaptureClock,
    detection_frame_output_args,
    segment_list_args,
    stream_frame_stats_supported,
)
from app.video_decode import (
    hwaccel_input_args,
    is_gpu_decode_error,
    normalize_video_decode,
    resolve_video_decode,
)


logger = logging.getLogger('daygle.ai.recording')


class RecordingService:
    """Event recording facade with policy selection and generated test footage."""

    PLAYBACK_FORMAT = 'mp4'
    # A prebuffer render is "degenerate" when it produced far less video than the
    # window we asked for - a sign the source segments held no usable continuous
    # footage (sparse keyframes / corrupt stream). It surfaces as a near-still
    # clip whose stored duration lies about its real length, so we re-capture
    # live instead. Only judged for windows long enough to be meaningful.
    DEGENERATE_MIN_REQUEST_SECONDS = 8.0
    DEGENERATE_MAX_RENDERED_SECONDS = 3.0
    DEGENERATE_MAX_RENDERED_FRACTION = 0.50
    # Decoded-frame rate the shared ingest writes to latest.jpg for object
    # detection. The live monitor samples at ~2 Hz by default, so 4 fps keeps a
    # fresh frame available without spending CPU on frames nothing reads.
    INGEST_FRAME_FPS = 4
    # JPEG quality for live snapshots on mjpeg's 2-31 scale (lower = better,
    # larger files). 2 matches the old OpenCV-encoded quality; ffmpeg's mjpeg
    # default is noticeably more compressed. Operator-overridable via the
    # Detection & Live "Snapshot Quality" setting.
    SNAPSHOT_QUALITY = 2
    # Event prebuffer video segment length. Tiny 1s stream-copy segments are
    # fragile with sparse-keyframe RTSP streams; 4s reduces concat boundaries
    # while keeping event timing reasonably granular.
    PREBUFFER_SEGMENT_SECONDS = 4
    PREBUFFER_SEGMENT_GLOB = 'segment-*.mp4'
    # Extra video retention beyond the prebuffer window. The window (``pre +
    # max_clip + 5``) ends at the clip's last frame, but the clip is rendered
    # only once its post-event capture has finished; with just the 5s margin a
    # long clip's oldest segment sat right at the retention edge and a few
    # seconds of scheduling or disk delay let the pruner delete it before
    # ffmpeg opened it, failing the whole render. ~15 extra 4s segments per
    # camera is a small price. Mirrors AUDIO_MUX_FINALIZATION_HEADROOM_SECONDS.
    PREBUFFER_RENDER_HEADROOM_SECONDS = 60
    # How long a segment timeline stays memoised. One event render asks for the
    # same directory more than once within milliseconds (the pre-roll check,
    # then the full window), each time globbing and stat'ing every segment on
    # disk. Two seconds collapses that into one scan
    # while a later event still sees whatever the ingest wrote in between.
    # Deletions drop the cache outright rather than waiting it out.
    SEGMENT_TIMELINE_CACHE_SECONDS = 2.0
    # Upper bound on a believable probed segment length. Segments close on the
    # first keyframe after PREBUFFER_SEGMENT_SECONDS, so even a sparse-keyframe
    # camera stays well under this; a larger value means a corrupt or
    # mis-timestamped file, and the timeline falls back to its estimate.
    PREBUFFER_SEGMENT_MAX_PROBED_SECONDS = 60.0
    # A prebuffer segment is fragmented MP4: an empty moov header first, its
    # video only when ffmpeg flushes the fragment at the next keyframe. When
    # the ingest stops mid-segment (the camera stream drops and reconnects)
    # the file it was writing is left as just that header -- about a kilobyte,
    # no footage. A closed segment that cannot be probed and is smaller than
    # this holds no video (even 4s at 64 kbit/s is ~32 KB), so it is skipped.
    PREBUFFER_EMPTY_SEGMENT_MAX_BYTES = 16 * 1024
    SEGMENT_TIMELINE_CACHE_MAX_ENTRIES = 64
    # Same bound rationale for the per-segment probed-duration cache. Unlike
    # the timeline cache it has no per-directory prune for cameras that have
    # been removed, so cap it outright -- a probe miss just pays one extra
    # ffprobe for the segment.
    SEGMENT_DURATION_CACHE_MAX_ENTRIES = 4096
    # One event used to launch up to six ffprobe processes while validating and
    # measuring the render, then validating the mux. Keep completed probe
    # results keyed by the file identity so those consumers share one process
    # per generated clip while bounding the cache across retained recordings.
    VIDEO_PROBE_CACHE_MAX_ENTRIES = 64
    _video_probe_lock = threading.Lock()
    _video_probe_cache: dict[str, tuple[tuple[int, int, int], dict[str, Any]]] = {}
    # Reconnect pacing for a prebuffer ingest worker whose ffmpeg keeps dying
    # without ever staying up (dead/flapping RTSP link). Mirrors the OpenCV
    # capture path in ``camera_backend`` so an unreachable camera backs off
    # instead of hammering a reconnect every ~25s and spamming the log with an
    # identical WARNING each cycle. A worker that stays up for
    # ``PREBUFFER_HEALTHY_RUN_SECONDS`` is considered recovered: the failure
    # streak resets and the next reconnect is prompt.
    PREBUFFER_RECONNECT_BACKOFF_BASE_SECONDS = 2.0
    PREBUFFER_RECONNECT_BACKOFF_MAX_SECONDS = 30.0
    PREBUFFER_HEALTHY_RUN_SECONDS = 60.0
    # Throttle for the repeated "stalled/exited; reconnecting" WARNING while a
    # camera stays down: log the first failure in a streak, then at most once
    # per this interval, then a single recovery line when it comes back.
    PREBUFFER_FAILURE_LOG_INTERVAL_SECONDS = 60.0
    # Continuous chunk recorder: an ffmpeg whose output has not grown for this
    # long is stalled (camera stopped sending data, half-open TCP connection)
    # and is restarted, mirroring the prebuffer worker's dead-stream check.
    CONTINUOUS_STALL_SECONDS = 60.0
    CONTINUOUS_POLL_SECONDS = 1.0
    # Floor for sidecar audio retention. The worker actually retains audio for
    # the full prebuffer window (pre + max_clip) so long event clips get audio
    # for their whole length; this is just the minimum when that window is tiny.
    AUDIO_SEGMENT_RETENTION_SECONDS = 20
    # Extra audio retention beyond the video prebuffer window, to cover the gap
    # between when a clip's oldest audio was captured and when the event clip is
    # actually finalized. The video buffer window (``pre + max_clip + 5``) ends
    # at the clip's last frame, but the mux runs only AFTER the post-event
    # capture completes and the clip is rendered/faststart-rewritten -- on a slow
    # appliance disk a long clip's render can take tens of seconds, during which
    # the rolling pruner would otherwise delete the head of the clip's audio
    # before the mux stages it (the "Audio sidecars disappeared before mux"
    # partial-audio loss). Audio sidecars are tiny (~1s WAV each), so retaining a
    # generous finalization margin is cheap insurance against that race.
    AUDIO_MUX_FINALIZATION_HEADROOM_SECONDS = 120
    # Minimum effective pre-roll for RTSP *event* rendering. The per-camera
    # rolling prebuffer runs continuously for every RTSP camera (see
    # ``app.live_monitor.run_live_alert_monitor_once`` -> ``prime_rtsp_prebuffer``),
    # so the trigger moment is always buffered. A configured ``pre_event_seconds``
    # of 0 would otherwise bypass that buffer and capture live *after* the event
    # window has elapsed -- recording the aftermath rather than the event. Flooring
    # the pre-roll to a couple of seconds keeps the trigger inside the rendered
    # window and absorbs detection + RTSP-connect latency; live capture remains
    # the fallback (below) when the buffer genuinely holds no usable segments.
    RTSP_EVENT_MIN_PRE_SECONDS = 2
    # How much requested pre-roll can go unrendered before it is worth a
    # diagnostic. The rendered clip starts at the oldest buffered segment
    # overlapping the window; keyframe alignment normally makes that start AT or
    # BEFORE the requested point (extra lead-in, never a shortfall). A start
    # materially LATER than requested means the rolling buffer had not filled
    # back to ``triggered_at - pre_seconds`` yet - a genuinely short clip. A
    # couple of seconds of slack absorbs segment-boundary jitter so only real
    # shortfalls (buffer not yet full after a restart / reconnect) are surfaced.
    PREBUFFER_SHORT_PREROLL_TOLERANCE_SECONDS = 2.0
    # Worst-case ceiling for ``_stop_worker``'s ``thread.join`` when the worker
    # that's being joined is the per-camera ingest / prebuffer ffmpeg (1s loop
    # sleep + up to 2s ``process.wait(timeout=2)`` for SIGTERM grace + SIGKILL
    # fallback in ``_run_prebuffer_worker``). Same value is used wherever this
    # worker is replaced or explicitly stopped so ``stop_*`` are synchronously
    # bound to the same ceiling as the ``_ensure_*`` paths.
    PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS = 4.0
    # Worst-case ceiling for ``_stop_worker``'s ``thread.join`` when the worker
    # that's being joined is the continuous-chunk ffmpeg (1s loop sleep + up to
    # 5s ``process.wait(timeout=5)`` for SIGTERM grace + SIGKILL fallback in
    # ``_run_continuous_chunk_worker``). Same value is used wherever this
    # worker is replaced or explicitly stopped so ``stop_*`` are synchronously
    # bound to the same ceiling as the ``_ensure_*`` paths.
    CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS = 7.0
    # Minimum interval between prebuffer restarts for the same camera.
    # When two callers (e.g. live-monitor loop and an API-driven prime)
    # alternate different stream URLs they restart each other on every
    # cycle. This debounce suppresses rapid toggles: a genuine admin-saved
    # URL change still restarts the worker once the window expires.
    PREBUFFER_RESTART_DEBOUNCE_SECONDS: float = 10.0
    # The audio mux writes a fresh copy of the clip (video stream-copied, audio
    # re-encoded) beside the silent render and atomically replaces it. It writes
    # the moov atom at the end (no +faststart second pass), so it needs roughly
    # one clip's worth of free space plus the sidecar bytes. Keep a margin so a
    # nearly-full recordings disk surfaces as a clear diagnostic instead of
    # ffmpeg's raw ENOSPC stderr after burning CPU through the whole encode.
    AUDIO_MUX_DISK_HEADROOM_FRACTION: float = 0.15
    AUDIO_MUX_DISK_HEADROOM_BYTES: int = 16 * 1024 * 1024
    # A filesystem can report free bytes while having no free inodes: the
    # recordings volume holds one tiny WAV sidecar per second per camera plus
    # every clip, so its inode table can run dry long before its bytes do. When
    # that happens ``df -h`` still shows ample space yet creating any new file
    # (the staged copy, or ffmpeg's output) fails with ENOSPC. The mux keeps a
    # small inode margin so this surfaces as an honest "out of inodes" diagnostic
    # instead of a misleading "disk is full" message that sends operators to
    # check free space that was never the problem.
    AUDIO_MUX_MIN_FREE_INODES: int = 4096
    # An ENOSPC raised while this much space is genuinely available to non-root
    # writers is not a plain capacity problem: a disk quota, blocks reserved
    # for root, or a transient fill-and-free are likelier explanations. The
    # mux says so in its diagnostic instead of telling operators to delete
    # recordings that were never the problem.
    AUDIO_MUX_AMPLE_FREE_BYTES: int = 2 * 1024 ** 3
    # Minimum interval between "recordings disk is full" camera diagnostics for
    # the same camera. While the disk stays full, every finalized event would
    # otherwise re-attempt the doomed mux and re-emit the diagnostic.
    AUDIO_MUX_DISK_FULL_DIAGNOSTIC_MIN_SECONDS: float = 1800.0

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.recording_config = config.get('recording', {})
        storage_config = config.get('storage', {})
        self.recordings_dir = Path(storage_config.get('recordings_dir') or Path(storage_config.get('data_dir', 'data')) / 'recordings')
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.prebuffer_dir = self.recordings_dir / '.prebuffer'
        self.prebuffer_dir.mkdir(parents=True, exist_ok=True)
        # Redirect ffmpeg and tempfile temp files to the recordings volume
        # (often a small tmpfs at /tmp on appliance deployments). Without this,
        # large audio-mux encodes exhaust the tmpfs and raise ENOSPC even when
        # the recordings drive has ample free space.
        os.environ['TMPDIR'] = str(self.prebuffer_dir)
        # Shared-ingest sidecar outputs (one ffmpeg per camera fans out to all
        # consumers, so each camera holds a single RTSP connection):
        #   .frames/<key>/latest.jpg  -> object detection + live snapshots
        #   .audio/<key>/aud-*.wav    -> sound detection (16 kHz mono PCM)
        self.frames_dir = self.recordings_dir / '.frames'
        self.frames_dir.mkdir(parents=True, exist_ok=True)
        self.audio_dir = self.recordings_dir / '.audio'
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        self._prebuffer_lock = threading.Lock()
        self._prebuffer_workers: dict[str, dict[str, Any]] = {}
        # Memoised timelines: cache key -> (built_at, directory_mtime_ns, timed).
        self._segment_timeline_lock = threading.Lock()
        self._segment_timeline_cache: dict[str, tuple[float, int, list[tuple[Path, float, float]]]] = {}
        self._segment_duration_lock = threading.Lock()
        self._segment_duration_cache: dict[str, tuple[tuple[int, int, int], float | None]] = {}
        # Per-camera timestamp of the last prebuffer restart; used to debounce
        # rapid ping-pong restarts when two callers (e.g. live-monitor loop and
        # an API-driven prime) alternate different stream URLs for the same
        # camera. Without this guard each caller restarts the other's worker on
        # every cycle, the rolling buffer never fills, and events render with no
        # pre-roll footage.
        self._prebuffer_last_restart: dict[str, float] = {}
        self._continuous_lock = threading.Lock()
        self._continuous_workers: dict[str, dict[str, Any]] = {}
        # Continuous recording carried by the camera's shared ingest ffmpeg
        # (camera_key -> chunks_dir / chunk_seconds / on_chunk_complete), so a
        # recording camera still holds ONE RTSP connection. The ingest worker
        # reads this each tick and reconnects when it changes. The dedicated
        # recorder above (``_continuous_workers``) remains only as a fallback
        # for a camera without a running ingest.
        self._shared_continuous: dict[str, dict[str, Any]] = {}
        # Decoder each camera's ingest is using ('gpu' / 'cpu'), for status.
        self._ingest_decode: dict[str, dict[str, Any]] = {}
        # Maps each camera's decoded detection frames onto the clip clock (see
        # app.frame_capture_clock); latest_frame_jpeg reads it.
        self._frame_clock = FrameCaptureClock()
        self._ingest_started_at: dict[str, float] = {}
        self._missing_ffmpeg_warnings: set[str] = set()
        # Final audio muxes are serialized because each operation creates a
        # second copy of a clip on the recordings filesystem. Concurrent
        # camera muxes can otherwise consume the shared free-space margin and
        # produce transient ENOSPC failures even when the steady-state disk
        # usage looks healthy.
        self._audio_mux_lock = threading.Lock()
        # Per-camera timestamp of the last "recordings disk is full" diagnostic,
        # used to rate-limit repeated audio-mux disk-full warnings while the
        # disk stays full (every finalized event would otherwise re-hit it).
        self._disk_full_lock = threading.Lock()
        self._disk_full_warned_at: dict[str, float] = {}
        # Optional hook the application sets to surface operational events
        # (e.g. prebuffer fallbacks) into the camera diagnostics log. Signature:
        # callback(camera_id, event_type, message, severity, details).
        self.diagnostic_callback: Callable[..., None] | None = None

    def _emit_diagnostic(
        self,
        camera_id: str | None,
        event_type: str,
        message: str,
        *,
        severity: str = 'info',
        details: dict[str, Any] | None = None,
    ) -> None:
        callback = self.diagnostic_callback
        if callback is None:
            return
        try:
            callback(camera_id, event_type, message, severity=severity, details=details)
        except Exception as exc:  # noqa: BLE001 - a diagnostic callback must never fail the recorder
            logger.debug('Camera diagnostic callback failed for %s/%s: %s', camera_id, event_type, exc)

    def should_record(self, detections: list[dict[str, Any]], recording_config: dict[str, Any] | None = None) -> tuple[bool, str, str | None]:
        config = recording_config or self.recording_config
        labels = [label for label in (str(detection.get('label') or '').strip().lower() for detection in detections) if label]

        def preferred_label(candidates: list[dict[str, Any]]) -> str | None:
            sorted_candidates = sorted(candidates, key=lambda detection: float(detection.get('confidence') or 0), reverse=True)
            for candidate in sorted_candidates:
                label = str(candidate.get('label') or '').strip().lower()
                if not label:
                    continue
                if label in GENERIC_TRIGGER_LABELS:
                    continue
                return label
            return None

        if bool(config.get('continuous')):
            # Prefer the strongest concrete label over a generic trigger word
            # so an always-on chunk that caught an object records what it saw.
            return True, 'continuous', preferred_label(detections) or (labels[0] if labels else None)
        # Non-continuous recording is gated per detection: a detection records
        # only when its zone/sound rule marked it alert_triggered (the rule's
        # record_on_detect flag). Detections without a matching record rule
        # must not start a recording.
        alert_detections = [detection for detection in detections if detection.get('alert_triggered') and detection.get('label')]
        alert_labels = [str(detection.get('label') or '').strip().lower() for detection in alert_detections]
        if alert_labels:
            if alert_labels[0] == 'motion':
                return True, 'alert', preferred_label(detections) or 'motion'
            return True, 'alert', alert_labels[0]
        return False, 'none', None

    def event_recording_metadata(
        self,
        event_id: int,
        event_time: str,
        source: str,
        detections: list[dict[str, Any]],
        *,
        write_clip: bool = True,
        recording_config: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        should_record, trigger_type, trigger_label = self.should_record(detections, recording_config)
        if not should_record:
            return None
        active_config = recording_config or self.recording_config

        try:
            created = datetime.fromisoformat(event_time)
        except ValueError:
            created = datetime.now(UTC)
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        # Normalize to UTC so the derived ``started_at`` / ``ended_at``
        # strings compare cleanly against the SQL cutoff / day-window
        # timestamps in ``DB.purge_recordings`` / ``list_recordings_for_camera_day``
        # -- which are bound in canonical UTC ``+00:00`` form. Without
        # this, a source event with a negative tz offset (e.g.
        # ``-05:00``) sorts lexicographically BEFORE the cutoff and the
        # recording gets purged up to TZ-offset hours early.
        created = created.astimezone(UTC)

        pre_seconds = max(0, int(active_config.get('pre_event_seconds', 5)))
        post_seconds = max(0, int(active_config.get('post_event_seconds', 10)))
        max_clip_seconds = max(1, int(active_config.get('max_clip_seconds', 60)))
        duration_seconds = min(max_clip_seconds, max(1, pre_seconds + post_seconds))
        started_at = created - timedelta(seconds=min(pre_seconds, duration_seconds))
        ended_at = started_at + timedelta(seconds=duration_seconds)
        extension = self.recording_format()
        filename = f"event_{event_id}_{created.strftime('%Y%m%d_%H%M%S_%f')}.{extension}"
        file_path = self.recordings_dir / filename
        if write_clip:
            # Strip internal ``_``-prefixed memo caches (see
            # detection_status.json_safe_detections): the metadata-fallback path
            # JSON-serialises these rows and a tuple-keyed memo crashed it.
            self.write_event_clip(file_path, event_id, json_safe_detections(detections), duration_seconds, trigger_type, trigger_label)

        mapped_source = 'upload' if source == 'upload' else 'rtsp' if source == 'rtsp' else 'camera'
        return {
            'event_id': event_id,
            'camera_id': None,
            'started_at': started_at.isoformat(),
            'ended_at': ended_at.isoformat(),
            'duration_seconds': duration_seconds,
            'file_path': str(file_path),
            'thumbnail_path': None,
            'source': mapped_source,
            'trigger_type': trigger_type,
            'trigger_label': trigger_label,
        }

    def write_rtsp_clip(self, stream_url: str, file_path: Path, duration_seconds: float) -> None:
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            raise RuntimeError('ffmpeg is required to record RTSP clips.')
        file_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = file_path.with_name(f'{file_path.stem}.recording.tmp{file_path.suffix}')
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        # stream_url may contain credentials (rtsp://user:pass@host/...). ffmpeg
        # requires them inline in the -i URL; there is no other mechanism for RTSP
        # auth. The command array is intentionally never logged for this reason.
        with camera_input_url(stream_url) as input_url:
            command = [
                ffmpeg,
                '-y',
                '-threads', '1',
                '-filter_threads', '1',
                # Keep glitchy-but-present video on a flaky stream rather than
                # discarding corrupt packets (which can empty the clip of video);
                # -err_detect ignore_err keeps the capture alive without dropping it.
                '-err_detect',
                'ignore_err',
                *camera_stream_input_options(input_url),
                '-i',
                input_url,
                '-t',
                f'{float(duration_seconds):.3f}',
                '-map',
                '0:v:0',
                '-map',
                '0:a:0?',
                '-c:v',
                'libx264',
                '-c:a',
                'aac',
                '-b:a',
                '128k',
                '-preset',
                'veryfast',
                # Preserve the source frame timestamps when the prebuffer is
                # unavailable and we must capture directly. No scale or output-rate
                # filter is applied, so the clip keeps the stream's own
                # resolution/FPS.
                '-fps_mode',
                'passthrough',
                '-pix_fmt',
                'yuv420p',
                '-movflags',
                '+faststart',
                str(tmp_path),
            ]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=max(30, int(duration_seconds) + 20), check=False)
            except subprocess.TimeoutExpired as exc:
                # subprocess.run has already killed ffmpeg; just make sure
                # the partial clip does not linger. No janitor sweeps
                # ``*.recording.tmp*`` files, and the tmp name is
                # event-scoped, so an orphan here is never reused or
                # cleaned up.
                tmp_path.unlink(missing_ok=True)
                raise RuntimeError(f'ffmpeg timed out recording RTSP clip after {exc.timeout:.0f}s.') from exc
        if result.returncode != 0:
            # Stream may have dropped mid-clip; keep partial footage if ffmpeg
            # wrote a decodable file before dying rather than discarding it.
            if tmp_path.exists() and tmp_path.stat().st_size > 0 and self.clip_has_video_stream(tmp_path):
                logger.warning('ffmpeg exited non-zero for RTSP clip but partial footage is usable; keeping it.')
                tmp_path.replace(file_path)
                return
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            stderr = result.stderr or ''
            error_detail = self.redact_stream_credentials(stderr if len(stderr) <= 500 else f'{stderr[:500]}\n...\n{stderr[-1000:]}')
            raise RuntimeError(f'ffmpeg failed to record RTSP clip: {error_detail}')
        if not tmp_path.exists():
            raise RuntimeError('ffmpeg did not create an RTSP recording file.')
        if not self.clip_has_video_stream(tmp_path):
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError('Recorded RTSP clip contains no decodable video stream.')
        tmp_path.replace(file_path)

    @staticmethod
    def _stop_worker(worker: dict[str, Any], join_timeout: float | None = None) -> None:
        # Default to the larger of the two worker ceilings so a caller that
        # forgets to pass an explicit value can't silently regress to a tight
        # 2s join that masks a still-running ffmpeg. Callers should always
        # pass the worker-appropriate constant explicitly; this fallback is
        # only here for safety on monkeypatched call paths.
        if join_timeout is None:
            join_timeout = RecordingService.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS
        stop_event = worker.get('stop_event')
        thread = worker.get('thread')
        if isinstance(stop_event, threading.Event):
            stop_event.set()
        if isinstance(thread, threading.Thread):
            join_start = time.monotonic()
            thread.join(timeout=join_timeout)
            if thread.is_alive():
                # Bug 5: a worker thread that ignored ``stop_event`` and
                # survived the full ``join_timeout`` window is a hung ffmpeg
                # teardown (network stall, SIGTERM-handler crash, kill
                # blocked on a flush), NOT a graceful shutdown. The
                # replacement worker is still started from the caller's
                # perspective because denying camera ingest would be worse
                # than a brief overlap, but operators deserve visibility -
                # surface this through the same ``diagnostic_callback``
                # already used by ``prebuffer_restart`` / ``ingest_restart``
                # / ``prebuffer_fallback`` so a hung camera shows up in the
                # camera-diagnostics log alongside the other ingest
                # failures. Capture ``join_start`` before the join so
                # ``alive_after_seconds`` measures the actual wall time we
                # spent waiting before giving up (≤ ``join_timeout``).
                alive_seconds = time.monotonic() - join_start
                # Worker kind is derived from the dict shape rather than a
                # call-site flag so diagnostic emission stays an internal
                # concern of ``_stop_worker``: prebuffer workers carry
                # ``buffer_seconds`` (the rolling-window size), continuous
                # chunk workers carry ``chunk_seconds`` (the segment size).
                worker_kind = 'prebuffer' if 'buffer_seconds' in worker else 'continuous'
                # ``camera_id`` is always populated by the ensure path
                # (prebuffer stores the friendly name, continuous stores
                # the sanitized key when no friendly name exists).
                camera_id = worker.get('camera_id')
                event_type = f'worker_stop_join_timeout_{worker_kind}'
                message = (
                    f'{worker_kind.capitalize()} worker thread for {camera_id or "(unknown camera)"} '
                    f'did not exit within {join_timeout}s of stop_event.set; thread {thread.name!r} '
                    f'was still alive after waiting {alive_seconds:.3f}s. The replacement worker has '
                    f'been started anyway and may briefly overlap with the previous ffmpeg, which was '
                    f'probably hung in its SIGTERM teardown.'
                )
                details = {
                    'camera_id': camera_id,
                    'requested_timeout_seconds': join_timeout,
                    'alive_after_seconds': round(alive_seconds, 3),
                    'worker_kind': worker_kind,
                    'thread_name': thread.name,
                }
                diagnostic_callback = worker.get('diagnostic_callback')
                if diagnostic_callback is not None:
                    try:
                        diagnostic_callback(
                            camera_id,
                            event_type,
                            message,
                            severity='warning',
                            details=details,
                        )
                    except Exception as exc:  # noqa: BLE001 - a diagnostic callback must never fail the recorder
                        # A misbehaving diagnostic surface must not crash
                        # the shutdown path - the worker thread is hung, we
                        # are racing to start the replacement, every error
                        # here is operator-noise at best.
                        logger.debug(
                            'Camera diagnostic callback failed for %s: %s',
                            event_type, exc,
                        )
                else:
                    # No application-level diagnostic surface is configured
                    # (e.g. in unit-test contexts); still log a warning so
                    # the assumption "the operator saw a structured event"
                    # doesn't silently degrade to "no signal at all".
                    logger.warning('%s details=%s', message, details)

    def stop_prebuffer_workers(self) -> None:
        # Bug 4 fix: hold ``_prebuffer_lock`` through the per-worker join so
        # a concurrent ``_ensure_prebuffer_worker`` cannot start a new ffmpeg
        # while the old ffmpeg is still in its SIGTERM teardown. Joining
        # under the same lock mirrors the pattern ``_ensure_prebuffer_worker``
        # already uses internally to close the Bug 2 race, applied here to
        # the explicit-shutdown entry points. The join_timeout matches
        # ``_ensure_prebuffer_worker``'s worst-case ceiling
        # (``PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS``) so an explicit shutdown
        # is synchronously bound to the same bound the ensure path enforces;
        # a multi-camera shutdown holds the lock for up to N * that value,
        # which is acceptable because this is a one-shot admin/shutdown path.
        with self._prebuffer_lock:
            workers = list(self._prebuffer_workers.values())
            self._prebuffer_workers = {}
            for worker in workers:
                self._stop_worker(worker, join_timeout=self.PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS)

    def start_continuous_chunk_recording(
        self,
        *,
        stream_url: str,
        camera_id: str,
        recording_config: dict[str, Any] | None = None,
        on_chunk_complete: Callable[[str, Path], None] | None = None,
    ) -> bool:
        # Bug 6 follow-up: acquire ``_state._apply_settings_lock`` so a
        # concurrent monitor poll that calls this method blocks while
        # ``apply_storage_and_recording_settings`` is mid-swap (publishing
        # the sentinel, stopping OLD workers, then publishing the NEW
        # service). Without this, a concurrent
        # ``start_continuous_chunk_recording`` could see the OLD service
        # mid-teardown and land a fresh ffmpeg in the just-vacated
        # ``continuous-<key>/`` directory while the OLD ffmpeg is still
        # alive in its SIGTERM teardown -- two workers writing into the
        # same per-camera directory at the same time. The lock is
        # reentrant (``RLock``) so the apply_* functions can already be
        # holding it when they call ``RecordingService`` methods that
        # would otherwise need to re-acquire it.
        with _state._apply_settings_lock:
            config = recording_config or self.recording_config
            chunk_seconds = max(60, int(config.get('chunk_duration_seconds', 3600)))
            if not self._worker_ffmpeg_available('continuous_chunk_recording'):
                return False
            camera_key = self._camera_key(camera_id)
            chunks_dir = self.recordings_dir / f'continuous-{camera_key}'
            chunks_dir.mkdir(parents=True, exist_ok=True)
            if self._attach_continuous_to_ingest(camera_key, stream_url, chunks_dir, chunk_seconds, on_chunk_complete):
                return True
            self._ensure_continuous_chunk_worker(camera_key, stream_url, chunks_dir, chunk_seconds, on_chunk_complete)
            return True

    def _attach_continuous_to_ingest(
        self,
        camera_key: str,
        stream_url: str,
        chunks_dir: Path,
        chunk_seconds: int,
        on_chunk_complete: Callable[[str, Path], None] | None,
    ) -> bool:
        """Record continuous chunks through the camera's running ingest ffmpeg.

        Returns False (caller starts the dedicated recorder instead) when the
        camera has no live ingest on this stream URL. On success any dedicated
        recorder left from before is stopped, so only one ffmpeg ever writes
        the ``continuous-<key>/`` directory; the ingest picks the new output up
        on its next tick (one reconnect, only when the setting changes).
        """
        with self._prebuffer_lock:
            ingest = self._prebuffer_workers.get(camera_key)
            thread = (ingest or {}).get('thread')
            alive = (
                ingest is not None
                and ingest.get('stream_url') == stream_url
                and isinstance(thread, threading.Thread)
                and thread.is_alive()
            )
        if not alive:
            return False
        # Stop the dedicated recorder BEFORE publishing this request: the ingest
        # only notices ``_shared_continuous`` on its next tick, so publishing
        # first let its new ffmpeg open chunks in ``continuous-<key>/`` while the
        # dedicated recorder was still in its several-second SIGTERM teardown.
        # Two recorders in one directory is the overlap
        # ``_ensure_continuous_chunk_worker`` joins threads to prevent. If the
        # ingest dies in the gap, the next monitor cycle simply calls start
        # again, which attaches or falls back to a dedicated recorder.
        with self._continuous_lock:
            dedicated = self._continuous_workers.pop(camera_key, None)
            if dedicated:
                self._stop_worker(dedicated, join_timeout=self.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS)
            self._shared_continuous[camera_key] = {
                'chunks_dir': chunks_dir,
                'chunk_seconds': int(chunk_seconds),
                'on_chunk_complete': on_chunk_complete,
            }
        return True

    @staticmethod
    def _continuous_signature(entry: dict[str, Any] | None) -> tuple[str, int] | None:
        if not entry:
            return None
        return str(entry['chunks_dir']), int(entry['chunk_seconds'])

    def ingest_decode_status(self) -> dict[str, dict[str, Any]]:
        """Per-camera decoder in use by the shared ingest (for System > Health)."""
        return {key: dict(value) for key, value in self._ingest_decode.items()}

    def stop_continuous_chunk_recording(self, camera_id: str) -> None:
        camera_key = self._camera_key(camera_id)
        self._shared_continuous.pop(camera_key, None)
        # Bug 4 fix: hold ``_continuous_lock`` through the join so a
        # concurrent ``_ensure_continuous_chunk_worker`` cannot start a new
        # ffmpeg writing into the just-vacated ``continuous-{key}/`` directory
        # while the old ffmpeg is still alive in its SIGTERM teardown. The
        # join_timeout matches ``_ensure_continuous_chunk_worker``'s
        # worst-case ceiling (``CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS``)
        # so this explicit shutdown is synchronously bound to the same bound
        # the ensure path enforces.
        with self._continuous_lock:
            worker = self._continuous_workers.pop(camera_key, None)
            if worker:
                self._stop_worker(worker, join_timeout=self.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS)

    def stop_all_continuous_recordings(self) -> None:
        # Bug 4 fix: same pattern as ``stop_continuous_chunk_recording`` -
        # hold ``_continuous_lock`` through the per-worker join so a
        # concurrent ensure for any key can't race in. The join_timeout
        # (``CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS``) matches
        # ``_ensure_continuous_chunk_worker``'s worst-case ceiling.
        self._shared_continuous.clear()
        with self._continuous_lock:
            workers = list(self._continuous_workers.values())
            self._continuous_workers = {}
            for worker in workers:
                self._stop_worker(worker, join_timeout=self.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS)

    def stop_camera_workers(self, camera_id: str) -> None:
        """Stop the prebuffer and continuous workers for a single camera.

        Called when a camera is removed from the active configuration so that
        its ffmpeg ingest process is torn down immediately rather than continuing
        to run (and emitting ingest_restart diagnostics) until the whole
        RecordingService is rebuilt.
        """
        camera_key = self._camera_key(camera_id)
        self._shared_continuous.pop(camera_key, None)
        self._ingest_decode.pop(camera_key, None)
        # A removed camera must not leave its no-audio memory behind: if the
        # camera is later re-added with a different stream, the replacement
        # worker would otherwise inherit video-only mode without ever
        # re-probing the new stream.
        self._audio_disabled_marker(camera_key).unlink(missing_ok=True)
        with self._prebuffer_lock:
            worker = self._prebuffer_workers.pop(camera_key, None)
            if worker:
                self._stop_worker(worker, join_timeout=self.PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS)
        self._ingest_started_at.pop(camera_key, None)
        with self._continuous_lock:
            worker = self._continuous_workers.pop(camera_key, None)
            if worker:
                self._stop_worker(worker, join_timeout=self.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS)

    def _ensure_continuous_chunk_worker(
        self,
        camera_key: str,
        stream_url: str,
        chunks_dir: Path,
        chunk_seconds: int,
        on_chunk_complete: Callable[[str, Path], None] | None,
    ) -> None:
        with self._continuous_lock:
            existing = self._continuous_workers.get(camera_key)
            if existing and existing.get('stream_url') == stream_url and existing.get('chunk_seconds') == chunk_seconds:
                thread = existing.get('thread')
                if isinstance(thread, threading.Thread) and thread.is_alive():
                    return
            # Bug 2 fix: same pattern as ``_ensure_prebuffer_worker`` -
            # join the old worker's thread before starting a replacement so
            # two ffmpegs can't write into the same ``continuous-{key}/``
            # directory concurrently and a chunk callback can't observe a
            # segment the new ffmpeg is still writing. Continuous workers
            # have a longer per-iteration teardown (ffmpeg SIGTERM waits up
            # to 5s before SIGKILL in ``_run_continuous_chunk_worker``), so
            # the join timeout uses
            # ``CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS`` and covers the
            # worst-case shutdown plus ~1s of headroom over OS scheduling
            # jitter, without padding the lock long enough to noticeably
            # delay concurrent settings changes for other cameras.
            if existing:
                self._stop_worker(existing, join_timeout=self.CONTINUOUS_WORKER_JOIN_TIMEOUT_SECONDS)

            stop_event = threading.Event()
            thread = threading.Thread(
                target=self._run_continuous_chunk_worker,
                args=(camera_key, stream_url, chunks_dir, chunk_seconds, on_chunk_complete, stop_event),
                name=f'continuous-recorder-{camera_key}',
                daemon=True,
            )
            self._continuous_workers[camera_key] = {
                'thread': thread,
                'stop_event': stop_event,
                'stream_url': stream_url,
                'chunk_seconds': chunk_seconds,
                # Continuous workers previously had no ``camera_id`` on the
                # dict; the sanitized camera_key was only available via the
                # outer dict key. Add it so ``_stop_worker``'s hang-on-stop
                # diagnostic (Bug 5) can identify which camera hung.
                'camera_id': camera_key,
                # Captured at construction for the same reason as the
                # prebuffer worker_state. See the matching comment there.
                'diagnostic_callback': self.diagnostic_callback,
            }
            thread.start()

    def _drain_chunk_list(
        self,
        camera_key: str,
        chunks_dir: Path,
        list_file: Path,
        seen_count: int,
        on_chunk_complete: Callable[[str, Path], None] | None,
    ) -> int:
        """Drain any unaccounted-for entries from ffmpeg's ``-segment_list``
        file, calling ``on_chunk_complete`` for each new chunk. Returns the
        updated ``seen_count``.

        Used both by the live polling loop inside
        ``_run_continuous_chunk_worker`` AND once after ffmpeg's graceful
        shutdown (SIGTERM) returns, so any chunk finalised during teardown
        is surfaced to the callback before the worker thread exits. Without
        the post-``process.wait`` drain the final chunk of a stopped
        continuous recording is orphaned on disk the moment the user stops
        recording: ``on_chunk_complete`` never fires for it, the database
        never learns about it, and the file sits in the chunks directory
        with no recordings row to point at it.
        """
        if not list_file.exists():
            return seen_count
        try:
            lines = list_file.read_text(encoding='utf-8').splitlines()
        except OSError:
            return seen_count
        for index in range(seen_count, len(lines)):
            segment_name = lines[index].strip()
            if not segment_name:
                seen_count = index + 1
                continue
            segment_path = chunks_dir / segment_name
            try:
                if segment_path.exists() and segment_path.stat().st_size > 0:
                    if on_chunk_complete:
                        try:
                            on_chunk_complete(camera_key, segment_path)
                        except Exception as exc:  # noqa: BLE001 - a callback failure must not stop the chunk loop
                            logger.warning(
                                'Continuous chunk callback failed for %s/%s: %s',
                                camera_key, segment_name, exc,
                            )
                    seen_count = index + 1
            except Exception as exc:  # noqa: BLE001 - a callback failure must not stop the chunk loop
                logger.warning(
                    'Continuous chunk callback failed for %s/%s: %s',
                    camera_key, segment_name, exc,
                )
                seen_count = index + 1
        return seen_count

    def _run_continuous_chunk_worker(
        self,
        camera_key: str,
        stream_url: str,
        chunks_dir: Path,
        chunk_seconds: int,
        on_chunk_complete: Callable[[str, Path], None] | None,
        stop_event: threading.Event,
    ) -> None:
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            logger.warning('ffmpeg is required for continuous chunk recording of %s but is not installed.', camera_key)
            return
        chunks_dir.mkdir(parents=True, exist_ok=True)
        output_pattern = chunks_dir / f'continuous_{camera_key}_%Y%m%dT%H%M%S.mp4'
        list_file = chunks_dir / '.segment_list.txt'
        # The camera's codec, learned from its last chunk (hvc1 for H.265).
        video_tag_args = hevc_mp4_tag_args(newest_video_file(chunks_dir))

        consecutive_failures = 0
        # Route every ffmpeg process through the loopback RTSP broker so a
        # camera cannot redirect capture to a different host/port. The
        # broker lives for the worker (it accepts each reconnect) and is
        # never bypassed: if it cannot start, the worker fails closed.
        try:
            broker = start_camera_broker(stream_url)
        except RtspBrokerError as exc:
            logger.warning('Continuous recorder for %s cannot start RTSP redirect broker (%s); refusing direct capture.', camera_key, exc)
            return
        input_url = broker.url if broker is not None else stream_url
        while not stop_event.is_set():
            list_file.unlink(missing_ok=True)
            command = [
                ffmpeg,
                '-nostdin',
                '-hide_banner',
                '-threads', '1',
                '-filter_threads', '1',
                '-loglevel', 'error',
                '-fflags', '+discardcorrupt',
                '-err_detect', 'ignore_err',
                *camera_stream_input_options(input_url),
                '-i', input_url,
                '-map', '0:v:0',
                '-map', '0:a:0?',
                '-c:v', 'copy',
                *video_tag_args,
                '-c:a', 'aac',
                '-b:a', '128k',
                '-f', 'segment',
                '-segment_time', str(chunk_seconds),
                '-segment_format', 'mp4',
                '-reset_timestamps', '1',
                '-strftime', '1',
                '-segment_list', str(list_file),
                '-segment_list_type', 'flat',
                str(output_pattern),
            ]
            try:
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                # ffmpeg can vanish between the which() guard and exec (binary
                # removed/upgraded mid-run). Retry with a backoff instead of
                # letting the exception kill the worker thread.
                logger.warning('Continuous chunk ingest for %s could not start ffmpeg (%s); retrying.', camera_key, exc)
                stop_event.wait(5)
                continue
            seen_count = 0
            started_at = time.monotonic()
            last_progress_at = started_at
            last_output_signature: tuple[int, float] | None = None
            stalled = False
            tick = 0
            try:
                while process.poll() is None and not stop_event.is_set():
                    seen_count = self._drain_chunk_list(camera_key, chunks_dir, list_file, seen_count, on_chunk_complete)
                    tick += 1
                    if tick % 5:
                        stop_event.wait(self.CONTINUOUS_POLL_SECONDS)
                        continue
                    # Dead-stream detection: without it a camera that stops
                    # sending data leaves ffmpeg blocked forever and continuous
                    # recording silently ends. Progress is any change in the
                    # newest chunk's size or mtime. Checked every 5th tick:
                    # finished chunks stay in this directory until retention,
                    # so the scan is not free, and the stall window is 60s.
                    signature = self._newest_chunk_signature(chunks_dir, camera_key)
                    now = time.monotonic()
                    if signature is not None and signature != last_output_signature:
                        last_output_signature = signature
                        last_progress_at = now
                    elif now - last_progress_at > self.CONTINUOUS_STALL_SECONDS:
                        stalled = True
                        logger.warning(
                            'Continuous recorder for %s stalled (no output in %.0fs); restarting ffmpeg.',
                            camera_key, self.CONTINUOUS_STALL_SECONDS,
                        )
                        break
                    stop_event.wait(self.CONTINUOUS_POLL_SECONDS)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        # Reap the killed process so it does not linger as a
                        # zombie until the next restart.
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            process.wait(timeout=5)
                # Bug 3 fix: drain any chunk ffmpeg finalised during graceful
                # shutdown (SIGTERM). The inner polling loop bailed out the
                # instant ``stop_event`` fired, so the chunk that was open at
                # that moment - and the entry ffmpeg appended to
                # ``.segment_list`` while tearing down - would otherwise never
                # reach ``on_chunk_complete`` and would sit orphaned on disk.
                seen_count = self._drain_chunk_list(camera_key, chunks_dir, list_file, seen_count, on_chunk_complete)
            if not stop_event.is_set():
                # Back off exponentially while the camera keeps failing (an
                # unreachable camera used to respawn ffmpeg every 2s forever);
                # a run that stayed healthy resets the failure count.
                if not stalled and time.monotonic() - started_at >= self.PREBUFFER_HEALTHY_RUN_SECONDS:
                    consecutive_failures = 0
                consecutive_failures += 1
                backoff = min(
                    self.PREBUFFER_RECONNECT_BACKOFF_MAX_SECONDS,
                    self.PREBUFFER_RECONNECT_BACKOFF_BASE_SECONDS * (2 ** (consecutive_failures - 1)),
                )
                logger.info(
                    'Continuous recorder for %s restarting after ffmpeg exit in %.0fs (attempt %d).',
                    camera_key, backoff, consecutive_failures,
                )
                stop_event.wait(backoff)

        if broker is not None:
            broker.close()

    @staticmethod
    def _newest_chunk_signature(chunks_dir: Path, camera_key: str) -> tuple[int, float] | None:
        """``(size, mtime)`` of the newest continuous chunk, or ``None``."""
        newest: tuple[float, int] | None = None
        try:
            for path in chunks_dir.glob(f'continuous_{camera_key}_*.mp4'):
                try:
                    stat = path.stat()
                except OSError:
                    continue
                if newest is None or stat.st_mtime > newest[0]:
                    newest = (stat.st_mtime, stat.st_size)
        except OSError:
            return None
        return None if newest is None else (newest[1], newest[0])

    def prebuffer_window_seconds(self, recording_config: dict[str, Any] | None = None) -> int:
        """Rolling prebuffer span. Must cover the longest possible event clip
        (pre + max_clip ceiling), not just pre+post: extended captures render the
        clip from these segments, and an undersized buffer would silently drop the
        start of the event."""
        config = recording_config or self.recording_config
        pre_seconds = max(0, int(config.get('pre_event_seconds', 0)))
        max_clip_seconds = max(1, int(config.get('max_clip_seconds', 60)))
        return max(pre_seconds + max_clip_seconds + 5, pre_seconds + 10, 15)

    def prime_rtsp_prebuffer(
        self,
        *,
        stream_url: str,
        camera_id: str,
        recording_config: dict[str, Any] | None = None,
    ) -> bool:
        # Bug 6 follow-up: acquire ``_state._apply_settings_lock`` so a
        # concurrent monitor poll (live_alert_monitor_loop,
        # sound_monitor, event-driven callbacks) blocks while
        # ``apply_storage_and_recording_settings`` is mid-swap. Without
        # this, a concurrent prime could see the OLD service mid-teardown
        # and land an ``_ensure_prebuffer_worker`` call that spawns a
        # fresh ffmpeg writing into the just-vacated
        # ``.prebuffer/<key>/`` / ``.audio/<key>/`` /
        # ``.frames/<key>/`` directories while the OLD ffmpeg is still
        # alive in its SIGTERM teardown -- two workers writing into the
        # same per-camera directory at the same time. Lock is reentrant
        # (``RLock``); see the matching ``start_continuous_chunk_recording``
        # note.
        with _state._apply_settings_lock:
            # The per-camera ingest is the SINGLE RTSP connection that feeds event
            # pre-roll, object detection (latest.jpg) and sound detection (audio
            # segments), so it runs whenever the camera has a stream - not only when
            # pre_event_seconds > 0.
            config = recording_config or self.recording_config
            if not self._worker_ffmpeg_available('camera_ingest'):
                return False
            camera_key = self._camera_key(camera_id)
            self._ensure_prebuffer_worker(camera_key, stream_url, self.prebuffer_window_seconds(config), camera_id=camera_id)
            return True

    def write_rtsp_clip_with_prebuffer(
        self,
        *,
        stream_url: str,
        camera_id: str,
        file_path: Path,
        triggered_at: datetime,
        pre_seconds: int,
        post_seconds: int,
        max_duration_seconds: float,
        buffer_seconds: int | None = None,
    ) -> tuple[float, float]:
        """Write the clip and return ``(content_start_ts, content_seconds)``:
        the wall-clock timestamp where the written media actually begins and
        its duration. Prebuffer segments split on keyframes, so the rendered
        clip rarely starts exactly at ``triggered_at - pre_seconds``; callers
        must anchor stored timing and the detection track to the returned
        window or playback overlays drift against the video."""
        pre_seconds = max(0, int(pre_seconds))
        post_seconds = max(0, int(post_seconds))
        max_duration_seconds = max(1.0, float(max_duration_seconds))

        # A configured pre-roll of 0 must NOT skip the (always-running) rolling
        # prebuffer: doing so rendered the clip live from the trigger forward,
        # missing the event and capturing the aftermath. Floor the pre-roll so
        # the buffered footage spanning the trigger is rendered instead. The
        # no-segments / ffmpeg-missing / degenerate-render branches below still
        # hand off to ``_live_capture`` when the buffer has nothing usable.
        if pre_seconds <= 0:
            pre_seconds = self.RTSP_EVENT_MIN_PRE_SECONDS

        # Use the same window the priming path computed, so re-ensuring the worker
        # here never restarts it mid-capture over a mismatched buffer size.
        if buffer_seconds is None:
            buffer_seconds = self.prebuffer_window_seconds()
        buffer_seconds = max(int(buffer_seconds), pre_seconds + post_seconds + 5, pre_seconds + 10, 15)
        camera_key = self._camera_key(camera_id)
        self._ensure_prebuffer_worker(camera_key, stream_url, buffer_seconds, camera_id=camera_id)

        # Check for ffmpeg and pre-event segments BEFORE sleeping so that if we
        # must fall back to a live capture it starts now (at trigger time) rather
        # than post_seconds later - giving the clip a meaningful timestamp.
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            self._emit_diagnostic(
                camera_id,
                'prebuffer_fallback',
                'ffmpeg is not installed, so the pre-event buffer could not be rendered and the clip was captured live.',
                severity='warning',
                details={'reason': 'ffmpeg_missing'},
            )
            return self._live_capture(stream_url, file_path, max_duration_seconds)

        pre_only_segments, _ = self._collect_prebuffer_segments(
            camera_key,
            triggered_at.timestamp() - pre_seconds,
            triggered_at.timestamp(),
        )
        if not pre_only_segments:
            logger.info('No prebuffer segments available for %s; falling back to direct RTSP clip capture.', camera_key)
            self._emit_diagnostic(
                camera_id,
                'prebuffer_fallback',
                'No pre-event buffer was available, so the clip was captured live from the trigger forward - '
                'the moments before the trigger are missing.',
                severity='warning',
                details={'reason': 'no_segments'},
            )
            return self._live_capture(stream_url, file_path, max_duration_seconds)

        end_capture_at = triggered_at.timestamp() + post_seconds
        delay = end_capture_at - time.time()
        if delay > 0:
            time.sleep(delay)

        start_ts = triggered_at.timestamp() - pre_seconds
        end_ts = end_capture_at
        segments, content_start_ts = self._collect_prebuffer_segments(camera_key, start_ts, end_ts)
        if not segments:
            logger.info('No prebuffer segments available for %s after waiting; falling back to direct RTSP clip capture.', camera_key)
            self._emit_diagnostic(
                camera_id,
                'prebuffer_fallback',
                'Pre-event buffer segments disappeared before rendering; falling back to live capture.',
                severity='warning',
                details={'reason': 'segments_expired'},
            )
            return self._live_capture(stream_url, file_path, max_duration_seconds)

        if content_start_ts is None:
            content_start_ts = start_ts
        list_path = file_path.with_name(f'{file_path.stem}.concat.txt')
        tmp_path = file_path.with_name(f'{file_path.stem}.prebuffer.tmp{file_path.suffix}')
        # The ingest worker keeps pruning the rolling buffer while this clip is
        # captured. A long clip (large max_clip_seconds) is only rendered once
        # its post-event window ends, by which time its oldest segments sit at
        # the edge of retention, and a segment deleted between selection and
        # ffmpeg opening it failed the WHOLE concat ("Impossible to open
        # segment-..."). Falling back to live capture at that point records
        # minutes after the event, so instead re-collect whatever segments
        # still exist and render those once more.
        pruned_segment_count = 0
        for attempt in range(2):
            # Render exactly the footage between where the first selected segment
            # starts and the capture deadline. The keyframe-aligned lead before
            # start_ts is kept (and reported via content_start_ts) rather than
            # silently eating the same amount off the end of the clip. The cap is
            # one maximum-believable prebuffer segment, not a fixed 10s: segments
            # close on a keyframe, so a camera with a sparse keyframe interval leads
            # the window by a whole segment, and a 10s allowance then cut the
            # remainder off the post-event tail - the exact footage loss this window
            # is meant to avoid.
            content_seconds = max(
                1.0,
                min(end_ts - content_start_ts, max_duration_seconds + self.PREBUFFER_SEGMENT_MAX_PROBED_SECONDS),
            )
            result = self._run_prebuffer_concat(ffmpeg, segments, list_path, tmp_path, content_seconds)
            output_has_video = tmp_path.exists() and tmp_path.stat().st_size > 0 and self.clip_has_video_stream(tmp_path)
            if attempt > 0 or result is None or output_has_video:
                break
            missing = [segment for segment in segments if not segment.exists()]
            if not missing:
                break
            retry_segments, retry_start_ts = self._collect_prebuffer_segments(camera_key, start_ts, end_ts)
            retry_segments = [segment for segment in retry_segments if segment.exists()]
            if not retry_segments:
                break
            logger.warning(
                'Prebuffer render for %s lost %d segment(s) to buffer pruning; retrying with the %d remaining.',
                camera_key, len(missing), len(retry_segments),
            )
            pruned_segment_count = len(missing)
            tmp_path.unlink(missing_ok=True)
            segments = retry_segments
            content_start_ts = retry_start_ts if retry_start_ts is not None else start_ts
        if result is not None and result.returncode != 0 and output_has_video:
            logger.warning('ffmpeg exited non-zero for prebuffer render of %s but partial footage is usable; keeping it.', camera_key)

        if result is None or not output_has_video:
            tmp_path.unlink(missing_ok=True)
            logger.warning('Failed to render clip from prebuffer for %s; falling back to direct RTSP capture.', camera_key)
            if result is None:
                render_reason = 'timeout'
                stderr_tail = ''
                return_code = None
            else:
                stderr_tail = self.redact_stream_credentials((result.stderr or '')[-1000:])
                return_code = result.returncode
                render_reason = 'no_video_frames' if 'frame= 0' in stderr_tail or 'video:0KiB' in stderr_tail else 'render_failed'
            self._emit_diagnostic(
                camera_id,
                'prebuffer_fallback',
                'Pre-event buffer could not be rendered, so the clip was captured live from the trigger forward - '
                'the moments before the trigger are missing.',
                severity='warning',
                details={
                    'reason': render_reason,
                    'returncode': return_code,
                    'segment_count': len(segments),
                    'requested_seconds': round(content_seconds, 1),
                    'window_start': datetime.fromtimestamp(start_ts, tz=UTC).isoformat(),
                    'window_end': datetime.fromtimestamp(end_ts, tz=UTC).isoformat(),
                    'content_start': datetime.fromtimestamp(content_start_ts, tz=UTC).isoformat(),
                    'stderr_tail': stderr_tail,
                },
            )
            return self._live_capture(stream_url, file_path, max_duration_seconds)

        # Surface a partial pre-roll. A total buffer miss already emits a
        # ``prebuffer_fallback`` above, but a buffer that holds SOME footage just
        # not reaching all the way back to the requested start renders fine and
        # was previously silent - producing a mysteriously short clip (e.g. 5s of
        # pre-roll instead of 10s). Flag it so operators can tell a short clip
        # apart from a real problem. Only fires when the shortfall exceeds the
        # jitter tolerance; keyframe lead-in (content_start_ts <= start_ts) never
        # trips it.
        preroll_shortfall = content_start_ts - start_ts
        if preroll_shortfall > self.PREBUFFER_SHORT_PREROLL_TOLERANCE_SECONDS:
            actual_pre_seconds = max(0.0, triggered_at.timestamp() - content_start_ts)
            if pruned_segment_count:
                cause = (
                    'The oldest buffered footage was pruned before the clip could be rendered - this can '
                    'happen on long clips when the device is slow to finish the render.'
                )
                reason = 'segments_pruned'
            else:
                cause = (
                    'The rolling buffer had not filled yet - this is normal right after saving recording '
                    'settings, a camera reconnect, or the camera first coming online, and recovers once the '
                    'buffer refills.'
                )
                reason = 'buffer_not_full'
            self._emit_diagnostic(
                camera_id,
                'prebuffer_short_preroll',
                f'Only ~{actual_pre_seconds:.0f}s of the requested {pre_seconds}s pre-event buffer was '
                f'available, so this clip is about {preroll_shortfall:.0f}s shorter at the start. {cause}',
                severity='warning',
                details={
                    'reason': reason,
                    'requested_pre_seconds': pre_seconds,
                    'actual_pre_seconds': round(actual_pre_seconds, 1),
                    'shortfall_seconds': round(preroll_shortfall, 1),
                    'segment_count': len(segments),
                },
            )
        # The render can pass the existence/decodability checks above yet still
        # contain far less video than the requested window (e.g. only a single
        # surviving keyframe when the stream's keyframes are sparse or corrupt).
        # Keep that partial prebuffer footage instead of starting a live fallback
        # after the event window has passed; a short clip from the right time is
        # more useful than a full-length clip of the wrong time.
        rendered_seconds = self.clip_duration_seconds(tmp_path)
        if self._clip_is_degenerate(rendered_seconds, content_seconds):
            logger.warning(
                'Prebuffer render for %s produced only %.1fs of video for a %.0fs window; keeping partial event footage.',
                camera_key, rendered_seconds or 0.0, content_seconds,
            )
            self._emit_diagnostic(
                camera_id,
                'prebuffer_partial',
                f'Pre-event buffer rendered only {rendered_seconds or 0.0:.1f}s of playable video for a '
                f'{content_seconds:.0f}s window (likely sparse keyframes or a corrupt stream); saved the partial footage.',
                severity='warning',
                details={'rendered_seconds': round(rendered_seconds or 0.0, 1), 'requested_seconds': round(content_seconds, 1)},
            )

        effective_seconds = rendered_seconds if rendered_seconds is not None else content_seconds
        try:
            self._mux_prebuffer_audio(camera_key, tmp_path, content_start_ts, effective_seconds, camera_id=camera_id)
        except Exception as exc:  # noqa: BLE001 - audio is best-effort; keep the rendered video
            # Audio is best-effort: an unexpected mux failure must not discard
            # the video that already rendered (the caller would replace the
            # whole clip with a generated placeholder) or orphan ``tmp_path``.
            logger.warning('Audio mux failed for %s; keeping silent video clip: %s', camera_key, exc)
        tmp_path.replace(file_path)
        # Report the clip's real duration, not the requested window - keyframe
        # alignment and short source footage make them differ, and a mismatch
        # shows up as playback that ends well before the stated length.
        return content_start_ts, effective_seconds

    @staticmethod
    def _camera_key(camera_id: str) -> str:
        # Class-level entry point sharing the pure key helper
        # with camera configuration without importing this service there.
        return camera_storage_key(camera_id)

    # Marker file written when the per-camera ingest learns the RTSP stream
    # has no audio track. The worker checks it on startup to skip the audio
    # output, ``audio_segments_after`` raises a clean RuntimeError when
    # consumers ask for audio on a marked camera, and
    # ``_ensure_prebuffer_worker`` clears it before probing a new stream URL.
    NO_AUDIO_MARKER_FILENAME = '.no_audio'
    # Substring to detect in ffmpeg stderr when an output target has no
    # mapped streams. ffmpeg's canonical message is
    # "Output file #N does not contain any stream\n" (see
    # libavformat/output.c av_log(FATAL, "Output file #%d …")).
    NO_AUDIO_FFMPEG_SUBSTRING = 'does not contain any stream'
    # Human-friendly prefix used in RuntimeError messages surfaced to
    # consumers (sound detector, external tests). Kept distinct from the
    # ffmpeg substring above so a test that simulates ffmpeg's exact text
    # can match the worker branch independently of the consumer branch.
    NO_AUDIO_EXC_PREFIX = 'no audio track in stream'

    def _audio_disabled_marker(self, camera_key: str) -> Path:
        return self.audio_dir / camera_key / self.NO_AUDIO_MARKER_FILENAME

    def _run_prebuffer_concat(
        self,
        ffmpeg: str,
        segments: list[Path],
        list_path: Path,
        tmp_path: Path,
        content_seconds: float,
    ) -> subprocess.CompletedProcess[str] | None:
        """Remux ``segments`` into ``tmp_path``; ``None`` means ffmpeg timed out."""
        # No per-file ``duration`` directives: ffmpeg reads each segment's real
        # timestamps. Declared durations were estimated from mtimes, and one
        # shorter than the real segment makes concat start the next file early,
        # squeezing every frame into a compressed timeline that -t then cuts
        # short (a 6s-keyframe camera lost ~2s per segment that way).
        list_content = ''.join(self._concat_file_line(segment) for segment in segments)
        list_path.write_text(list_content, encoding='utf-8')
        tmp_path.unlink(missing_ok=True)
        command = [
            ffmpeg,
            '-y',
            '-threads', '1',
            '-filter_threads', '1',
            # Do NOT use +discardcorrupt / -err_detect ignore_err on this concat.
            # Those are for the flaky *live* RTSP feed; on the rolling buffer's own
            # segments they treat any captured packet corruption as a reason to
            # drop frames, and once a stream carries some corruption (e.g. a flaky
            # link) they discard EVERY video packet, yielding a valid-but-videoless
            # clip (audio only). Verified: corrupted segments rendered 0 video
            # frames with these flags vs. recovering frames without them. Keep
            # corrupt frames and just repair timestamps so the video decodes.
            '-fflags',
            '+genpts',
            '-f',
            'concat',
            '-safe',
            '0',
            '-i',
            str(list_path),
            '-map',
            '0:v:0',
            '-an',
            # The rolling prebuffer segments are already browser-oriented H.264
            # video. Remux it instead of decoding/re-encoding: it is much
            # cheaper on small boards and preserves recoverable video packets
            # from imperfect RTSP segments.
            '-c',
            'copy',
            # H.265 copied into MP4 needs the hvc1 tag to play on Apple devices.
            *hevc_mp4_tag_args(segments[0] if segments else None),
            '-avoid_negative_ts',
            'make_zero',
            '-movflags',
            '+faststart',
            '-t',
            f'{content_seconds:.3f}',
            str(tmp_path),
        ]
        try:
            # Remuxing should be far faster than realtime, but keep a generous
            # ceiling for slow disks and large max_clip_seconds settings.
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                timeout=max(60, int(content_seconds) + 30),
                check=False,
            )
        except subprocess.TimeoutExpired:
            result = None
        finally:
            list_path.unlink(missing_ok=True)
        return result

    @staticmethod
    def _concat_file_line(file_path: Path, duration_seconds: float | None = None) -> str:
        """Return an ffmpeg concat-demuxer file line for this path.

        The concat demuxer parses backslashes as escapes and resolves relative
        paths from the list file location. Windows paths like
        ``data\\recordings\\.prebuffer\\...`` can therefore point at the wrong
        file or fail to parse, causing otherwise healthy prebuffer segments to
        fall back to late direct RTSP capture.
        """
        escaped = file_path.resolve().as_posix().replace("'", r"'\''")
        line = f"file '{escaped}'\n"
        if duration_seconds is not None and duration_seconds > 0:
            line += f"duration {duration_seconds:.6f}\n"
        return line

    def _worker_ffmpeg_available(self, purpose: str) -> bool:
        if shutil.which('ffmpeg'):
            self._missing_ffmpeg_warnings.discard(purpose)
            return True
        if purpose not in self._missing_ffmpeg_warnings:
            logger.warning('ffmpeg is required for %s but is not installed.', purpose.replace('_', ' '))
            self._missing_ffmpeg_warnings.add(purpose)
        return False

    def _ensure_prebuffer_worker(self, camera_key: str, stream_url: str, buffer_seconds: int, camera_id: str | None = None) -> None:
        restart_reason: str | None = None
        old_url: str | None = None
        with self._prebuffer_lock:
            existing = self._prebuffer_workers.get(camera_key)
            if existing and existing.get('stream_url') == stream_url:
                thread = existing.get('thread')
                if isinstance(thread, threading.Thread) and thread.is_alive():
                    existing['buffer_seconds'] = int(buffer_seconds)
                    return
            if existing:
                existing_thread = existing.get('thread')
                if isinstance(existing_thread, threading.Thread) and existing_thread.is_alive():
                    # Replacing a LIVE worker discards its rolling buffer. This is
                    # expected once after a settings change, but if it keeps
                    # happening the buffer never fills and events render as near-
                    # still clips - so surface why, to catch config churn / collisions.
                    if existing.get('stream_url') != stream_url:
                        old_url = str(existing.get('stream_url') or '')
                        restart_reason = 'stream_url_changed'
                        # Debounce: when two callers alternate different URLs they
                        # restart each other on every cycle, and the rolling buffer
                        # never fills. Suppress the restart (and keep the current
                        # worker running) when one was already performed within the
                        # debounce window for this camera. A genuine admin-saved
                        # URL change still takes effect once the window expires.
                        now = time.monotonic()
                        last = self._prebuffer_last_restart.get(camera_key, 0)
                        if now - last < self.PREBUFFER_RESTART_DEBOUNCE_SECONDS:
                            # Update buffer_seconds on the existing worker so the
                            # window size stays current even while we suppress.
                            existing['buffer_seconds'] = int(buffer_seconds)
                            return
            # Bug 2 fix: join the OLD worker's thread (via ``_stop_worker``)
            # BEFORE clearing the marker or starting a replacement worker.
            # Without joining, two ffmpegs race over the same rolling-buffer
            # directories (``frames``/``latest.jpg``, ``.audio``/``*.wav``,
            # ``.prebuffer``/``segment-*.mp4``), and the old worker's
            # ``finally``-block pruner can silently delete freshly-written
            # segments from the new worker - destroying event pre-roll footage
            # immediately after every restart. Joining also closes the
            # URL-change marker-write-back race (P1 from earlier review): the
            # old worker has fully exited by the time we clear the .no_audio
            # marker, so it can't re-touch the file after the unlink and lock
            # the new URL into permanent video-only mode. We hold the lock
            # across the join so concurrent ``_ensure_prebuffer_worker`` calls
            # cannot race in between ``stop_event.set`` and the new
            # ``thread.start``. The join timeout uses
            # ``PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS`` to cover the worker's
            # worst-case ffmpeg shutdown (1s loop sleep + up to 2s
            # SIGTERM/terminate wait + SIGKILL); if a hung worker exceeds it,
            # the replacement is still started (denying camera ingest would
            # be worse than a brief two-ffmpeg overlap). The operator
            # diagnostic itself is emitted by ``_stop_worker`` which derives
            # ``worker_kind`` from the worker dict ('prebuffer' for the
            # rolling-buffer workers spawned here, 'continuous' for the
            # chunk workers) and fires
            # ``worker_stop_join_timeout_prebuffer`` (this path) or
            # ``worker_stop_join_timeout_continuous`` (the chunk-worker
            # equivalent) through the per-worker ``diagnostic_callback``
            # captured below. Behaviour covered by
            # ``tests/test_stop_join_timeout_diagnostic.py``.
            if existing:
                self._stop_worker(existing, join_timeout=self.PREBUFFER_WORKER_JOIN_TIMEOUT_SECONDS)
                # The new worker starts a fresh segment sequence (and possibly
                # a different camera's footage after a URL change), so any
                # memoised timeline for this camera is about to be wrong.
                self._invalidate_segment_timeline_cache()
                if existing.get('stream_url') != stream_url:
                    # The marker was recorded against the OLD stream's audio
                    # layout, so the new stream must be probed fresh. Clearing
                    # only on the live-worker path (``restart_reason``) left the
                    # marker in place when the old worker had ALREADY exited
                    # on its own: the replacement worker read it at startup
                    # and ran video-only forever. Clearing after the join is
                    # race-safe on both paths -- a dead worker cannot
                    # re-touch the file, and a live one was just joined.
                    self._audio_disabled_marker(camera_key).unlink(missing_ok=True)

            stop_event = threading.Event()
            worker_state = {
                'stop_event': stop_event,
                'stream_url': stream_url,
                'buffer_seconds': int(buffer_seconds),
                'camera_id': camera_id or camera_key,
                # Captured at construction so `_stop_worker` can emit a
                # useful ``worker_stop_join_timeout_prebuffer`` diagnostic
                # later (Bug 5). The callback is set once at startup in
                # main.py and is not hot-reloaded, so capturing it here is
                # safe; if a future hot-reload path changes it on a live
                # service, the next ``_ensure_prebuffer_worker`` call will
                # record the new reference in the dict.
                'diagnostic_callback': self.diagnostic_callback,
            }
            thread = threading.Thread(
                target=self._run_prebuffer_worker,
                args=(camera_key, stream_url, worker_state),
                name=f'prebuffer-{camera_key}',
                daemon=True,
            )
            worker_state['thread'] = thread
            self._prebuffer_workers[camera_key] = worker_state
            # Record the debounce stamp INSIDE the locked critical section.
            # Writing it after lock release let a second caller acquire the
            # lock first, read a stale stamp, and double-restart within
            # milliseconds -- resetting the rolling buffer twice.
            if restart_reason == 'stream_url_changed':
                self._prebuffer_last_restart[camera_key] = time.monotonic()
            thread.start()
        if restart_reason:
            url_detail = self._url_diff_summary(old_url or '', stream_url) if old_url else ''
            logger.info(
                'Prebuffer worker for %s restarted (%s)%s; rolling buffer was reset.',
                camera_key,
                restart_reason,
                f': {url_detail}' if url_detail else '',
            )
            self._emit_diagnostic(
                camera_id or camera_key,
                'prebuffer_restart',
                f'Pre-event buffer worker restarted ({restart_reason}); the rolling buffer was reset. '
                'Frequent restarts leave events without pre-roll footage.',
                severity='warning',
                details={'reason': restart_reason, 'camera_key': camera_key, 'url_diff': url_detail} if url_detail else {'reason': restart_reason, 'camera_key': camera_key},
            )

    def _run_prebuffer_worker(self, camera_key: str, stream_url: str, worker_state: dict[str, Any]) -> None:
        stop_event = worker_state.get('stop_event')
        if not isinstance(stop_event, threading.Event):
            stop_event = threading.Event()
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            logger.warning('ffmpeg is required for rolling prebuffer but is not installed.')
            return
        camera_dir = self.prebuffer_dir / camera_key
        camera_dir.mkdir(parents=True, exist_ok=True)
        output_pattern = camera_dir / 'segment-%Y%m%dT%H%M%S.mp4'
        # Sidecar outputs for the other consumers of this single connection.
        frames_dir = self.frames_dir / camera_key
        frames_dir.mkdir(parents=True, exist_ok=True)
        latest_frame_path = frames_dir / 'latest.jpg'
        audio_camera_dir = self.audio_dir / camera_key
        audio_camera_dir.mkdir(parents=True, exist_ok=True)
        audio_pattern = audio_camera_dir / 'aud-%Y%m%dT%H%M%S.wav'
        # Sweep stderr logs orphaned by a previous hard kill (SIGKILL/OOM): the
        # normal exit path unlinks them in `finally`, but a non-graceful death
        # leaves them behind and the segment pruner never touches them.
        self._prune_stale_ingest_logs()

        # If a previous worker for this stream learned it has no audio track,
        # skip the audio output from the first iteration rather than rebuilding
        # and tearing it down just to immediately write the no-audio marker.
        # ``just_disabled_audio`` flags the next iteration as a recovery hop so
        # the worker can respawn video-only ffmpeg WITHOUT the normal 1-5s
        # backoff - otherwise a 4-fps camera would still get one audio-disabled
        # attempt every few seconds forever even after the stream has stabilized.
        audio_enabled = not self._audio_disabled_marker(camera_key).exists()
        just_disabled_audio = False

        # Reconnect backoff / log throttling for a flapping or dead RTSP link.
        stall_seconds = max(self.PREBUFFER_SEGMENT_SECONDS * 5, 20)
        consecutive_failures = 0
        last_failure_log_at = 0.0  # time.monotonic() of the last emitted WARNING
        # Set once GPU decoding has failed for this camera: it then decodes on
        # the CPU for the rest of the worker's life (see app.video_decode).
        gpu_decode_failed = False

        # Route every ffmpeg process through the loopback RTSP broker so a
        # camera cannot redirect capture to a different host/port. The
        # broker lives for the worker (it accepts each reconnect) and is
        # never bypassed: if it cannot start, the worker fails closed.
        try:
            broker = start_camera_broker(stream_url)
        except RtspBrokerError as exc:
            logger.warning('Prebuffer ingest for %s cannot start RTSP redirect broker (%s); refusing direct capture.', camera_key, exc)
            return
        input_url = broker.url if broker is not None else stream_url

        while not stop_event.is_set():
            from app.config_facades import effective_live_config as _elc
            from app.recording_settings import effective_camera_live_settings
            _live_config = _elc()
            camera_id = str(worker_state.get('camera_id') or camera_key)
            camera_config = next(
                (camera for camera in _state.cameras_config
                 if str(camera.get('id') or '') == camera_id),
                {},
            )
            _live_config = effective_camera_live_settings(camera_config, _live_config)
            _ingest_fps = int(_live_config.get('ingest_frame_fps', self.INGEST_FRAME_FPS))
            _snapshot_quality = int(_live_config.get('snapshot_quality', self.SNAPSHOT_QUALITY))
            # Pipe for the detection frames' stream times (see
            # app.frame_capture_clock); without it frames keep the mtime stamp.
            stats_read_fd: int | None = None
            stats_write_fd: int | None = None
            if stream_frame_stats_supported(ffmpeg):
                stats_read_fd, stats_write_fd = os.pipe()
            command = [
                ffmpeg,
                '-nostdin',
                '-hide_banner',
                '-loglevel',
                'error',
                # Do NOT use +discardcorrupt here. On a flaky camera link it drops
                # every corrupt VIDEO packet as it is captured, leaving near
                # audio-only segments, so the event render later finds no video
                # (frame=0) and falls back to a late live capture. Keep the
                # glitchy-but-present frames instead (same principle as the concat
                # render fix); -err_detect ignore_err keeps ffmpeg alive on the
                # bad stream without throwing the video away.
                '-err_detect',
                'ignore_err',
                *camera_stream_input_options(input_url),
                '-i',
                input_url,
                # Output 1: rolling fragmented-MP4 video segments for event clips.
                '-map',
                '0:v:0',
                '-c:v',
                'copy',
                '-an',
                '-f',
                'segment',
                '-segment_time',
                str(self.PREBUFFER_SEGMENT_SECONDS),
                '-segment_format',
                'mp4',
                '-segment_format_options',
                'movflags=+frag_keyframe+empty_moov+default_base_moof',
                '-strftime',
                '1',
                *(segment_list_args(camera_dir) if stats_write_fd is not None else []),
                str(output_pattern),
                # Output 2: latest decoded frame for object detection + snapshots.
                # Written to a temp name then atomically renamed so a reader never
                # sees a half-written JPEG. -update overwrites the same target.
                '-map',
                '0:v:0',
                # fps-limited frames; with a stats pipe they keep their own
                # timestamps and report them for the capture clock.
                *detection_frame_output_args(_ingest_fps, stats_write_fd),
                # JPEG quality on mjpeg's 2-31 scale (lower=better) so the live
                # snapshot matches the old OpenCV-encoded quality; ffmpeg's mjpeg
                # default is noticeably more compressed. Operator-overridable via
                # the Detection & Live "Snapshot Quality" setting.
                '-q:v',
                str(_snapshot_quality),
                '-update',
                '1',
                '-atomic_writing',
                '1',
                '-f',
                'image2',
                '-y',
                str(latest_frame_path),
            ]
            if audio_enabled:
                command += [
                    # Output 3: 1s mono 16 kHz PCM-WAV segments for sound detection.
                    # Only included when the worker has confirmed the stream
                    # carries audio; on a video-only camera ffmpeg refuses with
                    # "Output file does not contain any stream" and the entire
                    # ingest crashes (the optional ``?`` on ``-map 0:a:0?``
                    # makes only the *map* optional, never the output itself).
                    '-map',
                    '0:a:0?',
                    '-vn',
                    '-acodec',
                    'pcm_s16le',
                    '-ar',
                    '16000',
                    '-ac',
                    '1',
                    '-f',
                    'segment',
                    '-segment_time',
                    '1',
                    '-segment_format',
                    'wav',
                    '-reset_timestamps',
                    '1',
                    '-strftime',
                    '1',
                    str(audio_pattern),
                ]
            # Decoder for the detection frames (output 2). The stream-copied
            # outputs and audio are never decoded, so -hwaccel only moves the
            # frame decode - the app's largest CPU cost - onto NVDEC.
            desired_decode = resolve_video_decode(_live_config.get('video_decode'))
            decode = 'cpu' if gpu_decode_failed else desired_decode
            input_index = command.index('-i')
            command[input_index:input_index] = hwaccel_input_args(decode)
            self._ingest_decode[camera_key] = {
                'camera_id': camera_id,
                'decode': decode,
                'setting': normalize_video_decode(_live_config.get('video_decode')),
                'gpu_fallback': gpu_decode_failed,
            }
            # Output 4 (only while continuous recording is on): the continuous
            # chunks, from this same connection instead of a second RTSP session.
            continuous = self._shared_continuous.get(camera_key)
            continuous_signature = self._continuous_signature(continuous)
            chunk_list_file: Path | None = None
            chunks_seen = 0
            if continuous:
                chunks_dir = Path(continuous['chunks_dir'])
                chunks_dir.mkdir(parents=True, exist_ok=True)
                chunk_list_file = chunks_dir / '.segment_list.txt'
                chunk_list_file.unlink(missing_ok=True)
                command += [
                    '-map', '0:v:0',
                    '-map', '0:a:0?',
                    '-c:v', 'copy',
                    # The camera's codec, from its newest chunk or pre-roll
                    # segment (hvc1 for H.265 so Apple devices can play it).
                    *hevc_mp4_tag_args(newest_video_file(chunks_dir) or newest_video_file(camera_dir)),
                    '-c:a', 'aac',
                    '-b:a', '128k',
                    '-f', 'segment',
                    '-segment_time', str(int(continuous['chunk_seconds'])),
                    '-segment_format', 'mp4',
                    '-reset_timestamps', '1',
                    '-strftime', '1',
                    '-segment_list', str(chunk_list_file),
                    '-segment_list_type', 'flat',
                    str(chunks_dir / f'continuous_{camera_key}_%Y%m%dT%H%M%S.mp4'),
                ]
            planned_restart = False

            stderr_file = tempfile.NamedTemporaryFile(mode='w+', suffix='.log', delete=False, dir=str(self.prebuffer_dir))
            stderr_path = Path(stderr_file.name)
            # Publish this iteration's log so the stale-log sweep cannot unlink
            # it while this worker is alive (see _prune_stale_ingest_logs).
            worker_state['ingest_log'] = str(stderr_path)
            self._ingest_started_at[camera_key] = time.time()
            try:
                process = subprocess.Popen(
                    command, stdout=subprocess.DEVNULL, stderr=stderr_file,
                    pass_fds=(stats_write_fd,) if stats_write_fd is not None else (),
                )
            except OSError as exc:
                for fd in (stats_read_fd, stats_write_fd):
                    if fd is not None:
                        os.close(fd)
                # ffmpeg vanished between the which() guard and exec (binary
                # removed/upgraded mid-run). Mirror the dead-link path: close
                # the log, count the failure, throttle the warning, back off.
                stderr_file.close()
                with contextlib.suppress(OSError):
                    stderr_path.unlink(missing_ok=True)
                worker_state.pop('ingest_log', None)
                consecutive_failures += 1
                now = time.monotonic()
                if (
                    consecutive_failures == 1
                    or now - last_failure_log_at >= self.PREBUFFER_FAILURE_LOG_INTERVAL_SECONDS
                ):
                    logger.warning(
                        'Prebuffer ingest for %s could not start ffmpeg (%s); retrying.',
                        camera_key,
                        exc,
                    )
                    last_failure_log_at = now
                stop_event.wait(self.PREBUFFER_RECONNECT_BACKOFF_BASE_SECONDS)
                continue
            stderr_file.close()
            if stats_write_fd is not None and stats_read_fd is not None:
                # ffmpeg holds its own copy; closing ours lets the reader see
                # EOF when ffmpeg exits.
                os.close(stats_write_fd)
                self._frame_clock.attach(camera_key, stats_read_fd, camera_dir)
            else:
                self._frame_clock.detach(camera_key)
            ffmpeg_started_at = time.time()
            restart_reason = 'process_exit'
            try:
                last_segment_ts = time.time()
                prune_tick = 0
                while process.poll() is None and not stop_event.is_set():
                    keep_seconds = int(worker_state.get('buffer_seconds') or 15)
                    # Retention pruning does not need 1s precision -- the video
                    # window carries a 5s floor margin and audio retention adds
                    # a 120s finalization headroom -- so prune every 5th tick.
                    # Stall detection below still scans the video dir every
                    # second; this avoids doubling that scan plus an audio-dir
                    # scan per camera per second on the shared-ingest hot loop.
                    prune_tick += 1
                    if continuous and chunk_list_file is not None:
                        callback = (self._shared_continuous.get(camera_key) or continuous).get('on_chunk_complete')
                        chunks_seen = self._drain_chunk_list(camera_key, chunks_dir, chunk_list_file, chunks_seen, callback)
                    # Reconnect once when continuous recording is switched on/off
                    # for this camera, or the decoder setting changes.
                    if self._continuous_signature(self._shared_continuous.get(camera_key)) != continuous_signature:
                        restart_reason = 'continuous_recording_changed'
                        planned_restart = True
                        break
                    if prune_tick % 5 == 0:
                        self._prune_prebuffer_segments(camera_dir, keep_seconds)
                        self._prune_audio_segments(audio_camera_dir, keep_seconds)
                        if not gpu_decode_failed and resolve_video_decode(_elc().get('video_decode')) != decode:
                            restart_reason = 'video_decode_changed'
                            planned_restart = True
                            break
                    # Dead-stream detection: if the camera stops sending data
                    # ffmpeg can hang indefinitely. If no new segment has been
                    # written within several segment intervals, kill and restart.
                    try:
                        newest = max(
                            (p.stat().st_mtime for p in camera_dir.glob(self.PREBUFFER_SEGMENT_GLOB)),
                            default=last_segment_ts,
                        )
                        if newest > last_segment_ts:
                            last_segment_ts = newest
                    except OSError:
                        pass
                    if time.time() - last_segment_ts > stall_seconds:
                        restart_reason = 'segment_stall'
                        # SIGKILL rather than SIGTERM: the stream is already dead so
                        # graceful cleanup is pointless, and ffmpeg can segfault in its
                        # RTSP teardown path when the connection is in a broken state.
                        # Exception: an open continuous chunk (a plain MP4) needs the
                        # graceful exit to write its index, so terminate it instead
                        # and let the ``finally`` below escalate if it hangs.
                        if not continuous:
                            process.kill()
                        break
                    time.sleep(1)
            finally:
                return_code = process.poll()
                if return_code is None:
                    process.terminate()
                    try:
                        # A continuous chunk is a plain MP4 whose index is written
                        # on exit; give it the same 5s the dedicated recorder had.
                        process.wait(timeout=5 if continuous else 2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        with contextlib.suppress(subprocess.TimeoutExpired):
                            process.wait(timeout=5)
                    return_code = process.poll()
                # Surface the chunk ffmpeg finalised while exiting, as the
                # dedicated recorder does, so it is not orphaned on disk.
                if continuous and chunk_list_file is not None:
                    callback = (self._shared_continuous.get(camera_key) or continuous).get('on_chunk_complete')
                    chunks_seen = self._drain_chunk_list(camera_key, chunks_dir, chunk_list_file, chunks_seen, callback)
                try:
                    stderr_content = stderr_path.read_text(encoding='utf-8', errors='replace')
                    if stderr_content.strip():
                        logger.debug('Prebuffer ffmpeg %s: %s', camera_key, stderr_content.strip()[:1000])
                except OSError:
                    stderr_content = ''
                # GPU decoding that fails right away (driver, codec or ffmpeg
                # build without working CUDA) falls back to the CPU for this
                # camera instead of leaving it without detection frames.
                if (
                    decode == 'gpu'
                    and not planned_restart
                    and not stop_event.is_set()
                    and return_code not in (None, 0)
                    and time.time() - ffmpeg_started_at < self.PREBUFFER_HEALTHY_RUN_SECONDS
                    and is_gpu_decode_error(stderr_content)
                ):
                    gpu_decode_failed = True
                    just_disabled_audio = True  # reconnect now, without the backoff
                    logger.warning('GPU video decoding failed for %s; decoding on the CPU instead.', camera_key)
                    self._emit_diagnostic(
                        worker_state.get('camera_id') or camera_key,
                        'ingest_gpu_decode_fallback',
                        'GPU video decoding failed for this camera, so it now decodes on the CPU. '
                        'Check the NVIDIA driver and that ffmpeg supports CUDA (ffmpeg -hwaccels).',
                        severity='warning',
                        details={'stderr_tail': self.redact_stream_credentials((stderr_content or '')[-500:])},
                    )
                # ffmpeg aborts with "Output file does not contain any stream"
                # when an output target has no mapped streams - on a video-only
                # camera that means the audio-WAV output. Detect it from the
                # captured stderr, drop the audio output for the rest of this
                # worker's lifetime, and persist the decision in a marker file
                # so a restarted worker (same URL) skips the doomed probe.
                if (
                    audio_enabled
                    and not stop_event.is_set()
                    and return_code not in (None, 0)
                    and self.NO_AUDIO_FFMPEG_SUBSTRING in (stderr_content or '')
                ):
                    audio_enabled = False
                    just_disabled_audio = True
                    self._audio_disabled_marker(camera_key).touch()
                    self._emit_diagnostic(
                        worker_state.get('camera_id') or camera_key,
                        'ingest_audio_disabled',
                        'Camera ingest has switched to video-only mode because '
                        'the RTSP stream has no audio track. Sound detection '
                        'will be unavailable for this camera until the stream '
                        'URL changes.',
                        severity='info',
                        details={'reason': 'no_audio_stream'},
                    )
                # The ffmpeg process or another worker may still hold the log
                # file briefly on Windows. Missing or locked logs are not
                # fatal; they will be re-created or cleaned up later.
                with contextlib.suppress(OSError):
                    stderr_path.unlink(missing_ok=True)
                worker_state.pop('ingest_log', None)
                keep_seconds = int(worker_state.get('buffer_seconds') or 15)
                self._prune_prebuffer_segments(camera_dir, keep_seconds)
                self._prune_audio_segments(audio_camera_dir, keep_seconds)
                # Emit a diagnostic when ffmpeg exits unexpectedly (not via stop_event)
                # so operators can see frequent restarts that would leave the prebuffer
                # empty at event time.
                if not stop_event.is_set() and not planned_restart and return_code not in (None, 0):
                    uptime = time.time() - ffmpeg_started_at
                    camera_id = worker_state.get('camera_id') or camera_key
                    stderr_tail = self.redact_stream_credentials((stderr_content or '')[-500:])
                    self._emit_diagnostic(
                        camera_id,
                        'ingest_restart',
                        f'Camera ingest process exited (code {return_code}) after {uptime:.0f}s '
                        f'(reason: {restart_reason}) - reconnecting. If this happens frequently '
                        'the pre-event buffer may be empty when recordings are triggered.',
                        severity='warning',
                        details={
                            'return_code': return_code,
                            'restart_reason': restart_reason,
                            'uptime_seconds': round(uptime, 1),
                            'stderr_tail': stderr_tail,
                        },
                    )
            if not stop_event.is_set():
                # Skip the backoff on the recovery iteration so a worker that
                # just lost its audio output reconnects video-only immediately
                # rather than after 1-5s of doing nothing.
                if just_disabled_audio or planned_restart:
                    just_disabled_audio = False
                    if planned_restart:
                        logger.info('Camera ingest for %s reconnecting (%s).', camera_key, restart_reason)
                else:
                    run_seconds = time.time() - ffmpeg_started_at
                    if run_seconds >= self.PREBUFFER_HEALTHY_RUN_SECONDS:
                        # The worker stayed up long enough to be considered
                        # healthy; a stall/exit now is a transient glitch.
                        # Reset the failure streak and reconnect promptly.
                        if consecutive_failures:
                            logger.info(
                                'Prebuffer ingest for %s recovered after %d failed reconnect%s.',
                                camera_key,
                                consecutive_failures,
                                '' if consecutive_failures == 1 else 's',
                            )
                            consecutive_failures = 0
                        stop_event.wait(1)
                    else:
                        # Never stayed up: dead or flapping link. Back off
                        # exponentially and throttle the WARNING so a camera
                        # that is down for an hour does not emit ~140 identical
                        # lines.
                        consecutive_failures += 1
                        now = time.monotonic()
                        if (
                            consecutive_failures == 1
                            or now - last_failure_log_at >= self.PREBUFFER_FAILURE_LOG_INTERVAL_SECONDS
                        ):
                            if restart_reason == 'segment_stall':
                                logger.warning(
                                    'Prebuffer ingest for %s stalled (no segment in %.0fs); '
                                    'reconnecting (attempt %d).',
                                    camera_key,
                                    stall_seconds,
                                    consecutive_failures,
                                )
                            else:
                                logger.warning(
                                    'Prebuffer ingest for %s exited (%s); reconnecting (attempt %d).',
                                    camera_key,
                                    restart_reason,
                                    consecutive_failures,
                                )
                            last_failure_log_at = now
                        backoff = min(
                            self.PREBUFFER_RECONNECT_BACKOFF_MAX_SECONDS,
                            self.PREBUFFER_RECONNECT_BACKOFF_BASE_SECONDS * (2 ** (consecutive_failures - 1)),
                        )
                        # Wake promptly if the worker is asked to stop mid-backoff.
                        stop_event.wait(backoff)

        if broker is not None:
            broker.close()

    def _collect_prebuffer_segments_from_dir(self, camera_dir: Path, start_ts: float, end_ts: float) -> tuple[list[Path], float | None]:
        """Shared segment collector for any prebuffer directory.

        A segment's mtime marks when its content ENDS. Anchoring
        ``content_start_ts`` at the first selected segment's mtime therefore
        reported a start up to a full segment LATE (e.g. ~4s), which then
        dragged the rendered clip's ``-t`` window, the muxed audio delay and
        the baked detection track all late together. Select by content overlap
        and report the first selected segment's content START.
        """
        timed = self._segment_timeline(camera_dir, self.PREBUFFER_SEGMENT_GLOB, self.PREBUFFER_SEGMENT_SECONDS)
        timed = self._probe_window_segment_starts(camera_dir, timed, start_ts, end_ts)
        selected = [item for item in timed if item[2] > start_ts and item[1] < end_ts]
        if not selected:
            return [], None
        return [item[0] for item in selected], selected[0][1]

    def _prune_prebuffer_segments(self, camera_dir: Path, keep_seconds: int) -> None:
        # ``keep_seconds`` is exactly the longest clip window (pre + max_clip +
        # 5), but a clip is rendered only AFTER that window closes, so retain
        # extra headroom or the render loses its oldest segments to this pruner.
        cutoff = time.time() - max(keep_seconds, 5) - self.PREBUFFER_RENDER_HEADROOM_SECONDS
        removed = False
        for segment in list(camera_dir.glob(self.PREBUFFER_SEGMENT_GLOB)) + list(camera_dir.glob('segment-*.ts')):
            try:
                if segment.stat().st_mtime < cutoff:
                    segment.unlink(missing_ok=True)
                    removed = True
            except OSError:
                continue
        if removed:
            # A memoised timeline that still lists a pruned segment would hand a
            # deleted path to ffmpeg, so drop it now rather than wait out the TTL.
            self._invalidate_segment_timeline_cache()

    def _prune_stale_ingest_logs(self, max_age_seconds: float = 300.0) -> None:
        cutoff = time.time() - max_age_seconds
        # A log a LIVE worker is still writing must never be swept. A healthy
        # ffmpeg writes nothing to stderr, so the file's mtime stops at
        # creation: this sweep (a NEW worker's startup) would see an hours-old
        # file and delete a running ingest's log. On POSIX the ffmpeg keeps
        # writing to the unlinked inode, so that worker's own exit path reads
        # nothing back from ``stderr_path`` - and the no-audio switch-over, the
        # GPU-decode fallback and the restart diagnostic all decide from that
        # stderr. Read the worker map without ``_prebuffer_lock`` on purpose:
        # this runs on an ingest thread, and ``_ensure_prebuffer_worker`` holds
        # that lock while joining the previous worker, so waiting for it here
        # would stall that join for its whole timeout.
        live_logs = {
            str(worker.get('ingest_log'))
            for worker in list(self._prebuffer_workers.values())
            if worker.get('ingest_log')
            and isinstance(worker.get('thread'), threading.Thread)
            and worker['thread'].is_alive()
        }
        for log_path in self.prebuffer_dir.glob('*.log'):
            if str(log_path) in live_logs:
                continue
            try:
                if log_path.stat().st_mtime < cutoff:
                    log_path.unlink(missing_ok=True)
            except OSError:
                continue

    def _prune_audio_segments(self, audio_camera_dir: Path, keep_seconds: int | None = None) -> None:
        # Retain audio for the video prebuffer window (pre + max_clip) PLUS a
        # finalization margin so long event clips have real audio for their whole
        # length, not just the last AUDIO_SEGMENT_RETENTION_SECONDS. Audio shorter
        # than the video made the player's buffered bar stop early (buffered =
        # where all tracks exist). The margin keeps the head of a clip's audio
        # alive while the clip is still being rendered/finalized, so the mux is
        # not racing the pruner (see AUDIO_MUX_FINALIZATION_HEADROOM_SECONDS). The
        # 20s constant is now just a floor for tiny windows.
        window = int(keep_seconds or 0)
        retain = max(
            self.AUDIO_SEGMENT_RETENTION_SECONDS,
            window + self.AUDIO_MUX_FINALIZATION_HEADROOM_SECONDS,
            5,
        )
        cutoff = time.time() - retain
        for segment in audio_camera_dir.glob('aud-*.wav'):
            try:
                if segment.stat().st_mtime < cutoff:
                    segment.unlink(missing_ok=True)
            except OSError:
                continue

    # ── Shared-ingest accessors ──────────────────────────────────────
    def ingest_has_produced_frame(self, camera_id: str) -> bool:
        """True if the ingest has written at least one frame for this camera.
        Used to distinguish a warming-up ingest (file absent) from a stale or
        failed one (file present but old), so callers can avoid penalising cold
        starts the same way as genuine camera failures."""
        camera_key = self._camera_key(camera_id)
        path = self.frames_dir / camera_key / 'latest.jpg'
        try:
            return path.stat().st_mtime >= self._ingest_started_at.get(camera_key, 0.0)
        except OSError:
            return False

    def latest_frame_jpeg(self, camera_id: str, *, max_age_seconds: float = 30.0) -> tuple[bytes, float] | None:
        """Most recent decoded frame the ingest wrote for this camera, as
        (jpeg_bytes, captured_ts). ``captured_ts`` is the frame's place on the
        clip clock (see app.frame_capture_clock) so detection samples line up
        with recorded footage; until that is known it is the file mtime - when
        ffmpeg finished decoding and wrote the frame, which trails capture.
        Never decreases per camera. Returns
        None when no fresh frame is available (ingest warming up, camera
        offline, or ffmpeg unavailable)."""
        sample = self._read_latest_frame_jpeg(camera_id, max_age_seconds)
        return sample[:2] if sample is not None else None

    def latest_detection_frame_jpeg(self, camera_id: str) -> tuple[bytes, float, float | None] | None:
        """Read a detection frame with the start time of the process that wrote it."""
        return self._read_latest_frame_jpeg(camera_id, 30.0, require_current_ingest=True)

    def _read_latest_frame_jpeg(
        self, camera_id: str, max_age_seconds: float, *, require_current_ingest: bool = False,
    ) -> tuple[bytes, float, float | None] | None:
        camera_key = self._camera_key(camera_id)
        started_at = self._ingest_started_at.get(camera_key)
        path = self.frames_dir / camera_key / 'latest.jpg'
        # Open once and use fstat so the mtime and bytes come from the same
        # inode - eliminates the TOCTOU race between a separate stat() and
        # read_bytes() when ffmpeg atomically renames a new frame into place.
        # O_BINARY forces binary mode on Windows; without it os.open defaults to
        # text mode and reads stop at the first 0x1A (Ctrl-Z) byte, silently
        # truncating any JPEG stream that contains one early in its bytes.
        try:
            fd = os.open(str(path), os.O_RDONLY | getattr(os, 'O_BINARY', 0))
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            mtime = st.st_mtime
            if max_age_seconds and (time.time() - mtime) > max_age_seconds:
                return None
            # Read in a loop: os.read() may return fewer bytes than requested
            # on some platforms even for regular files (e.g. EINTR on slow I/O).
            remaining = st.st_size
            if remaining <= 0:
                data = b''
            else:
                parts: list[bytes] = []
                while remaining > 0:
                    chunk = os.read(fd, min(remaining, 65536))
                    if not chunk:
                        break
                    parts.append(chunk)
                    remaining -= len(chunk)
                data = b''.join(parts)
        except OSError:
            return None
        finally:
            os.close(fd)
        if not data:
            return None
        if require_current_ingest and (
            started_at != self._ingest_started_at.get(camera_key)
            or (started_at is not None and mtime < started_at)
        ):
            # FFmpeg leaves the previous process's latest.jpg in place while
            # reconnecting. Only the new process's frames seed its motion model.
            return None
        return data, self._frame_clock.stamp(camera_key, mtime), started_at

    def audio_segments_after(self, camera_id: str, after_ts: float) -> list[tuple[Path, float]]:
        """Audio WAV segments written strictly after ``after_ts``, oldest first,
        as (path, mtime). Lets the sound detector consume each 1s chunk once
        without reopening its own RTSP connection.

        Raises ``RuntimeError`` (``no audio track in stream``) when the
        per-camera ingest has already learned this RTSP stream has no audio
        track - the sound detector treats the prefix as a clean 'unavailable'
        signal rather than spinning on an empty queue.
        """
        audio_camera_dir = self.audio_dir / self._camera_key(camera_id)
        if not audio_camera_dir.exists():
            return []
        if self._audio_disabled_marker(self._camera_key(camera_id)).exists():
            raise RuntimeError(
                f'{self.NO_AUDIO_EXC_PREFIX}: {camera_id} (RTSP stream has no '
                f'audio; per-camera ingest is running video-only)'
            )
        out: list[tuple[Path, float]] = []
        for segment in audio_camera_dir.glob('aud-*.wav'):
            try:
                mtime = segment.stat().st_mtime
            except OSError:
                continue
            if mtime > after_ts:
                out.append((segment, mtime))
        out.sort(key=lambda item: item[1])
        return out

    def _segment_timeline(self, camera_dir: Path, glob_pattern: str, nominal_seconds: float) -> list[tuple[Path, float, float]]:
        """Return ``(path, content_start_ts, content_end_ts)`` for every segment
        in ``camera_dir``, oldest first.

        A segment's mtime marks when ffmpeg finished writing it - its content
        END. Its content START is estimated: the previous segment's content end
        while the stream is continuous, or the nominal length after a gap
        (worker restart). The estimate is cheap (one stat per file) but breaks
        down when a segment's real length sits near ``nominal_seconds * 1.5``:
        segments close on the first keyframe AFTER the nominal length, so a
        camera with a 6s keyframe interval writes 6s segments from a 4s
        ``segment_time``, and mtime jitter flips the gap test segment by
        segment. The video collector therefore replaces the estimate with a
        probed duration for the segments it is about to render (see
        :meth:`_probe_window_segment_starts`).

        Each file is stat()'d exactly once inside a try/except: the rolling
        pruner deletes segments concurrently, so a check-then-stat would race and
        raise FileNotFoundError out of the sort. Missing files are skipped.

        The result is memoised for ``SEGMENT_TIMELINE_CACHE_SECONDS`` so the
        scans one render performs collapse into one. A single directory
        ``stat`` invalidates the entry when ffmpeg creates/finalises a segment
        or the pruner deletes one; explicit lifecycle invalidation remains as
        an immediate safeguard (see :meth:`_invalidate_segment_timeline_cache`).
        """
        try:
            directory_mtime_ns = camera_dir.stat().st_mtime_ns
        except OSError:
            return []
        cache_key = f'{camera_dir}|{glob_pattern}|{nominal_seconds}'
        built_at = time.monotonic()
        with self._segment_timeline_lock:
            cached = self._segment_timeline_cache.get(cache_key)
            if (
                cached is not None
                and cached[1] == directory_mtime_ns
                and built_at - cached[0] < self.SEGMENT_TIMELINE_CACHE_SECONDS
            ):
                return cached[2]
        stamped: list[tuple[Path, float]] = []
        for segment in camera_dir.glob(glob_pattern):
            try:
                stamped.append((segment, segment.stat().st_mtime))
            except OSError:
                continue
        stamped.sort(key=lambda item: item[1])
        timed: list[tuple[Path, float, float]] = []
        prev_end: float | None = None
        for segment, end in stamped:
            # A small timing variance is normal at keyframe boundaries, but a
            # gap materially larger than the segment's nominal duration means
            # the worker missed one or more files. Keep that gap in the timeline
            # instead of making later audio catch up to video.
            gap = end - prev_end if prev_end is not None else None
            start = prev_end if gap is not None and 0 < gap <= nominal_seconds * 1.5 else end - nominal_seconds
            timed.append((segment, start, end))
            prev_end = end
        with self._segment_timeline_lock:
            # Bounded: one entry per (camera, kind), and cameras come and go, so
            # drop everything rather than grow without limit.
            if len(self._segment_timeline_cache) >= self.SEGMENT_TIMELINE_CACHE_MAX_ENTRIES:
                self._segment_timeline_cache.clear()
            self._segment_timeline_cache[cache_key] = (built_at, directory_mtime_ns, timed)
        return timed

    def _invalidate_segment_timeline_cache(self) -> None:
        """Drop memoised segment timelines after a deletion or worker restart."""
        with self._segment_timeline_lock:
            self._segment_timeline_cache.clear()

    def _probe_window_segment_starts(
        self,
        camera_dir: Path,
        timed: list[tuple[Path, float, float]],
        start_ts: float,
        end_ts: float,
    ) -> list[tuple[Path, float, float]]:
        """Replace the estimated START of every segment that could overlap
        ``[start_ts, end_ts]`` with ``end - probed duration``.

        Only those candidates are probed - a segment that ends before the
        window cannot overlap it whatever its length, and one ending more than
        ``PREBUFFER_SEGMENT_MAX_PROBED_SECONDS`` after the window cannot start
        inside it - so a long buffer costs nothing outside the clip being
        rendered. Each candidate is re-stat'ed here (the timeline may be up to
        ``SEGMENT_TIMELINE_CACHE_SECONDS`` old) and its probe is looked up by
        file identity, so a segment that grew or closed since the timeline was
        built is re-probed rather than read from a stale entry. Segments whose
        probe fails (e.g. the one still being written) keep the estimate.
        """
        self._prune_segment_duration_cache(camera_dir, {segment for segment, _, _ in timed})
        refined: list[tuple[Path, float, float]] = []
        newest = timed[-1][0] if timed else None
        # Without ffprobe every probe "fails", which says nothing about the
        # file, so a segment is only judged footage-less when ffprobe ran.
        can_probe = shutil.which('ffprobe') is not None
        for segment, start, end in timed:
            if end > start_ts and end - self.PREBUFFER_SEGMENT_MAX_PROBED_SECONDS < end_ts:
                try:
                    stat_result = segment.stat()
                except OSError:
                    continue
                end = stat_result.st_mtime
                still_writing = segment == newest
                probed = self._segment_duration_seconds(
                    segment, stat_result,
                    estimated_seconds=end - start, still_writing=still_writing,
                )
                if probed is None and can_probe and not still_writing and self._is_empty_segment(stat_result):
                    # Left behind by an interrupted ingest: no footage, so
                    # keep it out of the clip rather than count it as seconds.
                    continue
                if probed is not None:
                    start = end - probed
            refined.append((segment, start, end))
        return refined

    def _segment_duration_seconds(
        self,
        segment: Path,
        stat_result: os.stat_result,
        *,
        estimated_seconds: float | None = None,
        still_writing: bool = False,
    ) -> float | None:
        """Real duration of one prebuffer segment, or None if it can't be read.

        A None makes the caller fall back to the mtime estimate, which is wrong
        for any camera whose keyframe interval is not the nominal segment length
        (see ``_segment_timeline``). So a fallback is logged at WARNING, once per
        file identity (later lookups hit the cache), with the estimate it falls
        back to: a probed length outside the believable range, or a closed
        segment ffprobe cannot read. The newest segment (``still_writing``) is
        normally unreadable until its single fragment lands, so its failure is
        only DEBUG.

        Cached by inode/size/nanosecond mtime, so a finished segment is probed
        once for its whole life in the buffer while the segment still being
        written (whose size/mtime keep changing) is re-probed. That in-progress
        segment usually holds only its empty moov - fragments land one per
        keyframe - so its probe fails and the caller falls back to the estimate.
        """
        if stat_result.st_size <= 0:
            return None
        signature = (stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns)
        key = str(segment)
        with self._segment_duration_lock:
            cached = self._segment_duration_cache.get(key)
            if cached is not None and cached[0] == signature:
                return cached[1]
        ffprobe = shutil.which('ffprobe')
        if not ffprobe:
            return None
        try:
            result = subprocess.run(
                [ffprobe, '-v', 'error', *_recording_input_options(segment),
                 '-show_entries', 'format=duration',
                 '-of', 'default=noprint_wrappers=1:nokey=1', key],
                capture_output=True, text=True, timeout=5, check=False,
            )
            duration = float((result.stdout or '').strip()) if result.returncode == 0 else None
        except (OSError, subprocess.SubprocessError, ValueError):
            duration = None
        estimate = f'{estimated_seconds:.2f}s' if estimated_seconds is not None else 'the mtime estimate'
        if duration is not None and not 0 < duration <= self.PREBUFFER_SEGMENT_MAX_PROBED_SECONDS:
            logger.warning(
                'Prebuffer segment %s: ffprobe reported %.2fs, outside the believable 0-%.0fs range; '
                'falling back to the estimated %s, so clips including it may be mistimed.',
                segment.name, duration, self.PREBUFFER_SEGMENT_MAX_PROBED_SECONDS, estimate,
            )
            duration = None
        elif duration is None and not still_writing and self._is_empty_segment(stat_result):
            # Expected after a camera reconnect, not a fault: say so quietly.
            logger.debug(
                'Prebuffer segment %s has no footage (left by an interrupted ingest); skipping it.',
                segment.name,
            )
        elif duration is None:
            logger.log(
                logging.DEBUG if still_writing else logging.WARNING,
                'Prebuffer segment %s could not be probed; falling back to the estimated %s%s.',
                segment.name, estimate,
                ' (still being written)' if still_writing else ', so clips including it may be mistimed',
            )
        with self._segment_duration_lock:
            # Bounded like the timeline cache: removed cameras' entries are
            # never pruned by ``_prune_segment_duration_cache`` (which only
            # runs for a directory being probed), so drop the whole cache
            # rather than grow without limit across camera churn.
            if len(self._segment_duration_cache) >= self.SEGMENT_DURATION_CACHE_MAX_ENTRIES:
                self._segment_duration_cache.clear()
            self._segment_duration_cache[key] = (signature, duration)
        return duration

    def _is_empty_segment(self, stat_result: os.stat_result) -> bool:
        """True for a segment too small to hold any video fragment."""
        return stat_result.st_size < self.PREBUFFER_EMPTY_SEGMENT_MAX_BYTES

    def _prune_segment_duration_cache(self, camera_dir: Path, present: set[Path]) -> None:
        """Forget probed durations for this directory's segments that are gone."""
        prefix = f'{camera_dir}{os.sep}'
        keep = {str(segment) for segment in present}
        with self._segment_duration_lock:
            for key in [k for k in self._segment_duration_cache if k.startswith(prefix) and k not in keep]:
                del self._segment_duration_cache[key]

    def _collect_prebuffer_segments(self, camera_key: str, start_ts: float, end_ts: float) -> tuple[list[Path], float | None]:
        """Return the segments whose footage overlaps [start_ts, end_ts] plus
        the wall-clock timestamp where the first segment's content begins.

        Selecting by content overlap keeps footage from before the requested
        window out of the clip, and the returned start lets the caller align
        stored timing and the detection track with what the rendered video
        actually shows. Delegates to the shared collector so the mtime-anchor
        drift fix lives in exactly one place."""
        return self._collect_prebuffer_segments_from_dir(self.prebuffer_dir / camera_key, start_ts, end_ts)

    @staticmethod
    def _audio_segment_starts(
        segments: list[tuple[Path, float, float]],
    ) -> list[tuple[Path, float, float]]:
        """Anchor WAV starts at end minus the PCM header's actual duration.

        Mtime spacing is not sample duration: final segments can be short and
        write jitter must not stretch or shift audio. Read only headers, not
        the PCM payload. Unfinished/corrupt headers keep their estimate for the
        readability filter to reject; a concurrently pruned file is skipped.
        Run again on staged copies so timing describes the bytes we assemble.
        """
        timed: list[tuple[Path, float, float]] = []
        for segment, start, end in segments:
            try:
                with wave.open(str(segment), 'rb') as reader:
                    frames = reader.getnframes()
                    rate = reader.getframerate()
                    frame_bytes = reader.getsampwidth() * reader.getnchannels()
                    size = segment.stat().st_size
                # An open ffmpeg WAV can claim a placeholder data length much
                # larger than its file; it has no trustworthy duration yet.
                if rate > 0 and frames > 0 and frames * frame_bytes <= size:
                    start = end - frames / rate
            except FileNotFoundError:
                continue
            except (wave.Error, EOFError, OSError, ValueError):
                pass  # Preserve the existing unreadable-segment handling.
            timed.append((segment, start, end))
        return timed

    def _readable_audio_segments(
        self, segments: list[tuple[Path, float, float]]
    ) -> list[tuple[Path, float, float]]:
        """Keep only WAV sidecar segments ffmpeg can actually open.

        The audio segmenter writes ``aud-<ts>.wav`` files continuously, so the
        newest one in an event window is frequently still open (header/data
        sizes not yet finalized) or otherwise corrupt. Feeding such a file to
        the mux makes ffmpeg fail the entire input set with "Invalid data found
        when processing input", so a single in-progress segment silences the
        whole clip. Probing each candidate the same way the mux would open it
        drops just the bad segment and preserves the rest of the audio.
        """
        ffprobe = shutil.which('ffprobe')
        readable: list[tuple[Path, float, float]] = []
        for item in segments:
            segment = item[0]
            try:
                # A header-only (44-byte) or empty file is a segment that has
                # just been created but not yet written -- skip without probing.
                if not segment.exists() or segment.stat().st_size <= 44:
                    continue
            except OSError:
                continue
            if ffprobe:
                command = [
                    ffprobe, '-v', 'error',
                    '-protocol_whitelist', 'file', '-f', 'wav',
                    '-select_streams', 'a:0',
                    '-show_entries', 'stream=codec_name',
                    '-of', 'csv=p=0',
                    str(segment),
                ]
                try:
                    result = subprocess.run(command, capture_output=True, text=True, timeout=10, check=False)
                except (OSError, subprocess.SubprocessError):
                    continue
                if result.returncode != 0 or not result.stdout.strip():
                    continue
            readable.append(item)
        return readable

    @staticmethod
    def _stage_audio_segments(
        segments: list[tuple[Path, float, float]],
        staging_dir: Path,
    ) -> list[tuple[Path, float, float]]:
        """Copy selected sidecars to stable paths before starting the mux.

        The ingest worker prunes ``.audio`` while an event clip is being
        finalized. Passing the live paths directly to ffmpeg leaves a
        check-then-use race: a WAV can pass the readability probe and still be
        deleted before ffmpeg opens it. A staged copy keeps the mux input alive
        for the duration of the subprocess. Files that disappear during the
        copy are skipped; any surviving segments still contribute audio.
        """
        staged: list[tuple[Path, float, float]] = []
        staging_dir.mkdir(parents=True, exist_ok=True)
        skipped = 0
        for index, (segment, segment_start, segment_end) in enumerate(segments):
            staged_path = staging_dir / f'audio-{index:04d}.wav'
            try:
                # Opening/copying the file also closes the gap between the
                # readability probe and ffmpeg input construction. On POSIX an
                # already-open file remains readable if the pruner unlinks its
                # directory entry; on Windows the pruner cannot unlink it until
                # this short copy is complete.
                shutil.copyfile(segment, staged_path)
            except OSError as exc:
                if getattr(exc, 'errno', None) == errno.ENOSPC:
                    # A full staging filesystem (e.g. a tiny tmpfs TMPDIR) must
                    # not be misread as "the sidecar disappeared" - surface it
                    # as a disk-full condition. Re-raise so the mux caller can
                    # keep the silent clip and emit the diagnostic.
                    raise
                # A whole window can go stale when the audio segmenter stalls
                # or the ingest restarts: the rolling pruner deletes the
                # aged-out WAVs while the clip is being finalized, so each
                # missing 1-second sidecar would otherwise flood INFO with one
                # line per second. Keep the per-file detail at DEBUG and
                # summarize the loss in a single INFO line instead.
                logger.debug(
                    'Audio sidecar disappeared before mux; skipping %s',
                    segment,
                )
                skipped += 1
                staged_path.unlink(missing_ok=True)
                continue
            except shutil.Error:
                logger.debug(
                    'Audio sidecar disappeared before mux; skipping %s',
                    segment,
                )
                skipped += 1
                staged_path.unlink(missing_ok=True)
                continue
            staged.append((staged_path, segment_start, segment_end))
        if skipped:
            logger.info(
                'Audio sidecars disappeared before mux; skipping %d of %d for this clip '
                '(audio may be silent or partial)',
                skipped,
                len(segments),
            )
        return staged

    def _assemble_gapped_audio_wav(
        self,
        segments: list[tuple[Path, float, float]],
        start_ts: float,
        duration_seconds: float,
        output_path: Path,
    ) -> Path | None:
        """Assemble the sidecar WAVs into one gap-preserving PCM track.

        The sidecars are fixed-format 1-second mono PCM segments (16 kHz
        ``pcm_s16le`` as written by the ingest worker). Rather than hand ffmpeg
        one ``-i`` input per second and a filtergraph of dozens of ``adelay``
        nodes feeding a giant ``amix`` -- which ffmpeg 7.x's threaded scheduler
        has choked on with a spurious end-of-stream ENOSPC on a disk with tens
        of GiB free -- lay the samples directly onto a single zero-filled buffer
        at their wall-clock offsets. Silence (all-zero PCM) fills the gaps, so an
        ingest restart or a pruned sidecar leaves a hole in the timeline exactly
        as the old separate-delayed-inputs graph did (never a concat-style
        catch-up), and the mux then only ever sees two inputs: the video and this
        one track.

        Returns the written path, or ``None`` when no readable segment
        contributed a sample (the caller keeps the silent clip).

        Raises ``OSError`` (``ENOSPC``) if writing the assembled track fails for
        lack of space, so the caller surfaces the same disk-full diagnostic it
        uses for the staging copies.
        """
        if duration_seconds <= 0:
            return None
        # Derive the output format from the first segment that actually opens,
        # so the assembled track matches whatever the ingest wrote. Segments in
        # a different format (a reconfigured pipeline, a truncated header) are
        # skipped rather than resampled -- pure-Python resampling is not worth
        # the risk, and a skipped second is just a gap, which is already the
        # graceful-degradation contract here.
        params: wave._wave_params | None = None  # type: ignore[name-defined]
        frame_bytes = 0
        rate = 0
        total_frames = 0
        buffer: bytearray | None = None
        placed_any = False
        for segment, segment_start, _segment_end in segments:
            try:
                with wave.open(str(segment), 'rb') as reader:
                    seg_params = reader.getparams()
                    frames = reader.readframes(reader.getnframes())
            except (wave.Error, EOFError, OSError, ValueError):
                # An unreadable/mid-write sidecar contributes a gap, never an
                # abort -- matches the old graph, where a single bad input was
                # pruned by _readable_audio_segments before it could silence the
                # whole clip.
                logger.debug('Skipping unreadable audio sidecar during assembly: %s', segment)
                continue
            if params is None:
                params = seg_params
                rate = seg_params.framerate
                frame_bytes = seg_params.sampwidth * seg_params.nchannels
                if rate <= 0 or frame_bytes <= 0:
                    params = None
                    continue
                total_frames = int(round(duration_seconds * rate))
                if total_frames <= 0:
                    return None
                buffer = bytearray(total_frames * frame_bytes)
            elif (
                seg_params.framerate != params.framerate
                or seg_params.sampwidth != params.sampwidth
                or seg_params.nchannels != params.nchannels
            ):
                logger.debug(
                    'Skipping audio sidecar with mismatched format during assembly: %s', segment
                )
                continue
            assert buffer is not None
            # Frame position of this segment relative to the clip start. A
            # segment that began before the clip (the pre-roll overlap) gets its
            # leading samples trimmed so its content lands at output frame 0.
            start_frame = int(round((segment_start - start_ts) * rate))
            if start_frame < 0:
                trim_bytes = min(len(frames), -start_frame * frame_bytes)
                frames = frames[trim_bytes:]
                start_frame = 0
            start_byte = start_frame * frame_bytes
            if start_byte >= len(buffer) or not frames:
                continue
            end_byte = min(len(buffer), start_byte + len(frames))
            buffer[start_byte:end_byte] = frames[: end_byte - start_byte]
            placed_any = True
        if params is None or buffer is None or not placed_any:
            return None
        with wave.open(str(output_path), 'wb') as writer:
            writer.setnchannels(params.nchannels)
            writer.setsampwidth(params.sampwidth)
            writer.setframerate(params.framerate)
            writer.writeframes(bytes(buffer))
        return output_path

    @staticmethod
    def _volume_snapshot(path: Path) -> dict[str, int]:
        """Best-effort capacity snapshot of the filesystem holding ``path``.

        Reports the bytes actually writable by non-root users (``f_bavail``),
        the raw free bytes including blocks reserved for root (``f_bfree``),
        the volume size, and inode counts. Having ``f_bavail`` and ``f_bfree``
        side by side lets an ENOSPC-on-a-roomy-disk be traced to root-reserved
        blocks rather than guessed at. Fields the platform cannot report are
        simply absent from the returned dict; a failed probe returns ``{}``.
        """
        statvfs = getattr(os, 'statvfs', None)
        if statvfs is not None:
            try:
                st = statvfs(str(path))
            except OSError:
                return {}
        else:
            # No statvfs (e.g. Windows); fall back to shutil's portable view.
            try:
                usage = shutil.disk_usage(path)
            except (OSError, AttributeError):
                return {}
            return {'free_bytes': usage.free, 'total_bytes': usage.total}
        frsize = getattr(st, 'f_frsize', 0) or getattr(st, 'f_bsize', 0)
        snapshot: dict[str, int] = {}
        if frsize:
            snapshot['free_bytes'] = getattr(st, 'f_bavail', 0) * frsize
            snapshot['bfree_bytes'] = getattr(st, 'f_bfree', 0) * frsize
            snapshot['total_bytes'] = getattr(st, 'f_blocks', 0) * frsize
        # f_files == 0 means the filesystem does not track inodes (e.g. some
        # network/virtual mounts); treat that as "unknown" rather than "full".
        if getattr(st, 'f_files', 0):
            snapshot['free_inodes'] = st.f_favail
            snapshot['total_inodes'] = st.f_files
        return snapshot

    @staticmethod
    def _free_inodes(path: Path) -> tuple[int | None, int | None]:
        """Return ``(free_inodes, total_inodes)`` for ``path``'s filesystem.

        Used to tell a genuine byte shortage apart from inode exhaustion, which
        raises ENOSPC while ``df -h`` still shows free space (see
        ``AUDIO_MUX_MIN_FREE_INODES``). Returns ``(None, None)`` when the count
        is unavailable and callers fall back to the generic wording."""
        snapshot = RecordingService._volume_snapshot(path)
        return snapshot.get('free_inodes'), snapshot.get('total_inodes')

    def _probe_writable_space(self, directory: Path, probe_bytes: int = 4 * 1024 * 1024) -> dict[str, Any]:
        """Attempt a real write in ``directory`` to settle ENOSPC cause questions.

        statvfs numbers cannot see quotas, project caps, or a mount that filled
        moments ago; an actual write can. Writes ``probe_bytes``, fsyncs, then
        deletes the file. Returns ``{'ok': True, 'bytes_written': n}`` on
        success or ``{'ok': False, 'bytes_written': n, 'errno': e}`` on failure;
        never raises.
        """
        probe_path = directory / f'.write-probe-{os.getpid()}.tmp'
        written = 0
        try:
            chunk = b'\0' * (1024 * 1024)
            with open(probe_path, 'wb') as handle:
                while written < probe_bytes:
                    try:
                        written += handle.write(chunk)
                    except TypeError:  # partial write without count is fine for BufferedIO
                        break
                handle.flush()
                os.fsync(handle.fileno())
            return {'ok': True, 'bytes_written': written}
        except OSError as exc:
            return {'ok': False, 'bytes_written': written, 'errno': exc.errno}
        finally:
            with contextlib.suppress(OSError):
                probe_path.unlink(missing_ok=True)

    def _first_error_line(self, stderr: str) -> str:
        """Return the first ffmpeg stderr line that names an actual error.

        ffmpeg 7.x's threaded scheduler tears an aborted run down by printing a
        cascade of ``Task finished with error code`` / ``Terminating thread``
        lines whose only clue to the origin is the error *number*. The line that
        actually says what failed (e.g. a muxer or protocol reporting ``No space
        left on device``) is emitted once, earlier, and is easily lost in a
        fixed-size tail. Surface it verbatim (redacted) so an operator can tell a
        genuine filesystem ENOSPC from a spurious internal one.
        """
        origin = ''
        for raw_line in stderr.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            lowered = line.lower()
            # Skip the scheduler's propagation chatter -- it repeats the error
            # code without naming the failing operation.
            if 'task finished with error code' in lowered or 'terminating thread' in lowered:
                continue
            if 'no space left on device' in lowered or 'error' in lowered:
                origin = line
                break
        return self.redact_stream_credentials(origin[:500])

    def _warn_audio_mux_disk_full(
        self,
        camera_key: str,
        camera_id: str | None,
        *,
        stage: str,
        free_bytes: int | None = None,
        needed_bytes: int | None = None,
        stderr_tail: str = '',
        stderr_origin: str = '',
        probe_path: Path | None = None,
    ) -> None:
        """Surface a recordings-disk-full condition that forced a silent clip.

        Logs a clear warning for this clip and emits a rate-limited camera
        diagnostic so operators see the real problem instead of ffmpeg's raw
        ``No space left on device`` stderr. When the shortage came from an
        actual ENOSPC syscall (the staging copy or ffmpeg) rather than the
        byte pre-flight, ``probe_path`` is inspected: if the filesystem is out
        of inodes the message says so explicitly, because ``df -h`` will show
        free space and a plain "disk is full" line would send operators to
        check the wrong thing. While the condition persists every finalized
        event re-hits this path, so the diagnostic is emitted at most once per
        camera per ``AUDIO_MUX_DISK_FULL_DIAGNOSTIC_MIN_SECONDS``.
        """
        free_inodes = total_inodes = None
        bfree_bytes: int | None = None
        probe_result: dict[str, Any] | None = None
        # A byte shortage is only asserted when the CALLER measured one
        # (pre-flight); post-hoc snapshot bytes below must not reclassify a
        # syscall-driven ENOSPC away from the inode-exhaustion diagnosis.
        caller_measured_bytes = free_bytes is not None
        if probe_path is not None:
            snapshot = self._volume_snapshot(probe_path)
            free_inodes = snapshot.get('free_inodes')
            total_inodes = snapshot.get('total_inodes')
            if free_bytes is None:
                # Post-hoc measurement after a syscall-driven ENOSPC: capture
                # both the non-root-writable figure and the raw free figure so
                # a root-reserved-blocks gap is visible in the report.
                free_bytes = snapshot.get('free_bytes')
                bfree_bytes = snapshot.get('bfree_bytes')
        # A byte shortage is only asserted when the caller measured one
        # (pre-flight). For syscall-driven ENOSPC (free_bytes is None) the true
        # cause is often an exhausted inode table on an otherwise-roomy disk.
        inode_exhausted = (
            not caller_measured_bytes
            and free_inodes is not None
            and free_inodes <= self.AUDIO_MUX_MIN_FREE_INODES
        )
        if inode_exhausted:
            logger.warning(
                'Audio mux for %s was not completed because the recordings filesystem is out of inodes '
                '(%d free of %d); the disk still reports free space but cannot create new files because '
                'too many small files (per-second audio sidecars and clips) exhausted its inode table. '
                'Keeping the silent video clip. Delete old recordings to free inodes and restore event audio.',
                camera_key,
                free_inodes,
                total_inodes,
            )
        else:
            if free_bytes is None and probe_path is not None:
                # Syscall-driven ENOSPC with no pre-flight measurement was
                # already measured above via _volume_snapshot.
                pass
            if free_bytes is not None and needed_bytes is not None:
                space = (
                    f'free {free_bytes / (1024 ** 3):.2f} GiB, needs ~{needed_bytes / (1024 ** 3):.2f} GiB'
                )
            elif free_bytes is not None:
                space = (
                    f'only {free_bytes / (1024 ** 3):.2f} GiB free on the recordings '
                    f'filesystem at write time'
                )
            else:
                space = 'the recordings filesystem reported No space left on device'
            if free_inodes is not None:
                space += f'; {free_inodes} of {total_inodes} inodes free'
            # A large gap between raw-free and non-root-writable bytes means a
            # big slice of the volume is reserved for root; name it explicitly.
            if (
                bfree_bytes is not None and free_bytes is not None
                and bfree_bytes - free_bytes > self.AUDIO_MUX_AMPLE_FREE_BYTES
            ):
                space += (
                    f' ({(bfree_bytes - free_bytes) / (1024 ** 3):.2f} additional GiB '
                    'is reserved for root)'
                )
            # ENOSPC despite ample non-root-writable space is not solved by
            # deleting recordings: steer operators at quotas and mounts first.
            ample_but_failed = (
                needed_bytes is None and free_bytes is not None
                and free_bytes >= self.AUDIO_MUX_AMPLE_FREE_BYTES
            )
            if ample_but_failed and probe_path is not None:
                # Settle the quota-vs-transient-vs-hard-failure question with
                # evidence: attempt a real multi-megabyte write right here, in
                # the directory that just failed. A small write succeeding
                # where a large one failed points squarely at a size cap
                # (quota); everything failing points at a hard block; this
                # succeeding entirely supports a transient fill-and-free that
                # has already passed.
                probe_result = self._probe_writable_space(probe_path)
            if probe_result is not None:
                if probe_result.get('ok'):
                    space += (
                        f"; a live {probe_result.get('bytes_written', 0) / (1024 * 1024):.0f} MiB test write "
                        'to this exact directory SUCCEEDED moments later, which fits a transient '
                        'fill-and-free rather than a standing limit'
                    )
                else:
                    space += (
                        f"; a live test write to this exact directory FAILED too "
                        f"(errno {probe_result.get('errno')}), confirming a standing limit such as "
                        'a quota or per-directory cap'
                    )
            if ample_but_failed:
                space += (
                    ' - yet that much space is writable now, so the likely cause is a disk '
                    'quota on this volume, a separate full mount on the write path, or the '
                    'disk filling and being freed again moments later; check quotas '
                    '(repquota -s) and df -h before deleting recordings'
                )
            logger.warning(
                'Audio mux for %s was not completed because the recordings disk is full (%s); '
                'keeping the silent video clip.%s',
                camera_key,
                space,
                '' if not ample_but_failed else ' Freeing recordings may not help - see cause notes above.',
            )
        now = time.time()
        with self._disk_full_lock:
            last = self._disk_full_warned_at.get(camera_key)
            # First emission is always allowed; later ones are suppressed while
            # the disk stays full (keyed by ``last`` being set, not by an
            # absolute epoch comparison, so the check holds regardless of the
            # clock's origin).
            if last is not None and now - last < self.AUDIO_MUX_DISK_FULL_DIAGNOSTIC_MIN_SECONDS:
                return
            self._disk_full_warned_at[camera_key] = now
        details: dict[str, Any] = {
            'stage': stage,
            'free_bytes': free_bytes,
            'needed_bytes': needed_bytes,
        }
        if free_inodes is not None:
            details['free_inodes'] = free_inodes
            details['total_inodes'] = total_inodes
        if bfree_bytes is not None:
            details['bfree_bytes'] = bfree_bytes
        if probe_path is not None:
            details['probe_path'] = str(probe_path)
        if stderr_tail:
            details['stderr_tail'] = stderr_tail
        if stderr_origin:
            details['stderr_origin'] = stderr_origin
        if probe_result is not None:
            details['write_probe'] = probe_result
        if inode_exhausted:
            message = (
                f'Could not add audio to the event clip for {camera_id or camera_key} because the '
                f'recordings filesystem is out of inodes ({free_inodes} free); the disk still has free '
                'space but cannot create new files. Delete old recordings to free inodes and restore '
                'event audio.'
            )
        else:
            message = (
                f'Could not add audio to the event clip for {camera_id or camera_key} because the '
                'recordings disk is full; the clip was saved without sound. Free space on the recordings '
                'drive to restore event audio.'
            )
        self._emit_diagnostic(
            camera_id or camera_key,
            'audio_mux_disk_full',
            message,
            severity='warning',
            details=details,
        )

    def _mux_prebuffer_audio(
        self,
        camera_key: str,
        video_path: Path,
        start_ts: float,
        duration_seconds: float,
        camera_id: str | None = None,
    ) -> bool:
        with self._audio_mux_lock:
            ok, retryable = self._mux_prebuffer_audio_once(camera_key, video_path, start_ts, duration_seconds, camera_id)
        if not ok and retryable:
            # The write failed while the filesystem reported ample writable
            # space. One cause - a transient fill-and-free (a concurrent render
            # or purge storm momentarily claiming the headroom) - resolves
            # within seconds, so retry once before giving up on the audio.
            # Quotas and separate full mounts fail the retry identically and
            # cost only one extra encode.
            logger.info('Audio mux for %s hit ENOSPC with ample space reported; retrying once.', camera_key)
            time.sleep(2.0)
            with self._audio_mux_lock:
                ok, _retryable = self._mux_prebuffer_audio_once(camera_key, video_path, start_ts, duration_seconds, camera_id)
        return ok

    def _mux_prebuffer_audio_once(
        self,
        camera_key: str,
        video_path: Path,
        start_ts: float,
        duration_seconds: float,
        camera_id: str | None = None,
    ) -> tuple[bool, bool]:
        # A stream the ingest worker probed as carrying no audio track (it writes
        # ``.no_audio`` once) never produces ``aud-*.wav`` sidecars, so this
        # window is always empty. Skip the mux outright rather than staging an
        # empty window and logging "No readable audio sidecars" for every clip
        # of a camera that simply has no sound.
        if self._audio_disabled_marker(camera_key).exists():
            logger.debug('Audio mux skipped for %s: the stream has no audio track.', camera_key)
            return False, False
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg or duration_seconds <= 0:
            return False, False
        # The video render starts at the first selected video's content timestamp,
        # while the first selected WAV can begin slightly before or after it (the
        # two segmenters have different durations). Concatenating the WAVs from
        # time zero therefore introduces up to a segment of audible offset. Keep
        # the wall-clock position of the first audio segment and explicitly trim
        # or delay the audio so its first sample lines up with video time zero.
        audio_timed = self._segment_timeline(self.audio_dir / camera_key, 'aud-*.wav', 1.0)
        audio_timed = self._audio_segment_starts([
            item for item in audio_timed if item[2] > start_ts
        ])
        selected_audio = [
            item for item in audio_timed
            if item[2] > start_ts and item[1] < start_ts + duration_seconds
        ]
        # The ingest worker can prune a sidecar after the readability probe but
        # before ffmpeg opens its input. Stage the selected files first and use
        # only those copies for the mux; the temporary directory is kept until
        # the subprocess exits and is removed in the final cleanup block below.
        #
        # Stage ON THE RECORDINGS VOLUME (under ``.prebuffer``), not the default
        # ``$TMPDIR``. A bare ``mkdtemp()`` lands on ``/tmp``, which on appliance
        # deployments is a RAM-backed tmpfs far smaller than the recordings
        # drive: copying a long clip's worth of 1-second WAV sidecars (hundreds
        # per event, times concurrent cameras) exhausts that tmpfs and raises
        # ENOSPC, which this method reports as "the recordings disk is full"
        # even when the recordings drive has ample space. Staging on the same
        # filesystem as the mux output keeps that accounting honest and matches
        # the ``dir=self.prebuffer_dir`` placement the ingest stderr logs already
        # use. ``exist_ok`` guards the first mux after a fresh start.
        self.prebuffer_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(tempfile.mkdtemp(prefix='daygle-audio-mux-', dir=str(self.prebuffer_dir)))
        try:
            try:
                selected_audio = self._stage_audio_segments(selected_audio, staging_dir)
            except OSError as exc:
                if getattr(exc, 'errno', None) == errno.ENOSPC:
                    self._warn_audio_mux_disk_full(
                        camera_key,
                        camera_id,
                        stage='staging',
                        probe_path=staging_dir,
                    )
                    return False, True
                raise
            # Drop segments ffmpeg can't open BEFORE building the graph. The
            # newest WAV in the window is often still being written when an
            # event is finalized (its header/sizes not yet patched), and ffmpeg
            # aborts the whole mux -- silencing the entire clip -- if a single
            # input is invalid. Probe the STAGED copies so validation covers
            # exactly the bytes ffmpeg will open (the pruner can also delete a
            # live sidecar between probe and stage); probing once here instead
            # of before AND after staging halves the ffprobe spawns per event
            # (~one per second of clip window).
            staged_audio = selected_audio
            selected_audio = self._audio_segment_starts(self._readable_audio_segments(staged_audio))
            if not selected_audio:
                # Say whether the window held no sidecars at all or held some
                # that could not be read: a stalled segmenter and a window of
                # still-being-written WAVs need different fixes.
                if staged_audio:
                    logger.info(
                        'No readable audio sidecars remained for %s before mux (%d staged, none readable); '
                        'keeping silent video clip.',
                        camera_key,
                        len(staged_audio),
                    )
                else:
                    logger.info(
                        'No audio sidecars in this clip window for %s; keeping silent video clip.',
                        camera_key,
                    )
                return False, False

            # The mux writes a fresh copy of the clip (video stream-copied,
            # audio re-encoded) beside the silent render and atomically replaces
            # it. Check free space up front so a nearly-full recordings disk
            # surfaces as a clear diagnostic instead of ffmpeg's raw ENOSPC
            # stderr after burning CPU through the whole encode.
            try:
                free_bytes = shutil.disk_usage(video_path.parent).free
                needed_bytes = int(
                    (
                        video_path.stat().st_size
                        + sum(segment.stat().st_size for segment, _start, _end in selected_audio)
                    )
                    * (1.0 + self.AUDIO_MUX_DISK_HEADROOM_FRACTION)
                    + self.AUDIO_MUX_DISK_HEADROOM_BYTES
                )
            except OSError:
                free_bytes = needed_bytes = None
            if (
                free_bytes is not None
                and needed_bytes is not None
                and free_bytes < needed_bytes
            ):
                self._warn_audio_mux_disk_full(
                    camera_key,
                    camera_id,
                    stage='preflight',
                    free_bytes=free_bytes,
                    needed_bytes=needed_bytes,
                )
                return False, False

            # Bytes alone don't guarantee the write will succeed: the recordings
            # volume can exhaust its inode table (one WAV sidecar per second per
            # camera, plus every clip) while ``df -h`` still shows free space, so
            # both the staged copies and ffmpeg's output would fail with ENOSPC.
            # Catch that here with an honest diagnostic instead of after burning
            # CPU through the whole encode.
            free_inodes, _total_inodes = self._free_inodes(video_path.parent)
            if free_inodes is not None and free_inodes <= self.AUDIO_MUX_MIN_FREE_INODES:
                self._warn_audio_mux_disk_full(
                    camera_key,
                    camera_id,
                    stage='preflight',
                    probe_path=video_path.parent,
                )
                return False, False

            muxed_path = video_path.with_name(f'{video_path.stem}.audio{video_path.suffix}')
            if muxed_path.exists():
                muxed_path.unlink(missing_ok=True)

            # Pre-assemble the sidecars into ONE gap-preserving PCM track instead
            # of handing ffmpeg one delayed input per second. A 40-70s event has
            # 40-70 one-second sidecars, which the old path turned into a
            # filtergraph of that many ``adelay`` nodes feeding a single giant
            # ``amix`` -- and ffmpeg 7.x's threaded filtergraph scheduler chokes
            # on a graph that large with a spurious end-of-stream ENOSPC (-28) on
            # a recordings volume with tens of GiB and ample inodes free (the
            # disk-full handler's live write probe succeeds seconds later). Laying
            # the samples onto a zero-filled buffer in Python keeps the exact same
            # timeline semantics -- absolute wall-clock offsets, silence in the
            # gaps, no concat-style catch-up after an ingest restart -- while
            # reducing the mux to a trivial two-input job the scheduler handles.
            try:
                assembled_audio = self._assemble_gapped_audio_wav(
                    selected_audio, start_ts, duration_seconds, staging_dir / 'assembled.wav'
                )
            except OSError as exc:
                if getattr(exc, 'errno', None) == errno.ENOSPC:
                    self._warn_audio_mux_disk_full(
                        camera_key,
                        camera_id,
                        stage='assemble',
                        probe_path=staging_dir,
                    )
                    return False, True
                raise
            if assembled_audio is None:
                logger.info(
                    'No readable audio remained after assembly for %s; keeping silent video clip.',
                    camera_key,
                )
                return False, False

            command = [
                ffmpeg,
                '-y',
                '-i',
                str(video_path),
                '-i',
                str(assembled_audio),
                '-map',
                '0:v:0',
                '-map',
                '1:a:0',
                '-c:v',
                'copy',
                *hevc_mp4_tag_args(video_path),
                '-c:a',
                'aac',
                '-b:a',
                '128k',
                # The assembled track already spans the whole clip (silence pads
                # the gaps and the tail), so -shortest/-t only bound the output to
                # the video and guard a rounding-length difference.
                '-shortest',
                '-t',
                f'{float(duration_seconds):.3f}',
                # No +faststart here: ffmpeg's faststart second pass rewrites
                # the output in place after the encode and has been observed
                # failing with ENOSPC on a healthy recordings filesystem, which
                # discarded the whole mux and kept the silent clip. The
                # recordings endpoint serves moov-at-end files via HTTP range
                # requests, so the moov atom can safely stay at the end.
                str(muxed_path),
            ]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=max(30, int(duration_seconds) + 20), check=False)
            except (OSError, subprocess.SubprocessError, subprocess.TimeoutExpired):
                result = None

            if result is None or result.returncode != 0 or not muxed_path.exists() or not self.clip_has_video_stream(muxed_path):
                muxed_path.unlink(missing_ok=True)
                if result is not None:
                    stderr_full = result.stderr or ''
                    # Keep a wider tail than before (500 -> 2000): the field
                    # reports showed the originating error line -- the one that
                    # actually names what ran out of space -- cut mid-word just
                    # past a 500-char window, leaving only the "[fc#0] Task
                    # finished with error code: -28" propagation cascade. The
                    # scheduler's teardown chatter is verbose, so the origin sits
                    # a few lines back from the very end.
                    stderr_tail = self.redact_stream_credentials(stderr_full[-2000:])
                    # Preserve the first line that names the actual error verbatim
                    # so it survives even when it falls outside the tail window;
                    # this is what distinguishes a genuine filesystem ENOSPC from
                    # ffmpeg's internal scheduler surfacing a spurious -28.
                    stderr_origin = self._first_error_line(stderr_full)
                    if result.returncode == -28 or 'No space left on device' in stderr_tail:
                        self._warn_audio_mux_disk_full(
                            camera_key,
                            camera_id,
                            stage='mux',
                            stderr_tail=stderr_tail,
                            stderr_origin=stderr_origin,
                            probe_path=video_path.parent,
                        )
                    else:
                        logger.warning('Failed to mux prebuffer audio for %s; keeping silent video clip: %s', camera_key, stderr_tail)
                return False, bool(result is not None and (result.returncode == -28 or 'No space left on device' in stderr_tail))
            muxed_path.replace(video_path)
            return True, False
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    @staticmethod
    def redact_stream_credentials(message: str) -> str:
        return re.sub(r'(rtsps?://[^:\s/@]+):[^@]+@', r'\1:***@', message)

    @staticmethod
    def _url_diff_summary(old_url: str, new_url: str) -> str:
        """Return a short human-readable summary of what changed between two
        RTSP URLs, with credentials stripped. Returns 'credentials-only change'
        when they differ only in the credential portion.

        Uses a broader credential-strip regex than ``redact_stream_credentials``
        because the diff only needs to show host/port/path differences;
        ``redact_stream_credentials`` preserves the username portion for
        operator recognition in error messages."""
        a = re.sub(r'(rtsps?://)[^@]+@', r'\1<creds>@', old_url)
        b = re.sub(r'(rtsps?://)[^@]+@', r'\1<creds>@', new_url)
        if a == b:
            return '(credentials-only change)'
        return f'{a} -> {b}'

    @classmethod
    def _probe_clip(cls, file_path: Path) -> tuple[bool, dict[str, Any]]:
        """Return ``(probe_succeeded, payload)`` for one immutable media file.

        Codec, packet count, stream duration, and container duration are
        collected by a single ffprobe invocation. Completed results are shared
        by the render validator, duration reader, and post-mux validator, keyed
        by inode/size/nanosecond mtime so replacement or mutation cannot reuse
        stale metadata.
        """
        try:
            stat_result = file_path.stat()
        except OSError:
            return False, {}
        if stat_result.st_size <= 0:
            return False, {}
        signature = (stat_result.st_ino, stat_result.st_size, stat_result.st_mtime_ns)
        cache_key = str(file_path)
        with cls._video_probe_lock:
            cached = cls._video_probe_cache.get(cache_key)
            if cached is not None and cached[0] == signature:
                return True, cached[1]
        ffprobe = shutil.which('ffprobe')
        if not ffprobe:
            return False, {}
        command = [
            ffprobe,
            '-v', 'error',
            *_recording_input_options(file_path),
            '-select_streams', 'v:0',
            '-count_packets',
            '-show_entries',
            'stream=codec_name,duration,nb_read_packets:format=duration',
            '-of', 'json',
            str(file_path),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.SubprocessError):
            return False, {}
        if result.returncode != 0:
            payload: dict[str, Any] = {'streams': [], 'format': {}}
        else:
            try:
                parsed = json.loads(result.stdout or '{}')
            except (TypeError, ValueError, json.JSONDecodeError):
                parsed = {}
            payload = parsed if isinstance(parsed, dict) else {'streams': [], 'format': {}}
        with cls._video_probe_lock:
            if len(cls._video_probe_cache) >= cls.VIDEO_PROBE_CACHE_MAX_ENTRIES:
                cls._video_probe_cache.clear()
            cls._video_probe_cache[cache_key] = (signature, payload)
        return True, payload

    @staticmethod
    def clip_has_video_stream(file_path: Path) -> bool:
        """True if the clip actually contains a decodable video stream.

        ffmpeg can exit 0 while discarding every corrupt video frame (we pass
        +discardcorrupt / ignore_err to survive flaky RTSP), leaving a non-empty
        file with no video stream, or with a declared video stream but zero video
        packets. One combined ffprobe supplies both checks, avoiding the second
        process that used to count packets after the codec-only probe.
        """
        if not file_path.exists() or file_path.stat().st_size <= 0:
            return False
        probe_succeeded, payload = RecordingService._probe_clip(file_path)
        if not probe_succeeded:
            # Can't verify without ffprobe; assume the non-empty file is usable.
            return True
        streams = payload.get('streams')
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            return False
        stream = streams[0]
        if not str(stream.get('codec_name') or '').strip():
            return False
        raw_packet_count = stream.get('nb_read_packets')
        if raw_packet_count is None or str(raw_packet_count).strip().upper() == 'N/A':
            return True
        try:
            return int(raw_packet_count) > 0
        except (TypeError, ValueError):
            return True

    @staticmethod
    def clip_duration_seconds(file_path: Path) -> float | None:
        """Actual decodable video duration of a clip in seconds, or None if it
        can't be determined. Used to store an honest duration (the requested
        window and the real rendered length diverge when the source footage is
        short or keyframe-sparse) and to detect degenerate near-still clips."""
        video_duration = RecordingService.clip_video_duration_seconds(file_path)
        if video_duration is not None:
            return video_duration
        return RecordingService.clip_container_duration_seconds(file_path)

    @staticmethod
    def clip_video_duration_seconds(file_path: Path) -> float | None:
        """Duration of the first video stream, ignoring audio/container length."""
        probe_succeeded, payload = RecordingService._probe_clip(file_path)
        if not probe_succeeded:
            return None
        streams = payload.get('streams')
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            return None
        try:
            value = float(streams[0].get('duration'))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @staticmethod
    def clip_container_duration_seconds(file_path: Path) -> float | None:
        """Container duration fallback for files whose video stream duration is
        not available. This is less reliable for corrupted renders because audio
        can keep the container duration long after video frames stop.
        """
        probe_succeeded, payload = RecordingService._probe_clip(file_path)
        if not probe_succeeded:
            return None
        format_info = payload.get('format')
        if not isinstance(format_info, dict):
            return None
        try:
            value = float(format_info.get('duration'))
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    @classmethod
    def _clip_is_degenerate(cls, rendered_seconds: float | None, requested_seconds: float) -> bool:
        if rendered_seconds is None or rendered_seconds <= 0:
            return False
        minimum_usable_seconds = max(
            cls.DEGENERATE_MAX_RENDERED_SECONDS,
            requested_seconds * cls.DEGENERATE_MAX_RENDERED_FRACTION,
        )
        return (
            requested_seconds >= cls.DEGENERATE_MIN_REQUEST_SECONDS
            and rendered_seconds < minimum_usable_seconds
        )

    def _live_capture(self, stream_url: str, file_path: Path, max_duration_seconds: float) -> tuple[float, float]:
        """Capture live from now and report the clip's real duration. Used as the
        fallback when the prebuffer can't supply usable pre-event footage."""
        start_ts = time.time()
        self.write_rtsp_clip(stream_url, file_path, max_duration_seconds)
        return start_ts, (self.clip_duration_seconds(file_path) or max_duration_seconds)

    def recording_format(self) -> str:
        configured = str(self.recording_config.get('format', self.PLAYBACK_FORMAT)).strip().lstrip('.').lower()
        return self.PLAYBACK_FORMAT if configured in {'', 'avi'} else configured

    def write_event_clip(
        self,
        file_path: Path,
        event_id: int,
        detections: list[dict[str, Any]],
        duration_seconds: float,
        trigger_type: str,
        trigger_label: str | None,
    ) -> None:
        file_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            # Prefer FFmpeg so fallback clips are consistently H.264/MP4 for browsers.
            self._write_ffmpeg_placeholder_clip(file_path, duration_seconds)
            return
        except Exception as exc:  # noqa: BLE001 - falls through to the next clip generator
            logger.warning('FFmpeg placeholder clip generation failed for %s: %s', file_path.name, exc)
        try:
            self._write_opencv_clip(file_path, event_id, detections, duration_seconds, trigger_type, trigger_label)
            return
        except Exception as exc:  # noqa: BLE001 - falls through to the next clip generator
            logger.warning('OpenCV clip generation failed for %s: %s', file_path.name, exc)

        # Final fallback: persist metadata beside the target path, but never as .mp4 content.
        file_path.unlink(missing_ok=True)
        metadata_path = file_path.with_name(f'{file_path.name}.meta.json')
        payload = {
            'event_id': event_id,
            'detections': detections,
            'duration_seconds': duration_seconds,
            'trigger_type': trigger_type,
            'trigger_label': trigger_label,
            'note': 'Video encoder unavailable; metadata fallback was written.',
        }
        metadata_path.write_text(json.dumps(payload, indent=2), encoding='utf-8')

    def _write_ffmpeg_placeholder_clip(self, file_path: Path, duration_seconds: float) -> None:
        ffmpeg = shutil.which('ffmpeg')
        if not ffmpeg:
            raise RuntimeError('ffmpeg is not installed.')
        tmp_path = file_path.with_name(f'{file_path.stem}.tmp{file_path.suffix}')
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        command = [
            ffmpeg,
            '-y',
            '-f',
            'lavfi',
            '-i',
            'testsrc2=s=640x360:r=10',
            '-t',
            f'{float(max(1.0, duration_seconds)):.3f}',
            '-an',
            '-c:v',
            'libx264',
            '-profile:v',
            'main',
            '-level',
            '4.0',
            '-pix_fmt',
            'yuv420p',
            '-movflags',
            '+faststart',
            str(tmp_path),
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired as exc:
            # Same orphan-tmp cleanup as ``write_rtsp_clip``: subprocess.run
            # killed ffmpeg, but the partial tmp clip would otherwise stay
            # on disk forever.
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError('ffmpeg timed out generating placeholder clip.') from exc
        if result.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size <= 0:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise RuntimeError('ffmpeg failed to generate placeholder clip.')
        tmp_path.replace(file_path)

    def _write_opencv_clip(
        self,
        file_path: Path,
        event_id: int,
        detections: list[dict[str, Any]],
        duration_seconds: float,
        trigger_type: str,
        trigger_label: str | None,
    ) -> None:
        import cv2  # type: ignore[import-not-found]
        import numpy as np  # type: ignore[import-not-found]

        width = 640
        height = 360
        fps = 10
        frame_count = max(10, min(120, int(duration_seconds * fps)))
        suffix = file_path.suffix.lower()
        # Prefer MP4V for generated placeholder clips.
        codec_candidates = ['mp4v'] if suffix == '.mp4' else ['MJPG']
        writer = None
        selected_codec = None
        for codec in codec_candidates:
            fourcc = cv2.VideoWriter_fourcc(*codec)
            candidate = cv2.VideoWriter(str(file_path), fourcc, fps, (width, height))
            if candidate.isOpened():
                writer = candidate
                selected_codec = codec
                break
            candidate.release()
        if writer is None:
            raise RuntimeError(f"Video writer could not open output file with codecs: {', '.join(codec_candidates)}")
        if selected_codec and selected_codec != 'mp4v':
            logger.info('Recording fallback clip %s encoded with %s', file_path.name, selected_codec)
        try:
            labels = ', '.join(str(detection.get('label')) for detection in detections) or 'continuous'
            for index in range(frame_count):
                frame = np.zeros((height, width, 3), dtype=np.uint8)
                frame[:, :] = (44, 30, 22)
                sweep = int((index / max(1, frame_count - 1)) * width)
                cv2.rectangle(frame, (0, 0), (sweep, height), (96, 80, 32), -1)
                cv2.putText(frame, 'Daygle AI Camera', (28, 54), cv2.FONT_HERSHEY_SIMPLEX, 0.9, (255, 243, 237), 2)
                cv2.putText(frame, f'Event #{event_id}', (28, 98), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (163, 230, 73), 2)
                cv2.putText(frame, f'Trigger: {trigger_type} {trigger_label or ""}'.strip(), (28, 136), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (255, 214, 71), 2)
                cv2.putText(frame, f'Detections: {labels}', (28, 174), cv2.FONT_HERSHEY_SIMPLEX, 0.58, (235, 220, 210), 2)
                for detection in detections:
                    box = detection.get('box', {})
                    x = int(float(box.get('x', 0.12)) * width)
                    y = int(float(box.get('y', 0.2)) * height)
                    w = int(float(box.get('width', 0.28)) * width)
                    h = int(float(box.get('height', 0.28)) * height)
                    cv2.rectangle(frame, (x, y), (min(width - 1, x + w), min(height - 1, y + h)), (163, 230, 73), 2)
                    cv2.putText(frame, str(detection.get('label', 'object')), (x, max(20, y - 8)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (163, 230, 73), 1)
                writer.write(frame)
        finally:
            writer.release()
