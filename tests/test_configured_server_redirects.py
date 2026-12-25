"""Push and AI requests must not follow a redirect.

Following one drops the request body and hands the password or API key to
whichever address the answer names.
"""
from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from app import ai_verification, alert_retry
from app.push_notifications import (
    PushNotificationError,
    PushNotificationService,
    PushNotificationUnavailable,
)

pytestmark = pytest.mark.parametrize('code', [301, 302, 303, 307, 308])


@pytest.fixture
def redirecting(code, monkeypatch):
    """Server URL whose every path redirects to /elsewhere, and the requests it got."""
    monkeypatch.setattr(alert_retry, 'sleep_before_retry', lambda _attempt: None)
    requests: list[tuple[str, str]] = []

    class _Server(BaseHTTPRequestHandler):
        def _answer(self):
            requests.append((self.command, self.path))
            self.rfile.read(int(self.headers.get('Content-Length') or 0))
            body = b'{"data": []}'
            if self.path == '/elsewhere':
                self.send_response(200)
            else:
                self.send_response(code)
                self.send_header('Location', f'http://127.0.0.1:{self.server.server_port}/elsewhere')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _answer

        def log_message(self, *_args):
            pass

    server = HTTPServer(('127.0.0.1', 0), _Server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f'http://127.0.0.1:{server.server_port}', requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)


def test_a_redirected_push_is_reported_as_failed(redirecting, code):
    url, requests = redirecting
    service = PushNotificationService({
        'enabled': True, 'server_url': url, 'topic': 'secret-topic',
        'username': 'user', 'password': 'pw',
    })
    with pytest.raises(PushNotificationError, match=f'HTTP {code} .*as the server URL') as caught:
        service.send_test()
    # A configuration problem: not retried, and not queued for later either.
    assert requests == [('POST', '/secret-topic')]
    assert not isinstance(caught.value, PushNotificationUnavailable)
    assert 'secret-topic' not in str(caught.value)


@pytest.mark.parametrize(('method', 'path', 'body'), [
    ('GET', '/models', None),
    ('POST', '/chat/completions', {'model': 'm'}),
])
def test_a_redirected_ai_request_is_reported_as_failed(redirecting, code, method, path, body):
    url, requests = redirecting
    verifier = ai_verification.VisionVerifier({'server_url': url, 'model': 'm', 'api_key': 'key'})
    with pytest.raises(ai_verification.VerificationError, match=f'HTTP {code} .*as the server URL'):
        verifier._request(path, body)
    assert requests == [(method, path)]
