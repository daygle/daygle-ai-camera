"""What happens when a camera's stream drops out, goes silent or comes back.

A small TCP server plays the camera and a small script plays ffmpeg, so the
ingest worker and the RTSP broker run for real.
"""
from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
import time
from datetime import datetime, UTC
from types import SimpleNamespace

import pytest

import app.camera_backend as camera_backend
import app.live_frame_source as live_frame_source
import app.live_monitor as live_monitor
from app.recordings import RecordingService
from app.rtsp_broker import RtspBroker

SDP = 'v=0\r\nm=video 0 RTP/AVP 96\r\n{audio}'
needs_ffmpeg = pytest.mark.skipif(not (shutil.which('ffmpeg') and shutil.which('ffprobe')), reason='needs ffmpeg')


def _wait_for(predicate, timeout=12.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return bool(predicate())


class Camera:
    """Answers every connection with a stream description, then stays silent."""

    def __init__(self, *, audio=False):
        self.audio = audio
        self.connections = []
        self.listener = socket.create_server(('127.0.0.1', 0))
        self.url = f'rtsp://127.0.0.1:{self.listener.getsockname()[1]}/main'
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.listener.accept()
            except OSError:
                return
            self.connections.append(connection)
            body = SDP.format(audio='m=audio 0 RTP/AVP 97\r\n' if self.audio else '')
            connection.sendall(f'RTSP/1.0 200 OK\r\nCSeq: 1\r\nContent-Length: {len(body)}\r\n\r\n{body}'.encode())

    def close(self):
        self.listener.close()
        for connection in self.connections:
            connection.close()


@pytest.fixture
def camera():
    created = Camera()
    yield created
    created.close()


@pytest.fixture
def service(tmp_path):
    return RecordingService({'storage': {'recordings_dir': str(tmp_path / 'rec')}, 'recording': {}})


# --- the broker -----------------------------------------------------------------

def test_broker_disconnect_ends_the_stream_but_takes_new_connections(camera):
    with RtspBroker(camera.url) as broker:
        address = ('127.0.0.1', broker._broker_port)
        with socket.create_connection(address, timeout=5) as reader:
            assert reader.recv(100)
            broker.disconnect()
            while reader.recv(4096):
                pass  # the end of the stream arrives
        with socket.create_connection(address, timeout=5) as reader:
            assert reader.recv(100)


def test_broker_keeps_accepting_after_an_error(camera):
    """Without file handles for a moment, a camera used to be cut off until a restart."""
    broker = RtspBroker(camera.url)
    real, failures = broker._listener, [OSError(24, 'Too many open files')]

    def accept():
        if failures:
            raise failures.pop()
        return real.accept()

    broker._listener = SimpleNamespace(accept=accept, close=real.close)
    with broker, socket.create_connection(('127.0.0.1', broker._broker_port), timeout=5) as reader:
        assert reader.recv(100)


@pytest.mark.parametrize('audio', [True, False])
def test_broker_knows_whether_the_camera_offers_sound(audio):
    camera = Camera(audio=audio)
    try:
        with RtspBroker(camera.url) as broker:
            assert broker.offers_audio is None and broker.last_data_at is None
            with socket.create_connection(('127.0.0.1', broker._broker_port), timeout=5) as reader:
                assert reader.recv(100)
                assert _wait_for(lambda: broker.offers_audio is not None)
            assert broker.offers_audio is audio
            assert broker.last_data_at is not None
    finally:
        camera.close()


# --- the ingest worker ----------------------------------------------------------

FFMPEG = '''\
    #!{python}
    """Reads until the stream ends and only then finishes its files; like the
    real one it does not react to SIGTERM while it waits for the camera."""
    import signal, socket, sys, urllib.parse
    if '-i' not in sys.argv:
        sys.exit()  # only asked what it supports
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open({log!r}, 'a') as log:
        log.write('start ' + ' '.join(sys.argv[1:]) + '\\n')
    url = urllib.parse.urlsplit(sys.argv[sys.argv.index('-i') + 1])
    stream = socket.create_connection((url.hostname, url.port))
    while stream.recv(4096):
        pass
    with open({log!r}, 'a') as log:
        log.write('finished\\n')
'''


@pytest.fixture
def ingest(tmp_path, service, monkeypatch):
    """Runs the ingest worker with the script above in ffmpeg's place."""
    import app.recordings as recordings

    log = tmp_path / 'ffmpeg.log'
    log.touch()
    script = tmp_path / 'ffmpeg'
    script.write_text(textwrap.dedent(FFMPEG).format(python=sys.executable, log=str(log)))
    script.chmod(0o755)
    real_which = shutil.which
    monkeypatch.setattr(
        recordings.shutil, 'which', lambda name, *a, **k: str(script) if name == 'ffmpeg' else real_which(name, *a, **k),
    )
    monkeypatch.setattr(recordings, 'stream_frame_stats_supported', lambda _ffmpeg: False)
    monkeypatch.setattr(service, 'PREBUFFER_RECONNECT_BACKOFF_BASE_SECONDS', 0.01)
    notes = []
    service.diagnostic_callback = lambda _camera, kind, _message, **_extra: notes.append(kind)

    def start(url):
        service._ensure_prebuffer_worker('cam', url, 15, camera_id='cam')
        return SimpleNamespace(lines=lambda: log.read_text().splitlines(), notes=notes)

    yield start
    service.stop_prebuffer_workers()


def test_a_silent_stream_is_noticed_and_its_files_are_finished(camera, service, ingest, monkeypatch):
    """Killing ffmpeg instead left an open continuous recording unplayable."""
    monkeypatch.setattr(service, 'STREAM_SILENCE_SECONDS', 0.3)
    run = ingest(camera.url)
    # Well before the segment check, which needs 20 seconds.
    assert _wait_for(lambda: len(run.lines()) >= 3)
    assert [line.split()[0] for line in run.lines()[:3]] == ['start', 'finished', 'start']
    # ffmpeg ended without an error, but it still was a dropout.
    assert 'ingest_restart' in run.notes


def test_stopping_an_ingest_of_a_silent_camera_finishes_its_files(camera, service, ingest):
    run = ingest(camera.url)
    assert _wait_for(lambda: camera.connections)
    service.stop_prebuffer_workers()
    assert _wait_for(lambda: 'finished' in run.lines())


def test_sound_is_taken_up_when_the_camera_offers_it(service, ingest):
    """A camera's sound switched on later used to stay off until its address changed."""
    camera = Camera(audio=True)
    marker = service._audio_disabled_marker('cam')
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    try:
        run = ingest(camera.url)
        starts = lambda: [line for line in run.lines() if line.startswith('start')]  # noqa: E731
        assert _wait_for(lambda: len(starts()) >= 2)
        assert 'aud-%Y' not in starts()[0]
        assert 'aud-%Y' in starts()[1]
        assert not marker.exists()
        assert run.notes == []  # planned, not a fault
    finally:
        camera.close()


def test_files_finished_late_keep_the_time_their_footage_ended(service):
    now = time.time()
    videos, sounds = service.prebuffer_dir / 'cam', service.audio_dir / 'cam'
    for folder, name, age in (
        (videos, 'segment-1.mp4', 15), (videos, 'segment-2.mp4', 0), (sounds, 'aud-1.wav', 12), (sounds, 'aud-2.wav', 0),
    ):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_bytes(b'x')
        os.utime(folder / name, (now - age, now - age))
    service._segment_duration_seconds = lambda *_a, **_k: 3.0
    service._restamp_stalled_files('cam', now - 13)
    assert (videos / 'segment-2.mp4').stat().st_mtime == pytest.approx(now - 12, abs=0.1)
    assert (sounds / 'aud-2.wav').stat().st_mtime == pytest.approx(now - 11, abs=0.1)


# --- clips over a dropout -------------------------------------------------------

def _clip_over(service, tmp_path, monkeypatch, *, away):
    """A 14 second clip from four 3 second segments, with ``away`` seconds missing after the second."""
    folder = service.prebuffer_dir / 'cam'
    folder.mkdir(parents=True, exist_ok=True)
    source = tmp_path / 'source.mp4'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x120:rate=10', '-t', '3', '-c:v', 'libx264',
         '-pix_fmt', 'yuv420p', str(source)], check=True,
    )
    begin = time.time() - 40
    for index in range(4):
        end = begin + 3 * (index + 1) + (away if index > 1 else 0)
        segment = folder / f'segment-{index}.mp4'
        shutil.copyfile(source, segment)
        os.utime(segment, (end, end))
    monkeypatch.setattr(service, '_ensure_prebuffer_worker', lambda *_a, **_k: None)
    monkeypatch.setattr(service, '_mux_prebuffer_audio', lambda *_a, **_k: False)
    notes = []
    service.diagnostic_callback = lambda _camera, kind, _message, **_extra: notes.append(kind)
    clip = tmp_path / 'clip.mp4'
    started, seconds = service.write_rtsp_clip_with_prebuffer(
        stream_url='rtsp://x/y', camera_id='cam', file_path=clip,
        triggered_at=datetime.fromtimestamp(begin + 4, tz=UTC), pre_seconds=4, post_seconds=int(8 + away),
        max_duration_seconds=60,
    )
    times = [float(value) for value in subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v', '-show_entries', 'packet=pts_time', '-of', 'csv=p=0', str(clip)],
        capture_output=True, text=True, check=True,
    ).stdout.replace(',', ' ').split()]
    assert started == pytest.approx(begin, abs=0.2)
    return sorted(times), seconds, notes


@needs_ffmpeg
def test_a_clip_keeps_the_length_of_a_dropout(service, tmp_path, monkeypatch):
    """Footage after the dropout used to play too early for its sound and boxes."""
    times, seconds, notes = _clip_over(service, tmp_path, monkeypatch, away=7)
    pauses = [(before, after) for before, after in zip(times, times[1:], strict=False) if after - before > 1]
    assert pauses == [(pytest.approx(5.9, abs=0.2), pytest.approx(13.0, abs=0.2))]
    assert seconds == pytest.approx(19, abs=0.3)
    assert 'recording_gap' in notes


@needs_ffmpeg
def test_a_clip_without_a_dropout_has_no_pause(service, tmp_path, monkeypatch):
    times, seconds, notes = _clip_over(service, tmp_path, monkeypatch, away=0)
    assert max(after - before for before, after in zip(times, times[1:], strict=False)) < 0.3
    assert seconds == pytest.approx(12, abs=0.3)
    assert notes == []


# --- the pictures detection uses ------------------------------------------------

def test_a_direct_connection_nobody_reads_is_closed(monkeypatch):
    """Its buffers held the pictures from when it was last read, hours before."""
    monkeypatch.setattr(camera_backend, 'CAPTURE_IDLE_SECONDS', 0.2)
    opened = []

    class Capture:
        released = False

        def release(self):
            self.released = True

    camera = camera_backend.OpenCvStreamCamera('http://camera/stream')

    def open_capture():
        if camera._capture is None:
            camera._capture = Capture()
            opened.append(camera._capture)
        return camera._capture

    monkeypatch.setattr(camera, '_open_capture', open_capture)
    monkeypatch.setattr(camera, '_schedule_fps_probe', lambda: None)
    picture = SimpleNamespace(size=12, shape=(2, 2, 3))
    monkeypatch.setattr(camera, '_read_latest_frame', lambda *_a: (True, picture, time.time()))
    for _ in range(6):  # in use: stays open
        camera.read_frame()
        time.sleep(0.05)
    assert len(opened) == 1 and not opened[0].released
    assert _wait_for(lambda: opened[0].released, 3)
    camera.read_frame()
    assert len(opened) == 2
    assert _wait_for(lambda: opened[1].released, 3)


@pytest.fixture
def monitor(monkeypatch):
    """The live monitor's frame reader, fed by an ingest whose last picture is ``written_at``."""
    ingest = SimpleNamespace(written_at=None, current=True)
    ingest.latest_frame_written_at = lambda _camera: ingest.written_at
    ingest.ingest_has_produced_frame = lambda _camera: ingest.current
    monkeypatch.setattr(live_monitor._state, 'recording_service', ingest)
    monkeypatch.setattr(live_monitor._state, 'camera_instances', {})
    monkeypatch.setattr(
        live_monitor, 'read_ingest_frame', lambda _camera: ('picture', {}) if ingest.written_at is not None else None,
    )
    live_frame_source.forget_camera('cam')
    yield ingest
    live_frame_source.forget_camera('cam')


def test_the_last_picture_of_a_dead_stream_is_checked_once(monitor):
    monitor.written_at = 100.0
    assert live_monitor._read_live_detection_frame('cam') == ('picture', {})
    assert live_monitor._read_live_detection_frame('cam') is None
    monitor.written_at = 100.25
    assert live_monitor._read_live_detection_frame('cam') == ('picture', {})


def test_a_camera_that_sends_again_is_checked_before_its_retry_time(monitor, monkeypatch):
    waits = []
    monkeypatch.setattr(live_monitor, 'schedule_live_camera_backoff', lambda *_a, **_k: waits.append(1))
    arrived = lambda: live_frame_source.frame_has_arrived('cam', monitor)  # noqa: E731
    monitor.written_at = time.time()
    assert not arrived()  # an error in detection itself still waits its time
    monitor.written_at = None
    assert live_monitor._read_live_detection_frame('cam') is None
    assert waits == [1]
    assert not arrived()
    monitor.written_at = time.time()
    monitor.current = False  # left by the ingest that stopped
    assert not arrived()
    monitor.current = True
    assert arrived()
    assert live_monitor._read_live_detection_frame('cam') is not None
    assert not arrived()
