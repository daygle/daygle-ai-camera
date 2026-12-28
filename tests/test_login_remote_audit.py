"""Sign-in and remote-access audit: lockout, guess bursts, backups, proxies."""
from __future__ import annotations

import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from starlette.requests import Request

from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

HOME = '192.168.1.20'
STRANGER = '203.0.113.9'
PASSWORD = 'Admin123!'


@pytest.fixture
def auth(tmp_path):
    from app.auth import AuthService

    service = AuthService(str(tmp_path / 'auth.sqlite3'), {'max_login_attempts': 5, 'lockout_minutes': 15})
    service.create_initial_admin('owner', PASSWORD)
    return service


def _fail(auth, ip, times=5, password='wrong'):
    from app.auth import AuthError

    for _ in range(times):
        with pytest.raises(AuthError):
            auth.authenticate('owner', password, ip)


def _age_attempts(auth, minutes):
    """Move everything recorded so far ``minutes`` into the past."""
    with auth.connect() as db:
        for row in db.execute('SELECT id, created_at FROM login_attempts').fetchall():
            moved = datetime.fromisoformat(row['created_at']) - timedelta(minutes=minutes)
            db.execute('UPDATE login_attempts SET created_at = ? WHERE id = ?', (moved.isoformat(), row['id']))
        for row in db.execute('SELECT id, locked_until FROM users WHERE locked_until IS NOT NULL').fetchall():
            moved = datetime.fromisoformat(row['locked_until']) - timedelta(minutes=minutes)
            db.execute('UPDATE users SET locked_until = ? WHERE id = ?', (moved.isoformat(), row['id']))


def test_a_stranger_cannot_lock_the_owner_out_at_home(auth):
    auth.authenticate('owner', PASSWORD, HOME)
    _fail(auth, STRANGER, times=6)

    user, _token, _csrf, _expires = auth.authenticate('owner', PASSWORD, HOME)
    assert user['username'] == 'owner'


def test_a_new_address_is_still_locked_out_after_failures_elsewhere(auth):
    from app.auth import AuthError

    auth.authenticate('owner', PASSWORD, HOME)
    _fail(auth, STRANGER)
    with pytest.raises(AuthError, match='locked'):
        auth.authenticate('owner', PASSWORD, '198.51.100.4')
    # The owner signing in from home does not reopen the door for the stranger.
    auth.authenticate('owner', PASSWORD, HOME)
    with pytest.raises(AuthError, match='Too many'):
        auth.authenticate('owner', PASSWORD, STRANGER)


def test_a_known_address_keeps_its_own_limit(auth):
    from app.auth import AuthError

    auth.authenticate('owner', PASSWORD, HOME)
    _fail(auth, HOME)
    with pytest.raises(AuthError, match='Too many'):
        auth.authenticate('owner', PASSWORD, HOME)


def test_an_unresolved_address_is_never_known(auth):
    from app.auth import AuthError

    auth.authenticate('owner', PASSWORD, 'unknown')
    _fail(auth, STRANGER)
    with pytest.raises(AuthError, match='locked'):
        auth.authenticate('owner', PASSWORD, 'unknown')


def test_trying_again_while_locked_does_not_extend_the_lock(auth):
    _fail(auth, HOME)
    _age_attempts(auth, 10)
    # The owner remembers the password and keeps trying before the lock ends.
    _fail(auth, HOME, times=5, password=PASSWORD)
    _age_attempts(auth, 6)

    assert auth.authenticate('owner', PASSWORD, HOME)[0]['username'] == 'owner'


def test_guesses_sent_together_do_not_beat_the_limit(tmp_path, monkeypatch):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    service = sys.modules['app.state'].auth
    server, thread, base_url = _server(app)
    try:
        owner = LocalClient(base_url)
        _setup_admin(owner)
        checked = []
        real_verify = service.verify_password
        monkeypatch.setattr(service, 'verify_password', lambda *a: checked.append(1) or real_verify(*a))

        clients = []
        for _ in range(40):
            client = LocalClient(base_url)
            client.request('/login')
            clients.append(client)

        def guess(client):
            return client.request('/login', method='POST', form={
                'username': 'admin', 'password': 'wrong', 'csrf_token': client.cookie('daygle_csrf') or '',
            })[0]

        with ThreadPoolExecutor(40) as pool:
            statuses = list(pool.map(guess, clients))
        # rate_limit_max_attempts is 10 in the test configuration.
        assert len(checked) <= 10
        assert statuses.count(429) >= 30
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _session_tokens(path):
    connection = sqlite3.connect(path)
    try:
        return [row[0] for row in connection.execute('SELECT session_token FROM user_sessions')]
    finally:
        connection.close()


def test_backup_and_restore_carry_no_sessions(tmp_path, monkeypatch):
    app, database_path = _load_app(tmp_path, monkeypatch)
    backup = sys.modules['app.backup']
    server, thread, base_url = _server(app)
    try:
        admin = LocalClient(base_url)
        _setup_admin(admin)
        _login(admin)
        token = admin.cookie('daygle_session')
        assert _session_tokens(database_path) == [token]

        copy = backup.create_database_backup()
        assert _session_tokens(copy) == []
        assert token.encode() not in copy.read_bytes()
        assert _session_tokens(database_path) == [token], 'making a backup must not sign anyone out'

        # A backup from an earlier version still holds the session. Restoring
        # it after signing out must not bring the session back.
        old = tmp_path / 'old.sqlite3'
        source, target = sqlite3.connect(database_path), sqlite3.connect(old)
        source.backup(target)
        source.close()
        target.close()
        assert _session_tokens(old) == [token]
        sys.modules['app.state'].auth.delete_session(token)
        backup.overwrite_database_from_file(old)
        assert _session_tokens(database_path) == []
        assert admin.request('/api/auth/me')[0] == 401
        _login(admin)
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_camera_data_is_marked_private_for_caches(tmp_path, monkeypatch):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    try:
        admin = LocalClient(base_url)
        _setup_admin(admin)
        _login(admin)
        for path in ('/api/events', '/api/recordings', '/api/cameras', '/api/live/snapshot'):
            _status, headers, _body = admin.request(path)
            assert LocalClient.header(headers, 'Cache-Control') == 'private, no-cache', path
        # A route that sets its own policy keeps it.
        _status, headers, _body = admin.request('/api/auth/me')
        assert LocalClient.header(headers, 'Cache-Control') == 'no-store, must-revalidate'
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def test_client_address_from_a_proxy_that_adds_its_own_header_line(monkeypatch):
    import app.auth_gates as auth_gates

    monkeypatch.setattr(auth_gates, '_state', SimpleNamespace(
        database=None, auth_config={'trusted_proxies': ['10.0.0.2']},
    ))
    request = Request({
        'type': 'http', 'method': 'GET', 'path': '/', 'query_string': b'', 'client': ('10.0.0.2', 5000),
        # The client's own line first, then the one HAProxy adds.
        'headers': [(b'x-forwarded-for', b'1.2.3.4'), (b'x-forwarded-for', b'198.51.100.7')],
    })
    assert auth_gates._request_ip(request) == '198.51.100.7'
