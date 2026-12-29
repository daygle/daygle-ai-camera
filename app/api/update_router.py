"""Update APIRouter.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

from fastapi import APIRouter, Depends, HTTPException, Request

import app.state as _state

from app.auth_gates import require_admin
from app.backup import DATABASE_RESTORE_LOCK, backup_directory, create_database_backup, free_space_shortfall
from app.deps import get_logger
from app.model_management import BASE_DIR, _parse_semver
from app.utils import _current_version

GITHUB_REPO = 'daygle/daygle-ai-camera'
# update.sh reinstalls Python dependencies. On a GPU host that can mean
# multi-hundred-MB wheels (the Pascal cuDNN alone is ~665 MB), and stopping the
# script half-way can leave the CUDA libraries uninstalled, so allow plenty.
UPDATE_TIMEOUT_SECONDS = 1800

router = APIRouter()
logger = logging.getLogger('daygle.ai.updates')


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    """Stop the update process and every child in its process group."""
    if os.name != 'posix':
        process.kill()
        return
    # start_new_session makes the child its own session and process-group
    # leader, so its pid is the pgid for every child it starts.
    pgid = process.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    # Always follow with SIGKILL: the shell may exit on SIGTERM while a child
    # ignores it or is still finishing its own cleanup.
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def _run_update_script(command: list[str], *, cwd: str, timeout: float) -> subprocess.CompletedProcess[str]:
    """Run the update script in a new process group and kill the whole group on timeout."""
    # A child can keep inherited output handles open after the update shell
    # exits. Regular files let us wait for the shell without waiting for EOF.
    with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
        process = subprocess.Popen(
            command, cwd=cwd, stdout=stdout, stderr=stderr,
            start_new_session=os.name == 'posix',
        )
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_process_group(process)
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                logger.warning('Update process did not exit after termination.')
            raise
        stdout.seek(0)
        stderr.seek(0)
        return subprocess.CompletedProcess(
            command, returncode, stdout.read().decode('utf-8', errors='replace'),
            stderr.read().decode('utf-8', errors='replace'),
        )


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ['git', *args], cwd=str(BASE_DIR), capture_output=True, text=True, timeout=60, check=False,
    )


def _current_commit() -> str | None:
    try:
        result = _git('rev-parse', '--verify', 'HEAD')
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def _put_back_version(commit: str | None) -> str:
    """Return the code to ``commit`` after a failed update; says what happened.

    The script pulls the new code before it installs what that code needs. Left
    in place after a failure, the new code would run without it from the next
    restart on, while the update check, which reads the version from the code,
    would call it up to date and offer no way to try again. ``--keep`` never
    discards local edits: it refuses instead.
    """
    now = _current_commit()
    if not commit or not now or now == commit:
        return ''
    try:
        result = _git('reset', '--keep', commit)
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is None or result.returncode != 0:
        logger.warning('The previous version could not be put back after a failed update.')
        return 'The previous version could not be put back. Run the update again before restarting the service.'
    logger.info('Put the previous version back after a failed update.')
    return 'The previous version was put back, so the site keeps working. You can try the update again.'


def _back_up_database_before_update() -> str:
    """Keep a copy of the database from before the new version changes it."""
    from app.storage_metrics import database_size

    try:
        if free_space_shortfall(backup_directory(), planned_bytes=database_size(_state.database.database_path)):
            return 'WARNING: the database was not backed up before this update, because the drive is almost full.'
        return f'Database backed up to {create_database_backup("pre-update-daygle-database", keep=True)}'
    except Exception as exc:  # noqa: BLE001 - a backup problem must not block the update that may fix it
        logger.warning('Could not back up the database before the update (%s).', type(exc).__name__)
        return 'WARNING: the database could not be backed up before this update.'


def _finish_update() -> None:
    with _state._update_lock:
        _state._update_in_progress = False
    DATABASE_RESTORE_LOCK.release()


@router.post('/api/update/check')
def check_update(request: Request):
    require_admin(request)
    current_version = _current_version()
    try:
        req = urllib.request.Request(
            f'https://api.github.com/repos/{GITHUB_REPO}/releases/latest',
            headers={'User-Agent': 'daygle-ai-camera-updater/1.0', 'Accept': 'application/vnd.github.v3+json'},
        )
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read())
        tag_name = str(data.get('tag_name') or '')
        latest_version = tag_name.lstrip('v')
        update_available = bool(
            latest_version
            and current_version != 'unknown'
            and (_parse_semver(latest_version) > _parse_semver(current_version))
        )
        return {
            'current_version': current_version,
            'latest_version': latest_version,
            'tag_name': tag_name,
            'html_url': str(data.get('html_url') or ''),
            'release_notes': str(data.get('body') or ''),
            'published_at': str(data.get('published_at') or ''),
            'update_available': update_available,
        }
    except urllib.error.HTTPError as exc:
        logger.warning('Update check failed with HTTP status %s.', exc.code)
        return {
            'current_version': current_version,
            'latest_version': None,
            'update_available': False,
            'error': 'Unable to check for updates.',
        }
    except Exception as exc:  # noqa: BLE001 - network, TLS and malformed-response failures all mean "unknown"
        logger.warning('Update check failed (%s).', type(exc).__name__)
        return {
            'current_version': current_version,
            'latest_version': None,
            'update_available': False,
            'error': 'Unable to check for updates.',
        }


@router.post('/api/update/apply')
def apply_update(request: Request, logger=Depends(get_logger)):
    require_admin(request)
    with _state._update_lock:
        if _state._update_in_progress:
            raise HTTPException(status_code=409, detail='An update is already in progress.')
        # The restart that ends an update would cut a backup or restore off
        # half-way, so they exclude each other.
        if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
            raise HTTPException(status_code=409, detail='A backup or restore is in progress. Try again when it has finished.')
        _state._update_in_progress = True
    update_script = BASE_DIR / 'scripts' / 'update.sh'
    if not update_script.exists():
        _finish_update()
        raise HTTPException(status_code=503, detail='Update script not found.')
    previous_commit = _current_commit()
    backup_note = _back_up_database_before_update()
    try:
        result = _run_update_script(['bash', str(update_script)], cwd=str(BASE_DIR), timeout=UPDATE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        put_back = _put_back_version(previous_commit)
        _finish_update()
        raise HTTPException(status_code=504, detail=f'Update timed out after {UPDATE_TIMEOUT_SECONDS // 60} minutes. {put_back}'.strip()) from exc
    except Exception as exc:
        put_back = _put_back_version(previous_commit)
        _finish_update()
        logger.warning('Update apply failed (%s).', type(exc).__name__)
        raise HTTPException(status_code=500, detail=f'Update failed: {exc} {put_back}'.strip()) from exc
    # NOTE: the flag is intentionally NOT cleared here on the success path.
    # When a service restart is scheduled below, the flag must stay set until
    # the delayed-restart thread finishes -- otherwise the 3-second window
    # between this response and the restart would accept a second concurrent
    # apply_update() racing the imminent service restart. Every non-restart
    # exit path (timeout, failure, success-without-restart) clears it
    # explicitly; BaseException subclasses that skip the handlers above leave
    # the flag set until process restart, which is the safe direction for an
    # update-in-progress guard.
    put_back = _put_back_version(previous_commit) if result.returncode != 0 else ''
    parts = (backup_note, result.stdout, result.stderr, put_back)
    output = '\n'.join(part.strip() for part in parts if part and part.strip())
    service_restart_scheduled = False
    if result.returncode == 0:
        # ``_current_version()`` caches its result for the process lifetime;
        # check_update (or any earlier caller) has already populated that cache
        # with the PRE-update tag. Reset it so the response below and any
        # subsequent version display reflect the freshly pulled code.
        import app.utils as _utils
        _utils._cached_version = None
        # ``systemctl`` may not exist (non-systemd host / containers) or may
        # hang; neither should turn an ALREADY-SUCCESSFUL update into an
        # HTTP 500. Any probe failure simply means "no automatic restart".
        try:
            check = subprocess.run(['systemctl', 'is-active', 'daygle-ai-camera'], capture_output=True, text=True, timeout=5, check=False)
            service_active = check.returncode == 0
        except OSError as exc:
            # FileNotFoundError (no systemctl) and e.g. PermissionError under a
            # hardened unit: either way the update itself succeeded, so skip
            # the restart rather than 500 with the in-progress flag still set
            # (which would 409 every later update until a process restart).
            logger.info('Update applied; systemctl unavailable (%s) - skipping automatic restart.', type(exc).__name__)
            service_active = False
        except subprocess.TimeoutExpired:
            logger.warning('systemctl is-active timed out - skipping automatic restart.')
            service_active = False
        if service_active:

            def _delayed_restart() -> None:
                time.sleep(3)
                try:
                    subprocess.run(['systemctl', 'restart', 'daygle-ai-camera'], timeout=30, check=False)
                except Exception as exc:  # noqa: BLE001 - runs on a detached thread; the flag is cleared in finally
                    logger.warning('Service restart after update failed: %s', exc)
                finally:
                    _finish_update()

            threading.Thread(target=_delayed_restart, daemon=True, name='update-restart').start()
            service_restart_scheduled = True
        else:
            _finish_update()
    else:
        _finish_update()
    return {
        'ok': result.returncode == 0,
        'output': output[-4000:],
        'returncode': result.returncode,
        'message': put_back,
        'new_version': _current_version(),
        'service_restart_scheduled': service_restart_scheduled,
    }
