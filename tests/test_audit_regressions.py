"""Regression tests for the repository audit fixes.

Each test pins one bug fixed during the audit: tolerant reads of corrupt
JSON, compare-and-set review actions, archive validation, RTSP redirect
handling, credential redaction, numeric coercion, AI verdict handling and
state cleanup.
"""
from __future__ import annotations

import importlib
import json
import logging
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.auth import AuthError, AuthService, utc_now
from app.database import EventDatabase


def _db(tmp_path) -> EventDatabase:
    return EventDatabase(str(tmp_path / 'audit.sqlite3'))


# ── Settings / database reads ──────────────────────────────────────────────


def test_get_setting_ignores_corrupt_json(tmp_path):
    db = _db(tmp_path)
    db.set_setting('objects', {'default_mode': 'moving'}, utc_now())
    with db.connect() as conn:
        conn.execute("UPDATE app_settings SET value = '{broken' WHERE key = 'objects'")
    db.invalidate_setting_cache('objects')
    assert db.get_setting('objects') is None


def test_corrupt_details_json_is_read_as_empty_dict(tmp_path):
    db = _db(tmp_path)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO audit_log (created_at, username, action, resource, details, status, immutable) "
            "VALUES (?, 'admin', 'test', 'x', '{bad', 'success', 0)",
            (utc_now(),),
        )
        conn.execute(
            "INSERT INTO camera_diagnostics (created_at, camera_id, camera_name, event_type, severity, message, details) "
            "VALUES (?, 'c1', 'Front', 'test', 'info', 'm', '{bad')",
            (utc_now(),),
        )
        conn.execute(
            "INSERT INTO ai_diagnostics (created_at, camera_id, camera_name, event_type, severity, message, details) "
            "VALUES (?, 'c1', 'Front', 'test', 'info', 'm', '{bad')",
            (utc_now(),),
        )
    assert db.list_audit_logs(limit=10)[0]['details'] == {}
    assert db.list_camera_diagnostics(limit=10)[0]['details'] == {}
    assert db.list_ai_diagnostics(limit=10)[0]['details'] == {}


def test_deep_merge_null_section_keeps_defaults(tmp_path, monkeypatch):
    config_file = tmp_path / 'config.yaml'
    config_file.write_text('server:\n', encoding='utf-8')
    monkeypatch.setenv('DAYGLE_CONFIG', str(config_file))
    settings = importlib.import_module('app.settings')
    loaded = settings.load_settings(str(config_file))
    assert isinstance(loaded['server'], dict)
    assert loaded['server']['host'] == '0.0.0.0'


# ── Auth / users ───────────────────────────────────────────────────────────


@pytest.mark.parametrize('kwargs', [
    {'username': None, 'password': 'Abcdef1!'},
    {'username': 'bob', 'password': None},
    {'username': 'bob', 'password': 'Abcdef1!', 'role': 1},
    {'username': 'bob', 'password': 'Abcdef1!', 'first_name': 123},
    {'username': 'bob', 'password': 'Abcdef1!', 'last_name': ['x']},
])
def test_create_user_rejects_non_string_fields(tmp_path, kwargs):
    auth = AuthService(str(tmp_path / 'auth.sqlite3'), {'enabled': True})
    with pytest.raises(AuthError):
        auth.create_user(**kwargs)


def test_redaction_treats_auth_disabled_request_as_admin(monkeypatch):
    deps = importlib.import_module('app.deps')
    monkeypatch.setattr(deps, 'effective_email_alert_settings', lambda: {'host': 'smtp', 'password': 'secret'})
    monkeypatch.setattr(deps, 'get_auth_enabled', lambda _request: False)
    request = SimpleNamespace(state=SimpleNamespace())
    assert deps.get_redacted_email_alert_settings(request)['password'] == 'secret'


def test_redaction_strips_password_for_anonymous_request_with_auth_enabled(monkeypatch):
    deps = importlib.import_module('app.deps')
    monkeypatch.setattr(deps, 'effective_email_alert_settings', lambda: {'host': 'smtp', 'password': 'secret'})
    monkeypatch.setattr(deps, 'get_auth_enabled', lambda _request: True)
    request = SimpleNamespace(state=SimpleNamespace())
    assert 'password' not in deps.get_redacted_email_alert_settings(request)


# ── Unknown faces ──────────────────────────────────────────────────────────


def test_dismiss_unknown_face_is_compare_and_set(tmp_path):
    db = _db(tmp_path)
    face_id = db.store_unknown_face(camera_id='c1', embedding=b'x', dim=1, model='m')
    assert db.dismiss_unknown_face(face_id) is True
    assert db.dismiss_unknown_face(face_id) is False
    assert db.get_unknown_face(face_id)['status'] == 'dismissed'


# ── Backup archive validation ──────────────────────────────────────────────


def _write_zip(path: Path, members: dict[str, bytes]) -> Path:
    with zipfile.ZipFile(path, 'w') as archive:
        for name, data in members.items():
            archive.writestr(name, data)
    return path


def test_full_backup_rejects_conflicting_file_and_parent_paths(tmp_path):
    backup = importlib.import_module('app.backup')
    manifest = json.dumps({'format': backup.FULL_BACKUP_FORMAT, 'version': backup.FULL_BACKUP_VERSION}).encode()
    archive = _write_zip(tmp_path / 'conflict.zip', {
        'manifest.json': manifest,
        'database/app.sqlite3': b'db',
        'recordings/a': b'file',
        'recordings/a/b.mp4': b'child',
    })
    with pytest.raises(HTTPException) as error:
        backup._validate_full_backup_archive(archive)
    assert error.value.status_code == 400
    assert 'conflicting' in error.value.detail


def test_full_backup_rejects_encrypted_member(tmp_path):
    backup = importlib.import_module('app.backup')
    manifest = json.dumps({'format': backup.FULL_BACKUP_FORMAT, 'version': backup.FULL_BACKUP_VERSION}).encode()
    archive = _write_zip(tmp_path / 'encrypted.zip', {
        'manifest.json': manifest,
        'database/app.sqlite3': b'db',
    })
    # Set the general-purpose encryption bit in the central directory entry
    # (that is where zipfile reads flag_bits from).
    raw = bytearray(archive.read_bytes())
    pos = raw.find(b'PK\x01\x02')
    while pos != -1:
        name_len = int.from_bytes(raw[pos + 28:pos + 30], 'little')
        name = bytes(raw[pos + 46:pos + 46 + name_len])
        if name == b'database/app.sqlite3':
            raw[pos + 8] |= 0x1
            break
        pos = raw.find(b'PK\x01\x02', pos + 4)
    archive.write_bytes(bytes(raw))
    with pytest.raises(HTTPException) as error:
        backup._validate_full_backup_archive(archive)
    assert error.value.status_code == 400


# ── RTSP broker / redaction ────────────────────────────────────────────────


def test_rtsp_redirect_policy_blocks_second_cross_authority_location():
    broker_mod = importlib.import_module('app.rtsp_broker')
    broker = broker_mod.RtspBroker('rtsp://cam.local:554/stream')
    try:
        message = (
            b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
            b'Location: rtsp://cam.local/live\r\n'
            b'Location: rtsp://evil.internal/steal\r\n\r\n'
        )
        assert broker._apply_redirect_policy(message) is None
    finally:
        broker.close()


def test_rtsp_redirect_policy_rewrites_same_authority_and_keeps_crlf():
    broker_mod = importlib.import_module('app.rtsp_broker')
    broker = broker_mod.RtspBroker('rtsp://cam.local:554/stream')
    try:
        message = (
            b'RTSP/1.0 302 Found\r\nCSeq: 1\r\n'
            b'Location: rtsp://cam.local/live\\1\r\n\r\n'
        )
        result = broker._apply_redirect_policy(message)
        assert result is not None
        assert b'cam.local' not in result
        assert b'Location: rtsp://127.0.0.1:' in result
        assert result.endswith(b'\r\n\r\n')
        assert b'/live\\1\r\n\r\n' in result
    finally:
        broker.close()


@pytest.mark.parametrize(('raw', 'expected'), [
    ('rtsp://admin:p@ssw0rd@192.168.1.10:554/live', 'rtsp://admin:***@192.168.1.10:554/live'),
    ('RTSP://:secret@cam.local/stream', 'RTSP://:***@cam.local/stream'),
    ('rtsps://user:pass@cam.local/live', 'rtsps://user:***@cam.local/live'),
    # A ':' in the password must not be kept as part of the username.
    ('rtsp://admin:secret:tail@camera/live', 'rtsp://admin:***@camera/live'),
    ('rtsp://admin:se:cr@et@camera/live', 'rtsp://admin:***@camera/live'),
    ('ffmpeg: rtsp://admin:a:b@cam:554/x failed', 'ffmpeg: rtsp://admin:***@cam:554/x failed'),
    ('rtsp://cam.local/live', 'rtsp://cam.local/live'),
    # Every scheme a camera may use, not only rtsp.
    ('Error opening input file http://user:pass@cam/video.', 'Error opening input file http://user:***@cam/video.'),
    ('rtmp://user:p@ss@cam/live', 'rtmp://user:***@cam/live'),
    # Passwords given as URL parameters.
    ('srt://cam:9000?passphrase=secret&mode=caller', 'srt://cam:9000?passphrase=***&mode=caller'),
    ('http://cam/flv?user=admin&password=secret', 'http://cam/flv?user=admin&password=***'),
    ('rtsp://cam/user=admin_password=secret_channel=1.sdp', 'rtsp://cam/user=admin_password=***'),
])
def test_redact_stream_credentials(raw, expected):
    recordings = importlib.import_module('app.recordings')
    assert recordings.RecordingService.redact_stream_credentials(raw) == expected


def test_stream_url_change_summary_hides_credentials_of_any_scheme():
    service = importlib.import_module('app.recordings').RecordingService
    assert service._url_diff_summary('http://u:old@cam/a', 'http://u:new@cam/a') == '(credentials-only change)'
    summary = service._url_diff_summary('srt://cam:1?passphrase=old', 'srt://cam:2?passphrase=new')
    assert summary == 'srt://cam:1?passphrase=*** -> srt://cam:2?passphrase=***'


def test_first_error_line_redacts_before_shortening():
    service_class = importlib.import_module('app.recordings').RecordingService
    service = service_class.__new__(service_class)
    prefix = 'Error opening input: '
    # The 500-character cut falls inside the password.
    line = f"{prefix}{'x' * (500 - len(prefix) - len('rtsp://admin:sec'))}rtsp://admin:secret@cam/live"
    result = service._first_error_line(line)
    assert ':sec' not in result
    assert 'rtsp://admin:***' in result


# ── Detection state / camera config / zones ────────────────────────────────


def test_confirm_motion_detections_clears_streak_when_disabled():
    detection_state = importlib.import_module('app.detection_state')
    camera_id = 'audit-streak-camera'
    detections = [{'label': 'motion', 'zone_id': 'z1'}]
    try:
        assert detection_state.confirm_motion_detections(camera_id, detections, required_frames=2) == []
        assert detection_state.confirm_motion_detections(camera_id, detections, required_frames=1) == detections
        # A stale streak from before confirmation was disabled must not confirm
        # the very next sample.
        assert detection_state.confirm_motion_detections(camera_id, detections, required_frames=2) == []
    finally:
        detection_state.confirm_motion_detections(camera_id, [], required_frames=1)


def test_normalize_camera_settings_tolerates_malformed_numbers():
    camera_config = importlib.import_module('app.camera_config')
    normalized = camera_config.normalize_camera_settings({
        'id': 'c1', 'name': 'Front',
        'width': 'wide', 'height': None, 'fps': 'fast', 'stale_frame_grabs': 'many',
    })
    assert normalized['width'] == 1280
    assert normalized['height'] == 720
    assert normalized['fps'] is None
    assert normalized['stale_frame_grabs'] is None
    assert camera_config.normalize_camera_settings({'width': '-5', 'height': '0'})['width'] == 1280
    assert camera_config.normalize_camera_settings({'width': '-5', 'height': '0'})['height'] == 720


def test_zone_ignore_areas_match_label_aliases():
    schema = importlib.import_module('app.zone_schema')
    geometry = importlib.import_module('app.zone_geometry')
    areas = schema.normalize_zone_ignore_areas({
        'ignore_areas': [{'label': 'Human', 'x': 0.1, 'y': 0.1, 'width': 0.2, 'height': 0.2}],
    })
    assert areas[0]['label'] == 'person'
    zone = {'ignore_areas': areas}
    detection = {'label': 'human', 'box': {'x': 0.15, 'y': 0.15, 'width': 0.05, 'height': 0.05}}
    assert geometry._in_ignore_area(detection, zone) is True


# ── AI verdicts ────────────────────────────────────────────────────────────


def test_ai_tag_unsure_verdict_keeps_term_but_is_not_confirmed(monkeypatch):
    av = importlib.import_module('app.ai_verification')
    tags = importlib.import_module('app.ai_tag_alerts')
    monkeypatch.setattr(av, '_read_snapshot', lambda _event: b'jpeg')
    monkeypatch.setattr(av, 'effective_ai_verification_settings', lambda: dict(av.DEFAULT_AI_VERIFICATION_SETTINGS))
    monkeypatch.setattr(av.VisionVerifier, 'ask', lambda *_a, **_kw: ('unsure', 'unclear'))
    cache: dict = {}
    terms, verdicts = tags._confirm_terms({'id': 1, 'detections': []}, ['cat'], 'Front', cache)
    assert terms == ['cat']
    assert verdicts == set()


def test_reopen_rejected_skips_group_confirmed_detector_label(monkeypatch):
    av = importlib.import_module('app.ai_verification')
    presence = importlib.import_module('app.event_presence')
    captured: list[set[str]] = []
    monkeypatch.setattr(presence, 'reopen_rejected', lambda _cam, labels, **_kw: captured.append(set(labels)) or set())
    triggered = [
        {'label': 'bird', 'ai_verify': True, 'ai_verify_label': 'animal'},
        {'label': 'person', 'ai_verify': True},
    ]
    kept = [
        {'label': 'cat', 'detector_label': 'bird', 'ai_verify': True, 'ai_verify_label': 'animal'},
    ]
    av._reopen_rejected('c1', triggered, kept, {'id': 1, 'recording_id': None})
    assert captured == [{'person'}]


# ── Integrations / runtime state ───────────────────────────────────────────


def test_ollama_release_check_failure_clears_stale_release():
    ollama = importlib.import_module('app.ollama_manager')

    class FailingUpdates:
        def latest_version(self):
            raise RuntimeError('network down')

        def release_checksums(self, _version):
            return {}

    manager = ollama.OllamaManager(
        updates=FailingUpdates(), asset_name='ollama-linux-amd64.tgz',
        in_container=False, is_root=False, which=lambda _name: None,
    )
    manager._release = {'latest_version': '9.9.9', 'sha256': 'abc', 'checked_at': 'old', 'error': None}
    manager._check_release()
    assert manager._release['latest_version'] is None
    assert manager._release['sha256'] is None
    assert manager._release['error']


def test_cloudflare_resolution_ignores_process_env_when_environ_is_empty(monkeypatch):
    cloudflare = importlib.import_module('app.cloudflare_tunnel')
    monkeypatch.setenv(cloudflare.CLOUDFLARED_TOKEN_ENV, 'leaked-token')
    resolved = cloudflare.resolve_cloudflare_tunnel_settings({}, {}, {})
    assert resolved.token is None


def test_ptz_dispatch_resets_busy_when_submit_fails(monkeypatch):
    ptz = importlib.import_module('app.ptz_tracking')
    monkeypatch.setattr(ptz, '_get_executor', lambda: (_ for _ in ()).throw(RuntimeError('pool closed')))
    state = ptz._CameraState()
    with pytest.raises(RuntimeError):
        ptz._dispatch('audit-cam', state, lambda: None, 'pan')
    assert state.busy is False


def test_app_log_parse_entry_handles_out_of_range_timestamp():
    app_log = importlib.import_module('app.api.app_log_router')
    entry = app_log._parse_entry({'__REALTIME_TIMESTAMP': '9' * 40, 'MESSAGE': 'hello'})
    assert entry['timestamp'] == ''
    assert entry['message'] == 'hello'


# ── Additional audit follow-ups ────────────────────────────────────────────


def test_create_user_treats_null_optional_profile_fields_as_empty(tmp_path):
    auth = AuthService(str(tmp_path / 'auth.sqlite3'), {'enabled': True})
    user = auth.create_user(
        'nullfields', 'Abcdef1!', role='viewer',
        first_name=None, last_name=None, email=None,  # type: ignore[arg-type]
    )
    assert user['first_name'] == ''
    assert user['last_name'] == ''
    assert user['email'] == ''


def test_corrupt_setting_warns_only_once(tmp_path, caplog):
    db = _db(tmp_path)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO app_settings (key, value, updated_at) VALUES ('objects', '{bad', ?)",
            (utc_now(),),
        )
    with caplog.at_level(logging.WARNING, logger='daygle.ai.storage'):
        assert db.get_setting('objects') is None
        assert db.get_setting('objects') is None
    warnings = [record for record in caplog.records if 'corrupt JSON' in record.getMessage()]
    assert len(warnings) == 1


def test_drain_chunk_list_advances_past_missing_and_empty_entries(tmp_path):
    recordings = importlib.import_module('app.recordings')
    service = recordings.RecordingService.__new__(recordings.RecordingService)
    chunks = tmp_path / 'chunks'
    chunks.mkdir()
    good = chunks / 'good.mp4'
    good.write_bytes(b'video')
    list_file = tmp_path / 'chunks.txt'
    list_file.write_text('missing.mp4\n\ngood.mp4\n', encoding='utf-8')
    completed: list[tuple[str, Path]] = []
    seen = service._drain_chunk_list(
        'cam', chunks, list_file, 0, lambda key, path: completed.append((key, path)),
    )
    assert seen == 3
    assert completed == [('cam', good)]
    # A later call starts after the entries already seen.
    assert service._drain_chunk_list('cam', chunks, list_file, seen, lambda *_: completed.append(('again', good))) == 3
    assert completed == [('cam', good)]


def test_camera_cleanup_clears_added_runtime_state():
    lifecycle = importlib.import_module('app.camera_lifecycle')
    state = importlib.import_module('app.state')
    cam = 'audit-cleanup-camera'
    state._camera_motion_state[cam] = {'level': 1}
    state.face_detection_last_checked[cam] = 1.0
    state.last_rtsp_capture_end[cam] = 2.0
    state.last_rtsp_capture_capped[cam] = True
    state._frame_motion_ingest_window[cam] = 3.0
    try:
        lifecycle._cleanup_camera_runtime_state({cam})
        assert cam not in state._camera_motion_state
        assert cam not in state.face_detection_last_checked
        assert cam not in state.last_rtsp_capture_end
        assert cam not in state.last_rtsp_capture_capped
        assert cam not in state._frame_motion_ingest_window
    finally:
        for mapping in (state._camera_motion_state, state.face_detection_last_checked,
                        state.last_rtsp_capture_end, state.last_rtsp_capture_capped,
                        state._frame_motion_ingest_window):
            mapping.pop(cam, None)


def test_extend_recording_tolerates_malformed_numeric_config():
    ext = importlib.import_module('app.recording_extension')
    result = ext.extend_active_rtsp_recording(
        camera_id='audit-no-session-camera',
        event_time='2026-01-01T00:00:00+00:00',
        recording_config={'extension_step_seconds': 'bad', 'post_event_seconds': 'bad'},
    )
    assert result is None


# ── Settings that never passed the validator ───────────────────────────────


@pytest.mark.parametrize('bad', ['junk', None, [], float('nan'), float('inf')])
def test_malformed_live_numbers_fall_back_instead_of_stopping_detection(bad):
    from app import detection_history, live_monitor

    for key, default in (('motion_pixel_threshold', 30), ('motion_gate_fraction', 0.005),
                         ('motion_scale_fraction', 0.03), ('motion_background_alpha', 0.05)):
        assert live_monitor._parse_motion_override(bad, default, key) == default
    assert live_monitor._bounded_live_number({'motion_frame_width': bad}, 'motion_frame_width', 160, 40, 640) == 160
    detection_history.record_live_detection_history('cam', [], live_config={'detection_history_minutes': bad})


def test_int_setting_survives_infinity():
    from app.api.utility_router import _int_setting

    assert _int_setting(float('inf'), 7) == 7


# ── Camera removal and bulk save ───────────────────────────────────────────


def test_removed_camera_leaves_no_near_miss_or_second_look_state(monkeypatch):
    from app import ai_near_miss, second_look

    monkeypatch.setattr(ai_near_miss, '_entries', {'gone': [{}], 'kept': [{}]})
    monkeypatch.setattr(ai_near_miss, '_last_submit', {'gone': 1.0, 'kept': 1.0})
    monkeypatch.setattr(second_look, '_failed', {'gone': [], 'kept': []})
    importlib.import_module('app.camera_lifecycle')._cleanup_camera_runtime_state({'gone'})
    assert set(ai_near_miss._entries) == set(ai_near_miss._last_submit) == set(second_look._failed) == {'kept'}


def test_bulk_camera_save_reads_the_current_settings_inside_the_write_lock(monkeypatch):
    from app.api import cameras_router

    state = importlib.import_module('app.state')

    class Checked(Exception):
        pass

    def validate(_payload):
        assert state._cameras_config_write_lock.locked()
        raise Checked

    monkeypatch.setattr(cameras_router, 'validate_cameras_settings', validate)
    with pytest.raises(Checked):
        cameras_router._persist_and_apply_cameras([], None, None)
    assert not state._cameras_config_write_lock.locked()
