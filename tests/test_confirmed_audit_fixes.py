"""Regression tests for the bugs confirmed from a repository-wide audit.

Each one was reproduced on the code before its fix. The PTZ off-home and the
dashboard fixes are tested beside the code they belong to.
"""
from __future__ import annotations

import json
import os
import time
import wave
from datetime import UTC, datetime, timedelta

import numpy as np
import pytest
from fastapi import HTTPException

import app.main  # noqa: F401 - wires the shared app modules before they are used below
import app.sound_detector as sound_detector
from app.ai_settings import validate_ai_settings
from app.auth import AuthService
from app.database import EventDatabase
from app.face_recognition import FaceEmbedder, FaceMatcher, embedding_to_bytes
from app.face_recognition_service import FaceRecognitionService
from app.live_detection_reasons import _below_threshold_object_reason
from app.recording_files import sweep_orphaned_recording_artifacts
from app.zone_schema import normalize_monitoring_zones
from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

PASSWORD = 'Str0ng-Pass!'
NOW = '2026-06-06T00:00:00+00:00'


# ── Sessions ──────────────────────────────────────────────────────────────

def _auth(tmp_path):
    auth = AuthService(str(tmp_path / 'auth.sqlite3'), {})
    return auth, int(auth.create_user('alex', PASSWORD, role='admin')['id'])


@pytest.mark.parametrize('column', ['expires_at', 'absolute_expires_at'])
def test_cleanup_reads_old_session_times_without_a_timezone_as_utc(tmp_path, column):
    auth, _ = _auth(tmp_path)
    tokens = [auth.authenticate('alex', PASSWORD, '10.0.0.9')[1] for _ in range(4)]
    now = datetime.now(UTC)
    values = [
        (now + timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S'),
        (now - timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S'),
        'not a time',
        (now + timedelta(minutes=5)).isoformat(),
    ]
    with auth.connect() as db:
        for token, value in zip(tokens, values, strict=True):
            db.execute(f'UPDATE user_sessions SET {column} = ? WHERE session_token = ?', (value, token))
    auth.cleanup_expired_sessions()
    with auth.connect() as db:
        left = {row[0] for row in db.execute('SELECT session_token FROM user_sessions')}
    assert left == {tokens[0], tokens[3]}


def test_startup_keeps_a_valid_old_session(tmp_path):
    auth, _ = _auth(tmp_path)
    token = auth.authenticate('alex', PASSWORD, '10.0.0.9')[1]
    soon = (datetime.now(UTC) + timedelta(minutes=5)).strftime('%Y-%m-%d %H:%M:%S')
    with auth.connect() as db:
        db.execute('UPDATE user_sessions SET expires_at = ?', (soon,))
    auth.init()
    assert auth.get_session(token) is not None


def test_a_username_change_keeps_only_the_session_that_made_it(tmp_path, monkeypatch):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    client, other = LocalClient(base_url), LocalClient(base_url)
    try:
        _setup_admin(client)
        csrf = _login(client)
        _login(other)
        status, _headers, body = client.request(
            '/api/profile', method='PUT', headers={'X-CSRF-Token': csrf},
            json_body={'username': 'renamed', 'current_password': 'Admin123!'},
        )
        assert status == 200, body
        status, _headers, me = client.request('/api/auth/me')
        assert status == 200 and me['user']['username'] == 'renamed'
        assert other.request('/api/auth/me')[0] == 401
    finally:
        server.should_exit = True
        thread.join(timeout=5)


# ── Recordings ────────────────────────────────────────────────────────────

def _recording(database, **fields):
    row = {
        'event_id': None, 'camera_id': 'front', 'started_at': NOW, 'ended_at': NOW, 'duration_seconds': 5,
        'file_path': 'clip.mp4', 'thumbnail_path': None, 'source': 'rtsp', 'created_at': NOW, **fields,
    }
    return database.add_recording(**row)


def test_words_that_only_say_what_started_a_clip_are_not_stored_as_labels(tmp_path):
    database = EventDatabase(str(tmp_path / 'labels.sqlite3'))
    event_id = database.add_event_with_alerts(
        created_at=NOW, source='rtsp', snapshot_path=None, alerts=[],
        detections=[{'label': 'motion', 'confidence': 0.5}],
    )
    recording_id = _recording(database, event_id=event_id, trigger_type='motion', trigger_label='motion')
    assert database.get_recording(recording_id)['labels'] == []
    assert database.add_recording_labels(recording_id, ['Motion', 'cat', 'object']) == 1
    assert database.get_recording(recording_id)['labels'] == ['cat']
    # The clip is still found by the word, through its trigger.
    assert [row['id'] for row in database.list_recordings_page(query='motion')[0]] == [recording_id]
    # An AI tag is the model's description of the picture, not a trigger.
    assert database.add_recording_labels(recording_id, ['human'], source='ai') == 1
    assert database.get_recording(recording_id)['ai_labels'] == ['human']


def test_the_sweep_removes_a_metadata_fallback_once_its_clip_is_unknown(tmp_path):
    old = time.time() - 7200
    names = {kind: f'event_{i}_20260101_000000_000000.mp4' for i, kind in enumerate(('gone', 'known', 'present'))}
    for name in [*(f'{name}.meta.json' for name in names.values()), names['present'], 'notes.meta.json']:
        (tmp_path / name).write_text('{}')
        os.utime(tmp_path / name, (old, old))
    report = sweep_orphaned_recording_artifacts(
        tmp_path, referenced_paths={str(tmp_path / names['known']), str(tmp_path / names['present'])},
    )
    assert report['orphaned_copies'] == report['files_deleted'] == 1
    assert not (tmp_path / f"{names['gone']}.meta.json").exists()
    assert len(list(tmp_path.iterdir())) == 4


# ── Faces ─────────────────────────────────────────────────────────────────

def _face(face_id, name, embedding):
    return {'face_id': face_id, 'person_id': face_id, 'person_name': name, 'dim': 4, 'embedding': embedding}


@pytest.mark.parametrize('bad', [np.nan, np.inf])
def test_a_corrupt_enrolled_face_matches_nobody(bad):
    eye = np.eye(4, dtype=np.float32)
    matcher = FaceMatcher([
        _face(1, 'Corrupt', np.full(4, bad, dtype='<f4').tobytes()),
        _face(2, 'Alex', embedding_to_bytes(eye[0])),
    ])
    assert len(matcher) == 1
    assert matcher.match(eye[0], threshold=0.5).name == 'Alex'
    assert matcher.match(eye[1], threshold=0.5) is None
    assert matcher.match(np.full(4, bad), threshold=0.5) is None


def test_the_embedder_rejects_a_result_that_is_not_a_number(monkeypatch):
    embedder = object.__new__(FaceEmbedder)
    monkeypatch.setattr(FaceEmbedder, 'available', property(lambda _self: True))
    monkeypatch.setattr(FaceEmbedder, 'preprocess', lambda _self, face: face)
    monkeypatch.setattr(FaceEmbedder, '_embed_tensor', lambda _self, _tensor: np.full(4, np.nan))
    with pytest.raises(ValueError, match='not a number'):
        embedder.embed(np.zeros((8, 8, 3)))


def test_a_failed_refresh_keeps_the_enrolled_faces():
    class _Database:
        broken = False

        def load_face_embeddings(self, _model_id):
            if self.broken:
                raise RuntimeError('database is locked')
            return [_face(1, 'Alex', embedding_to_bytes(np.eye(4)[0]))]

    database = _Database()
    service = FaceRecognitionService({'enabled': False}, database)
    generation = service.matcher_generation
    database.broken = True
    service.refresh_matcher()
    assert len(service._matcher) == 1 and service.matcher_generation == generation


# ── Settings ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize('number', ['1e999', '1' + '0' * 400])
@pytest.mark.parametrize('field', [
    'inference_threads', 'max_concurrent_inferences', 'input_size', 'keypoint_count', 'face_keypoint_count',
    'confidence', 'iou_threshold', 'face_confidence',
])
def test_a_number_too_large_for_its_type_is_a_bad_request(field, number):
    _assert_bad_request(field, number)


def test_an_infinite_memory_limit_is_a_bad_request():
    _assert_bad_request('gpu_mem_limit', '1e999')


def _assert_bad_request(field, number):
    with pytest.raises(HTTPException) as caught:
        validate_ai_settings(json.loads(f'{{"{field}": {number}}}'))
    assert caught.value.status_code == 400


@pytest.mark.parametrize('bad', [float('nan'), float('inf')])
def test_zone_values_that_are_not_numbers_fall_back_to_the_default(bad):
    zone = normalize_monitoring_zones([{
        'id': 'z', 'x': bad, 'y': 0, 'width': 0.5, 'height': 0.5,
        'object_rules': [{
            'label': 'person', 'min_confidence': bad, 'max_confidence': bad,
            'min_box_area': bad, 'ai_verify_skip_above': bad,
        }],
    }])[0]
    rule = zone['object_rules'][0]
    assert (zone['x'], zone['width']) == (0.0, 0.5)
    assert (rule['min_confidence'], rule['max_confidence'], rule['min_box_area']) == (0.5, 1.0, None)
    points = [{'x': 0.1, 'y': 0.1}, {'x': 0.4, 'y': 0.1}, {'x': 0.4, 'y': 0.4}, {'x': bad, 'y': 0.4}]
    assert len(normalize_monitoring_zones([{'id': 'z', 'points': points}])[0]['points']) == 3


def test_a_minimum_of_zero_is_not_reported_as_the_default():
    zone = normalize_monitoring_zones([{
        'id': 'z', 'x': 0, 'y': 0, 'width': 1, 'height': 1,
        'object_rules': [{'label': 'person', 'min_confidence': 0.0}],
    }])
    detection = {'label': 'person', 'confidence': 0.3, 'box': {'x': 0.4, 'y': 0.4, 'width': 0.1, 'height': 0.1}}
    assert _below_threshold_object_reason([detection], zone) is None
    zone[0]['object_rules'][0]['min_confidence'] = 0.6
    assert _below_threshold_object_reason([detection], zone)['threshold'] == 0.6
    assert _below_threshold_object_reason([{**detection, 'confidence': float('nan')}], zone) is None


# ── Sound ─────────────────────────────────────────────────────────────────

def _wait_for(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, 'timed out'
        time.sleep(0.01)


def test_an_unexpected_ingest_error_is_reported_and_retried(monkeypatch):
    monkeypatch.setattr(sound_detector._yamnet, 'preload', lambda: None)
    calls = []

    def _provider(_after):
        calls.append(1)
        return [('only one value',)] if len(calls) == 1 else []

    detector = sound_detector.SoundDetector(
        on_detect=lambda *_a, **_k: None, rules=[], source='ingest', audio_segment_provider=_provider,
    )
    waits = []
    real_wait = detector._stop_event.wait
    monkeypatch.setattr(
        detector._stop_event, 'wait', lambda seconds: (waits.append((seconds, detector.status)), real_wait(0.01))[1],
    )
    detector.start()
    try:
        _wait_for(lambda: len(calls) > 2)
        assert waits[0][0] == 5.0 and waits[0][1].startswith('error: ')
        assert detector.running and detector.status == 'listening'
    finally:
        detector.stop()


def test_a_segment_cut_in_half_a_sample_is_still_heard(tmp_path, monkeypatch):
    monkeypatch.setattr(sound_detector._yamnet, 'preload', lambda: None)
    path = tmp_path / 'aud-1.wav'
    with wave.open(str(path), 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sound_detector.SAMPLE_RATE)
        wav.writeframes(b'\x01\x00' * sound_detector.SAMPLE_RATE * 2)
    path.write_bytes(path.read_bytes()[:-1])
    detector = sound_detector.SoundDetector(
        on_detect=lambda *_a, **_k: None, rules=[], source='ingest', sample_duration_seconds=1.0,
        audio_segment_provider=lambda after: [(path, time.time() + 60)] if after < time.time() + 1 else [],
    )
    chunks = []
    monkeypatch.setattr(detector, '_handle_chunk', chunks.append)
    detector.start()
    try:
        _wait_for(lambda: chunks)
        assert detector.status == 'listening'
    finally:
        detector.stop()


def test_a_reload_does_not_use_the_download_a_killed_reload_left(tmp_path, monkeypatch):
    model, class_map = tmp_path / 'yamnet.tflite', tmp_path / 'yamnet.csv'
    monkeypatch.setattr(sound_detector, '_YAMNET_TFLITE_PATH', model)
    monkeypatch.setattr(sound_detector, '_YAMNET_CLASS_MAP_PATH', class_map)
    leftovers = [model.with_suffix('.tflite.update'), class_map.with_suffix('.csv.update')]
    for leftover in leftovers:
        leftover.write_text('old download')
    fetched = []

    def _fetch(_url, target):
        fetched.append(target)
        raise OSError('offline')

    monkeypatch.setattr(sound_detector, 'urlretrieve', _fetch)
    yamnet = type(sound_detector._yamnet)()
    monkeypatch.setattr(yamnet, '_interpreter_class', lambda: object)
    assert yamnet.reload() is False
    assert fetched and not any(leftover.exists() for leftover in leftovers)
