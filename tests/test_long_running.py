"""What happens when the app runs for weeks: cameras that die, a drive that
fills up, a clock that is set back, and records nobody ever deletes."""

from __future__ import annotations

import os
import sqlite3
import threading
import time
import types
from datetime import datetime, timedelta, UTC

import pytest

from tests.support import LocalClient, _load_app, _server, _setup_admin

JPEG = b'\xff\xd8jpeg'


class _Camera:
    """A camera whose ``read_jpeg`` blocks until ``release`` is set."""

    def __init__(self, *, blocked: bool) -> None:
        self.release = threading.Event()
        if not blocked:
            self.release.set()
        self.reads = 0

    def read_jpeg(self):
        self.reads += 1
        # Longer than any test runs: a slow machine must not see a late frame.
        self.release.wait(60)
        return JPEG, {'timestamp': time.time()}


# --- a camera that connects but sends nothing ------------------------------

def test_direct_read_returns_a_working_cameras_frame():
    from app.live_frame_source import DirectFrameReader

    camera = _Camera(blocked=False)
    reader = DirectFrameReader()
    assert reader.read('cam', camera)[0] == JPEG
    assert reader.read('cam', camera)[0] == JPEG
    assert camera.reads == 2


def test_direct_read_of_a_dead_camera_never_blocks_for_long_or_piles_up_reads():
    from app.live_frame_source import DirectFrameReader

    camera = _Camera(blocked=True)
    reader = DirectFrameReader()
    try:
        with pytest.raises(RuntimeError):
            reader.read('cam', camera, wait=0.05)
        started = time.monotonic()
        for _ in range(50):
            with pytest.raises(RuntimeError):
                reader.read('cam', camera)
        assert time.monotonic() - started < 1.0
        assert camera.reads == 1
    finally:
        camera.release.set()


def test_direct_read_hands_over_a_frame_that_came_late():
    from app.live_frame_source import DirectFrameReader

    camera = _Camera(blocked=True)
    reader = DirectFrameReader()
    with pytest.raises(RuntimeError):
        reader.read('cam', camera, wait=0.01)
    camera.release.set()
    assert reader._reads['cam'].done.wait(5)
    assert reader.read('cam', camera)[0] == JPEG
    assert camera.reads == 1


def test_direct_read_reports_the_cameras_error():
    from app.live_frame_source import DirectFrameReader

    def fail():
        raise RuntimeError('Unable to open stream.')

    with pytest.raises(RuntimeError, match='Unable to open stream'):
        DirectFrameReader().read('cam', types.SimpleNamespace(read_jpeg=fail))


def test_dead_camera_does_not_hold_the_shared_detection_worker(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.live_frame_source as source
    import app.live_monitor as live_monitor
    import app.state as state

    monkeypatch.setattr(source, 'READ_WAIT_SECONDS', 0.05)
    monkeypatch.setattr(source.DirectFrameReader.read, '__kwdefaults__', {'wait': 0.05})
    camera = _Camera(blocked=True)
    state.camera_instances['dead'] = camera
    try:
        started = time.monotonic()
        for _ in range(10):
            assert live_monitor.read_live_detection_frame('dead') is None
        assert time.monotonic() - started < 2.0
    finally:
        camera.release.set()


def test_dead_camera_with_a_live_tab_open_does_not_freeze_the_dashboard(tmp_path, monkeypatch):
    app, _db = _load_app(tmp_path, monkeypatch)
    import app.api.live_router as live_router

    camera = _Camera(blocked=True)
    monkeypatch.setattr(live_router, 'get_camera_instance', lambda _camera_id: camera)
    monkeypatch.setattr(live_router, 'get_camera_config', lambda _camera_id: {'id': 'dead'})
    server, thread, base_url = _server(app)
    try:
        client = LocalClient(base_url)
        _setup_admin(client)
        from tests.support import _login
        _login(client)
        statuses: list[int] = []
        tiles = [
            threading.Thread(target=lambda: statuses.append(client.request('/api/live/snapshot?camera_id=dead')[0]))
            for _ in range(50)
        ]
        started = time.monotonic()
        for tile in tiles:
            tile.start()
        for tile in tiles:
            tile.join(15)
        assert client.request('/api/cameras')[0] == 200
        assert time.monotonic() - started < 10
        assert statuses == [503] * 50
        assert camera.reads == 1
    finally:
        camera.release.set()
        server.should_exit = True
        thread.join(timeout=5)


# --- a dead camera is reported offline --------------------------------------

@pytest.fixture
def silent_camera(tmp_path, monkeypatch):
    """A configured camera whose ingest never delivers a frame, and a clock to turn."""
    _load_app(tmp_path, monkeypatch)
    import app.live_frame_source as source
    import app.live_monitor as live_monitor
    import app.state as state

    ticks = [1000.0]
    monkeypatch.setattr(source, 'time', types.SimpleNamespace(monotonic=lambda: ticks[0]))
    state.camera_instances.pop('cam', None)
    monkeypatch.setattr(live_monitor, 'read_ingest_frame', lambda _camera_id: None)
    return types.SimpleNamespace(live_monitor=live_monitor, state=state, ticks=ticks)


def test_camera_that_keeps_reconnecting_without_a_frame_goes_offline(silent_camera):
    read = silent_camera.live_monitor.read_live_detection_frame
    retry_after = silent_camera.state.live_detection_retry_after

    read('cam')
    silent_camera.ticks[0] += 20
    read('cam')
    assert 'cam' not in retry_after, 'a camera still starting up is not offline'
    silent_camera.ticks[0] += 15
    read('cam')
    assert retry_after['cam'] > time.time()
    for _ in range(8):
        read('cam')
    assert retry_after['cam'] - time.time() <= silent_camera.live_monitor.NO_FRAME_RETRY_SECONDS


def test_silence_is_counted_from_the_last_frame_and_not_across_a_pause(silent_camera, monkeypatch):
    read = silent_camera.live_monitor.read_live_detection_frame
    read('cam')
    silent_camera.ticks[0] += 25
    monkeypatch.setattr(silent_camera.live_monitor, 'read_ingest_frame', lambda _camera_id: ('image', {}))
    assert read('cam') == ('image', {})
    monkeypatch.setattr(silent_camera.live_monitor, 'read_ingest_frame', lambda _camera_id: None)
    read('cam')
    silent_camera.ticks[0] += 25
    read('cam')
    assert 'cam' not in silent_camera.state.live_detection_retry_after
    silent_camera.ticks[0] += 3600  # detection was switched off for an hour
    read('cam')
    assert 'cam' not in silent_camera.state.live_detection_retry_after


def test_a_retry_that_is_due_does_not_report_the_camera_as_back(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.camera_health as camera_health
    import app.state as state

    sent: list[str] = []
    monkeypatch.setattr(camera_health, '_submit_camera_notification', lambda _id, _name, kind: sent.append(kind))
    monkeypatch.setattr(state, 'cameras_config', [{'id': 'cam', 'name': 'Cam'}])
    state._camera_health_state['cam'] = {
        'online': False, 'offline_since': time.time() - 600, 'offline_notified': True,
        'recovery_notified': False, 'recovery_pending': False,
    }
    state.live_detection_retry_after['cam'] = time.time() - 1
    camera_health._check_cameras_health()
    assert state._camera_health_state['cam']['online'] is False
    assert sent == []

    state.live_detection_retry_after.pop('cam')  # what a delivered frame does
    camera_health._check_cameras_health()
    assert state._camera_health_state['cam']['online'] is True
    assert sent == ['recovery']


# --- a full drive ------------------------------------------------------------

def _add_recordings(database, folder, *, count: int, age_days: float, saved: bool = False) -> list:
    folder.mkdir(parents=True, exist_ok=True)
    paths = []
    with database.connect() as db:
        for index in range(count):
            started = (datetime.now(UTC) - timedelta(days=age_days, minutes=-index)).isoformat()
            path = folder / f'clip-{age_days}-{saved}-{index}.mp4'
            path.write_bytes(b'x' * 1000)
            paths.append(path)
            db.execute(
                'INSERT INTO recordings (camera_id, started_at, ended_at, duration_seconds, file_path, '
                "source, trigger_type, created_at, is_saved) VALUES ('c', ?, ?, 1, ?, 'camera', 'motion', ?, ?)",
                (started, started, str(path), started, int(saved)),
            )
    return paths


def test_almost_full_drive_deletes_only_the_oldest_unsaved_recordings(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.backup as backup
    import app.state as state

    folder = state.recording_service.recordings_dir
    saved = _add_recordings(state.database, folder, count=2, age_days=5, saved=True)
    old = _add_recordings(state.database, folder, count=5, age_days=3)
    new = _add_recordings(state.database, folder, count=2, age_days=0)

    monkeypatch.setattr(backup, 'free_space_shortfall', lambda _path: 0)
    assert backup.purge_recordings_by_policy()['purged'] == 0
    monkeypatch.setattr(backup, 'free_space_shortfall', lambda _path: 2500)
    assert backup.purge_recordings_by_policy(force=True)['purged'] == 0
    assert backup.purge_recordings_by_policy()['purged'] == 3
    assert [path.exists() for path in old] == [False, False, False, True, True]
    monkeypatch.setattr(backup, 'free_space_shortfall', lambda _path: 10 ** 9)
    assert backup.purge_recordings_by_policy()['purged'] == 2
    assert all(path.exists() for path in saved + new)


def test_almost_full_drive_leaves_recordings_on_another_drive(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.db.recordings as recordings_db
    import app.state as state

    folder = state.recording_service.recordings_dir
    paths = _add_recordings(state.database, folder, count=3, age_days=3)
    real_stat = os.stat
    monkeypatch.setattr(recordings_db, 'os', types.SimpleNamespace(
        stat=lambda path: types.SimpleNamespace(st_dev=1) if str(path) == str(folder) else real_stat(path),
    ))
    state.database.purge_oldest_recordings_to_free(
        10 ** 9, drive=folder, _linked_event_ids=[], _on_purged_batch=lambda _rows: pytest.fail('deleted a recording'),
    )
    assert all(path.exists() for path in paths)


def test_free_space_reserve_is_a_small_share_of_the_drive(monkeypatch):
    import app.backup as backup

    gb = 1024 ** 3

    def shortfall(total, free):
        monkeypatch.setattr(
            'app.storage_metrics.volume_usage', lambda _path: {'total_bytes': total, 'free_bytes': free},
        )
        return backup.free_space_shortfall('/recordings')

    assert shortfall(4000 * gb, 3 * gb) == 0
    assert shortfall(4000 * gb, 1 * gb) == 1 * gb
    assert shortfall(20 * gb, 0) == 1 * gb
    monkeypatch.setattr('app.storage_metrics.volume_usage', lambda _path: None)
    assert backup.free_space_shortfall('/recordings') == 0


def test_retention_makes_room_for_itself_on_a_completely_full_drive(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.backup as backup
    import app.state as state

    service = state.recording_service
    segment = service.prebuffer_dir / 'cam' / 'segment-1.mp4'
    segment.parent.mkdir(parents=True)
    segment.write_bytes(b'x' * 1000)
    [expired] = _add_recordings(state.database, service.recordings_dir, count=1, age_days=60)
    real_purge = state.database.purge_recordings

    def purge(**kwargs):
        if segment.exists():
            error = sqlite3.OperationalError('database or disk is full')
            error.sqlite_errorcode = sqlite3.SQLITE_FULL
            raise error
        return real_purge(**kwargs)

    monkeypatch.setattr(state.database, 'purge_recordings', purge)
    assert backup.purge_recordings_by_policy()['purged'] == 1
    assert not expired.exists()


def test_other_database_errors_do_not_cost_the_rolling_segments(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.backup as backup
    import app.state as state

    def locked(**_kwargs):
        error = sqlite3.OperationalError('database is locked')
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY
        raise error

    monkeypatch.setattr(state.database, 'purge_recordings', locked)
    monkeypatch.setattr(state.recording_service, 'release_scratch_space', lambda: pytest.fail('deleted segments'))
    with pytest.raises(sqlite3.OperationalError):
        backup.purge_recordings_by_policy()


def test_retention_still_runs_when_database_maintenance_fails(tmp_path, monkeypatch):
    from app.database import EventDatabase

    database = EventDatabase(str(tmp_path / 'events.db'))
    cleaned = threading.Event()

    def full():
        raise sqlite3.OperationalError('database or disk is full')

    monkeypatch.setattr(database, 'maintain', full)
    waits = iter([False])
    database._maintenance_stop = types.SimpleNamespace(
        clear=lambda: None, set=lambda: None, wait=lambda _seconds: next(waits, True),
    )
    database.start_maintenance(callback=cleaned.set)
    assert cleaned.wait(5)


# --- the clock is set back ----------------------------------------------------

def test_clock_watch_reports_only_a_real_step_back(monkeypatch):
    import app.clock_step as clock_step

    wall, mono = [5000.0], [100.0]
    monkeypatch.setattr(clock_step, 'time', types.SimpleNamespace(time=lambda: wall[0], monotonic=lambda: mono[0]))
    watch = clock_step.ClockStepWatch()
    wall[0] += 10
    mono[0] += 10
    assert watch.seconds_set_back() == 0
    wall[0] -= 1  # a small correction
    assert watch.seconds_set_back() == 0
    wall[0] += 7200
    assert watch.seconds_set_back() == 0
    wall[0] -= 7200
    assert watch.seconds_set_back() == 7200
    assert watch.seconds_set_back() == 0


def test_detection_carries_on_after_the_clock_is_set_back(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.clock_step as clock_step
    import app.sound_monitor as sound_monitor
    import app.state as state

    monkeypatch.setattr(sound_monitor, 'apply_sound_settings', lambda: None)
    monkeypatch.setattr(state, 'cameras_config', [{'id': 'cam', 'name': 'Cam'}])
    now = time.time()
    ahead = now + 7200
    service = state.recording_service
    frame = service.frames_dir / 'cam' / 'latest.jpg'
    kept = service.prebuffer_dir / 'cam' / 'segment-kept.mp4'
    future = service.prebuffer_dir / 'cam' / 'segment-future.mp4'
    for path, stamp in ((frame, ahead), (future, ahead), (kept, now - 5)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'x')
        os.utime(path, (stamp, stamp))
    state.live_detection_last_checked['cam'] = ahead
    state.face_detection_last_checked['cam'] = ahead
    state.live_detection_retry_after['cam'] = ahead + 15
    state._camera_health_state['cam'] = {'online': False, 'offline_since': ahead - 30}
    state.live_event_presence['cam'] = {'person': {'high': 1, 'last_seen': ahead}}
    state._object_tracks['cam'] = {'tracks': [{'id': 7}], 'next_id': 8}
    session = {'capture_deadline_ts': ahead + 10}
    state.active_rtsp_recordings['cam'] = session

    clock_step.recover_from_clock_step(7200)

    assert 'cam' not in state.live_detection_last_checked
    assert 'cam' not in state.face_detection_last_checked
    assert state.live_detection_retry_after['cam'] == pytest.approx(now + 15)
    assert state._camera_health_state['cam']['offline_since'] == pytest.approx(now - 30)
    assert state.live_event_presence['cam']['person']['last_seen'] == pytest.approx(now)
    assert state._object_tracks['cam']['tracks'] == []
    assert state._object_tracks['cam']['next_id'] == 8
    assert session['capture_deadline_ts'] <= time.time()
    assert not frame.exists() and not future.exists()
    assert kept.exists()


def test_live_monitor_recovers_from_a_clock_step(monkeypatch):
    import app.live_monitor as live_monitor

    stop = threading.Event()
    recovered = []

    def recover(seconds):
        recovered.append(seconds)
        stop.set()

    monkeypatch.setattr(live_monitor._state, 'live_alert_monitor_stop', stop)
    monkeypatch.setattr(live_monitor, 'ClockStepWatch', lambda: types.SimpleNamespace(seconds_set_back=lambda: 60.0))
    monkeypatch.setattr(live_monitor, 'recover_from_clock_step', recover)
    monkeypatch.setattr(live_monitor, 'run_live_alert_monitor_once', lambda _settings: None)
    monkeypatch.setattr(live_monitor, '_check_cameras_health', stop.set)
    live_monitor.live_alert_monitor_loop()
    assert recovered == [60.0]


def test_a_cooldown_from_before_the_clock_change_has_passed():
    from app.behaviour import cooldown_passed

    assert cooldown_passed(10_000.0, 2_800.0, 120)
    assert not cooldown_passed(2_800.0, 2_810.0, 120)
    assert cooldown_passed(2_800.0, 2_920.0, 120)


# --- logs and records nobody deletes -------------------------------------------

def test_running_ingest_log_is_trimmed_while_ffmpeg_keeps_writing(tmp_path, monkeypatch):
    """A fake ffmpeg that reports a damaged frame over and over, never exiting."""
    import app.recordings as recordings

    service = recordings.RecordingService({'storage': {'recordings_dir': str(tmp_path / 'rec')}, 'recording': {}})
    fake = tmp_path / 'ffmpeg'
    fake.write_text('#!/bin/sh\nwhile :; do echo "error while decoding MB 15 6" >&2; sleep 0.001; done\n')
    fake.chmod(0o755)
    clock = types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=lambda _seconds: time.sleep(0.02))
    monkeypatch.setattr(recordings, 'time', clock)
    monkeypatch.setattr(recordings, 'stream_frame_stats_supported', lambda _ffmpeg: False)
    monkeypatch.setattr(service, 'INGEST_LOG_MAX_BYTES', 2000)
    trims = []
    real_truncate = os.truncate

    def truncate(path, size):
        trims.append(os.path.getsize(path))
        real_truncate(path, size)

    monkeypatch.setattr(recordings.os, 'truncate', truncate)
    stop = threading.Event()
    worker_state = {'camera_id': 'cam', 'buffer_seconds': 15}
    worker = threading.Thread(
        target=service._prebuffer_ingest_loop, args=('cam', 'rtsp://x/y', str(fake), worker_state, stop), daemon=True,
    )
    worker.start()
    try:
        deadline = time.monotonic() + 15
        while len(trims) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        content = open(worker_state['ingest_log'], 'rb').read()
    finally:
        stop.set()
        worker.join(10)
    assert len(trims) >= 3
    # Each trim starts the file again; without append mode ffmpeg would carry
    # on at its old position and leave a hole of NUL bytes in front.
    assert b'\0' not in content
    assert max(trims) < 3 * min(trims)


def test_blocked_sign_in_attempts_cannot_fill_the_audit_log(tmp_path, monkeypatch):
    app, database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    try:
        _setup_admin(LocalClient(base_url))
        client = LocalClient(base_url)
        statuses = []
        for _ in range(12):
            client.request('/login')
            statuses.append(client.request(
                '/login', method='POST', follow_redirects=False,
                form={'username': 'x' * 50_000, 'password': 'wrong', 'csrf_token': client.cookie('daygle_csrf')},
            )[0])
    finally:
        server.should_exit = True
        thread.join(timeout=5)
    blocked = statuses.count(429)
    assert blocked >= 2
    with sqlite3.connect(database_path) as db:
        rows = db.execute("SELECT resource, length(username) FROM audit_log WHERE action = 'login'").fetchall()
        attempts = db.execute('SELECT max(length(username)) FROM login_attempts').fetchone()[0]
    assert [resource for resource, _ in rows].count('rate_limit') == 1
    assert len(rows) == len(statuses) - blocked + 1
    assert max(length for _, length in rows) <= 256
    assert attempts <= 256


def test_blocked_attempts_are_audited_again_after_a_minute(monkeypatch):
    import app.rate_limiter as rate_limiter

    ticks = [1000.0]
    monkeypatch.setattr(rate_limiter, 'time', types.SimpleNamespace(monotonic=lambda: ticks[0], time=time.time))
    monkeypatch.setattr(
        rate_limiter, 'blocked_attempt_audit_limiter',
        rate_limiter.SlidingWindowRateLimiter(max_requests=1, window_seconds=60),
    )
    audit = rate_limiter.should_audit_blocked_attempt
    assert [audit('login:a'), audit('login:a'), audit('login:b')] == [True, False, True]
    results = []
    for _ in range(12):  # an attack that never pauses
        ticks[0] += 20
        results.append(audit('login:a'))
    assert results.count(True) == pytest.approx(4, abs=1)
