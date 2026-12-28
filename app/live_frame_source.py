"""Frames read straight from a camera, and how long a camera has sent none.

The shared ffmpeg ingest is the normal source of live frames. A camera whose
ingest has none is read directly through OpenCV, and that call can block for
half a minute or more when the camera accepts the connection but sends nothing.
Every camera shares the detection workers, and every page shares the web
server's threads, so neither may make that call itself: one dead camera used to
stop detection for all cameras, and an open Live tab then used up the web
threads and froze the dashboard. ``DirectFrameReader`` makes the call on a
thread of its own, at most one per camera, and callers wait only briefly.
"""
from __future__ import annotations

import threading
import time
from typing import Any

# How long a caller waits for a camera that answered last time. A camera that
# did not is still retried in the background, but nobody waits for it.
READ_WAIT_SECONDS = 2.0
# A frame that arrived after its caller gave up is still handed to the next one.
LATE_FRAME_SECONDS = 5.0


class _Read:
    """One camera read running on its own thread."""

    def __init__(self, camera: Any) -> None:
        self.camera = camera
        self.done = threading.Event()
        self.frame: tuple[bytes, dict[str, Any]] | None = None
        self.error = 'The camera did not send a picture in time.'
        self.finished_at = 0.0
        self.delivered = False

    def run(self) -> None:
        try:
            self.frame = self.camera.read_jpeg()
        except Exception as exc:  # noqa: BLE001 - cv2 raises its own types; the caller gets the text
            self.error = str(exc) or type(exc).__name__
        finally:
            self.finished_at = time.monotonic()
            self.done.set()


class DirectFrameReader:
    """Bounded access to ``camera.read_jpeg()``: one read at a time per camera."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reads: dict[str, _Read] = {}
        self._unresponsive: set[str] = set()

    def read(self, camera_id: str, camera: Any, *, wait: float = READ_WAIT_SECONDS) -> tuple[bytes, dict[str, Any]]:
        """The camera's next frame, or ``RuntimeError`` when none came in time."""
        with self._lock:
            read = self._reads.get(camera_id)
            if read is not None and read.camera is not camera:
                read = None  # reconfigured: the old instance's read ends by itself
                self._unresponsive.discard(camera_id)
            late = (
                read is not None and read.done.is_set() and read.frame is not None and not read.delivered
                and time.monotonic() - read.finished_at <= LATE_FRAME_SECONDS
            )
            if not late and (read is None or read.done.is_set()):
                read = _Read(camera)
                self._reads[camera_id] = read
                threading.Thread(target=read.run, name=f'direct-frame-{camera_id}', daemon=True).start()
            if camera_id in self._unresponsive:
                wait = 0.0
        finished = read.done.wait(wait)
        with self._lock:
            if finished and read.frame is not None:
                self._unresponsive.discard(camera_id)
                read.delivered = True
                return read.frame
            if self._reads.get(camera_id) is read:
                self._unresponsive.add(camera_id)
        raise RuntimeError(read.error)

    def forget(self, camera_id: str) -> None:
        with self._lock:
            self._reads.pop(camera_id, None)
            self._unresponsive.discard(camera_id)


direct_frames = DirectFrameReader()

# A break in the checks this long (detection switched off, camera disabled)
# starts the count again: the time in between says nothing about the camera.
_CHECK_GAP_SECONDS = 120.0

_no_frame_lock = threading.Lock()
# camera id -> (monotonic time of the first check without a frame, and the last)
_no_frame: dict[str, tuple[float, float]] = {}
_awaiting_frame: set[str] = set()


# camera id -> write time of the ingest picture its last check used.
_checked_pictures: dict[str, float] = {}


def already_checked(camera_id: str, written_at: float | None) -> bool:
    """True when the last check used this very picture; otherwise remembers it.

    The ingest's last picture stays on disk when the camera stops sending.
    Checking it again and again confirmed a one-off mistake as a real object
    and kept a recording going on an object nobody could see any more.
    """
    if written_at is None:
        return False
    if _checked_pictures.get(camera_id) == written_at:
        return True
    _checked_pictures[camera_id] = written_at
    return False


def note_frame(camera_id: str) -> None:
    """A check got a frame from this camera."""
    with _no_frame_lock:
        _no_frame.pop(camera_id, None)
        _awaiting_frame.discard(camera_id)


def note_awaiting_frame(camera_id: str) -> None:
    """The next check waits for a retry time, only because there was no frame."""
    with _no_frame_lock:
        _awaiting_frame.add(camera_id)


def frame_has_arrived(camera_id: str, service: Any) -> bool:
    """True when a camera waited for since ``note_awaiting_frame`` sends again."""
    with _no_frame_lock:
        if camera_id not in _awaiting_frame:
            return False
    written_at_of = getattr(service, 'latest_frame_written_at', None)
    if not callable(written_at_of) or not service.ingest_has_produced_frame(camera_id):
        return False
    written_at = written_at_of(camera_id)
    return written_at is not None and time.time() - written_at < LATE_FRAME_SECONDS


def note_no_frame(camera_id: str) -> float:
    """A check got no frame; returns how many seconds that has been so."""
    now = time.monotonic()
    with _no_frame_lock:
        first, last = _no_frame.get(camera_id, (now, now))
        if now - last > _CHECK_GAP_SECONDS:
            first = now
        _no_frame[camera_id] = (first, now)
        return now - first


def forget_camera(camera_id: str) -> None:
    direct_frames.forget(camera_id)
    note_frame(camera_id)
    _checked_pictures.pop(camera_id, None)
