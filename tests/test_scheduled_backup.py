"""Automatic backups: on time, on another drive, and never silently missing."""

from __future__ import annotations

import errno
import sqlite3
import time
import zipfile
from datetime import datetime, timedelta, UTC
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

URL = '/api/settings/system/backup-schedule'
GB = 1024 ** 3


def _utc(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


# --- when --------------------------------------------------------------------


@pytest.fixture
def clock(monkeypatch):
    import app.scheduled_backup as scheduled

    monkeypatch.setattr(scheduled, '_alert_datetime_prefs', lambda: ('Australia/Sydney', 'au', '24h'))
    return scheduled


def _settings(**changes):
    return {'enabled': True, 'drive': '/mnt/usb', 'contents': 'database', 'frequency': 'daily', 'weekday': 6,
            'time': '03:00', 'keep': 7, 'since': '2026-06-01T00:00:00+00:00', **changes}


def test_the_time_is_in_the_admins_time_zone(clock):
    # 3 am in Sydney is 17:00 UTC in winter and 16:00 UTC in summer.
    assert clock.latest_slot(_settings(), _utc('2026-06-10T17:01')) == _utc('2026-06-10T17:00')
    assert clock.latest_slot(_settings(), _utc('2026-06-10T16:59')) == _utc('2026-06-09T17:00')
    assert clock.latest_slot(_settings(), _utc('2026-12-10T16:01')) == _utc('2026-12-10T16:00')


def test_weekly_uses_the_chosen_day(clock):
    slot = clock.latest_slot(_settings(frequency='weekly', weekday=6), _utc('2026-06-10T00:00'))
    assert slot == _utc('2026-06-06T17:00')  # Sunday 7 June, 3 am in Sydney
    assert clock.latest_slot(_settings(frequency='weekly', weekday=6), slot - timedelta(minutes=1)) == slot - timedelta(days=7)


def test_due_once_per_slot_including_one_missed_while_off(clock):
    now = _utc('2026-06-10T18:00')
    assert clock.is_due(_settings(), {}, now)
    assert clock.is_due(_settings(), {'last_success': '2026-06-08T17:00:05+00:00'}, now)
    assert not clock.is_due(_settings(), {'last_success': '2026-06-10T17:00:05+00:00'}, now)
    assert not clock.is_due(_settings(enabled=False), {}, now)


def test_turning_it_on_waits_for_the_next_time(clock):
    settings = _settings(since='2026-06-10T18:00:00+00:00')
    assert not clock.is_due(settings, {}, _utc('2026-06-10T18:01'))
    assert clock.is_due(settings, {}, _utc('2026-06-11T17:00'))


def test_a_failure_is_retried_after_an_hour(clock):
    failed = {'last_failure': '2026-06-10T17:00:00+00:00', 'error': 'x'}
    assert not clock.is_due(_settings(), failed, _utc('2026-06-10T17:59'))
    assert clock.is_due(_settings(), failed, _utc('2026-06-10T18:00'))


def test_a_time_in_the_future_does_not_stop_backups(clock):
    """The clock was wrong when the last backup was made."""
    assert clock.is_due(_settings(), {'last_success': '2031-01-01T00:00:00+00:00'}, _utc('2026-06-10T18:00'))


# --- which drives ------------------------------------------------------------


@pytest.fixture
def drives(tmp_path, monkeypatch):
    import app.backup_drives as module
    import app.state as state

    root = tmp_path / 'mnt'
    data = tmp_path / 'data'
    media = root / 'video'
    usb = root / 'my usb'
    for folder in (data, media / 'recordings', usb):
        folder.mkdir(parents=True)
    table = tmp_path / 'mountinfo'

    def mount(*lines):
        table.write_text(''.join(f'{line}\n' for line in lines))

    base = [
        '1 0 8:1 / / rw - ext4 /dev/sda1 rw',
        f'2 1 8:33 / {media} rw,noatime shared:1 - ext4 /dev/sdc1 rw',
        f'3 1 8:17 / {str(usb).replace(" ", chr(92) + "040")} rw - ext4 /dev/sdb1 rw',
        f'4 1 0:50 / {root} rw - tmpfs tmpfs rw',
    ]
    mount(*base)
    monkeypatch.setattr(module, 'MOUNT_TABLE', str(table))
    monkeypatch.setattr(module, 'DRIVE_ROOTS', (str(root),))
    monkeypatch.setattr(module, '_disks', lambda entry: {entry.source.rstrip('0123456789')})
    monkeypatch.setattr(module, 'effective_storage_config', lambda: {
        'data_dir': str(data), 'recordings_dir': str(media / 'recordings'),
    })
    monkeypatch.setattr(state, 'database', SimpleNamespace(database_path=str(data / 'db.sqlite3')))
    return SimpleNamespace(module=module, mount=mount, base=base, usb=str(usb), media=str(media), root=str(root))


def test_only_mounted_drives_are_offered(drives):
    found = {drive['path']: drive for drive in drives.module.list_drives()}
    assert set(found) == {drives.usb, drives.media}
    assert found[drives.usb]['problems'] == {'database': '', 'full': ''}
    assert found[drives.usb]['free_bytes'] > 0


def test_a_disk_holding_the_recordings_only_takes_settings(drives):
    problems = drives.module.find_drive(drives.media)['problems']
    assert problems['database'] == '' and 'recordings' in problems['full']


def test_another_partition_of_the_settings_disk_is_refused(drives):
    drives.mount(*drives.base[:2], drives.base[2].replace('8:17', '8:2').replace('sdb1', 'sda2'))
    assert 'already on' in drives.module.find_drive(drives.usb)['problems']['database']


def test_an_unplugged_drive_is_not_mistaken_for_its_empty_folder(drives):
    drives.mount(*drives.base[:2])
    assert Path(drives.usb).is_dir()
    assert drives.module.find_drive(drives.usb) is None


def test_a_read_only_drive_is_refused(drives):
    drives.mount(*drives.base[:2], drives.base[2].replace(' rw - ext4', ' ro - ext4'))
    assert 'not allowed to write' in drives.module.find_drive(drives.usb)['problems']['database']


# --- making one --------------------------------------------------------------


@pytest.fixture
def site(tmp_path, monkeypatch):
    app, _db_path = _load_app(tmp_path, monkeypatch)
    import app.scheduled_backup as scheduled
    import app.state as state

    drive = tmp_path / 'usb'
    drive.mkdir()
    connected = {'path': str(drive), 'free_bytes': 5 * GB, 'total_bytes': 9 * GB, 'problems': {'database': '', 'full': ''}}
    plugged = [connected]
    monkeypatch.setattr(scheduled, 'find_drive', lambda path: next((d for d in plugged if d['path'] == path), None))
    monkeypatch.setattr('app.api.settings_system_router.list_drives', lambda: list(plugged))
    notices = []
    monkeypatch.setattr('app.camera_health.send_admin_notice', lambda settings, title, body, **kw: notices.append((title, body)))
    server, thread, base_url = _server(app)
    client = LocalClient(base_url)
    _setup_admin(client)
    csrf = _login(client)

    def call(method, path=URL, body=None):
        return client.request(path, method=method, json_body=body, headers={'X-CSRF-Token': csrf})

    try:
        yield SimpleNamespace(
            call=call, scheduled=scheduled, state=state, drive=drive, plugged=plugged, connected=connected,
            folder=drive / 'daygle-backups', notices=notices, client=client, base_url=base_url,
        )
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _save(site, **changes):
    body = {'enabled': True, 'drive': str(site.drive), 'contents': 'database', 'frequency': 'daily',
            'weekday': 6, 'time': '03:00', 'keep': 2, **changes}
    return site.call('PUT', body=body)


def _names(site):
    return sorted(path.name for path in site.folder.iterdir())


def test_back_up_now_saves_a_database_that_can_be_restored(site):
    assert _save(site)[0] == 200
    status, _headers, result = site.call('POST', URL + '/run', {})
    assert status == 200 and result['status']['running'] is True
    deadline = time.time() + 20
    while time.time() < deadline:
        state = site.call('GET', URL + '?drives=0')[2]['status']
        if not state['running']:
            break
        time.sleep(0.1)
    assert state['error'] == '' and state['size_bytes'] > 0
    saved = Path(state['file'])
    assert saved.parent == site.folder and _names(site) == [saved.name]
    assert saved.stat().st_mode & 0o777 == 0o600
    from app.backup import backup_directory, validate_restore_database
    validate_restore_database(saved)
    with sqlite3.connect(saved) as db:
        assert db.execute('SELECT COUNT(*) FROM users').fetchone()[0] == 1
        assert db.execute('SELECT COUNT(*) FROM user_sessions').fetchone()[0] == 0
    assert not list(backup_directory().iterdir())


def test_a_full_backup_is_built_on_the_backup_drive(site):
    from app.backup import backup_directory, validate_full_backup

    clip = Path(site.state.recording_service.recordings_dir) / 'clip.mp4'
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b'footage')
    _save(site, contents='full')
    assert site.scheduled.run_backup(site.scheduled.effective_settings())
    [made] = site.folder.iterdir()
    validate_full_backup(made)
    with zipfile.ZipFile(made) as archive:
        assert archive.read('recordings/clip.mp4') == b'footage'
    assert not list(backup_directory().iterdir())


def test_a_new_full_backup_is_on_disk_before_older_ones_go(site, monkeypatch):
    _save(site, contents='full', keep=1)
    site.folder.mkdir()
    older = site.folder / 'auto-daygle-full-2026-01-01T00-00-00Z.zip'
    names = []
    monkeypatch.setattr(site.scheduled, '_auto_backups', lambda folder, kind: [older] if older.exists() else [])
    monkeypatch.setattr(site.scheduled, '_flush', lambda path: names.append((path.name, older.exists())))
    older.write_bytes(b'older')
    assert site.scheduled.run_backup(site.scheduled.effective_settings())
    [(flushed, older_was_there)] = names
    assert flushed in _names(site) and older_was_there and not older.exists()


def test_a_full_backup_needs_room_for_its_database_copy_on_the_data_drive(site, monkeypatch):
    """The archive goes to the backup drive, but the database is copied beside the live one first."""
    import app.backup as backup

    _save(site, contents='full')
    data = Path(site.state.database.database_path).resolve().parent
    monkeypatch.setattr(backup, '_device', lambda path: 1 if str(path).startswith(str(site.drive)) else 2)
    monkeypatch.setattr(backup, 'free_space_shortfall', lambda path, *, planned_bytes=0: (
        planned_bytes if Path(path) == data else 0
    ))
    monkeypatch.setattr(backup, '_snapshot_database_file', lambda _path: pytest.fail('copied without room for it'))
    site.scheduled.run_backup(site.scheduled.effective_settings())
    assert str(data) in site.scheduled.status()['error']
    assert _names(site) == []


def test_only_old_automatic_backups_of_the_same_kind_are_deleted(site):
    _save(site, keep=2)
    site.folder.mkdir()
    kept = ['auto-daygle-full-20200101T000000Z-aa.zip', 'holiday.jpg', 'daygle-database-20200101T000000Z-aa.sqlite3']
    old = [f'auto-daygle-database-2020010{day}T000000Z-aa.sqlite3' for day in (1, 2, 3)]
    for name in kept + old + ['.building-auto-daygle-full-20200101T000000Z-bb.zip']:
        (site.folder / name).write_bytes(b'x')
    assert site.scheduled.run_backup(site.scheduled.effective_settings())
    names = _names(site)
    assert set(kept) < set(names) and old[2] in names
    assert old[0] not in names and old[1] not in names
    assert len(names) == len(kept) + 2


def test_an_unplugged_drive_writes_nothing_and_tells_once(site):
    _save(site)
    site.plugged.clear()
    for _ in range(2):
        assert site.scheduled.run_backup(site.scheduled.effective_settings())
    assert not site.folder.exists()
    state = site.scheduled.status()
    assert 'is not connected' in state['error']
    assert len(site.notices) == 1 and 'is not connected' in site.notices[0][1]
    site.plugged.append(site.connected)
    site.scheduled.run_backup(site.scheduled.effective_settings())
    assert site.scheduled.status()['error'] == ''


def test_a_failed_copy_keeps_the_older_backups_and_leaves_nothing_behind(site, monkeypatch):
    _save(site, keep=1)
    site.scheduled.run_backup(site.scheduled.effective_settings())
    before = _names(site)

    def full_drive(_source, target):
        Path(target).write_bytes(b'half')
        raise OSError(errno.ENOSPC, 'No space left on device')

    monkeypatch.setattr(site.scheduled.shutil, 'copyfile', full_drive)
    site.scheduled.run_backup(site.scheduled.effective_settings())
    assert site.scheduled.status()['error'] == 'The backup drive is full.'
    assert _names(site) == before


def test_it_waits_for_a_restore_or_update(site):
    from app.backup import DATABASE_RESTORE_LOCK

    _save(site)
    with DATABASE_RESTORE_LOCK:
        assert site.scheduled.run_backup(site.scheduled.effective_settings()) is False
    assert 'error' not in site.scheduled.status()


def test_a_link_on_the_drive_is_not_followed(site, tmp_path):
    _save(site)
    elsewhere = tmp_path / 'elsewhere'
    elsewhere.mkdir()
    site.folder.symlink_to(elsewhere)
    site.scheduled.run_backup(site.scheduled.effective_settings())
    assert 'is a link' in site.scheduled.status()['error']
    assert not list(elsewhere.iterdir())


@pytest.mark.parametrize('changes', [
    {'drive': ''}, {'drive': '/etc'}, {'drive': 5}, {'time': '25:00'}, {'time': None}, {'keep': 0}, {'keep': True},
    {'weekday': 7}, {'frequency': 'hourly'}, {'contents': 'all'}, {'enabled': 'yes'},
])
def test_bad_settings_are_refused(site, changes):
    status, _headers, result = _save(site, **changes)
    assert status in (400, 409) and isinstance(result['detail'], str)
    assert site.scheduled.effective_settings()['enabled'] is False


def test_it_can_be_turned_off_while_the_drive_is_unplugged(site):
    _save(site)
    site.plugged.clear()
    assert _save(site, enabled=False)[0] == 200


def test_changing_a_setting_does_not_skip_the_next_backup(site):
    _save(site)
    since = site.scheduled.effective_settings()['since']
    _save(site, keep=5)
    assert site.scheduled.effective_settings()['since'] == since


def test_signed_out_visitors_get_nothing(site):
    stranger = LocalClient(site.base_url)
    for method, path in (('GET', URL), ('PUT', URL), ('POST', URL + '/run')):
        assert stranger.request(path, method=method, json_body=None if method == 'GET' else {})[0] == 401


def test_errors_say_what_to_do():
    from app.scheduled_backup import _failure_text

    assert 'FAT32' in _failure_text(OSError(errno.EFBIG, 'File too large'))
    assert _failure_text(HTTPException(status_code=507, detail='why')) == 'why'
    assert 'log' in _failure_text(ValueError('x'))
