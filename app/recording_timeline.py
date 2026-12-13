"""Timeline and ffprobe helpers for the recording service.

Extracted from ``app/recordings.py`` so the segment bookkeeping (which
segments overlap a window, how long each one really is) and the clip probes
(one ffprobe per file, cached by inode/size/mtime) live apart from the capture
workers. ``RecordingService`` inherits these methods, so every call site and
every test that patches a method on ``RecordingService`` behaves the same.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import time
import wave
from pathlib import Path
from typing import Any

from app.media_utils import _recording_input_options


logger = logging.getLogger('daygle.ai.recording')


class RecordingTimelineMixin:
    """Segment timelines, duration probes and clip checks."""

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

    @classmethod
    def clip_has_video_stream(cls, file_path: Path) -> bool:
        """True if the clip actually contains a decodable video stream.

        ffmpeg can exit 0 while discarding every corrupt video frame (we pass
        +discardcorrupt / ignore_err to survive flaky RTSP), leaving a non-empty
        file with no video stream, or with a declared video stream but zero video
        packets. One combined ffprobe supplies both checks, avoiding the second
        process that used to count packets after the codec-only probe.
        """
        if not file_path.exists() or file_path.stat().st_size <= 0:
            return False
        probe_succeeded, payload = cls._probe_clip(file_path)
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

    @classmethod
    def clip_duration_seconds(cls, file_path: Path) -> float | None:
        """Actual decodable video duration of a clip in seconds, or None if it
        can't be determined. Used to store an honest duration (the requested
        window and the real rendered length diverge when the source footage is
        short or keyframe-sparse) and to detect degenerate near-still clips."""
        video_duration = cls.clip_video_duration_seconds(file_path)
        if video_duration is not None:
            return video_duration
        return cls.clip_container_duration_seconds(file_path)

    @classmethod
    def clip_video_duration_seconds(cls, file_path: Path) -> float | None:
        """Duration of the first video stream, ignoring audio/container length."""
        probe_succeeded, payload = cls._probe_clip(file_path)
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

    @classmethod
    def clip_container_duration_seconds(cls, file_path: Path) -> float | None:
        """Container duration fallback for files whose video stream duration is
        not available. This is less reliable for corrupted renders because audio
        can keep the container duration long after video frames stop.
        """
        probe_succeeded, payload = cls._probe_clip(file_path)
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
