"""Updates and backups must never cost footage, settings or a working site."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from tests.support import LocalClient, _load_app, _login, _server, _setup_admin

DAY = 86400.0


@pytest.fixture
def site(tmp_path, monkeypatch):
    app, _db_path = _load_app(tmp_path, monkeypatch)
    import app.state as state

    server, thread, base_url = _server(app)
    client = LocalClient(base_url)
    _setup_admin(client)
    csrf = _login(client)
    try:
        yield SimpleNamespace(client=client, state=state, csrf=csrf)
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _upload(site, data: bytes, *, name='backup.sqlite3', field='file'):
    body = (
        f'--b\r\nContent-Disposition: form-data; name="{field}"; filename="{name}"\r\n'
        'Content-Type: application/octet-stream\r\n\r\n'
    ).encode() + data + b'\r\n--b--\r\n'
    return site.client.request(
        '/api/settings/system/database/restore', method='POST', data=body,
        headers={
            'Content-Type': 'multipart/form-data; boundary=b',
            'X-CSRF-Token': site.csrf,
        },
    )


def _sweep(site):
    from app.backup import unknown_footage_cutoff
    from app.recording_files import sweep_orphaned_recording_artifacts

    return sweep_orphaned_recording_artifacts(
        site.state.recording_service.recordings_dir,
        referenced_paths=site.state.database.recording_file_paths(),
        keep_unknown_until=unknown_footage_cutoff(),
    )


def _clip(site, name='event_1_20260101_000000_000000.mp4') -> Path:
    root = Path(site.state.recording_service.recordings_dir)
    clip = root / name
    clip.parent.mkdir(parents=True, exist_ok=True)
    clip.write_bytes(b'footage')
    old = time.time() - 7200
    os.utime(clip, (old, old))
    return clip


def test_restoring_an_older_database_keeps_newer_recordings(site, monkeypatch):
    """The clean-up used to delete them for good, minutes after the restore."""
    import app.backup as backup

    older = backup.create_database_backup()
    before = older.read_bytes()
    older.unlink()
    clip = _clip(site)
    chunk = _clip(site, 'continuous-front/continuous_front_20260101T000000.mp4')

    status, _headers, result = _upload(site, before)
    assert status == 200, result
    safety = Path(result['safety_backup'])
    assert safety.is_file() and safety.name.startswith('pre-restore-daygle-database-')
    assert not list(Path(site.state.database.database_path).parent.glob('.restore-*'))

    _sweep(site)
    assert clip.exists() and chunk.exists()

    # A drive short of room comes first.
    real_shortfall = backup.free_space_shortfall
    monkeypatch.setattr(backup, 'free_space_shortfall', lambda *_a, **_k: 1)
    assert backup.unknown_footage_cutoff() is None
    monkeypatch.setattr(backup, 'free_space_shortfall', real_shortfall)

    # Once the safety backup expires, so do the recordings only it knows.
    real_time = time.time
    monkeypatch.setattr(backup.time, 'time', lambda: real_time() + 15 * DAY)
    assert backup.unknown_footage_cutoff() is None
    _sweep(site)
    assert not clip.exists() and not chunk.exists()


def test_leftover_backup_files_are_removed_and_kept_ones_are_not(site):
    import app.backup as backup

    data = Path(site.state.database.database_path).resolve().parent
    folder = backup.backup_directory()
    unfinished = [
        folder / '.building-daygle-full-20260101T000000Z-abc_1234.zip',
        data / '.full-backup-abc.sqlite3', data / '.restore-abc.sqlite3', data / '.restore-abc.sqlite3-wal',
    ]
    staging = data / '.full-restore-abc'
    (staging / 'recordings').mkdir(parents=True)
    old_safety = folder / 'pre-restore-daygle-full-20260101T000000Z-abc_1234.zip'
    new_safety = folder / 'pre-update-daygle-database-20260102T000000Z-abc_1234.sqlite3'
    own_copy = folder / 'daygle-full-20260101T000000Z-abc_1234.zip'
    for path in (*unfinished, old_safety, new_safety, own_copy):
        path.write_bytes(b'x')
    long_ago = time.time() - 15 * DAY
    for path in (old_safety, own_copy):
        os.utime(path, (long_ago, long_ago))

    # A running backup or restore owns its files.
    with backup.DATABASE_RESTORE_LOCK:
        backup.clean_up_backup_files(at_startup=True)
    assert old_safety.exists() and staging.exists()

    backup.clean_up_backup_files()
    assert all(path.exists() for path in unfinished), 'a download may still be using it'
    assert not old_safety.exists()
    backup.clean_up_backup_files(at_startup=True)
    assert not any(path.exists() for path in (*unfinished, staging))
    assert new_safety.exists() and own_copy.exists()


def test_a_downloaded_backup_has_a_plain_name_and_leaves_nothing_behind(site):
    import app.backup as backup

    status, headers, _body = site.client.request('/api/settings/system/database/backup')
    assert status == 200
    disposition = {key.lower(): value for key, value in dict(headers).items()}['content-disposition']
    assert 'daygle-database-' in disposition and '.building-' not in disposition
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and list(backup.backup_directory().iterdir()):
        time.sleep(0.02)
    assert list(backup.backup_directory().iterdir()) == []


def test_a_library_of_any_size_can_be_restored(site, monkeypatch):
    """A backup over 100 GB was made without complaint and then refused."""
    import app.backup as backup

    archive = backup.create_full_backup()
    try:
        real_infolist = zipfile.ZipFile.infolist

        def huge(self):
            infos = real_infolist(self)
            for info in infos:
                if info.filename.startswith('database/'):
                    info.file_size = 900 * 1024 ** 3
            return infos

        monkeypatch.setattr(zipfile.ZipFile, 'infolist', huge)
        assert backup.validate_full_backup(archive)['format'] == backup.FULL_BACKUP_FORMAT
        # The room it needs is what decides, before anything is changed.
        with pytest.raises(HTTPException) as refused:
            backup.create_full_backup('pre-restore-daygle-full', restore_upload=archive, keep=True)
        assert refused.value.status_code == 507
        assert 'nothing was changed' in refused.value.detail
    finally:
        archive.unlink()


def test_an_upload_the_drive_cannot_hold_is_refused_before_it_is_written(site, monkeypatch):
    import app.api.settings_system_router as router

    asked = []
    monkeypatch.setattr(router, 'free_space_shortfall', lambda _path, *, planned_bytes: asked.append(planned_bytes) or 5 * 1024 ** 3)
    status, _headers, result = _upload(site, b'x' * 1000)
    assert status == 507 and '5.0 GB more' in result['detail']
    assert asked and asked[0] > 1000
    assert not list(Path(site.state.database.database_path).parent.glob('.restore-*'))


def test_an_upload_is_written_once_and_never_to_the_system_temp_folder(site, monkeypatch, tmp_path):
    import tempfile

    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path / 'missing'))
    payload = os.urandom(3 * 1024 * 1024)
    status, _headers, result = _upload(site, payload)
    assert status == 400 and result['detail'] == 'Uploaded file is not a valid SQLite database.'
    # Refused at its first line. This client closes the connection after one
    # request, so a large body still on its way would cost it the answer.
    status, _headers, result = _upload(site, payload[:1000], field='other')
    assert status == 400 and result['detail'] == 'Invalid multipart backup upload.'
    assert not list(Path(site.state.database.database_path).parent.glob('.restore-*'))


def test_received_upload_is_byte_for_byte(tmp_path):
    import asyncio

    from app.backup_upload import receive_backup_upload

    payload = b'--b\r\n--\r\n' + os.urandom(200_000) + b'\r\n--'
    body = b'--b9\r\nContent-Disposition: form-data; name="file"; filename="C:\\\\x\\\\my backup.zip"\r\n\r\n' + payload + b'\r\n--b9--\r\n'

    async def stream():
        for start in range(0, len(body), 7001):
            yield body[start:start + 7001]

    created = []
    name = asyncio.run(receive_backup_upload('multipart/form-data; boundary=b9', stream(), tmp_path, on_created=created.append))
    assert name == 'my backup.zip'
    assert created[0].read_bytes() == payload


# --- updates -----------------------------------------------------------------


def _git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *args],
        cwd=folder, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    if os.name != 'posix' or shutil.which('git') is None:
        pytest.skip('needs bash and git')
    import app.api.update_router as router
    import app.backup as backup
    import app.state as state

    code = tmp_path / 'code'
    (code / 'scripts').mkdir(parents=True)
    (code / 'app.txt').write_text('old')
    script = code / 'scripts' / 'update.sh'
    # As the real one: the code moves first, then its components are installed.
    script.write_text(
        'echo new > app.txt; git -c user.name=t -c user.email=t@example.invalid commit -qam new\n'
        '. "$(git rev-parse --git-dir)/then"\n'
    )
    _git(code, 'init', '-q')
    _git(code, 'add', '.')
    _git(code, 'commit', '-qm', 'old')
    data = tmp_path / 'data'
    data.mkdir()
    with sqlite3.connect(data / 'site.sqlite3') as db:
        db.execute('CREATE TABLE app_settings (key TEXT, value TEXT)')
    monkeypatch.setattr(state, 'database', SimpleNamespace(database_path=data / 'site.sqlite3'))
    monkeypatch.setattr(backup, 'effective_storage_config', lambda: {'data_dir': str(data)})
    monkeypatch.setattr(router, 'BASE_DIR', code)
    monkeypatch.setattr(router, 'require_admin', lambda _request: None)
    monkeypatch.setattr(state, '_update_in_progress', False)

    def update(then: str):
        (code / '.git' / 'then').write_text(then)
        return router.apply_update(object(), logger=router.logger)

    return SimpleNamespace(code=code, data=data, update=update, router=router, state=state)


def test_a_failed_update_puts_the_previous_version_back(checkout):
    before = _git(checkout.code, 'rev-parse', 'HEAD')
    result = checkout.update('echo "no network" >&2; exit 1\n')
    assert result['ok'] is False
    assert _git(checkout.code, 'rev-parse', 'HEAD') == before
    assert (checkout.code / 'app.txt').read_text() == 'old'
    assert 'previous version was put back' in result['message']
    assert 'no network' in result['output']
    assert not checkout.router.DATABASE_RESTORE_LOCK.locked()


def test_a_timed_out_update_puts_the_previous_version_back(checkout, monkeypatch):
    before = _git(checkout.code, 'rev-parse', 'HEAD')
    monkeypatch.setattr(checkout.router, 'UPDATE_TIMEOUT_SECONDS', 2)
    with pytest.raises(HTTPException) as failed:
        checkout.update('sleep 30\n')
    assert failed.value.status_code == 504 and 'put back' in failed.value.detail
    assert _git(checkout.code, 'rev-parse', 'HEAD') == before


def test_going_back_never_discards_local_edits(checkout):
    result = checkout.update('echo mine > app.txt; exit 1\n')
    assert (checkout.code / 'app.txt').read_text() == 'mine\n'
    assert 'could not be put back' in result['message']


def test_a_good_update_stays_and_keeps_a_database_backup(checkout):
    before = _git(checkout.code, 'rev-parse', 'HEAD')
    result = checkout.update('true\n')
    assert result['ok'] is True and result['message'] == ''
    assert _git(checkout.code, 'rev-parse', 'HEAD') != before
    [saved] = (checkout.data / 'backups').iterdir()
    assert saved.name.startswith('pre-update-daygle-database-')
    with sqlite3.connect(saved) as db:
        assert db.execute('SELECT count(*) FROM app_settings').fetchone() == (0,)


def test_an_update_does_not_fill_the_drive_with_its_database_copy(checkout, monkeypatch):
    monkeypatch.setattr(checkout.router, 'free_space_shortfall', lambda *_a, **_k: 1)
    result = checkout.update('true\n')
    assert result['ok'] is True and 'almost full' in result['output']
    assert list((checkout.data / 'backups').iterdir()) == []


def test_an_update_waits_for_a_backup_or_restore_and_the_other_way_round(checkout, monkeypatch):
    lock = checkout.router.DATABASE_RESTORE_LOCK
    with lock:
        with pytest.raises(HTTPException) as busy:
            checkout.update('true\n')
    assert busy.value.status_code == 409
    assert checkout.state._update_in_progress is False

    import app.api.settings_system_router as settings
    monkeypatch.setattr(settings, 'require_admin', lambda _request: None)
    seen = []
    real_run = checkout.router._run_update_script

    def during(*args, **kwargs):
        with pytest.raises(HTTPException) as refused:
            settings.backup_database(object(), db=None)
        seen.append(refused.value.status_code)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(checkout.router, '_run_update_script', during)
    checkout.update('true\n')
    assert seen == [409] and not lock.locked()
