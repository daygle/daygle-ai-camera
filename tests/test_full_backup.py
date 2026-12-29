"""Unit tests for ``app.backup.create_full_backup`` archive creation."""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import app.state as _state  # noqa: E402
import app.backup as backup_module  # noqa: E402


def _make_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE users(id INTEGER PRIMARY KEY, username TEXT)")
        conn.execute("INSERT INTO users(username) VALUES ('admin')")
        conn.commit()
    finally:
        conn.close()


def _configure(monkeypatch, tmp_path: Path) -> tuple[Path, Path, Path]:
    data = tmp_path / "data"
    data.mkdir()
    db_path = data / "daygle.sqlite3"
    _make_db(db_path)
    recordings = tmp_path / "recordings"
    snapshots = tmp_path / "snapshots"
    monkeypatch.setattr(_state, "database", SimpleNamespace(database_path=db_path))
    monkeypatch.setattr(
        backup_module,
        "effective_storage_config",
        lambda: {
            "data_dir": str(data),
            "recordings_dir": str(recordings),
            "snapshots_dir": str(snapshots),
        },
    )
    return db_path, recordings, snapshots


def test_create_full_backup_includes_database_recordings_and_snapshots(tmp_path, monkeypatch):
    _db_path, recordings, snapshots = _configure(monkeypatch, tmp_path)
    (recordings / ".prebuffer").mkdir(parents=True)
    (recordings / ".frames").mkdir()
    (recordings / ".audio").mkdir()
    (recordings / "clip.mp4").write_bytes(b"video-bytes")
    (recordings / ".prebuffer" / "seg.mp4").write_bytes(b"transient")
    (recordings / ".frames" / "latest.jpg").write_bytes(b"transient")
    (recordings / ".audio" / "aud.wav").write_bytes(b"transient")
    snapshots.mkdir()
    (snapshots / "snap.jpg").write_bytes(b"jpg-bytes")

    archive = backup_module.create_full_backup()
    assert archive.suffix == ".zip" and archive.exists()
    try:
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            assert "manifest.json" in names
            # The archived database must carry its REAL filename, not the
            # temporary snapshot name used while the archive is built.
            assert f"database/{_db_path.name}" in names
            db_entries = [n for n in names if n.startswith("database/") and n.endswith(".sqlite3")]
            assert db_entries, "the database snapshot must be inside the archive"
            assert "recordings/clip.mp4" in names
            assert "snapshots/snap.jpg" in names
            # Transient ingest state must never be archived.
            assert not any(
                ".prebuffer" in name or ".frames" in name or ".audio" in name
                for name in names
            )
            manifest = json.loads(zf.read("manifest.json"))
            assert manifest["format"] == "daygle-full-backup"
            assert manifest["database_filename"] == _db_path.name
            # Storage roots are recorded so a future restore can remap the
            # absolute file_path values stored in the database.
            assert manifest["storage"]["recordings_dir"] == str(recordings)
            assert manifest["storage"]["snapshots_dir"] == str(snapshots)
            assert manifest["included"]["recordings"]["files"] == 1
            assert manifest["included"]["snapshots"]["files"] == 1
            assert "events" in manifest["included"]
            assert "models" in manifest["included"]
            assert manifest["included"]["database"]["files"] == 1
            assert manifest["version"] == backup_module.FULL_BACKUP_VERSION

            # The embedded database must be a valid SQLite file that survived the zip.
            embedded = zf.read(db_entries[0])
        extracted = tmp_path / "embedded.sqlite3"
        extracted.write_bytes(embedded)
        conn = sqlite3.connect(str(extracted))
        try:
            assert conn.execute("SELECT username FROM users").fetchone()[0] == "admin"
        finally:
            conn.close()
    finally:
        archive.unlink(missing_ok=True)
    # The temporary snapshot must be cleaned up.
    assert not list(tmp_path.rglob(".full-backup-*.sqlite3"))


def test_create_full_backup_handles_empty_dirs_and_relative_roots(tmp_path, monkeypatch):
    _db_path, recordings, snapshots = _configure(monkeypatch, tmp_path)
    recordings.mkdir(parents=True)
    snapshots.mkdir(parents=True)

    # Relative configured roots must resolve against the process CWD.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        backup_module,
        "effective_storage_config",
        lambda: {
            "data_dir": str(tmp_path / "data"),
            "recordings_dir": "recordings",
            "snapshots_dir": "snapshots",
        },
    )
    archive = backup_module.create_full_backup()
    assert archive.exists()
    try:
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            assert "manifest.json" in names
            assert not any(name.startswith("recordings/") for name in names)
    finally:
        archive.unlink(missing_ok=True)


def test_create_full_backup_skips_backups_dir_inside_recordings(tmp_path, monkeypatch):
    # A config where recordings_dir == data_dir means the backups directory (and
    # any archive written there) lives INSIDE the walked tree. It must be pruned
    # so the archive never contains itself or accumulated backups.
    db_path, _, _ = _configure(monkeypatch, tmp_path)
    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True)
    (data / "clip.mp4").write_bytes(b"video")
    restore_upload = data / '.restore-upload.sqlite3'
    with zipfile.ZipFile(restore_upload, 'w') as pending:
        pending.writestr('manifest.json', '{}')
    for suffix in ('-wal', '-shm', '-journal'):
        db_path.with_name(db_path.name + suffix).write_bytes(b'live database sidecar')
    monkeypatch.setattr(
        backup_module,
        "effective_storage_config",
        lambda: {
            "data_dir": str(data),
            "recordings_dir": str(data),
            "snapshots_dir": str(data),
        },
    )
    archive = backup_module.create_full_backup(restore_upload=restore_upload)
    assert archive.exists()
    try:
        with zipfile.ZipFile(archive) as zf:
            names = set(zf.namelist())
            assert "recordings/clip.mp4" in names
            assert {name for name in names if db_path.name in name} == {f'database/{db_path.name}'}
            assert not any('.full-backup-' in name for name in names)
            assert not any(restore_upload.name in name for name in names)
            assert not any("backups" in name for name in names)
            assert not any("daygle-full-" in name for name in names)
    finally:
        archive.unlink(missing_ok=True)


def test_create_full_backup_uses_default_for_blank_storage_root(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    monkeypatch.chdir(tmp_path)
    storage = backup_module.effective_storage_config()
    storage['events_dir'] = ' '
    monkeypatch.setattr(backup_module, 'effective_storage_config', lambda: storage)
    (tmp_path / '.env').write_text('local secret', encoding='utf-8')
    (tmp_path / 'data' / 'events').mkdir()
    (tmp_path / 'data' / 'events' / 'event.jpg').write_bytes(b'event')
    with zipfile.ZipFile(backup_module.create_full_backup()) as archive:
        assert {name for name in archive.namelist() if name.startswith('events/')} == {'events/event.jpg'}


@pytest.mark.skipif(os.name != 'posix', reason='POSIX permission bits are unavailable')
def test_backup_files_are_private_even_with_a_permissive_umask(tmp_path, monkeypatch):
    _configure(monkeypatch, tmp_path)
    old_umask = os.umask(0)
    try:
        database_backup = backup_module.create_database_backup()
        full_backup = backup_module.create_full_backup()
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(database_backup.parent.stat().st_mode) == 0o700
    for path in (database_backup, full_backup):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_archive_directory_skips_a_clip_purged_mid_scan(tmp_path, monkeypatch):
    """A recording removed by retention mid-scan must not abort the backup.

    ``purge_recordings_by_policy`` runs while a backup can be archiving the
    same tree, so a file can disappear between the ``stat`` and the
    ``ZipFile.write`` that stores it.
    """
    media = tmp_path / 'recordings'
    media.mkdir()
    (media / 'a.mp4').write_bytes(b'a' * 32)
    (media / 'b.mp4').write_bytes(b'b' * 32)
    archive_path = tmp_path / 'archive.zip'
    real_write = zipfile.ZipFile.write
    calls = {'count': 0}

    def flaky_write(self, filename, arcname=None, **kwargs):
        calls['count'] += 1
        if calls['count'] == 1:
            raise FileNotFoundError(str(filename))
        return real_write(self, filename, arcname, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, 'write', flaky_write)
    with zipfile.ZipFile(archive_path, 'w') as archive:
        section = backup_module._archive_directory(
            archive, media, 'recordings',
            excluded_abs=set(), excluded_names=frozenset(),
        )
    assert section['files'] == 1
    with zipfile.ZipFile(archive_path) as zf:
        assert len(zf.namelist()) == 1


def test_extract_full_backup_caps_the_bytes_it_actually_writes(tmp_path, monkeypatch):
    """The size cap must not trust the central directory's claimed sizes.

    ``_validate_full_backup_archive`` sums ``file_size`` from the archive
    metadata, which a crafted archive can understate; without a running cap on
    the extraction stream a zip bomb would fill the staging disk before the
    CRC check failed.
    """
    archive_path = tmp_path / 'bomb.zip'
    with zipfile.ZipFile(archive_path, 'w') as archive:
        archive.writestr('database/daygle.sqlite3', b'x' * 4096)
        archive.writestr('manifest.json', '{}')
    monkeypatch.setattr(
        backup_module,
        '_validate_full_backup_archive',
        lambda _path: ({}, 'database/daygle.sqlite3'),
    )
    monkeypatch.setattr(backup_module, 'FULL_BACKUP_MAX_UNCOMPRESSED_BYTES', 1024)
    with pytest.raises(HTTPException) as excinfo:
        backup_module._extract_full_backup(archive_path, tmp_path / 'staging')
    assert excinfo.value.status_code == 400
