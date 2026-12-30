"""Tests for full-backup restoration and portable media paths."""

from __future__ import annotations

from contextlib import closing
import errno
import json
import sqlite3
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from tests.support import symlink_or_skip

import app.backup as backup_module
import app.state as state


def _make_database(path: Path, *, media_root: Path, snapshot_root: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            """
            CREATE TABLE users(id INTEGER PRIMARY KEY, role TEXT, is_active INTEGER DEFAULT 1);
            CREATE TABLE events(
                id INTEGER PRIMARY KEY,
                snapshot_path TEXT,
                thumbnail_path TEXT
            );
            CREATE TABLE detections(id INTEGER PRIMARY KEY, event_id INTEGER, label TEXT);
            CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE recordings(
                id INTEGER PRIMARY KEY,
                file_path TEXT NOT NULL,
                thumbnail_path TEXT
            );
            INSERT INTO users(id, role, is_active) VALUES (1, 'admin', 1);
            """
        )
        conn.execute(
            "INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)",
            (
                "storage",
                json.dumps({
                    "data_dir": str(media_root.parent),
                    "recordings_dir": str(media_root),
                    "snapshots_dir": str(snapshot_root),
                    "events_dir": str(media_root.parent / "events"),
                    "database": str(path),
                }),
                "2026-01-01T00:00:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO recordings(id, file_path, thumbnail_path) VALUES (?, ?, ?)",
            (1, str(media_root / "clip.mp4"), str(snapshot_root / "thumb.jpg")),
        )
        conn.execute(
            "INSERT INTO events(id, snapshot_path, thumbnail_path) VALUES (?, ?, ?)",
            (1, str(snapshot_root / "event.jpg"), str(snapshot_root / "event-thumb.jpg")),
        )
        conn.commit()
    finally:
        conn.close()


def _make_restore_sources_and_target(tmp_path, monkeypatch):
    source_root = tmp_path / 'source' / 'recordings'
    source_snapshots = tmp_path / 'source' / 'snapshots'
    source_events = tmp_path / 'source' / 'events'
    for path in (source_root, source_snapshots, source_events):
        path.mkdir(parents=True)
    source_db = tmp_path / 'source' / 'daygle.sqlite3'
    _make_database(source_db, media_root=source_root, snapshot_root=source_snapshots)
    (source_root / 'clip.mp4').write_bytes(b'video')
    (source_snapshots / 'event.jpg').write_bytes(b'snapshot')
    (source_snapshots / 'event-thumb.jpg').write_bytes(b'thumbnail')
    (source_snapshots / 'thumb.jpg').write_bytes(b'recording thumbnail')
    monkeypatch.setattr(state, 'database', SimpleNamespace(database_path=source_db))
    monkeypatch.setattr(backup_module, 'MODELS_ROOT', tmp_path / 'models')
    monkeypatch.setattr(
        backup_module,
        'effective_storage_config',
        lambda: {
            'data_dir': str(source_root.parent),
            'recordings_dir': str(source_root),
            'snapshots_dir': str(source_snapshots),
            'events_dir': str(source_events),
        },
    )
    archive = backup_module.create_full_backup()
    target_root = tmp_path / 'target' / 'recordings'
    target_snapshots = tmp_path / 'target' / 'snapshots'
    target_events = tmp_path / 'target' / 'events'
    target_db = tmp_path / 'target' / 'daygle.sqlite3'
    _make_database(target_db, media_root=target_root, snapshot_root=target_snapshots)
    monkeypatch.setattr(state, 'database', SimpleNamespace(database_path=target_db))
    monkeypatch.setattr(
        backup_module,
        'effective_storage_config',
        lambda: {
            'data_dir': str(target_root.parent),
            'recordings_dir': str(target_root),
            'snapshots_dir': str(target_snapshots),
            'events_dir': str(target_events),
        },
    )
    return archive, target_root, target_snapshots, target_db


def test_full_restore_remaps_database_paths_and_restores_media(tmp_path, monkeypatch):
    source_root = tmp_path / "source" / "recordings"
    source_snapshots = tmp_path / "source" / "snapshots"
    source_events = tmp_path / "source" / "events"
    source_root.mkdir(parents=True)
    source_snapshots.mkdir(parents=True)
    source_events.mkdir(parents=True)
    source_db = tmp_path / "source" / "daygle.sqlite3"
    _make_database(source_db, media_root=source_root, snapshot_root=source_snapshots)
    (source_root / "clip.mp4").write_bytes(b"video")
    (source_snapshots / "event.jpg").write_bytes(b"snapshot")
    (source_snapshots / "event-thumb.jpg").write_bytes(b"thumbnail")
    (source_snapshots / "thumb.jpg").write_bytes(b"recording thumbnail")

    target_root = tmp_path / "target" / "recordings"
    target_snapshots = tmp_path / "target" / "snapshots"
    target_events = tmp_path / "target" / "events"
    target_db = tmp_path / "target" / "daygle.sqlite3"
    _make_database(target_db, media_root=target_root, snapshot_root=target_snapshots)

    monkeypatch.setattr(state, "database", SimpleNamespace(database_path=source_db))
    # Keep backup/restore away from the repository's real models/ directory.
    monkeypatch.setattr(backup_module, "MODELS_ROOT", tmp_path / "models")
    monkeypatch.setattr(
        backup_module,
        "effective_storage_config",
        lambda: {
            "data_dir": str(source_root.parent),
            "recordings_dir": str(source_root),
            "snapshots_dir": str(source_snapshots),
            "events_dir": str(source_events),
        },
    )
    archive = backup_module.create_full_backup()
    try:
        monkeypatch.setattr(state, "database", SimpleNamespace(database_path=target_db))
        monkeypatch.setattr(
            backup_module,
            "effective_storage_config",
            lambda: {
                "data_dir": str(target_root.parent),
                "recordings_dir": str(target_root),
                "snapshots_dir": str(target_snapshots),
                "events_dir": str(target_events),
            },
        )
        result = backup_module.restore_full_backup(archive)
        assert result["copied"]["recordings"] == 1
        assert result["copied"]["snapshots"] == 3

        assert (target_root / "clip.mp4").read_bytes() == b"video"
        assert (target_snapshots / "event.jpg").read_bytes() == b"snapshot"
        with closing(sqlite3.connect(str(target_db))) as conn, conn:
            recording_path = conn.execute("SELECT file_path FROM recordings WHERE id = 1").fetchone()[0]
            event_path = conn.execute("SELECT snapshot_path FROM events WHERE id = 1").fetchone()[0]
            storage = json.loads(conn.execute("SELECT value FROM app_settings WHERE key = 'storage'").fetchone()[0])
        assert recording_path == str(target_root / "clip.mp4")
        assert event_path == str(target_snapshots / "event.jpg")
        assert storage["recordings_dir"] == str(target_root)
        assert storage["snapshots_dir"] == str(target_snapshots)
        assert storage["database"] == str(target_db.resolve())
        assert not list(tmp_path.rglob('.restore-*'))
    finally:
        archive.unlink(missing_ok=True)


def test_full_restore_cleans_staged_media_when_copy_fails(tmp_path, monkeypatch):
    archive, target_root, target_snapshots, target_db = _make_restore_sources_and_target(
        tmp_path, monkeypatch,
    )
    try:
        target_root.mkdir(parents=True)
        target_snapshots.mkdir(parents=True)
        (target_root / 'clip.mp4').write_bytes(b'old-video')
        (target_snapshots / 'event.jpg').write_bytes(b'old-snapshot')
        live_db_bytes = target_db.read_bytes()
        # The media folders are on another drive than the database, so files
        # are copied there instead of moved.
        real_replace = backup_module.os.replace

        def across_drives(source, destination):
            if '.full-restore-' in str(source):
                raise OSError(errno.EXDEV, 'Invalid cross-device link')
            return real_replace(source, destination)

        monkeypatch.setattr(backup_module.os, 'replace', across_drives)
        real_copy2 = backup_module.shutil.copy2
        copy_calls = {'count': 0}

        def flaky_copy2(source, destination, *args, **kwargs):
            copy_calls['count'] += 1
            if copy_calls['count'] == 2:
                raise OSError('disk full')
            return real_copy2(source, destination, *args, **kwargs)

        monkeypatch.setattr(backup_module.shutil, 'copy2', flaky_copy2)
        database_swaps = []
        monkeypatch.setattr(
            backup_module,
            'overwrite_database_from_file',
            lambda source: database_swaps.append(source),
        )

        with pytest.raises(OSError, match='disk full'):
            backup_module.restore_full_backup(archive)

        assert database_swaps == []
        assert (target_root / 'clip.mp4').read_bytes() == b'old-video'
        assert (target_snapshots / 'event.jpg').read_bytes() == b'old-snapshot'
        assert target_db.read_bytes() == live_db_bytes
        assert not list(tmp_path.rglob('.restore-*'))
    finally:
        archive.unlink(missing_ok=True)


def test_full_restore_rolls_back_media_when_database_swap_fails(tmp_path, monkeypatch):
    archive, target_root, target_snapshots, target_db = _make_restore_sources_and_target(
        tmp_path, monkeypatch,
    )
    try:
        target_root.mkdir(parents=True)
        target_snapshots.mkdir(parents=True)
        (target_root / 'clip.mp4').write_bytes(b'old-video')
        (target_root / 'keep-me.mp4').write_bytes(b'keep-me')
        (target_snapshots / 'event.jpg').write_bytes(b'old-snapshot')
        live_db_bytes = target_db.read_bytes()

        def fail_swap(_source):
            raise sqlite3.OperationalError('database is locked')

        monkeypatch.setattr(backup_module, 'overwrite_database_from_file', fail_swap)

        with pytest.raises(sqlite3.OperationalError, match='database is locked'):
            backup_module.restore_full_backup(archive)

        assert (target_root / 'clip.mp4').read_bytes() == b'old-video'
        assert (target_root / 'keep-me.mp4').read_bytes() == b'keep-me'
        assert (target_snapshots / 'event.jpg').read_bytes() == b'old-snapshot'
        assert not (target_snapshots / 'event-thumb.jpg').exists()
        assert target_db.read_bytes() == live_db_bytes
        assert not list(tmp_path.rglob('.restore-*'))
    finally:
        archive.unlink(missing_ok=True)


def test_full_restore_rolls_back_once_when_staged_install_fails(tmp_path, monkeypatch):
    archive, target_root, target_snapshots, target_db = _make_restore_sources_and_target(
        tmp_path, monkeypatch,
    )
    try:
        target_root.mkdir(parents=True)
        target_snapshots.mkdir(parents=True)
        (target_root / 'clip.mp4').write_bytes(b'old-video')
        (target_snapshots / 'event.jpg').write_bytes(b'old-snapshot')
        live_db_bytes = target_db.read_bytes()
        real_replace = backup_module.os.replace
        failed = False

        def fail_installing_event(source, destination, *args, **kwargs):
            nonlocal failed
            if (
                not failed
                and Path(source).name.startswith('.restore-')
                and Path(destination) == target_snapshots / 'event.jpg'
            ):
                failed = True
                raise OSError('install failed')
            return real_replace(source, destination, *args, **kwargs)

        monkeypatch.setattr(backup_module.os, 'replace', fail_installing_event)

        with pytest.raises(OSError, match='install failed'):
            backup_module.restore_full_backup(archive)

        assert (target_root / 'clip.mp4').read_bytes() == b'old-video'
        assert (target_snapshots / 'event.jpg').read_bytes() == b'old-snapshot'
        assert not (target_snapshots / 'event-thumb.jpg').exists()
        assert not (target_snapshots / 'thumb.jpg').exists()
        assert target_db.read_bytes() == live_db_bytes
        assert not list(tmp_path.rglob('.restore-*'))
    finally:
        archive.unlink(missing_ok=True)


def test_full_restore_surfaces_rollback_failure_with_recovery_paths(tmp_path, monkeypatch):
    archive, target_root, target_snapshots, target_db = _make_restore_sources_and_target(
        tmp_path, monkeypatch,
    )
    try:
        target_root.mkdir(parents=True)
        target_snapshots.mkdir(parents=True)
        (target_root / 'clip.mp4').write_bytes(b'old-video')
        (target_snapshots / 'event.jpg').write_bytes(b'old-snapshot')

        def fail_swap(_source):
            raise sqlite3.OperationalError('database is locked')

        monkeypatch.setattr(backup_module, 'overwrite_database_from_file', fail_swap)
        real_replace = backup_module.os.replace

        def fail_saved_copy_restore(source, destination, *args, **kwargs):
            if Path(source).name.startswith('.restore-old-'):
                raise OSError('rollback rename failed')
            return real_replace(source, destination, *args, **kwargs)

        monkeypatch.setattr(backup_module.os, 'replace', fail_saved_copy_restore)

        with pytest.raises(backup_module.FullRestoreRollbackError, match='Manual recovery is required') as error:
            backup_module.restore_full_backup(archive)

        message = str(error.value)
        backups = list(tmp_path.rglob('.restore-old-*'))
        assert backups
        for backup in backups:
            assert str(backup) in message
        assert str(target_root / 'clip.mp4') in message
        assert 'database is locked' in message
        assert isinstance(error.value.__cause__, sqlite3.OperationalError)
        assert (target_root / 'clip.mp4').read_bytes() == b'video'
        assert any(backup.read_bytes() == b'old-video' for backup in backups)
    finally:
        archive.unlink(missing_ok=True)


def test_full_restore_keeps_media_when_post_commit_checkpoint_fails(
    tmp_path, monkeypatch, caplog,
):
    archive, target_root, target_snapshots, target_db = _make_restore_sources_and_target(
        tmp_path, monkeypatch,
    )
    try:
        target_root.mkdir(parents=True)
        target_snapshots.mkdir(parents=True)
        (target_root / 'clip.mp4').write_bytes(b'old-video')
        (target_snapshots / 'event.jpg').write_bytes(b'old-snapshot')
        real_connect = backup_module.sqlite3.connect

        class FailingCheckpointConnection(sqlite3.Connection):
            checkpoint_calls = 0

            def execute(self, sql, *args, **kwargs):
                if 'wal_checkpoint' in str(sql).lower():
                    type(self).checkpoint_calls += 1
                    if type(self).checkpoint_calls == 2:
                        raise sqlite3.OperationalError('disk I/O error')
                return super().execute(sql, *args, **kwargs)

        def spy_connect(database, *args, **kwargs):
            kwargs.setdefault('factory', FailingCheckpointConnection)
            return real_connect(database, *args, **kwargs)

        monkeypatch.setattr(backup_module.sqlite3, 'connect', spy_connect)

        result = backup_module.restore_full_backup(archive)

        assert FailingCheckpointConnection.checkpoint_calls == 2
        assert result['copied']['recordings'] == 1
        assert result['copied']['snapshots'] == 3
        assert (target_root / 'clip.mp4').read_bytes() == b'video'
        assert (target_snapshots / 'event.jpg').read_bytes() == b'snapshot'
        assert (target_snapshots / 'event-thumb.jpg').read_bytes() == b'thumbnail'
        with closing(real_connect(str(target_db))) as conn, conn:
            recording_path = conn.execute('SELECT file_path FROM recordings WHERE id = 1').fetchone()[0]
        assert recording_path == str(target_root / 'clip.mp4')
        assert any(
            'checkpoint failed after database replacement' in record.message
            for record in caplog.records
        )
        assert not list(tmp_path.rglob('.restore-*'))
    finally:
        archive.unlink(missing_ok=True)


def test_restore_copy_does_not_overwrite_hardlinked_file(tmp_path):
    source = tmp_path / 'source'
    target = tmp_path / 'target'
    source.mkdir()
    target.mkdir()
    protected = tmp_path / 'protected'
    protected.write_bytes(b'private')
    (source / 'clip.mp4').write_bytes(b'restored')
    (target / 'clip.mp4').hardlink_to(protected)

    staged = backup_module._stage_restored_tree(source, target)
    assert len(staged) == 1
    backup_module._commit_staged_files(staged)
    assert protected.read_bytes() == b'private'
    assert (target / 'clip.mp4').read_bytes() == b'restored'


def test_restore_copy_rejects_dangling_symlink(tmp_path):
    source = tmp_path / 'source'
    target = tmp_path / 'target'
    source.mkdir()
    target.mkdir()
    (source / 'clip.mp4').write_bytes(b'restored')
    symlink_or_skip(tmp_path / 'missing', target / 'clip.mp4')

    with pytest.raises(HTTPException, match='symbolic link'):
        backup_module._stage_restored_tree(source, target)
    assert not (tmp_path / 'missing').exists()


@pytest.mark.parametrize('section', ['recordings', 'snapshots', 'events'])
@pytest.mark.parametrize('directory', ['.prebuffer', '.frames', '.audio', 'backups'])
def test_full_restore_rejects_runtime_directories(tmp_path, section, directory):
    archive = tmp_path / 'backup.zip'
    with zipfile.ZipFile(archive, 'w') as zf:
        zf.writestr('manifest.json', json.dumps({'format': backup_module.FULL_BACKUP_FORMAT, 'version': 2}))
        zf.writestr('database/source.sqlite3', b'database')
        zf.writestr(f'{section}/{directory}/camera/segment.mp4', b'untrusted')
    with pytest.raises(HTTPException, match='reserved runtime directory'):
        backup_module.validate_full_backup(archive)


def test_full_restore_rejects_archive_traversal(tmp_path):
    archive = tmp_path / "malicious.zip"
    manifest = {"format": backup_module.FULL_BACKUP_FORMAT, "version": 2}
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("recordings/../outside.txt", b"should not extract")

    with pytest.raises(HTTPException, match="unsafe archive path"):
        backup_module.validate_full_backup(archive)
    assert not (tmp_path / "outside.txt").exists()


@pytest.mark.parametrize('declared_length', [None, '1', '10000'])
def test_restore_upload_limit_applies_before_multipart_spooling(tmp_path, monkeypatch, declared_length):
    from app.api import settings_system_router as router

    monkeypatch.setattr(router, 'MAX_BACKUP_UPLOAD_BYTES', 256)
    monkeypatch.setattr(router, 'require_admin', lambda request: None)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router.get_database] = lambda: SimpleNamespace(database_path=tmp_path / 'db.sqlite3')
    headers = {'Content-Type': 'multipart/form-data; boundary=boundary'}
    if declared_length is not None:
        headers['Content-Length'] = declared_length
    body = (
        b'--boundary\r\nContent-Disposition: form-data; name="file"; filename="backup.zip"\r\n\r\n'
        + b'x' * 512 + b'\r\n--boundary--\r\n'
    )
    with TestClient(app) as client:
        response = client.post('/api/settings/system/database/restore', content=iter([body[:128], body[128:]]), headers=headers)
    assert response.status_code == 413
    assert not list(tmp_path.glob('.restore-*'))
    assert not router.DATABASE_RESTORE_LOCK.locked()


def test_restore_upload_validates_multipart_file(tmp_path, monkeypatch):
    from app.api import settings_system_router as router

    monkeypatch.setattr(router, 'require_admin', lambda request: None)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router.get_database] = lambda: SimpleNamespace(database_path=tmp_path / 'db.sqlite3')
    with TestClient(app) as client:
        response = client.post('/api/settings/system/database/restore', files={'file': ('empty.sqlite3', b'')})
    assert response.status_code == 400
    assert response.json()['detail'] == 'Uploaded backup is empty.'
    assert not list(tmp_path.glob('.restore-*'))


def test_refresh_after_restore_rebuilds_the_detector(monkeypatch):
    """AI settings must be re-applied like the other settings families.

    A restore can change the backend / model path / confidence, and a full
    restore may have replaced the model files; the live detector otherwise
    keeps the ONNX session it built at startup, so the restored configuration
    only took effect after the next AI-settings save or a restart.
    """
    calls: list[object] = []
    monkeypatch.setattr(state, 'database', SimpleNamespace(init=lambda: calls.append('db')))
    monkeypatch.setattr(
        state, 'auth',
        SimpleNamespace(init=lambda: calls.append('auth'), apply_config=lambda _c: calls.append('auth_config')),
    )
    monkeypatch.setattr(state, 'apply_storage_and_recording_settings', lambda: calls.append('storage'))
    monkeypatch.setattr(state, 'apply_cameras_settings', lambda _c: calls.append('cameras'))
    monkeypatch.setattr(backup_module, 'effective_cameras_config', lambda: [])
    monkeypatch.setattr(backup_module, 'effective_auth_config', lambda: {})
    monkeypatch.setattr(backup_module, 'effective_ai_config', lambda: {'backend': 'onnx'})
    monkeypatch.setattr(backup_module, 'refresh_label_groups', lambda: calls.append('labels'))
    monkeypatch.setattr(state, 'reload_detector', lambda settings: calls.append(('detector', settings)))

    backup_module.refresh_runtime_after_database_restore()

    assert calls[:3] == ['db', 'auth', 'storage']
    assert calls[-1] == ('detector', {'backend': 'onnx'})


def test_refresh_after_restore_survives_a_standalone_host(monkeypatch):
    """``reload_detector`` is wired by camera_lifecycle; a host without it must
    still complete the restore refresh."""
    calls: list[object] = []
    monkeypatch.setattr(state, 'database', SimpleNamespace(init=lambda: calls.append('db')))
    monkeypatch.setattr(
        state, 'auth',
        SimpleNamespace(init=lambda: None, apply_config=lambda _c: None),
    )
    monkeypatch.setattr(state, 'apply_storage_and_recording_settings', lambda: None)
    monkeypatch.setattr(state, 'apply_cameras_settings', lambda _c: None)
    monkeypatch.setattr(backup_module, 'effective_cameras_config', lambda: [])
    monkeypatch.setattr(backup_module, 'effective_auth_config', lambda: {})
    monkeypatch.setattr(backup_module, 'refresh_label_groups', lambda: None)
    monkeypatch.setattr(state, 'reload_detector', None)

    backup_module.refresh_runtime_after_database_restore()

    assert calls == ['db']


@pytest.mark.parametrize(('stored', 'root', 'expected'), [
    ('data/recordings/clip.mp4', '/opt/daygle/data/recordings', 'clip.mp4'),
    ('data/recordings/cam/clip.mp4', '/opt/daygle/data/recordings', 'cam/clip.mp4'),
    ('../media/clip.mp4', '/opt/media', 'clip.mp4'),
    ('data/snapshots/shot.jpg', '/opt/daygle/data/recordings', None),
    ('clip.mp4', '/opt/daygle/data/recordings', 'clip.mp4'),
    ('../../etc/passwd', '/opt/daygle/data/recordings', None),
])
def test_restore_maps_paths_stored_under_a_relative_folder(stored, root, expected):
    relative = backup_module._portable_relative_path(stored, root)
    assert (relative.as_posix() if relative else None) == expected


@pytest.mark.parametrize(('name', 'accepted'), [('./manifest.json', True), ('manifest.json/', False)])
def test_odd_manifest_entries_are_read_or_refused_not_a_server_error(tmp_path, name, accepted):
    archive = tmp_path / 'backup.zip'
    manifest = {'format': backup_module.FULL_BACKUP_FORMAT, 'version': backup_module.FULL_BACKUP_VERSION}
    with zipfile.ZipFile(archive, 'w') as target:
        target.writestr(name, json.dumps(manifest) if accepted else '')
        target.writestr('database/app.sqlite3', b'x')
    if accepted:
        assert backup_module.validate_full_backup(archive) == manifest
        return
    with pytest.raises(HTTPException) as error:
        backup_module.validate_full_backup(archive)
    assert error.value.status_code == 400
