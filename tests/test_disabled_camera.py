"""The power button on the Cameras page: a camera that is switched off really stops
(stream, recording, sound, offline notices). That the choice is saved is covered
in test_viewer_access.py, which has a running server."""
from __future__ import annotations

import importlib
import threading

import pytest


class _App:
    """The ``app`` modules in use now: other test files reload them, so names
    bound when this file was imported could be stale copies."""

    def __getattr__(self, name):
        return importlib.import_module(f'app.{name}')


app = _App()
SOUND = {'enabled': True, 'rules': [{'class': 'dog_bark', 'enabled': True}]}


def _camera(**extra):
    return {'id': 'gate', 'name': 'Gate', 'backend': 'rtsp', 'stream_url': 'rtsp://127.0.0.1/x',
            'recording': {'continuous': True}, 'detection': {'sound': SOUND}, **extra}


class _Service:
    """Recording service with one running camera; records what is called."""

    def __init__(self):
        self.running = {'gate'}
        self.calls = []

    def has_camera_workers(self, camera_id):
        return camera_id in self.running

    def stop_camera_workers(self, camera_id):
        self.calls.append('stop_camera_workers')
        self.running.discard(camera_id)

    def __getattr__(self, name):
        if name.startswith('__'):
            raise AttributeError(name)
        return lambda *_args, **_kwargs: self.calls.append(name)


@pytest.fixture
def service(monkeypatch):
    fake = _Service()
    monkeypatch.setattr(app.state, 'recording_service', fake)
    monkeypatch.setattr(app.state, 'cameras_config', [_camera(enabled=False)])
    monkeypatch.setattr(app.state, 'live_detection_status', {})
    return fake


@pytest.mark.parametrize(('stored', 'expected'), [({}, True), ({'enabled': None}, True), ({'enabled': 'false'}, False)])
def test_stored_enabled_value_is_read_as_a_boolean(stored, expected):
    from app.camera_config import normalize_camera_settings

    assert normalize_camera_settings({'id': 'gate', 'backend': 'onvif', **stored})['enabled'] is expected


def test_monitor_pass_stops_a_disabled_camera_once(service):
    app.live_monitor.run_live_alert_monitor_once({})
    assert service.calls == ['stop_camera_workers']
    status = app.state.live_detection_status['gate']
    assert (status['state'], status['reason']) == ('skipped', app.camera_lifecycle.DISABLED_CAMERA_REASON)
    app.live_monitor.run_live_alert_monitor_once({})
    assert service.calls == ['stop_camera_workers']


def test_applying_settings_stops_a_disabled_camera(service, monkeypatch):
    monkeypatch.setattr(app.camera_lifecycle, 'create_camera_instances', lambda _settings: {})
    monkeypatch.setattr(app.camera_lifecycle, 'apply_sound_settings', lambda: None)
    for name in ('camera_instances', 'camera'):
        monkeypatch.setattr(app.state, name, getattr(app.state, name))
    app.camera_lifecycle.apply_cameras_settings([_camera(enabled=False)])
    assert 'stop_camera_workers' in service.calls
    assert not service.running


def test_disabled_camera_does_not_listen_for_sounds(service, monkeypatch):
    class NoDetector:
        def __init__(self, *_args, **_kwargs):
            raise AssertionError('started a sound detector')

    monkeypatch.setattr(app.state, '_sound_detectors', {})
    monkeypatch.setattr(app.state, '_sound_statuses', {})
    monkeypatch.setattr(app.sound_monitor, 'SoundDetector', NoDetector)
    app.sound_monitor.apply_sound_settings()
    assert app.state._sound_detectors == {}


def test_live_page_does_not_start_the_ingest_of_a_disabled_camera(service):
    app.live_monitor.queue_live_stream_alerts(None, {}, _camera(enabled=False))
    assert service.calls == []


def test_disabled_camera_is_not_reported_offline(service, monkeypatch):
    monkeypatch.setattr(app.state, '_camera_health_state', {'gate': {'online': False}})

    def report(*_args, **_kwargs):
        raise AssertionError('checked a disabled camera')

    monkeypatch.setattr(app.camera_health, '_update_camera_health', report)
    app.camera_health._check_cameras_health()
    assert app.state._camera_health_state == {}


def test_recording_service_reports_running_workers():
    from app.recordings import RecordingService

    service = RecordingService.__new__(RecordingService)
    service._prebuffer_workers = {}
    service._continuous_workers = {}
    service._shared_continuous = {}
    assert not service.has_camera_workers('gate')
    service._prebuffer_workers[service._camera_key('gate')] = threading.current_thread()
    assert service.has_camera_workers('gate')


def test_a_disabled_camera_never_opens_its_stream():
    camera = app.camera_instance.create_camera(_camera(enabled=False))
    # /api/status asks for this on every Live page poll.
    assert camera.get_frame()['stream_url']
    assert camera._fps_probe_thread is None
    with pytest.raises(RuntimeError, match='disabled'):
        camera._open_capture()
    assert app.camera_instance.create_camera(_camera()).enabled


def test_live_snapshot_of_a_disabled_camera_reads_nothing(service, monkeypatch):
    from fastapi import HTTPException

    router = importlib.import_module('app.api.live_router')
    monkeypatch.setattr(router, 'require_user', lambda _request: None)

    def read(*_args, **_kwargs):
        raise AssertionError('read a picture from a disabled camera')

    monkeypatch.setattr(router.direct_frames, 'read', read)
    with pytest.raises(HTTPException) as error:
        router.live_snapshot(None, camera_id='gate', width=None, recording_service=service)
    assert (error.value.status_code, error.value.detail) == (503, 'Camera is disabled.')
    assert service.calls == []
