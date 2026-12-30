"""Database backup, restore and retention purge helpers.

Constants:
- ``DATABASE_RESTORE_REQUIRED_TABLES`` -- tables a valid restore must contain
- ``DATABASE_RESTORE_LOCK`` -- process-wide lock serialising database overwrites

Helpers:
- ``backup_directory()`` -- compute (and create) the data/backups directory
- ``safe_backup_timestamp()`` -- UTC timestamp for backup file names
- ``create_database_backup(prefix)`` -- SQLite online backup to a timestamped file
- ``validate_restore_database(path)`` -- integrity-check an uploaded database
- ``validate_full_backup(path)`` -- validate a full-backup ZIP manifest and members
- ``restore_full_backup(path)`` -- restore database, media and model artifacts
- ``overwrite_database_from_file(restore_source)`` -- hot-swap the live database
- ``refresh_runtime_after_database_restore()`` -- re-init singletons after a restore
- ``clean_up_backup_files(*, at_startup)`` -- drop unfinished and expired backup files
- ``purge_recordings_by_policy(*, force)`` -- age out old recordings and files
- ``purge_camera_diagnostics_by_policy()`` -- age out old camera-log rows
- ``purge_ai_diagnostics_by_policy()`` -- age out old AI-log rows

After a restore, the runtime singletons are rebuilt through the callables
registered on :mod:`app.state`.
"""
from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta, UTC
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import HTTPException

import app.state as _state
from app.config_facades import (
    DEFAULT_STORAGE_CONFIG,
    effective_ai_config,
    effective_auth_config,
    effective_cameras_config,
    effective_face_recognition_config,
    effective_recording_config,
    effective_storage_config,
)
from app.database import AUDIT_LOG_IMMUTABLE_TRIGGERS
from app.db.descriptions import EVENT_DESCRIPTION_FTS_DDL, EVENT_DESCRIPTION_TRIGGERS
from app.label_groups import refresh_label_groups
from app.recording_files import delete_recording_files, delete_snapshot_files
from app.media_utils import safe_storage_path
from app.utils import normalize_bool_setting

logger = logging.getLogger('daygle.ai.storage')

DATABASE_RESTORE_REQUIRED_TABLES: set[str] = {'events', 'detections', 'app_settings', 'users'}
DATABASE_RESTORE_LOCK: threading.Lock = threading.Lock()
FULL_BACKUP_FORMAT = 'daygle-full-backup'
FULL_BACKUP_VERSION = 2
SUPPORTED_FULL_BACKUP_VERSIONS = {1, FULL_BACKUP_VERSION}
FULL_BACKUP_MAX_MANIFEST_BYTES = 1024 * 1024
# Module-level so tests can point backups at a temporary models directory.
MODELS_ROOT = (Path(__file__).resolve().parent.parent / 'models').resolve(strict=False)
# Far above any real library, so a backup this app made is never refused. What
# actually limits a restore is the room on the drive (``_require_space``).
FULL_BACKUP_MAX_MEMBERS = 5_000_000
FULL_BACKUP_MAX_UNCOMPRESSED_BYTES = 16 * 1024 ** 4
# A backup being built or downloaded is hidden under this prefix, so one that a
# restart or a lost connection left behind can be told from a file to keep.
BACKUP_WORK_PREFIX = '.building-'
# How long safety backups are kept, and recordings a restored database does not
# know: long enough to notice a wrong restore and go back.
SAFETY_BACKUP_KEEP_SECONDS = 14 * 86400.0
_SAFETY_BACKUP_RE = re.compile(r'pre-(?:restore|update)-daygle-(?:database|full)-\d{8}T\d{6}Z-\w+\.(?:sqlite3|zip)')
_WORK_FILE_KEEP_SECONDS = 86400.0
LAST_RESTORE_SETTING = 'last_restore'


class FullRestoreRollbackError(RuntimeError):
    """A full restore failed and media rollback could not finish cleanly."""


def _normalize_ddl(sql: str | None) -> str:
    """Normalise a CREATE statement for allowlist comparison.

    Collapses runs of whitespace, drops the ``IF NOT EXISTS`` clause and the
    trailing statement terminator (both of which ``sqlite_master.sql`` strips)
    so a trigger stored in an uploaded backup compares equal to the canonical
    DDL regardless of formatting. Comparison is case-insensitive.
    """
    collapsed = ' '.join((sql or '').split())
    collapsed = collapsed.replace('CREATE TRIGGER IF NOT EXISTS', 'CREATE TRIGGER')
    collapsed = collapsed.replace('CREATE VIRTUAL TABLE IF NOT EXISTS', 'CREATE VIRTUAL TABLE')
    return collapsed.rstrip(' ;').lower()


# Allowlist of the application's own triggers, keyed by name -> normalised
# body. A trigger in an uploaded backup is accepted only if BOTH its name and
# its normalised body match an entry here; every other trigger and all views
# are rejected by ``overwrite_database_from_file``.
_ALLOWED_TRIGGER_DDL: dict[str, str] = {
    name: _normalize_ddl(sql)
    for name, sql in {**AUDIT_LOG_IMMUTABLE_TRIGGERS, **EVENT_DESCRIPTION_TRIGGERS}.items()
}
# The only virtual table the application creates: the full-text index over AI
# event descriptions. Any other virtual table in an uploaded backup is
# rejected, like an unknown trigger (a virtual table runs module code on use).
_ALLOWED_VIRTUAL_TABLE_DDL: dict[str, str] = {
    'event_description_fts': _normalize_ddl(EVENT_DESCRIPTION_FTS_DDL),
}


def backup_directory() -> Path:
    backups_dir = Path(str(effective_storage_config().get('data_dir') or 'data')) / 'backups'
    backups_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return backups_dir


def safe_backup_timestamp() -> str:
    return datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')


def _private_temp_path(directory: Path, prefix: str, suffix: str) -> Path:
    fd, path = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=suffix)
    os.close(fd)
    return Path(path)


def _remove_sign_ins(connection: sqlite3.Connection) -> None:
    """Delete every signed-in session from a database copy.

    A session row is as good as a password: whoever holds a backup file could
    copy one into a browser cookie and be signed in. A restored one would also
    bring back sessions that had since been signed out or revoked.
    ``secure_delete`` overwrites the rows, which SQLite otherwise leaves
    readable in the file's free space.
    """
    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'user_sessions'"
    ).fetchone() is None:
        return
    connection.execute('PRAGMA secure_delete = ON')
    connection.execute('DELETE FROM user_sessions')
    connection.commit()


def _record_restore(connection: sqlite3.Connection) -> None:
    """Note the restore in the database being restored (see ``unknown_footage_cutoff``)."""
    now = datetime.now(UTC)
    connection.execute(
        'INSERT OR REPLACE INTO app_settings (key, value, updated_at) VALUES (?, ?, ?)',
        (LAST_RESTORE_SETTING, json.dumps({'at': now.timestamp()}), now.isoformat()),
    )
    connection.commit()


def _online_backup_snapshot(source_path: str | Path, destination_path: str | Path, *, failure_detail: str) -> None:
    """Copy *source_path* to *destination_path* via SQLite's online-backup API.

    ``source.backup()`` performs a page-by-page scan-and-copy that folds in WAL
    frames, so the copy is by-construction physically consistent even while the
    source connection is mid-write. ``PRAGMA integrity_check`` then confirms the
    page tree + free lists on the new file BEFORE callers declare success (N1):
    torn writes, power loss, or mid-cycle filesystem faults are rejected here
    instead of surfacing during a restore.
    """
    source = sqlite3.connect(str(source_path))
    try:
        destination = sqlite3.connect(str(destination_path))
        try:
            source.backup(destination)
            _remove_sign_ins(destination)
        finally:
            destination.close()
    finally:
        source.close()
    verify = sqlite3.connect(str(destination_path))
    try:
        integrity = verify.execute('PRAGMA integrity_check').fetchone()
        if not integrity or str(integrity[0]).lower() != 'ok':
            offending = '<none>' if not integrity else str(integrity[0])
            raise HTTPException(status_code=500, detail=f'{failure_detail} ({offending})')
    finally:
        verify.close()


def _keep_backup(path: Path) -> Path:
    """Give a finished backup its visible name; from now on it is kept."""
    kept = path.with_name(backup_download_name(path))
    os.replace(path, kept)
    return kept


def backup_download_name(path: Path) -> str:
    return path.name.removeprefix(BACKUP_WORK_PREFIX)


def create_database_backup(prefix: str = 'daygle-database', *, keep: bool = False) -> Path:
    """Back up the database. Without ``keep`` the caller deletes the file."""
    backup_path = _private_temp_path(
        backup_directory(), f'{BACKUP_WORK_PREFIX}{prefix}-{safe_backup_timestamp()}-', '.sqlite3',
    )
    try:
        _online_backup_snapshot(
            _state.database.database_path,
            backup_path,
            failure_detail='Backup failed integrity check',
        )
        return _keep_backup(backup_path) if keep else backup_path
    except BaseException:
        backup_path.unlink(missing_ok=True)
        raise


def _snapshot_database_file(destination: Path) -> None:
    """Snapshot the live database for a full-backup archive."""
    _online_backup_snapshot(
        _state.database.database_path,
        destination,
        failure_detail='Full backup database snapshot failed integrity check',
    )


def _archive_directory(
    archive,
    source_root: Path,
    arc_prefix: str,
    *,
    excluded_abs: set[Path],
    excluded_names: frozenset[str],
) -> dict[str, int]:
    """Zip *source_root* into *archive* under ``arc_prefix/``.

    Symlinks and other non-regular files are skipped. Entries in
    ``excluded_names`` (rolling ingest state, the backups dir) and any path in
    ``excluded_abs`` (the live database, the archive itself) are pruned. Media
    is already compressed, so files >= 1 MiB are stored verbatim instead of
    re-deflating gigabytes of video.
    """
    manifest_section = {'files': 0, 'bytes': 0}
    if not source_root.exists():
        return manifest_section
    for dirpath, dirnames, filenames in os.walk(source_root, followlinks=False):
        current = Path(dirpath)
        kept: list[str] = []
        for name in dirnames:
            child = current / name
            if (
                name.casefold() in excluded_names
                or child.is_symlink()
                or child in excluded_abs
            ):
                continue
            kept.append(name)
        dirnames[:] = kept
        for name in filenames:
            child = current / name
            if name.casefold() in excluded_names or child in excluded_abs:
                continue
            # Skip capture/render intermediates: a mid-write temp clip, audio-
            # mux staging copy, or concat manifest would be archived torn and
            # unplayable, and each is deleted moments after render anyway.
            lower = name.lower()
            if (
                lower.endswith('.concat.txt')
                or lower.endswith('.audio.mp4')
                or '.prebuffer.tmp.' in lower
                or '.recording.tmp.' in lower
            ):
                continue
            arcname = f'{arc_prefix}/{child.relative_to(source_root).as_posix()}'
            try:
                file_stat = child.lstat()
            except OSError:
                continue
            if not stat.S_ISREG(file_stat.st_mode):
                continue
            size = file_stat.st_size
            try:
                if size < 1024 * 1024:
                    archive.write(child, arcname, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
                else:
                    archive.write(child, arcname, compress_type=zipfile.ZIP_STORED)
            except FileNotFoundError:
                # Retention (``purge_recordings_by_policy``, every five
                # minutes) can delete a clip between the ``stat`` above and
                # this write. ``ZipFile.write`` stats and opens the file BEFORE
                # adding the member, so a vanished one leaves the archive
                # intact -- skip it rather than fail the whole backup.
                continue
            manifest_section['files'] += 1
            manifest_section['bytes'] += size
    return manifest_section


def _resolve_storage_root(storage_config: dict[str, Any], key: str) -> Path:
    raw = str(storage_config.get(key) or '').strip() or DEFAULT_STORAGE_CONFIG[key]
    return Path(raw).expanduser().resolve()


def create_full_backup(
    prefix: str = 'daygle-full', *, restore_upload: Path | None = None, keep: bool = False,
    directory: Path | None = None,
) -> Path:
    """Create a downloadable zip containing the database, recordings, and snapshots.

    The archive is intentionally a zip (openable on Windows and Linux without
    extra tooling) and contains:

    * ``database/<name>.sqlite3`` - a consistent online-backup snapshot of the
      live database (metadata, settings, users, recording rows).
    * ``recordings/`` - final event + continuous clips (the rolling
      ``.prebuffer`` / ``.frames`` / ``.audio`` ingest state is EXCLUDED - it
      is regenerated continuously and would only bloat the archive).
    * ``snapshots/`` - saved event snapshots.
    * ``events/`` - legacy event artifacts, when present.
    * ``models/`` - installed detection and sound-model assets.
    * ``manifest.json`` - format marker, timestamp, and per-section file
      counts/sizes for restore-time verification.

    ``directory`` builds it on another drive instead of in the backups folder.

    Returns the archive path; without ``keep`` the caller is responsible for
    deleting it once served. The temporary database snapshot is always cleaned up here.
    """
    storage_config = effective_storage_config()

    recordings_root = _resolve_storage_root(storage_config, 'recordings_dir')
    snapshots_root = _resolve_storage_root(storage_config, 'snapshots_dir')
    events_root = _resolve_storage_root(storage_config, 'events_dir')
    models_root = MODELS_ROOT
    directory = directory or backup_directory()
    _require_space_for_full_backup(
        (recordings_root, snapshots_root, events_root, models_root), restore_upload, directory,
    )
    archive_path = _private_temp_path(
        directory, f'{BACKUP_WORK_PREFIX}{prefix}-{safe_backup_timestamp()}-', '.zip',
    )
    database_path = Path(_state.database.database_path).absolute()
    db_filename = database_path.name
    excluded_names = frozenset({'.prebuffer', '.frames', '.audio', 'backups'})
    db_snapshot = None
    try:
        db_snapshot = _private_temp_path(database_path.parent, '.full-backup-', '.sqlite3')
        excluded_abs = {archive_path.resolve()}
        for path in (database_path, db_snapshot, restore_upload):
            if path is None:
                continue
            for location in {path, path.resolve()}:
                excluded_abs.update(
                    location.with_name(location.name + suffix) for suffix in ('', '-wal', '-shm', '-journal')
                )
        _snapshot_database_file(db_snapshot)
        included: dict[str, Any] = {}
        with zipfile.ZipFile(archive_path, 'w', allowZip64=True) as archive:
            try:
                db_size = db_snapshot.stat().st_size
            except OSError:
                db_size = 0
            archive.write(db_snapshot, f'database/{db_filename}', compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
            included['database'] = {'files': 1, 'bytes': db_size}
            included['recordings'] = _archive_directory(
                archive, recordings_root, 'recordings',
                excluded_abs=excluded_abs, excluded_names=excluded_names,
            )
            included['snapshots'] = _archive_directory(
                archive, snapshots_root, 'snapshots',
                excluded_abs=excluded_abs, excluded_names=excluded_names,
            )
            included['events'] = _archive_directory(
                archive, events_root, 'events',
                excluded_abs=excluded_abs, excluded_names=excluded_names,
            )
            included['models'] = _archive_directory(
                archive, models_root, 'models',
                excluded_abs=excluded_abs, excluded_names=frozenset(),
            )
            manifest = {
                'format': FULL_BACKUP_FORMAT,
                'version': FULL_BACKUP_VERSION,
                'created_at': datetime.now(UTC).isoformat(),
                'database_filename': db_filename,
                'storage': {
                    'data_dir': str(storage_config.get('data_dir') or ''),
                    # Resolved absolute roots: the database's ``file_path``
                    # values are absolute, so record the same form to let a
                    # future restore remap them accurately.
                    'recordings_dir': str(recordings_root),
                    'snapshots_dir': str(snapshots_root),
                    'events_dir': str(events_root),
                    'database': str(Path(str(_state.database.database_path)).resolve(strict=False)),
                    'models_dir': str(models_root),
                },
                'included': included,
            }
            archive.writestr(
                'manifest.json',
                json.dumps(manifest, indent=2, sort_keys=True),
                compress_type=zipfile.ZIP_DEFLATED,
            )
        return _keep_backup(archive_path) if keep else archive_path
    except BaseException:
        archive_path.unlink(missing_ok=True)
        raise
    finally:
        if db_snapshot is not None:
            db_snapshot.unlink(missing_ok=True)


def _normalise_archive_member(name: str) -> str:
    if not name or '\x00' in name or '\\' in name:
        raise HTTPException(status_code=400, detail='Full backup contains an invalid archive path.')
    path = PurePosixPath(name)
    if path.is_absolute() or any(part in {'', '.', '..'} for part in path.parts):
        raise HTTPException(status_code=400, detail='Full backup contains an unsafe archive path.')
    return path.as_posix()


def _validate_full_backup_archive(path: Path) -> tuple[dict[str, Any], str]:
    try:
        archive = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise HTTPException(status_code=400, detail='Uploaded full backup is not a valid ZIP archive.') from exc
    try:
        infos = archive.infolist()
        if len(infos) > FULL_BACKUP_MAX_MEMBERS:
            raise HTTPException(status_code=400, detail='Full backup contains too many files.')
        total_size = 0
        names: set[str] = set()
        file_members: set[str] = set()
        allowed_roots = {'database', 'recordings', 'snapshots', 'events', 'models'}
        database_members: list[str] = []
        manifest_info: zipfile.ZipInfo | None = None
        for info in infos:
            name = _normalise_archive_member(info.filename)
            if name in names:
                raise HTTPException(status_code=400, detail='Full backup contains duplicate archive paths.')
            names.add(name)
            if info.flag_bits & 0x1:
                raise HTTPException(status_code=400, detail='Full backup contains an encrypted file.')
            if not info.is_dir():
                file_members.add(name)
            mode = (info.external_attr >> 16) & 0o170000
            if mode == 0o120000:
                raise HTTPException(status_code=400, detail='Full backup contains a symbolic link.')
            if name == 'manifest.json':
                if not info.is_dir():
                    manifest_info = info
            else:
                root = name.split('/', 1)[0]
                if root not in allowed_roots:
                    raise HTTPException(status_code=400, detail='Full backup contains an unexpected archive section.')
                # Full backups never contain live ingest state. Reject it in
                # every media section: configured storage roots can overlap.
                if root in {'recordings', 'snapshots', 'events'} and any(
                    part.casefold() in {'.prebuffer', '.frames', '.audio', 'backups'}
                    for part in PurePosixPath(name).parts[1:]
                ):
                    raise HTTPException(status_code=400, detail='Full backup contains a reserved runtime directory.')
                if root == 'database' and not info.is_dir():
                    database_members.append(name)
            total_size += max(0, int(info.file_size))
            if total_size > FULL_BACKUP_MAX_UNCOMPRESSED_BYTES:
                raise HTTPException(status_code=400, detail='Full backup is too large to restore safely.')
        # A file member cannot also be a parent directory of another member:
        # extraction would fail with FileExistsError/IsADirectoryError (HTTP 500)
        # instead of rejecting the malformed archive as a client error.
        for name in file_members:
            for parent in PurePosixPath(name).parents:
                if parent.as_posix() in file_members:
                    raise HTTPException(status_code=400, detail='Full backup contains conflicting archive paths.')
        if manifest_info is None:
            raise HTTPException(status_code=400, detail='Full backup is missing manifest.json.')
        if manifest_info.file_size > FULL_BACKUP_MAX_MANIFEST_BYTES:
            raise HTTPException(status_code=400, detail='Full backup manifest is too large.')
        try:
            manifest = json.loads(archive.read(manifest_info))
        except (OSError, ValueError, UnicodeDecodeError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
            raise HTTPException(status_code=400, detail='Full backup manifest is invalid.') from exc
        if not isinstance(manifest, dict) or manifest.get('format') != FULL_BACKUP_FORMAT:
            raise HTTPException(status_code=400, detail='Uploaded ZIP is not a Daygle full backup.')
        try:
            version = int(manifest.get('version', 0))
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail='Full backup manifest version is invalid.') from exc
        if version not in SUPPORTED_FULL_BACKUP_VERSIONS:
            raise HTTPException(status_code=400, detail='This full backup version is not supported by the installed application.')
        if len(database_members) != 1 or not database_members[0].lower().endswith('.sqlite3'):
            raise HTTPException(status_code=400, detail='Full backup must contain exactly one SQLite database.')
        return manifest, database_members[0]
    finally:
        archive.close()


def validate_full_backup(path: Path) -> dict[str, Any]:
    """Validate a full-backup container without extracting or changing state."""
    manifest, _database_member = _validate_full_backup_archive(path)
    return manifest


def _extract_full_backup(path: Path, destination: Path) -> tuple[dict[str, Any], Path]:
    manifest, database_member = _validate_full_backup_archive(path)
    destination.mkdir(parents=True, exist_ok=True)
    written_total = 0
    try:
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                name = _normalise_archive_member(info.filename)
                if info.is_dir():
                    continue
                target = (destination / name).resolve(strict=False)
                if not target.is_relative_to(destination.resolve(strict=False)):
                    raise HTTPException(status_code=400, detail='Full backup extraction escaped its staging directory.')
                target.parent.mkdir(parents=True, exist_ok=True)
                # Enforce the size cap on the bytes actually written, not on the
                # ``file_size`` the central directory claims: that number is
                # attacker-controlled metadata, so a crafted archive can understate
                # it and a zip bomb would fill the staging disk before the CRC
                # check failed.
                with archive.open(info, 'r') as source, target.open('wb') as output:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        written_total += len(chunk)
                        if written_total > FULL_BACKUP_MAX_UNCOMPRESSED_BYTES:
                            raise HTTPException(
                                status_code=400,
                                detail='Full backup is too large to restore safely.',
                            )
                        output.write(chunk)
    except HTTPException:
        raise
    except (OSError, zipfile.BadZipFile, RuntimeError, NotImplementedError, EOFError) as exc:
        # Corrupt/unsupported members (bad CRC, unsupported compression,
        # encrypted entry, path conflict) are a bad upload, not a server fault.
        raise HTTPException(status_code=400, detail='Full backup contains invalid or conflicting archive paths.') from exc
    return manifest, destination / database_member


def _portable_relative_path(raw_path: Any, source_root: Any) -> Path | None:
    raw = str(raw_path or '').strip().replace('\\', '/')
    source = str(source_root or '').strip().replace('\\', '/').rstrip('/')
    if not raw or not source:
        return None
    raw_cmp = raw.casefold()
    source_cmp = source.casefold()
    prefix = source_cmp + '/'
    if raw_cmp.startswith(prefix):
        relative = raw[len(source) + 1:]
    elif not raw.startswith('/') and not (len(raw) > 1 and raw[1] == ':'):
        # A relative storage folder ("data/recordings") is stored in front of
        # the file name as it was configured, while the manifest records the
        # resolved folder: drop the parts the two share.
        parts = [part for part in PurePosixPath(raw).parts if part != '..']
        folded = [part.casefold() for part in parts]
        root_parts = [part.casefold() for part in PurePosixPath(source).parts]
        shared = next(
            (count for count in range(min(len(parts) - 1, len(root_parts)), 0, -1)
             if folded[:count] == root_parts[-count:]),
            0,
        )
        if not shared and len(parts) > 1:
            return None  # belongs to another storage folder
        relative = '/'.join(parts[shared:])
    else:
        return None
    relative_path = PurePosixPath(relative)
    if not relative or relative_path.is_absolute() or any(part in {'', '.', '..'} for part in relative_path.parts):
        return None
    return Path(*relative_path.parts)


def _remap_restored_database(database_path: Path, manifest: dict[str, Any], target_storage: dict[str, Any]) -> None:
    source_storage = manifest.get('storage') if isinstance(manifest.get('storage'), dict) else {}
    mappings = (
        ('recordings_dir', 'recordings_dir', ('recordings', 'file_path')),
        ('snapshots_dir', 'snapshots_dir', ('events', 'snapshot_path')),
        ('snapshots_dir', 'snapshots_dir', ('events', 'thumbnail_path')),
        ('snapshots_dir', 'snapshots_dir', ('recordings', 'thumbnail_path')),
        ('events_dir', 'events_dir', ('events', 'snapshot_path')),
    )
    conn = sqlite3.connect(str(database_path))
    try:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for source_key, target_key, (table, column) in mappings:
            if table not in tables:
                continue
            columns = {row[1] for row in conn.execute(f'PRAGMA table_info("{table}")')}
            if column not in columns:
                continue
            source_root = source_storage.get(source_key)
            target_root = _resolve_storage_root(target_storage, target_key)
            rows = conn.execute(f'SELECT rowid, "{column}" FROM "{table}" WHERE "{column}" IS NOT NULL').fetchall()
            updates: list[tuple[str, int]] = []
            for rowid, raw_value in rows:
                relative = _portable_relative_path(raw_value, source_root)
                if relative is not None:
                    updates.append((str(target_root / relative), rowid))
            # One executemany per table/column instead of a statement per row --
            # a large library can carry hundreds of thousands of media paths.
            if updates:
                conn.executemany(
                    f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?',
                    updates,
                )
        if 'app_settings' in tables:
            row = conn.execute("SELECT value FROM app_settings WHERE key = 'storage'").fetchone()
            if row:
                try:
                    storage_override = json.loads(row[0])
                except (TypeError, ValueError):
                    storage_override = None
                if isinstance(storage_override, dict):
                    for key in ('data_dir', 'snapshots_dir', 'events_dir', 'recordings_dir'):
                        if target_storage.get(key):
                            storage_override[key] = str(_resolve_storage_root(target_storage, key))
                    storage_override['database'] = str(Path(str(_state.database.database_path)).resolve(strict=False))
                    conn.execute(
                        "UPDATE app_settings SET value = ?, updated_at = ? WHERE key = 'storage'",
                        (json.dumps(storage_override), datetime.now(UTC).isoformat()),
                    )
        conn.commit()
    finally:
        conn.close()
    # This restore wrote ``app_settings`` on a raw connection, bypassing
    # ``set_setting``, so drop the live instance's cached settings to avoid
    # serving the pre-restore config until the next write.
    database = getattr(_state, 'database', None)
    if database is not None and hasattr(database, 'invalidate_setting_cache'):
        database.invalidate_setting_cache()


def _iter_restored_files(source: Path, target: Path) -> Iterator[tuple[Path, Path]]:
    if not source.exists():
        return
    if target.is_symlink():
        raise HTTPException(status_code=400, detail='Configured restore directory is a symbolic link.')
    target.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(source, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = [name for name in dirnames if not (current / name).is_symlink()]
        for name in filenames:
            source_file = current / name
            if source_file.is_symlink():
                raise HTTPException(status_code=400, detail='Full backup contains a symbolic link.')
            relative = source_file.relative_to(source)
            current_target = target
            for part in relative.parts[:-1]:
                current_target = current_target / part
                if current_target.is_symlink():
                    raise HTTPException(status_code=400, detail='Configured restore directory contains a symbolic link.')
            raw_target_file = target / relative
            if raw_target_file.is_symlink():
                raise HTTPException(status_code=400, detail='Configured restore directory contains a symbolic link.')
            target_file = raw_target_file.resolve(strict=False)
            if not target_file.is_relative_to(target.resolve(strict=False)):
                raise HTTPException(status_code=400, detail='Full backup media path is unsafe.')
            yield source_file, target_file


def _stage_restored_tree(source: Path, target: Path) -> list[tuple[Path, Path]]:
    """Move restored files beside their targets without replacing live files."""
    staged: list[tuple[Path, Path]] = []
    try:
        for source_file, target_file in _iter_restored_files(source, target):
            target_file.parent.mkdir(parents=True, exist_ok=True)
            # A new directory entry, never a write into the existing inode,
            # which may be hard-linked to a file outside the restore root.
            fd, temp_name = tempfile.mkstemp(prefix='.restore-', dir=target_file.parent)
            os.close(fd)
            temp_file = Path(temp_name)
            try:
                try:
                    os.replace(source_file, temp_file)
                except OSError as exc:
                    # The recordings can be on another drive than the database.
                    if exc.errno != errno.EXDEV:
                        raise
                    shutil.copy2(source_file, temp_file)
            except BaseException:
                temp_file.unlink(missing_ok=True)
                raise
            staged.append((temp_file, target_file))
    except BaseException:
        for temp_file, _target_file in staged:
            temp_file.unlink(missing_ok=True)
        raise
    return staged


def _commit_staged_files(staged: list[tuple[Path, Path]]) -> list[tuple[Path, Path | None]]:
    """Replace live target files with staged files, keeping old files for rollback."""
    committed: list[tuple[Path, Path | None]] = []
    try:
        for temp_file, target_file in staged:
            backup_file: Path | None = None
            if target_file.exists():
                fd, backup_name = tempfile.mkstemp(prefix='.restore-old-', dir=target_file.parent)
                os.close(fd)
                backup_file = Path(backup_name)
                try:
                    os.replace(target_file, backup_file)
                except BaseException:
                    backup_file.unlink(missing_ok=True)
                    raise
            committed_entry = (target_file, backup_file)
            try:
                os.replace(temp_file, target_file)
            except BaseException:
                # Include this target in the single rollback below. The old file
                # was already moved to ``backup_file``, so it must be restored
                # with the earlier committed files.
                committed.append(committed_entry)
                raise
            committed.append(committed_entry)
    except BaseException as exc:
        failures = _rollback_committed_files(committed)
        if failures:
            raise _rollback_failure_error(failures, exc) from exc
        raise
    return committed


def _rollback_committed_files(committed: list[tuple[Path, Path | None]]) -> list[str]:
    failures: list[str] = []
    for target_file, backup_file in reversed(committed):
        try:
            if backup_file is not None:
                os.replace(backup_file, target_file)
            else:
                target_file.unlink(missing_ok=True)
        except OSError as exc:
            if backup_file is not None:
                failures.append(
                    f'restore original {target_file} from saved copy {backup_file}: {exc}'
                )
            else:
                failures.append(f'remove restored file {target_file}: {exc}')
    return failures


def _rollback_failure_error(failures: list[str], cause: BaseException) -> FullRestoreRollbackError:
    return FullRestoreRollbackError(
        'Full restore failed and media rollback was incomplete. Manual recovery is required: '
        'original files saved in .restore-old-* copies must be restored. '
        f'Failed rollback actions: {"; ".join(failures)}. Original error: {cause}'
    )


def _discard_commit_backups(committed: list[tuple[Path, Path | None]]) -> None:
    for _target_file, backup_file in committed:
        if backup_file is not None:
            with contextlib.suppress(OSError):
                backup_file.unlink(missing_ok=True)


def restore_full_backup(path: Path) -> dict[str, Any]:
    """Restore a full backup's database, media, and model artifacts.

    The archive is extracted into a private staging directory first. Database
    media paths and the persisted storage override are rewritten from the
    source machine's roots to the current installation's roots before the
    validated database is installed. Secrets from environment variables and
    the protected Cloudflare token file are intentionally not imported.
    """
    target_storage = effective_storage_config()
    database_parent = Path(str(_state.database.database_path)).resolve(strict=False).parent
    with tempfile.TemporaryDirectory(prefix='.full-restore-', dir=str(database_parent)) as staging_name:
        staging = Path(staging_name)
        manifest, staged_database = _extract_full_backup(path, staging)
        validate_restore_database(staged_database)
        _remap_restored_database(staged_database, manifest, target_storage)
        validate_restore_database(staged_database)
        storage_targets = {
            'recordings': _resolve_storage_root(target_storage, 'recordings_dir'),
            'snapshots': _resolve_storage_root(target_storage, 'snapshots_dir'),
            'events': _resolve_storage_root(target_storage, 'events_dir'),
            'models': MODELS_ROOT,
        }
        # Stage every restored file beside its target first, then replace live
        # files and swap the database. If staging, replacement, or the database
        # swap fails, roll the live media back so the old database never stays
        # paired with restored files.
        staged_by_section: dict[str, list[tuple[Path, Path]]] = {}
        staged_files: list[tuple[Path, Path]] = []
        try:
            for section, target in storage_targets.items():
                staged = _stage_restored_tree(staging / section, target)
                staged_by_section[section] = staged
                staged_files.extend(staged)
            committed = _commit_staged_files(staged_files)
            try:
                overwrite_database_from_file(staged_database)
            except BaseException as exc:
                failures = _rollback_committed_files(committed)
                if failures:
                    raise _rollback_failure_error(failures, exc) from exc
                raise
            _discard_commit_backups(committed)
        finally:
            for temp_file, _target_file in staged_files:
                temp_file.unlink(missing_ok=True)
        copied = {
            section: len(staged)
            for section, staged in staged_by_section.items()
        }
    return {'version': manifest.get('version'), 'copied': copied}


def _validate_restore_schema(source: sqlite3.Connection) -> None:
    """Reject executable schema before inspecting or rewriting uploaded rows."""
    with contextlib.suppress(AttributeError, sqlite3.NotSupportedError):
        source.enable_load_extension(False)
    rows = source.execute(
        "SELECT type, name, sql FROM sqlite_master "
        "WHERE (type IN ('view', 'trigger') "
        "OR (type = 'table' AND UPPER(sql) LIKE 'CREATE VIRTUAL TABLE%')) "
        "AND sql IS NOT NULL AND sql <> ''"
    ).fetchall()
    offending = [
        (row[0] if row[0] != 'table' else 'virtual table', row[1])
        for row in rows
        if not (
            (row[0] == 'trigger' and _ALLOWED_TRIGGER_DDL.get(row[1]) == _normalize_ddl(row[2]))
            or (row[0] == 'table' and _ALLOWED_VIRTUAL_TABLE_DDL.get(row[1]) == _normalize_ddl(row[2]))
        )
    ]
    if offending:
        sample = ', '.join(f'{typ}:{name}' for typ, name in offending[:5])
        raise HTTPException(
            status_code=400,
            detail=f'Restored database contains unexpected views or triggers ({sample}); restore rejected.',
        )


def validate_restore_database(path: Path) -> None:
    try:
        db = sqlite3.connect(path)
        try:
            _validate_restore_schema(db)
            integrity = db.execute('PRAGMA integrity_check').fetchone()
            if not integrity or str(integrity[0]).lower() != 'ok':
                raise HTTPException(status_code=400, detail='Uploaded database failed SQLite integrity check.')
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
            missing = sorted(DATABASE_RESTORE_REQUIRED_TABLES - tables)
            if missing:
                raise HTTPException(status_code=400, detail=f"Uploaded database is missing required table(s): {', '.join(missing)}.")
            admin_count = db.execute("SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1").fetchone()[0]
            if int(admin_count) < 1:
                raise HTTPException(status_code=400, detail='Uploaded database must include at least one active administrator account.')
        finally:
            db.close()
    except sqlite3.DatabaseError as exc:
        raise HTTPException(status_code=400, detail='Uploaded file is not a valid SQLite database.') from exc


def overwrite_database_from_file(restore_source: Path) -> None:
    # Flush pending WAL frames into the main database file before overwriting so
    # that frames written by the live connection cannot be replayed on top of the
    # restored data after the backup completes.
    live_flush = sqlite3.connect(str(_state.database.database_path))
    try:
        live_flush.execute('PRAGMA wal_checkpoint(TRUNCATE)')
    finally:
        live_flush.close()

    # C2 fix: harden the SQLite restore path against malicious backup files.
    # The pre-restore validation in ``validate_restore_database`` already
    # checks integrity + minimum tables + admin presence, but it does NOT
    # inspect stored SQL or control extension loading. Two additional
    # defences are applied HERE, on the connection that backs the upcoming
    # ``source.backup(...)``:
    #
    # 1. ``enable_load_extension(False)`` is called explicitly. Python's
    #    standard library disables extension loading by default on 3.12+ but
    #    some distros / SQLite compile flags flip the default; the explicit
    #    call is a no-op when already disabled and a belt-and-braces fix
    #    when it isn't. Without this, a stored trigger / view whose body
    #    calls ``SELECT load_extension('/tmp/evil.so')`` would autoload
    #    attacker code on the first connection-using query after restore.
    #
    # 2. ``sqlite_master`` is queried for VIEWs and TRIGGERs. The application
    #    ships only the triggers it creates itself (the immutable audit-log
    #    guards and the description search index's sync triggers) and no views.
    #    Those triggers are allowlisted by their exact (normalised) body, so an attacker cannot smuggle a ``load_extension`` / ``readfile``
    #    / ``writefile`` payload under a trusted trigger NAME. Any other
    #    trigger, and ANY view, is rejected with HTTP 400 before any row-level
    #    SQL is run. This blocks the wrapper vectors that can ride inside a
    #    view or trigger body even when the live application never queries
    #    them explicitly, while still permitting a legitimate backup produced
    #    by this application (which always carries the audit-log triggers).
    #
    # Both defences are evaluated on the OPEN ``source`` connection; the
    # subsequent ``source.backup(...)`` reuses the same connection after the
    # checks pass, so the destination receives the still-validated schema.
    source = sqlite3.connect(str(restore_source))
    try:
        _validate_restore_schema(source)
        # Backups made by earlier versions still carry sessions. Remove them
        # before the copy, so they never exist in the live database.
        _remove_sign_ins(source)
        # In the same step as the swap, so no clean-up can run in between.
        _record_restore(source)
        destination = sqlite3.connect(str(_state.database.database_path))
        try:
            source.backup(destination)
            try:
                checkpoint = destination.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                if checkpoint and checkpoint[0] != 0:
                    logger.warning('Database restore WAL checkpoint returned error code %s', checkpoint[0])
            except (sqlite3.Error, OSError):
                logger.warning(
                    'Database restore WAL checkpoint failed after database replacement',
                    exc_info=True,
                )
        finally:
            with contextlib.suppress(sqlite3.Error, OSError):
                destination.close()
    finally:
        with contextlib.suppress(sqlite3.Error, OSError):
            source.close()


def refresh_runtime_after_database_restore() -> None:
    _state.database.init()
    _state.auth.init()
    # Bug 7 fix: apply the storage / recording swap BEFORE applying the
    # camera settings. ``apply_cameras_settings`` finishes with a call to
    # ``apply_sound_settings`` which (when not suppressed) invokes
    # ``_state.recording_service.prime_rtsp_prebuffer`` on every enabled
    # camera. If the OLD recording service is still published at that
    # point, every prime spawns a fresh ``prebuffer-<key>`` worker on the
    # OLD service -- ``apply_storage_and_recording_settings`` then
    # immediately drains and replaces the OLD service, tearing those
    # fresh workers down without ever serving a recorded frame. The OLD
    # service's per-camera locks synthesize enough disk / CPU / network
    # churn during the redundant ingest that the user can observe
    # several seconds of ffmpeg restart-rate spikes on every restore.
    #
    # Running ``apply_storage_and_recording_settings`` first publishes
    # the NEW (``RecordingService(...)``) onto ``_state.recording_service``
    # before any prime call lands, so the primes land on the NEW one's
    # empty worker dicts -- workers that survive the swap rather than
    # being immediately torn down. The locking discipline from Bug 6
    # (``_apply_settings_lock`` already serialises the two apply_*
    # functions; the swap-order simply removes the wasted work; the lock
    # only needs to be held once because the apply_* functions no longer
    # have a meaningful interleave).
    _state.apply_storage_and_recording_settings()
    _state.apply_cameras_settings(effective_cameras_config())
    _state.auth.apply_config(effective_auth_config())
    # The object-label groups cache may have been primed from the OLD database;
    # re-read so zone/alert matching reflects the restored group map.
    refresh_label_groups()
    # AI is the one settings family the applies above do not cover. A restore
    # can change the backend / model path / confidence AND a full backup may
    # just have replaced the model files themselves, but the detector keeps the
    # ONNX session it built at startup -- so the restored configuration only
    # took effect after the next AI-settings save or a process restart.
    # ``reload_detector`` publishes an unavailable-detector sentinel (with
    # ``last_detector_error``) instead of raising, so a backup whose model
    # cannot load cannot fail the restore that already succeeded.
    reload_detector = getattr(_state, 'reload_detector', None)
    if callable(reload_detector):
        reload_detector(effective_ai_config())


_AUTOMATIC_RECORDING_RETENTION_INTERVAL_SECONDS = 300.0
# Retention drops a recording row even when its media file cannot be unlinked
# (a Windows lock, a transcode still reading it). The start-up sweep reclaims
# such files, but without a later sweep a file locked for the whole uptime
# would sit there until the next restart. Throttled because the sweep walks the
# recordings tree.
_ORPHAN_SWEEP_INTERVAL_SECONDS = 900.0
_orphan_sweep_lock = threading.Lock()
_orphan_sweep_last_started: float | None = None


def _sweep_orphans_after_retention() -> dict[str, int]:
    """Reclaim artifacts retention unlinked the row for but not the file."""
    global _orphan_sweep_last_started
    now = time.monotonic()
    with _orphan_sweep_lock:
        if (
            _orphan_sweep_last_started is not None
            and now - _orphan_sweep_last_started < _ORPHAN_SWEEP_INTERVAL_SECONDS
        ):
            return {}
        _orphan_sweep_last_started = now
    try:
        from app.recording_files import sweep_orphaned_recording_artifacts

        swept = sweep_orphaned_recording_artifacts(
            _state.recording_service.recordings_dir,
            referenced_paths=_state.database.recording_file_paths(),
            keep_unknown_until=unknown_footage_cutoff(),
        )
    except Exception:
        logger.warning('Recording artifact sweep after retention failed', exc_info=True)
        return {}
    if swept.get('files_deleted'):
        logger.info(
            'Retention sweep removed %d unreferenced recording artifact(s) (%d bytes)',
            swept['files_deleted'], swept['bytes_deleted'],
        )
    return swept


_automatic_retention_lock = threading.Lock()
_automatic_retention_last_started: float | None = None
_automatic_retention_running = False


def schedule_recordings_retention() -> bool:
    """Coalesce automatic retention requests and run the sweep off hot paths.

    Event recording and continuous-chunk callbacks can run on latency-sensitive
    workers. They only schedule one best-effort sweep per interval; startup
    maintenance and the explicit admin purge continue to call the synchronous
    policy function directly.
    """
    global _automatic_retention_last_started, _automatic_retention_running
    now = time.monotonic()
    with _automatic_retention_lock:
        if _automatic_retention_running:
            return False
        if (
            _automatic_retention_last_started is not None
            and now - _automatic_retention_last_started
            < _AUTOMATIC_RECORDING_RETENTION_INTERVAL_SECONDS
        ):
            return False
        _automatic_retention_last_started = now
        _automatic_retention_running = True

    def _run() -> None:
        global _automatic_retention_last_started, _automatic_retention_running
        succeeded = False
        try:
            purge_recordings_by_policy()
            succeeded = True
        except Exception:
            logger.warning('Automatic recording retention failed', exc_info=True)
        finally:
            with _automatic_retention_lock:
                _automatic_retention_running = False
                if not succeeded:
                    _automatic_retention_last_started = None

    try:
        threading.Thread(
            target=_run, name='automatic-recording-retention', daemon=True,
        ).start()
    except Exception:
        with _automatic_retention_lock:
            _automatic_retention_running = False
            _automatic_retention_last_started = None
        logger.warning('Could not start automatic recording retention', exc_info=True)
        return False
    return True


# Free space automatic retention keeps on the recordings drive. A drive that
# fills up completely stops recording, and the database (normally on the same
# drive) then cannot be written, so nobody can even sign in to make room.
_FREE_SPACE_RESERVE_BYTES = 2 * 1024 ** 3
_FREE_SPACE_RESERVE_FRACTION = 0.05


def free_space_shortfall(path: str | os.PathLike[str], *, planned_bytes: int = 0) -> int:
    """How many bytes the drive holding ``path`` is below its free-space reserve,
    or would be after writing ``planned_bytes`` more."""
    from app.storage_metrics import volume_usage

    usage = volume_usage(path)
    if usage is None:
        return 0
    reserve = min(_FREE_SPACE_RESERVE_BYTES, int(usage['total_bytes'] * _FREE_SPACE_RESERVE_FRACTION))
    return max(0, reserve + planned_bytes - int(usage['free_bytes']))


def _device(path: Path) -> int:
    """The drive ``path`` is, or will be, on."""
    path = path.absolute()
    for candidate in (path, *path.parents):
        with contextlib.suppress(OSError):
            return candidate.stat().st_dev
    return -1


def _full_restore_bytes(archive_path: Path) -> list[tuple[Path, int]]:
    """The room unpacking ``archive_path`` takes, by folder.

    Everything is unpacked beside the database first. The files are then moved
    into place, or copied when their folder is on another drive.
    """
    storage_config = effective_storage_config()
    staging = Path(str(_state.database.database_path)).resolve(strict=False).parent
    roots = {
        'recordings': _resolve_storage_root(storage_config, 'recordings_dir'),
        'snapshots': _resolve_storage_root(storage_config, 'snapshots_dir'),
        'events': _resolve_storage_root(storage_config, 'events_dir'),
        'models': MODELS_ROOT,
    }
    writes = []
    with zipfile.ZipFile(archive_path) as archive:
        for info in archive.infolist():
            writes.append((staging, info.file_size))
            root = roots.get(info.filename.split('/', 1)[0])
            if root is not None:
                writes.append((root, info.file_size))
    totals: dict[Path, int] = {}
    for folder, size in writes:
        totals[folder] = totals.get(folder, 0) + size
    staging_device = _device(staging)
    return [(folder, size) for folder, size in totals.items() if folder == staging or _device(folder) != staging_device]


def _require_space_for_full_backup(
    media_roots: tuple[Path, ...], restore_upload: Path | None = None, directory: Path | None = None,
) -> None:
    """Refuse a full backup, or restore, that would fill a drive.

    The archive is about as large as the media it holds. Building one without
    the room for it stops recording, and then fails anyway. A restore makes a
    safety backup first and then unpacks the uploaded one.
    """
    from app.storage_metrics import database_size, directory_size

    database_bytes = database_size(_state.database.database_path)
    writes = [
        (directory or backup_directory(), database_bytes + sum(directory_size(root) for root in media_roots)),
        # The database is copied beside the live one before it goes in the archive.
        (Path(str(_state.database.database_path)).resolve(strict=False).parent, database_bytes),
    ]
    if restore_upload is not None:
        writes += _full_restore_bytes(restore_upload)
    planned: dict[int, tuple[Path, int]] = {}
    for folder, size in writes:
        device = _device(folder)
        planned[device] = (planned.get(device, (folder, 0))[0], planned.get(device, (folder, 0))[1] + size)
    for folder, needed in planned.values():
        shortfall = free_space_shortfall(folder if folder.exists() else folder.parent, planned_bytes=needed)
        if not shortfall:
            continue
        size_text = (
            f'It needs about {needed / 1024 ** 3:.1f} GB on the drive holding {folder}, '
            f'{shortfall / 1024 ** 3:.1f} GB more than is available.'
        )
        if restore_upload is not None:
            raise HTTPException(status_code=507, detail=(
                f'Not enough free space to restore this full backup; nothing was changed. {size_text} '
                'The current state is saved to a safety backup first. Free up space and try again.'
            ))
        raise HTTPException(status_code=507, detail=(
            f'Not enough free space for a full backup. {size_text} Free up space, or download a '
            'database backup and copy the recordings folder yourself.'
        ))


def unknown_footage_cutoff() -> float | None:
    """Files changed up to this time are not cleaned up as unknown footage.

    A restored database does not know the recordings made after its backup, so
    the clean-up saw them as leftovers and deleted them for good within
    minutes, before anyone could go back to the safety backup. They stay for as
    long as that backup does, unless the drive runs short of room.
    """
    saved = _state.database.get_setting(LAST_RESTORE_SETTING)
    try:
        restored_at = float(saved['at'])
    except (TypeError, KeyError, ValueError):
        return None
    if not 0 <= time.time() - restored_at < SAFETY_BACKUP_KEEP_SECONDS:
        return None
    if free_space_shortfall(_state.recording_service.recordings_dir):
        return None
    return restored_at


def clean_up_backup_files(*, at_startup: bool = False) -> None:
    """Delete backup files nothing will use again.

    Unfinished ones: a restart or a lost connection during a backup, download or
    restore left them behind, as large as the whole library, and nothing else
    ever removed them. Finished safety backups go after
    ``SAFETY_BACKUP_KEEP_SECONDS``. Any other file in the folder is left alone.
    """
    if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
        return
    try:
        now = time.time()
        database_dir = Path(str(_state.database.database_path)).resolve(strict=False).parent
        backups = backup_directory()
        work = [path for pattern in ('.full-backup-*', '.full-restore-*', '.restore-*.sqlite3*')
                for path in database_dir.glob(pattern)]
        work += backups.glob(f'{BACKUP_WORK_PREFIX}*')
        expired = [(path, 0.0 if at_startup else _WORK_FILE_KEEP_SECONDS) for path in work]
        expired += [(path, SAFETY_BACKUP_KEEP_SECONDS) for path in backups.iterdir()
                    if _SAFETY_BACKUP_RE.fullmatch(path.name)]
        for path, keep_seconds in expired:
            try:
                info = path.lstat()
                if now - info.st_mtime < keep_seconds:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError as exc:
                logger.warning('Could not remove old backup file %s (%s).', path.name, type(exc).__name__)
            else:
                logger.info('Removed old backup file %s.', path.name)
    finally:
        DATABASE_RESTORE_LOCK.release()


def purge_recordings_by_policy(
    *, force: bool = False, include_recordings: bool | None = None,
) -> dict[str, Any]:
    """Delete recordings past the age limit, over the size limit, or, for the
    automatic sweep, the oldest ones on a drive that is almost full."""
    try:
        return _purge_recordings_by_policy(force=force, include_recordings=include_recordings)
    except sqlite3.OperationalError as exc:
        if exc.sqlite_errorcode != sqlite3.SQLITE_FULL:
            raise
        # The drive is completely full, and deleting rows needs a little space
        # itself. The rolling segments are expendable: make room and try again.
        service = _state.recording_service
        if service is None or not service.release_scratch_space():
            raise
        logger.warning('The drive is full; removed the rolling camera segments so old recordings can be deleted.')
        return _purge_recordings_by_policy(force=force, include_recordings=include_recordings)


def _purge_recordings_by_policy(*, force: bool, include_recordings: bool | None) -> dict[str, Any]:
    # Manual purges historically returned the deleted recording rows. Automatic
    # sweeps stream batches and keep no row copies in memory.
    if include_recordings is None:
        include_recordings = force
    recording_settings = effective_recording_config()
    if not force and (not normalize_bool_setting(recording_settings.get('auto_purge_enabled', True), True)):
        return {
            'purged': 0,
            'files_deleted': 0,
            'bytes_deleted': 0,
            'events_purged': 0,
            'snapshot_files_deleted': 0,
            'snapshot_bytes_deleted': 0,
            'recordings': [],
        }
    # Both bounds are validated to ``>= 1`` by the settings API
    # (app.payload_validators), but this policy also reads a hand-edited
    # config YAML / restored database, where ``0`` (or a negative) is a
    # plausible way to write "no limit" -- and it is exactly how the rest of
    # this codebase spells it (``storage_metrics`` reports a missing cap as
    # ``None`` for ``max_gb <= 0``, and the face-recognition
    # ``retention_days`` is documented as "0 = keep indefinitely"). Taken
    # literally here, ``0`` would compute a cutoff of *now* and a byte cap of
    # zero, deleting every recording on the next sweep. Treat a non-positive
    # bound as "no limit" instead, so an ambiguous value can only ever retain
    # too much rather than destroy the library.
    retention_days = int(recording_settings.get('retention_days', 14))
    max_storage_gb = int(recording_settings.get('max_storage_gb', 20))
    # ``older_than`` is already in canonical UTC ``+00:00`` form from
    # ``datetime.now(timezone.utc).isoformat()`` but we run it through the
    # normaliser so it matches the bound SQL receives + the
    # UTC-``+00:00`` form rows get stored in once ``add_recording``'s
    # normaliser runs (defense in depth on every layer where a TZ
    # mismatch could sort a cutoff before the row it should be comparing
    # against).
    from app.utils import _normalize_iso_to_utc
    older_than = (
        _normalize_iso_to_utc(
            (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        )
        if retention_days > 0
        else None
    )
    max_storage_bytes = max_storage_gb * 1024 * 1024 * 1024 if max_storage_gb > 0 else None
    # Capture linked events while the recording rows still exist. Events with
    # another surviving recording are retained by the database cleanup below.
    linked_event_ids: list[int] = []
    purged_recordings: list[dict[str, Any]] = []
    bytes_deleted = 0
    files_deleted = 0
    purged_count = 0
    events_purged = 0
    snapshot_files_deleted = 0
    snapshot_bytes_deleted = 0
    handled_event_index = 0

    def delete_event_snapshots(events: list[dict[str, Any]]) -> None:
        nonlocal snapshot_files_deleted, snapshot_bytes_deleted
        if not events:
            return
        deleted_files, deleted_bytes = delete_snapshot_files(events)
        snapshot_files_deleted += deleted_files
        snapshot_bytes_deleted += deleted_bytes

    def purge_pending_linked_events() -> None:
        nonlocal handled_event_index, events_purged
        if handled_event_index >= len(linked_event_ids):
            return
        pending_event_ids = linked_event_ids[handled_event_index:]
        removed = _state.database.purge_events_without_recordings(pending_event_ids)
        handled_event_index = len(linked_event_ids)
        events_purged += len(removed)
        delete_event_snapshots(removed)

    def handle_purged_batch(batch: list[dict[str, Any]]) -> None:
        nonlocal bytes_deleted, files_deleted, purged_count
        purged_count += len(batch)
        if include_recordings:
            purged_recordings.extend(batch)
        # Clean up events for this committed batch now. A later batch can fail,
        # and a retry cannot rediscover these events after the recording rows
        # are gone and their links are cleared.
        purge_pending_linked_events()
        for recording in batch:
            file_path = safe_storage_path(recording.get('file_path'), roots=('recordings_dir',))
            if file_path is None:
                continue
            # The purge rows are already gone from the database at this point,
            # so a file that vanishes between the checks and the stat (another
            # delete, a concurrent sweep) must not raise: that aborted retention
            # before ``delete_recording_files``/the orphan sweep ran and left the
            # remaining media on disk with no row pointing at it.
            with contextlib.suppress(OSError):
                if file_path.is_file():
                    bytes_deleted += file_path.stat().st_size
                    files_deleted += 1
        delete_recording_files(batch)

    try:
        _state.database.purge_recordings(
            older_than=older_than,
            max_storage_bytes=max_storage_bytes,
            _linked_event_ids=linked_event_ids,
            _on_purged_batch=handle_purged_batch,
        )
        service = _state.recording_service
        shortfall = 0 if force or service is None else free_space_shortfall(service.recordings_dir)
        if shortfall:
            before = purged_count
            _state.database.purge_oldest_recordings_to_free(
                shortfall,
                drive=service.recordings_dir,
                _linked_event_ids=linked_event_ids,
                _on_purged_batch=handle_purged_batch,
            )
            logger.warning(
                'The recordings drive is almost full; deleted the %d oldest unsaved recording(s) to keep '
                'recording. Lower Max Storage or free up space on the drive.', purged_count - before,
            )
    except BaseException:
        # If a later batch fails after an earlier batch committed, remove the
        # events linked only to the committed batches before the retry runs.
        with contextlib.suppress(Exception):
            purge_pending_linked_events()
        raise
    purge_pending_linked_events()
    if older_than is not None:
        # With no age bound (an explicit "keep indefinitely") there is nothing
        # to age out; skip the sweep rather than bind a NULL cutoff that can
        # only ever match nothing.
        expired_events = _state.database.purge_expired_events_without_recordings(older_than)
        events_purged += len(expired_events)
        delete_event_snapshots(expired_events)
    if include_recordings:
        # Preserve the manual purge API's oldest-first order even when a
        # size-based sweep streams batches newest-first.
        purged_recordings.sort(
            key=lambda row: (str(row.get('started_at') or ''), int(row['id']))
        )
    _sweep_orphans_after_retention()
    return {
        'purged': purged_count,
        'files_deleted': files_deleted,
        'bytes_deleted': bytes_deleted,
        'events_purged': events_purged,
        'snapshot_files_deleted': snapshot_files_deleted,
        'snapshot_bytes_deleted': snapshot_bytes_deleted,
        'recordings': purged_recordings if include_recordings else [],
    }


def purge_camera_diagnostics_by_policy() -> int:
    """Age out old camera diagnostic events.

    Two bounds keep the log from growing without limit: a hard row cap enforced
    on every insert (see EventDatabase.add_camera_diagnostic) and this
    time-based purge. Retention follows the same recording retention window
    (``retention_days``) so diagnostics age out alongside the recordings they
    explain.
    """
    if _state.database is None:
        # Not started yet (or a unit test without a database): nothing to purge.
        return 0
    try:
        retention_days = int(effective_recording_config().get('retention_days', 14))
        if retention_days <= 0:
            return 0
        older_than = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        return _state.database.purge_camera_diagnostics_older_than(older_than)
    except Exception as exc:  # noqa: BLE001 - retention is best-effort and retried on the next tick
        # Warning, not debug: a purge that keeps failing means rows are no
        # longer aged out, which must be visible in the Application Log.
        logger.warning('Camera diagnostics purge failed: %s', exc)
        return 0


def purge_ai_diagnostics_by_policy() -> int:
    """Age out old AI activity events (app/diagnostics.py log_ai_diagnostic).

    Same two bounds as the camera diagnostics log: a hard row cap on every
    insert and this time-based purge following the recording retention
    window, so the AI log ages out alongside the recordings it explains.
    """
    if _state.database is None:
        # Not started yet (or a unit test without a database): nothing to purge.
        return 0
    try:
        retention_days = int(effective_recording_config().get('retention_days', 14))
        if retention_days <= 0:
            return 0
        older_than = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        return _state.database.purge_ai_diagnostics_older_than(older_than)
    except Exception as exc:  # noqa: BLE001 - retention is best-effort and retried on the next tick
        logger.warning('AI diagnostics purge failed: %s', exc)
        return 0


def purge_face_identities_by_policy() -> int:
    """Age out recognised-identity data on events per the recognition policy.

    The face-recognition ``retention_days`` setting governs how long recognised
    identities are kept on event metadata; ``0`` (the default) means keep
    indefinitely, so this is a no-op then. Otherwise events older than the window
    have their ``face_identities`` block stripped (the event itself is kept).
    """
    if _state.database is None:
        # Not started yet (or a unit test without a database): nothing to purge.
        return 0
    try:
        retention_days = int(effective_face_recognition_config().get('retention_days', 0) or 0)
        if retention_days <= 0:
            return 0
        older_than = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        return _state.database.purge_face_identities(older_than=older_than)
    except Exception as exc:  # noqa: BLE001 - retention is best-effort and retried on the next tick
        logger.warning('Face identity purge failed: %s', exc)
        return 0


def purge_unknown_faces_by_policy() -> int:
    """Age out reviewed unknown-face captures per the recognition policy.

    Captures that have been reviewed (assigned or dismissed) still hold their
    embedding + thumbnail blobs; without this sweep those biometric rows would
    accumulate forever. Governed by the same face-recognition ``retention_days``
    window as recognised identities (``0``/default = keep indefinitely). Pending
    captures are always kept -- they are the active review queue (and are already
    bounded by a hard cap at capture time).
    """
    if _state.database is None:
        # Not started yet (or a unit test without a database): nothing to purge.
        return 0
    try:
        retention_days = int(effective_face_recognition_config().get('retention_days', 0) or 0)
        if retention_days <= 0:
            return 0
        older_than = (datetime.now(UTC) - timedelta(days=retention_days)).isoformat()
        return _state.database.purge_old_unknown_faces(older_than)
    except Exception as exc:  # noqa: BLE001 - retention is best-effort and retried on the next tick
        logger.warning('Unknown-face capture purge failed: %s', exc)
        return 0
