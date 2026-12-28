"""Set up a freshly started demo server, or check that its logins still work.

    seed.py          create the logins, cameras and alerts
    seed.py check    exit with an error if either login no longer works
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from typing import Any

BASE = 'http://daygle:8080'
ADMIN = (os.environ['DEMO_ADMIN_USER'], os.environ['DEMO_ADMIN_PASSWORD'])
VIEWER = (os.environ['DEMO_VIEWER_USER'], os.environ['DEMO_VIEWER_PASSWORD'])

WHOLE_PICTURE = [{'x': 0, 'y': 0}, {'x': 1, 'y': 0}, {'x': 1, 'y': 1}, {'x': 0, 'y': 1}]
CAMERAS = [
    ('parking-lot', 'Parking Lot', ['car', 'person']),
    ('visitor-parking', 'Visitor Parking', ['person', 'bicycle', 'car']),
    ('hallway', 'Hallway', ['person']),
]
# ntfy.sh allows about 250 free messages a day. One every 10 minutes stays
# well under that.
PUSH_COOLDOWN_SECONDS = 600


class Client:
    """A signed-in browser, as far as the server can tell."""

    def __init__(self) -> None:
        self.cookies = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookies))
        self.csrf = ''

    def _cookie(self, name: str) -> str:
        return next((cookie.value or '' for cookie in self.cookies if cookie.name == name), '')

    def post_form(self, path: str, **fields: str) -> str:
        """Submit one of the sign-in forms and return the path it led to."""
        self.opener.open(BASE + path, timeout=30).read()
        body = urllib.parse.urlencode({**fields, 'csrf_token': self._cookie('daygle_csrf')}).encode()
        with self.opener.open(BASE + path, data=body, timeout=30) as response:
            return urllib.parse.urlsplit(response.url).path

    def sign_in(self, username: str, password: str) -> dict[str, Any] | None:
        """Return the account, or None when the server refuses the login."""
        self.post_form('/login', username=username, password=password)
        try:
            me = self.call('GET', '/api/auth/me')
        except urllib.error.HTTPError:
            return None
        self.csrf = me['csrf_token']
        return me['user']

    def call(self, method: str, path: str, payload: Any = None) -> Any:
        request = urllib.request.Request(
            BASE + path, method=method,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={'Content-Type': 'application/json', 'Origin': BASE, 'X-CSRF-Token': self.csrf},
        )
        with self.opener.open(request, timeout=60) as response:
            return json.load(response)


def camera(camera_id: str, name: str, labels: list[str]) -> dict[str, Any]:
    zone: dict[str, Any] = {
        'id': f'{camera_id}-zone', 'name': name, 'enabled': True, 'points': WHOLE_PICTURE,
        'object_rules': [
            {'id': f'{camera_id}-{label}', 'label': label, 'enabled': True, 'min_confidence': 0.4}
            for label in labels
        ],
    }
    if camera_id == 'hallway':
        zone['tripwire'] = {
            'enabled': True, 'name': 'Hallway Line', 'labels': ['person'],
            'a': {'x': 0.5, 'y': 0}, 'b': {'x': 0.5, 'y': 1},
            'push_enabled': True, 'cooldown_seconds': PUSH_COOLDOWN_SECONDS,
        }
    return {
        'id': camera_id, 'name': name, 'enabled': True, 'backend': 'rtsp',
        'stream_url': f'rtsp://cameras:8554/{camera_id}', 'width': 768, 'height': 432, 'fps': 12,
        'detection': {'zones': [zone]},
    }


def seed() -> None:
    admin = Client()
    admin.post_form('/setup', username=ADMIN[0], password=ADMIN[1], confirm_password=ADMIN[1],
                    first_name='Demo', last_name='Admin')
    if admin.sign_in(*ADMIN) is None:
        sys.exit('The demo administrator could not sign in. Run ./demo.sh reset.')
    if any(user['username'] == VIEWER[0] for user in admin.call('GET', '/api/users')):
        print('The demo is already set up.')
        return
    admin.call('PUT', '/api/settings/system/recording', {
        'pre_event_seconds': 5, 'post_event_seconds': 5, 'max_clip_seconds': 60,
        'retention_days': 2, 'max_storage_gb': 3, 'auto_purge_enabled': True,
    })
    # Once a second is plenty for these clips, and halves the work.
    admin.call('PUT', '/api/settings/system/live', {'detection_interval_seconds': 1.0})
    admin.call('PUT', '/api/settings/alert-push', {
        'enabled': True, 'server_url': 'https://ntfy.sh', 'topic': os.environ['DEMO_NTFY_TOPIC'],
    })
    admin.call('PUT', '/api/cameras', {'cameras': [camera(*entry) for entry in CAMERAS]})
    # Last, so that a run that failed part-way is not mistaken for a finished one.
    admin.call('POST', '/api/users', {
        'username': VIEWER[0], 'password': VIEWER[1], 'role': 'viewer',
        'first_name': 'Demo', 'last_name': 'Viewer',
    })
    print('The demo is set up.')


def check() -> None:
    for (username, password), role in ((ADMIN, 'admin'), (VIEWER, 'viewer')):
        user = Client().sign_in(username, password)
        if user is None or user['role'] != role:
            sys.exit(f'The {role} login no longer works.')
    print('Both logins work.')


if __name__ == '__main__':
    check() if sys.argv[1:] == ['check'] else seed()
