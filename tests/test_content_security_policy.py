"""The Content-Security-Policy, and that no page needs more than it allows."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

WEB = Path(__file__).resolve().parent.parent / 'web'


@pytest.fixture
def server(tmp_path, monkeypatch):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    uvicorn_server, thread, base_url = _server(app)
    try:
        yield base_url
    finally:
        uvicorn_server.should_exit = True
        thread.join(timeout=5)


def _directives(headers) -> dict[str, str]:
    policy = LocalClient.header(headers, 'Content-Security-Policy')
    assert policy
    return {name: value for name, _, value in (part.partition(' ') for part in policy.split('; '))}


def test_every_response_carries_a_policy_without_inline_scripts(server):
    client = LocalClient(server)
    # The setup page is public; the rest cover pages, static files and the API.
    paths = ['/setup']
    responses = {path: client.request(path) for path in paths}
    _setup_admin(client)
    responses['/login'] = client.request('/login')
    csrf = _login(client)
    for path in ('/', '/cameras', '/recordings', '/static/utils.js', '/static/live.html', '/api/auth/me'):
        responses[path] = client.request(path)
    assert client.request('/api/users', 'POST', headers={'X-CSRF-Token': csrf}, json_body={
        'username': 'watcher', 'password': 'Viewer123!', 'role': 'viewer'})[0] == 200
    viewer = LocalClient(server)
    _login(viewer, 'watcher', 'Viewer123!')
    responses['/users'] = viewer.request('/users')
    assert responses['/users'][0] == 403

    for path, (_status, headers, _body) in responses.items():
        directives = _directives(headers)
        assert directives['script-src'] == "'self'", path
        assert directives['object-src'] == directives['base-uri'] == "'none'", path
    # Pages the server builds itself (sign-in, setup, 403) hold no inline script either.
    for path in ('/setup', '/login', '/users'):
        assert not re.search(r'<script(?![^>]*\bsrc=)|\son\w+=', responses[path][2]), path


def test_api_browser_pages_that_run_cdn_scripts_are_off(server):
    client = LocalClient(server)
    _setup_admin(client)
    _login(client)
    assert client.request('/docs')[0] == 404
    assert client.request('/redoc')[0] == 404


def test_pages_have_no_inline_or_external_scripts():
    pages = sorted(WEB.glob('*.html'))
    assert len(pages) > 20
    for page in pages:
        html = page.read_text(encoding='utf-8')
        assert not re.search(r'<script(?![^>]*\bsrc="/static/)', html), page.name
        assert not re.search(r'<[a-z][^>]*\son[a-z]+=', html), page.name
        # The theme is set before the stylesheet paints.
        assert html.index('/static/theme-init.js') < html.index('/static/styles.css'), page.name


def test_page_scripts_build_no_inline_handlers():
    for script in sorted(WEB.glob('*.js')):
        source = script.read_text(encoding='utf-8')
        assert not re.search(r'''<[a-z][^>\n]*\son[a-z]+=["']''', source), script.name
        assert 'javascript:' not in source, script.name
