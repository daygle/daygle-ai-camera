"""The public demo's setup script (demo/seed.py) against a real server."""
import importlib.util
from pathlib import Path

import pytest

from tests.support import _load_app, _m, _server

DEMO = Path(__file__).resolve().parents[1] / 'demo'


@pytest.fixture
def seed(tmp_path, monkeypatch):
    for name, value in {
        'DEMO_ADMIN_USER': 'review-admin', 'DEMO_ADMIN_PASSWORD': 'Demo-abcd2345-10',
        'DEMO_VIEWER_USER': 'review-viewer', 'DEMO_VIEWER_PASSWORD': 'Demo-abcd2345-20',
        'DEMO_NTFY_TOPIC': 'daygle-demo-test',
    }.items():
        monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location('demo_seed', DEMO / 'seed.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    # The pretend cameras only exist in Docker; nothing may dial out here.
    make_camera = module.camera
    monkeypatch.setattr(module, 'camera', lambda *entry: {**make_camera(*entry), 'enabled': False})
    app, _ = _load_app(tmp_path, monkeypatch)
    server, thread, base = _server(app)
    module.BASE = base
    yield module
    server.should_exit = True
    thread.join(timeout=5)


def test_seed_sets_up_both_logins_cameras_and_alerts(seed, capsys):
    seed.seed()
    seed.check()

    cameras = {camera['id']: camera for camera in _m().state.cameras_config}
    assert list(cameras) == ['parking-lot', 'visitor-parking', 'hallway']
    for camera_id, _name, labels in seed.CAMERAS:
        (zone,) = cameras[camera_id]['detection']['zones']
        assert [rule['label'] for rule in zone['object_rules']] == labels
    tripwire = cameras['hallway']['detection']['zones'][0]['tripwire']
    assert tripwire['push_enabled'] and tripwire['cooldown_seconds'] == seed.PUSH_COOLDOWN_SECONDS

    push = _m().state.database.get_setting('alert_push')
    assert (push['enabled'], push['server_url'], push['topic']) == (True, 'https://ntfy.sh', 'daygle-demo-test')

    # Running it again leaves a finished demo alone.
    capsys.readouterr()
    seed.seed()
    assert 'already set up' in capsys.readouterr().out


def test_check_fails_once_a_visitor_changes_a_password(seed):
    seed.seed()
    admin = seed.Client()
    admin.sign_in(*seed.ADMIN)
    viewer = next(user for user in admin.call('GET', '/api/users') if user['username'] == seed.VIEWER[0])
    admin.call('PATCH', f"/api/users/{viewer['id']}", {'password': 'Changed-by-visitor-1'})

    with pytest.raises(SystemExit, match='viewer login'):
        seed.check()


def test_clips_and_cameras_have_the_same_names(seed):
    """prepare.py, mediamtx.yml and seed.py each name the three streams."""
    names = [camera_id for camera_id, _name, _labels in seed.CAMERAS]
    prepare = (DEMO / 'prepare.py').read_text(encoding='utf-8')
    streams = (DEMO / 'mediamtx.yml').read_text(encoding='utf-8').split('\npaths:\n')[1].split()
    assert streams == [f'{name}:' for name in names]
    assert all(f"    '{name}': (" in prepare for name in names)
