"""Audio staging and muxing for the recording service.

Extracted from ``app/recordings.py``. These methods turn the per-camera audio
sidecars into one padded/gapped WAV and mux it into the rendered clip, and they
report the disk/inode conditions that make that mux fail. ``RecordingService``
inherits them, so the method names, signatures and patch points do not change.
"""
from __future__ import annotations

import contextlib
import errno
import logging
import os
import shutil
import subprocess
import tempfile
import time
import wave
from pathlib import Path
from typing import Any

from app.media_utils import hevc_mp4_tag_args


logger = logging.getLogger('daygle.ai.recording')


class RecordingAudioMixin:
    """Audio segment staging, WAV assembly and the clip mux."""

    def _audio_disabled_marker(self, camera_key: str) -> Path:
        return self.audio_dir / camera_key / self.NO_AUDIO_MARKER_FILENAME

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

    @classmethod
    def _free_inodes(cls, path: Path) -> tuple[int | None, int | None]:
        """Return ``(free_inodes, total_inodes)`` for ``path``'s filesystem.

        Used to tell a genuine byte shortage apart from inode exhaustion, which
        raises ENOSPC while ``df -h`` still shows free space (see
        ``AUDIO_MUX_MIN_FREE_INODES``). Returns ``(None, None)`` when the count
        is unavailable and callers fall back to the generic wording."""
        snapshot = cls._volume_snapshot(path)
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
