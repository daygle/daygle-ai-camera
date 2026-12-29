"""Automatic backups to another drive.

A thread checks twice a minute whether a backup is due. One that was missed
because the server was off is made once it is back. A failed one is tried again
every hour, and the first failure sends a notice: a backup that quietly stopped
weeks ago is only noticed on the day it is needed.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import shutil
import threading
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

import app.state as _state
from app.alert_dispatch import _alert_datetime_prefs
from app.backup import (
    BACKUP_WORK_PREFIX,
    DATABASE_RESTORE_LOCK,
    backup_directory,
    backup_download_name,
    create_database_backup,
    create_full_backup,
    free_space_shortfall,
)
from app.backup_drives import find_drive
from app.storage_metrics import database_size

logger = logging.getLogger('daygle.ai.storage')

SETTING = 'scheduled_backup'
STATUS_SETTING = 'scheduled_backup_status'
FOLDER_NAME = 'daygle-backups'
DEFAULTS: dict[str, Any] = {
    'enabled': False, 'drive': '', 'contents': 'database', 'frequency': 'daily', 'weekday': 6, 'time': '03:00', 'keep': 7,
}
MAX_KEEP = 365
RETRY_AFTER = timedelta(hours=1)
_POLL_SECONDS = 30.0
_FILE_RE = re.compile(r'auto-daygle-(?P<kind>database|full)-(?P<at>\d{8}T\d{6}Z)-\w+\.(?:sqlite3|zip)')
_TIME_RE = re.compile(r'(?:[01]\d|2[0-3]):[0-5]\d')

_thread: threading.Thread | None = None
_wake = threading.Event()
_stop = threading.Event()
_requested = threading.Event()
_running = threading.Event()


def effective_settings() -> dict[str, Any]:
    saved = _state.database.get_setting(SETTING)
    return {**DEFAULTS, **(saved if isinstance(saved, dict) else {})}


def status() -> dict[str, Any]:
    saved = _state.database.get_setting(STATUS_SETTING)
    result = dict(saved) if isinstance(saved, dict) else {}
    result['running'] = _running.is_set() or _requested.is_set()
    return result


def validate(payload: dict[str, Any]) -> dict[str, Any]:
    """Check a settings payload, and that its drive is connected and usable."""
    settings = {key: payload.get(key, value) for key, value in effective_settings().items() if key in DEFAULTS}
    if not isinstance(settings['enabled'], bool):
        raise HTTPException(status_code=400, detail='enabled must be true or false.')
    if settings['contents'] not in ('database', 'full'):
        raise HTTPException(status_code=400, detail='Choose what to back up.')
    if settings['frequency'] not in ('daily', 'weekly'):
        raise HTTPException(status_code=400, detail='Choose a daily or weekly backup.')
    for key, low, high, name in (('weekday', 0, 6, 'The day'), ('keep', 1, MAX_KEEP, 'Backups to Keep')):
        if type(settings[key]) is not int or not low <= settings[key] <= high:
            raise HTTPException(status_code=400, detail=f'{name} must be a whole number from {low} to {high}.')
    if not isinstance(settings['time'], str) or not _TIME_RE.fullmatch(settings['time']):
        raise HTTPException(status_code=400, detail='Enter the time as HH:MM.')
    if not isinstance(settings['drive'], str):
        raise HTTPException(status_code=400, detail='Choose a drive for the backups.')
    if settings['enabled']:
        _require_drive(settings)
    elif settings['drive'] and settings['drive'] != effective_settings()['drive']:
        # Off: a drive that has since been unplugged must not block saving that.
        _require_drive(settings)
    return settings


def _require_drive(settings: dict[str, Any]) -> dict[str, Any]:
    if not settings['drive']:
        raise HTTPException(status_code=400, detail='Choose a drive for the backups.')
    drive = find_drive(settings['drive'])
    if drive is None:
        raise HTTPException(status_code=409, detail=f"The backup drive {settings['drive']} is not connected.")
    problem = drive['problems'][settings['contents']]
    if problem:
        raise HTTPException(status_code=400, detail=problem)
    return drive


def save(settings: dict[str, Any]) -> dict[str, Any]:
    now = datetime.now(UTC).isoformat()
    previous = _state.database.get_setting(SETTING)
    since = previous.get('since') if isinstance(previous, dict) and previous.get('enabled') else None
    # Turning it on waits for the next set time rather than starting at once.
    _state.database.set_setting(SETTING, {**settings, 'since': since or now}, now)
    return effective_settings()


def _timezone():
    try:
        return ZoneInfo(_alert_datetime_prefs()[0])
    except (ZoneInfoNotFoundError, KeyError, TypeError, ValueError):
        return UTC


def latest_slot(settings: dict[str, Any], now: datetime) -> datetime:
    """The last time a backup should have started, up to ``now``."""
    zone = _timezone()
    local = now.astimezone(zone)
    hour, minute = (int(part) for part in settings['time'].split(':'))
    for days_back in range(9):
        day = local.date() - timedelta(days=days_back)
        if settings['frequency'] == 'weekly' and day.weekday() != settings['weekday']:
            continue
        slot = datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(UTC)
        if slot <= now:
            return slot
    raise AssertionError('a week always holds a slot')


def _when(value: Any, now: datetime) -> datetime | None:
    """A saved time; one in the future (the clock was set back) counts as none."""
    try:
        moment = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo is not None and moment <= now else None


def is_due(settings: dict[str, Any], state: dict[str, Any], now: datetime) -> bool:
    if not settings['enabled']:
        return False
    slot = latest_slot(settings, now)
    since = _when(settings.get('since'), now)
    done = _when(state.get('last_success'), now)
    if (since and since >= slot) or (done and done >= slot):
        return False
    failed = _when(state.get('last_failure'), now)
    return failed is None or failed < slot or now - failed >= RETRY_AFTER


def _failure_text(exc: BaseException) -> str:
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    if isinstance(exc, OSError):
        return {
            errno.ENOSPC: 'The backup drive is full.',
            errno.EDQUOT: 'The backup drive is full.',
            errno.EFBIG: 'The backup is larger than this drive\'s format allows for one file. '
                         'A drive formatted as FAT32 takes files up to 4 GB: format it as exFAT or ext4.',
            errno.EROFS: 'The backup drive is read-only.',
            errno.EACCES: 'The server is not allowed to write to the backup drive.',
            errno.EPERM: 'The server is not allowed to write to the backup drive.',
        }.get(exc.errno or 0, f'The backup drive could not be written to ({exc.strerror or type(exc).__name__}).')
    return 'The backup could not be made. The application log has the details.'


def _flush(path: Path) -> None:
    with path.open('rb+') as handle:
        os.fsync(handle.fileno())


def _back_up_database_to(folder: Path) -> Path:
    # SQLite cannot write reliably to every network share, so the copy is made
    # and checked on the data drive first.
    size = database_size(_state.database.database_path)
    for directory, place in ((backup_directory(), 'data'), (folder, 'backup')):
        shortfall = free_space_shortfall(directory, planned_bytes=size)
        if shortfall:
            raise HTTPException(status_code=507, detail=(
                f'The {place} drive is too full for a backup: {shortfall / 1024 ** 3:.1f} GB more is needed.'
            ))
    local = create_database_backup('auto-daygle-database')
    try:
        unfinished = folder / local.name
        try:
            # Owner-only from the start: it holds password hashes and secrets.
            os.close(os.open(unfinished, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
            shutil.copyfile(local, unfinished)
            _flush(unfinished)
            finished = folder / backup_download_name(local)
            os.replace(unfinished, finished)
        except BaseException:
            with contextlib.suppress(OSError):
                unfinished.unlink(missing_ok=True)
            raise
        return finished
    finally:
        local.unlink(missing_ok=True)


def _auto_backups(folder: Path, kind: str) -> list[Path]:
    """Finished automatic backups of one kind, newest first."""
    found = [(match['at'], path) for path in folder.iterdir()
             if (match := _FILE_RE.fullmatch(path.name)) and match['kind'] == kind]
    return [path for _at, path in sorted(found, reverse=True)]


def _make_backup(settings: dict[str, Any]) -> Path:
    drive = _require_drive(settings)
    folder = Path(drive['path']) / FOLDER_NAME
    if folder.is_symlink():
        raise HTTPException(status_code=409, detail=f'{folder} is a link to another place. Remove it and try again.')
    folder.mkdir(mode=0o700, exist_ok=True)
    # Left behind when the server stopped, or the drive was unplugged, part-way.
    for leftover in folder.glob(f'{BACKUP_WORK_PREFIX}auto-daygle-*'):
        leftover.unlink(missing_ok=True)
    if settings['contents'] == 'full':
        made = create_full_backup('auto-daygle-full', keep=True, directory=folder)
        _flush(made)
    else:
        made = _back_up_database_to(folder)
    # Only now that the new one is complete, and never another kind of file.
    for old in [path for path in _auto_backups(folder, settings['contents']) if path != made][settings['keep'] - 1:]:
        try:
            old.unlink()
        except OSError as exc:
            logger.warning('Could not remove old backup %s (%s).', old.name, type(exc).__name__)
    return made


def run_backup(settings: dict[str, Any]) -> bool:
    """Make one backup and note how it went. False when something else is busy."""
    if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
        return False
    try:
        _running.set()
        error, made, size = '', None, 0
        try:
            made = _make_backup(settings)
            size = made.stat().st_size
        except Exception as exc:  # noqa: BLE001 - reported to the admin below
            error = _failure_text(exc)
            logger.warning('Automatic backup failed: %s', error, exc_info=not isinstance(exc, HTTPException))
        now = datetime.now(UTC).isoformat()
        saved = _state.database.get_setting(STATUS_SETTING)
        state = dict(saved) if isinstance(saved, dict) else {}
        first_failure = bool(error) and not state.get('error')
        if error:
            state.update(error=error, last_failure=now)
        else:
            state.update(error='', last_failure=None, last_success=now, file=str(made), size_bytes=size,
                         contents=settings['contents'])
            logger.info('Automatic backup saved to %s (%d bytes).', made, size)
        _state.database.set_setting(STATUS_SETTING, state, now)
    finally:
        _running.clear()
        DATABASE_RESTORE_LOCK.release()
    if first_failure:
        _send_failure_notice(error)
    return True


def _send_failure_notice(error: str) -> None:
    from app.camera_health import effective_camera_offline_alert_settings, send_admin_notice

    try:
        send_admin_notice(
            effective_camera_offline_alert_settings(), 'Automatic Backup Failed',
            f'{error}\nIt is tried again every hour. See Settings > Maintenance > Automatic Backups.',
            key='backup', name='Automatic Backups',
        )
    except Exception:
        logger.warning('Could not send the backup failure notice.', exc_info=True)


def request_backup() -> None:
    """Make a backup now, on the backup thread."""
    _require_drive(effective_settings())
    _requested.set()
    _wake.set()


def _tick() -> None:
    settings = effective_settings()
    asked = _requested.is_set()
    # When a restore or an update is busy, the next tick tries again.
    if (asked or is_due(settings, status(), datetime.now(UTC))) and run_backup(settings) and asked:
        _requested.clear()


def _loop() -> None:
    while not _stop.is_set():
        try:
            _tick()
        except Exception:
            _requested.clear()
            logger.warning('Automatic backup check failed.', exc_info=True)
        _wake.wait(_POLL_SECONDS)
        _wake.clear()


def start_scheduler() -> None:
    global _thread
    if _thread is not None and _thread.is_alive():
        return
    _stop.clear()
    _requested.clear()
    _thread = threading.Thread(target=_loop, name='automatic-backup', daemon=True)
    _thread.start()


def stop_scheduler() -> None:
    """Stop at shutdown. A backup cut short leaves a hidden file the next one removes."""
    global _thread
    _stop.set()
    _wake.set()
    if _thread is not None:
        _thread.join(timeout=3.0)
    _thread = None
