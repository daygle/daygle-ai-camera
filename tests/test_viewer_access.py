"""What a viewer account may read and change (app.auth_gates, app.camera_config)."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from app import ai_search
from app.alert_recipients import filter_inactive_push_topics, resolve_email_recipients
from app.camera_config import viewer_camera_settings
from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

VIEWER_WRITES = {
    '/api/profile', '/api/profile/password',
    '/api/events/{event_id}/false-positive', '/api/recordings/{recording_id}/false-positive',
}


@pytest.fixture
def clients(tmp_path, monkeypatch):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    admin, viewer = LocalClient(base_url), LocalClient(base_url)
    try:
        _setup_admin(admin)
        admin_headers = {'X-CSRF-Token': _login(admin)}
        assert admin.request('/api/users', 'POST', headers=admin_headers, json_body={
            'username': 'watcher', 'password': 'Viewer123!', 'role': 'viewer',
        })[0] == 200
        viewer_headers = {'X-CSRF-Token': _login(viewer, 'watcher', 'Viewer123!')}
        yield admin, admin_headers, viewer, viewer_headers
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_a_viewer_can_only_write_to_the_listed_routes(clients):
    _admin, _admin_headers, viewer, headers = clients
    writes = {
        (method.upper(), path)
        for source in Path('app/api').glob('*.py')
        for method, path in re.findall(
            r"@router\.(post|put|patch|delete)\(\s*'(/api/[^']+)'", source.read_text(encoding='utf-8'))
    }
    assert len(writes) > 80
    allowed = set()
    for method, path in sorted(writes):
        # FastAPI checks these two inputs before the route's own admin check.
        url = re.sub(r'\{[^}]+\}', '1', path) + '?source=upload'
        if viewer.request(url, method, json_body={'saved': True}, headers=headers)[0] != 403:
            allowed.add(path)
    assert allowed == VIEWER_WRITES


def test_viewer_camera_settings_leave_out_connection_location_and_recipients():
    rule = {
        'label': 'person', 'email_enabled': True, 'email_recipients': ['boss@example.com'],
        'alert_schedules': [{'push_enabled': True, 'push_recipients': ['user:1']}],
    }
    camera = {
        'id': 'front', 'name': 'Front', 'host': '192.0.2.7', 'port': 554, 'username': 'svc', 'password': 'pw1',
        # Some brands carry the login in the path, which query stripping misses.
        'path': '/user=svc&password=pw2', 'stream_url': 'rtsp://192.0.2.7/user=svc&password=pw2',
        'latitude': -33.8, 'longitude': 151.2, 'added_later': 'pw3',
        'ptz': {'enabled': True}, 'detection': {'zones': [{'object_rules': [rule]}]},
    }
    result = viewer_camera_settings(camera)
    assert result == {
        'id': 'front', 'name': 'Front', 'ptz': {'enabled': True},
        'detection': {'zones': [{'object_rules': [{
            'label': 'person', 'email_enabled': True, 'email_recipients': [],
            'alert_schedules': [{'push_enabled': True, 'push_recipients': []}],
        }]}]},
    }
    assert rule['email_recipients'] == ['boss@example.com']


def test_viewer_settings_reads(clients):
    admin, admin_headers, viewer, _headers = clients
    assert admin.request('/api/settings/alert-email', 'PUT', headers=admin_headers, json_body={
        'enabled': True, 'host': 'mail.private', 'port': 587, 'username': 'mailuser', 'password': 'pw',
        'from_address': 'home@example.com',
    })[0] == 200
    assert viewer.request('/api/settings/alert-email')[2] == {'enabled': True}
    assert admin.request('/api/settings/alert-email')[2]['password'] == 'pw'

    config = viewer.request('/api/config')[2]
    assert config['auth'] == {'enabled': True}
    assert {'cameras', 'live', 'ai'} <= config.keys()
    assert not {'server', 'storage', 'alerts'} & config.keys()
    assert {'server', 'storage', 'alerts'} <= admin.request('/api/config')[2].keys()

    # Playback draws the cat an ``animal`` rule is for, for viewers too.
    assert 'cat' in config['label_groups']['animal']

    # The Android app needs these to receive pushes for a viewer account.
    push = viewer.request('/api/settings/alert-push')[2]
    assert {'server_url', 'topic', 'username', 'user_topic'} <= push.keys()
    assert 'password' not in push

    # No camera is set up: a clear answer, not a server error.
    assert viewer.request('/api/live/snapshot')[0] == 404


def test_no_readable_route_gives_a_viewer_private_settings(clients):
    admin, admin_headers, viewer, _headers = clients
    rule = {'label': 'person', 'enabled': True, 'email_enabled': True, 'email_recipients': ['boss@example.com']}
    camera = {
        'id': 'front', 'name': 'Front', 'host': '127.0.0.77', 'port': 9, 'username': 'camlogin',
        'password': 'campass', 'path': '/user=camlogin&password=campass/live', 'latitude': 12.3456, 'longitude': 65.4321,
        'detection': {'zones': [{
            'name': 'Drive', 'x': 0, 'y': 0, 'width': 1, 'height': 1, 'object_labels': ['person'],
            'object_rules': [{**rule, 'alert_schedules': [{**rule, 'name': 'Always'}]}],
        }]},
    }
    status, _response_headers, body = admin.request(
        '/api/cameras', 'PUT', headers=admin_headers, json_body={'cameras': [camera]})
    assert status == 200, body
    assert 'boss@example.com' in json.dumps(body)
    routes = {
        path for source in Path('app/api').glob('*.py')
        for path in re.findall(r"@router\.get\(\s*'(/api/[^']+)'", source.read_text(encoding='utf-8'))
    }
    assert {'/api/status', '/api/cameras', '/api/config'} <= routes
    leaks = {}
    for path in sorted(routes):
        url = re.sub(r'\{[^}]+\}', '1', path) + '?kind=events'
        status, _response_headers, body = viewer.request(url)
        found = [text for text in ('127.0.0.77', 'camlogin', 'campass', 'boss@example.com', '12.3456')
                 if text in json.dumps(body, default=str)]
        if found:
            leaks[path] = found
    assert leaks == {}


def test_account_changes_a_user_makes_are_audited(clients):
    admin, _admin_headers, viewer, headers = clients
    assert viewer.request('/api/profile', 'PUT', headers=headers, json_body={'theme': 'dark'})[0] == 200
    assert viewer.request('/api/profile/password', 'POST', headers=headers, json_body={
        'current_password': 'Viewer123!', 'new_password': 'Viewer456!',
    })[0] == 200
    assert viewer.request('/api/profile', 'PUT', headers=headers, json_body={
        'username': 'renamed', 'current_password': 'Viewer456!',
    })[0] == 200
    entries = admin.request('/api/audit?resource=profile')[2]['entries']
    details = [json.loads(e['details']) if isinstance(e['details'], str) else e['details'] for e in entries]
    assert [e['username'] for e in entries] == ['watcher', 'watcher']
    assert details == [{'username': 'renamed'}, {'changed': 'password'}]


def test_a_contact_shared_with_an_active_account_keeps_receiving():
    active = {'id': 1, 'is_active': 1, 'email': 'home@example.com', 'ntfy_topic': 'home'}
    disabled = {'id': 2, 'is_active': 0, 'email': 'Home@example.com', 'ntfy_topic': 'home'}
    for entries in (['user:1'], ['home@example.com']):
        assert resolve_email_recipients(entries, [active, disabled]) == ['home@example.com']
        assert resolve_email_recipients(['user:2', 'home@example.com'], [disabled]) == []
    assert filter_inactive_push_topics(['home'], [active, disabled]) == ['home']
    assert filter_inactive_push_topics(['home', 'Home'], [disabled]) == ['Home']


def test_searches_past_the_limit_do_not_wait_for_the_model(monkeypatch):
    calls = []
    monkeypatch.setattr(ai_search, 'effective_ai_verification_settings', lambda: {})
    monkeypatch.setattr(ai_search, 'model_available', lambda _settings: True)
    monkeypatch.setattr(ai_search, 'admin_timezone', lambda: ai_search.UTC)
    monkeypatch.setattr(ai_search, '_cameras', lambda: [])

    class Database:
        def search_event_descriptions(self, **_kwargs):
            return []

    monkeypatch.setattr(ai_search._state, 'database', Database())

    def plan(query, settings, now_utc):
        calls.append(query)
        # Arrives while this one holds a slot.
        if len(calls) < 5:
            nested.append(ai_search.search_events('cat')['interpretation']['interpreted_by'])
        raise RuntimeError('model down')

    nested: list[str] = []
    monkeypatch.setattr(ai_search, 'plan_with_model', plan)
    for _ in range(2):  # a failed search gives its slot back
        calls.clear()
        ai_search.search_events('cat')
        assert len(calls) == 2
    assert set(nested) == {'keywords'}


def test_only_an_admin_sees_ai_error_details(clients):
    admin, _admin_headers, viewer, _headers = clients
    assert viewer.request('/api/status/ai')[0] == 403
    assert admin.request('/api/status/ai')[0] == 200
    # The test server has no model, so the admin is told which file is missing.
    assert 'yolo' in admin.request('/api/status')[2]['ai_error']
    for path in ('/api/status', '/api/live/detection-status'):
        status, _response_headers, payload = viewer.request(path)
        assert status == 200
        assert payload['ai_error'] == 'Detector unavailable.'
        assert '.onnx' not in json.dumps(payload)


def test_a_viewer_is_told_detection_failed_but_not_why():
    from app.detection_status import viewer_detection_status

    failed = {'state': 'error', 'reason': "No such file: '/srv/daygle/model.onnx'", 'ai_error': None}
    assert viewer_detection_status(failed)['reason'] == 'Detection failed.'
    skipped = {'state': 'skipped', 'reason': '/srv/x', 'ai_error': None, 'ai': {'last_detector_error': '/srv/x'}}
    assert '/srv' not in json.dumps(viewer_detection_status(skipped))
    normal = {'state': 'checked', 'reason': 'No matching rule.', 'ai_error': None}
    assert viewer_detection_status(normal) == normal


def test_switching_a_camera_off_and_on_is_saved(clients):
    admin, headers, _viewer, _viewer_headers = clients

    def save(camera):
        status, _response_headers, payload = admin.request(
            '/api/cameras', method='PUT', json_body=[camera], headers=headers)
        assert status == 200, payload
        return payload['cameras'][0]

    assert save({'id': 'gate', 'name': 'Gate', 'backend': 'onvif', 'host': '127.0.0.1'})['enabled'] is True
    assert save({'id': 'gate', 'enabled': False})['enabled'] is False
    # Saving something else about it does not switch it back on.
    assert save({'id': 'gate', 'name': 'Front Gate'})['enabled'] is False
    assert admin.request('/api/config')[2]['cameras'][0]['enabled'] is False
    assert save({'id': 'gate', 'enabled': True})['enabled'] is True
