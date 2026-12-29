"""System Settings APIRouter.
"""

from __future__ import annotations

import sqlite3
import threading
import zipfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from app.auth import SESSION_COOKIE, utc_now
from app.cloudflare_tunnel import MAX_TUNNEL_TOKEN_LENGTH, CloudflareTunnelSecretStore, resolve_cloudflare_tunnel_settings
from app.cloudflared_updater import get_cloudflared_updater
from app.auth_gates import require_admin
from app.camera_lifecycle import apply_storage_and_recording_settings
from app.config_facades import (
    effective_auth_config,
    effective_cameras_config,
    effective_live_config,
    effective_recording_config,
    effective_storage_config,
    effective_system_config,
    get_camera_config,
)
from app.deps import (
    get_auth,
    get_auth_enabled,
    get_database,
)
from app.payload_validators import (
    validate_auth_settings,
    validate_live_settings,
    validate_recording_settings,
    validate_storage_settings,
    validate_system_settings,
)
from app.request_helpers import admin_json_object, write_audit_log
from app.backup import (
    DATABASE_RESTORE_LOCK,
    FULL_BACKUP_MAX_UNCOMPRESSED_BYTES,
    FullRestoreRollbackError,
    backup_download_name,
    create_database_backup,
    create_full_backup,
    free_space_shortfall,
    overwrite_database_from_file,
    refresh_runtime_after_database_restore,
    restore_full_backup,
    validate_full_backup,
    validate_restore_database,
)
from app.backup_drives import list_drives
from app.backup_upload import InvalidUpload, receive_backup_upload
from app.utils import _current_version
from app.profile_automation import profile_status
from app.profile_presets import list_presets
from app import scheduled_backup
import app.state as _state

router = APIRouter()

# Allow room for multipart framing around a maximum-size full backup.
BACKUP_BUSY = 'A backup, restore or update is already in progress. Try again when it has finished.'
MAX_BACKUP_UPLOAD_BYTES = FULL_BACKUP_MAX_UNCOMPRESSED_BYTES + 1024 * 1024


async def _bounded_backup_stream(request: Request):
    declared = request.headers.get('content-length')
    if declared is not None:
        try:
            length = int(declared)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail='Invalid Content-Length.') from exc
        if length < 0:
            raise HTTPException(status_code=400, detail='Invalid Content-Length.')
        if length > MAX_BACKUP_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail='Backup upload is too large.')
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BACKUP_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail='Backup upload is too large.')
        yield chunk


def _require_space_for_upload(request: Request, directory: Path) -> None:
    """Refuse an upload the drive has no room for, before any of it is written."""
    declared = request.headers.get('content-length', '')
    size = int(declared) if declared.isdigit() else 0
    shortfall = free_space_shortfall(directory, planned_bytes=size)
    if size and shortfall:
        raise HTTPException(status_code=507, detail=(
            f'Not enough free space to upload this backup: {shortfall / 1024 ** 3:.1f} GB more is needed on the '
            'data drive. Nothing was changed.'
        ))


@router.get('/api/settings/system')
def get_system_settings(request: Request, db=Depends(get_database), auth_enabled: bool = Depends(get_auth_enabled)):
    # M1 fix: handler-level admin gate. Middleware already enforces the
    # admin role via the /api/settings/system branch-5 match, but the
    # explicit gate here is the second line if a future refactor moves
    # the path out of the middleware's admin match list.
    require_admin(request)
    cameras = effective_cameras_config()
    for camera in cameras:
        camera['profile_status'] = profile_status(str(camera.get('id') or ''))
    auth_config = effective_auth_config()
    auth_fields = (
        'session_timeout_hours', 'max_login_attempts', 'lockout_minutes',
        'rate_limit_max_attempts', 'rate_limit_window_seconds',
        'rate_limit_base_delay', 'rate_limit_max_delay', 'trusted_proxies',
    )
    return {
        'version': _current_version(),
        'camera': get_camera_config(None),
        'cameras': cameras,
        'live': effective_live_config(),
        'recording': effective_recording_config(),
        'storage': effective_storage_config(),
        'system': effective_system_config(),
        'cloudflare_tunnel': _tunnel_status(db),
        'profile_presets': list_presets(db.get_setting('camera_profile_presets')),
        'auth': {field: auth_config.get(field) for field in auth_fields},
        'bootstrap': {
            'database': _state.config.get('storage', {}).get('database'),
            'auth_enabled': auth_enabled,
            'cookie_name': str(auth_config.get('cookie_name', SESSION_COOKIE)),
            'server': _state.config.get('server', {}),
        },
    }


@router.get('/api/settings/system/database/backup')
def backup_database(request: Request, db=Depends(get_database)):
    require_admin(request)
    # Serialise against restores and other backups: a backup running during a
    # restore would archive a half-swapped database, and duplicate concurrent
    # full archives can exhaust the recordings disk.
    if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=BACKUP_BUSY)
    try:
        backup_path = create_database_backup()
    finally:
        DATABASE_RESTORE_LOCK.release()
    write_audit_log(request, db, 'backup', 'database', details={'filename': backup_download_name(backup_path)})
    return FileResponse(backup_path, media_type='application/vnd.sqlite3', filename=backup_download_name(backup_path), headers={'Cache-Control': 'no-store'}, background=BackgroundTask(backup_path.unlink, missing_ok=True))


@router.get('/api/settings/system/database/backup/full')
def backup_database_full(request: Request, db=Depends(get_database)):
    require_admin(request)
    if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=BACKUP_BUSY)
    try:
        backup_path = create_full_backup()
    finally:
        DATABASE_RESTORE_LOCK.release()
    write_audit_log(request, db, 'backup', 'database.full', details={'filename': backup_download_name(backup_path)})
    return FileResponse(
        backup_path,
        media_type='application/zip',
        filename=backup_download_name(backup_path),
        headers={'Cache-Control': 'no-store'},
        background=BackgroundTask(backup_path.unlink, missing_ok=True),
    )


@router.get('/api/settings/system/backup-schedule')
def get_backup_schedule(request: Request, drives: bool = True):
    """``drives=0`` skips looking at the drives, for a page waiting on a running backup."""
    require_admin(request)
    return {
        'settings': scheduled_backup.effective_settings(),
        'status': scheduled_backup.status(),
        **({'drives': list_drives()} if drives else {}),
    }


@router.put('/api/settings/system/backup-schedule')
def update_backup_schedule(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    settings = scheduled_backup.save(scheduled_backup.validate(payload))
    write_audit_log(request, db, 'update', 'settings.backup_schedule', details={'enabled': settings['enabled']})
    return {'settings': settings, 'status': scheduled_backup.status()}


@router.post('/api/settings/system/backup-schedule/run')
def run_backup_now(request: Request, db=Depends(get_database)):
    require_admin(request)
    scheduled_backup.request_backup()
    write_audit_log(request, db, 'backup', 'database.scheduled')
    return {'status': scheduled_backup.status()}


@router.post('/api/settings/system/database/restore')
async def restore_database(request: Request, db=Depends(get_database)):
    require_admin(request)
    if not DATABASE_RESTORE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail=BACKUP_BUSY)
    restore_temp: Path | None = None

    def _created(path: Path) -> None:
        nonlocal restore_temp
        restore_temp = path

    try:
        content_type = request.headers.get('content-type', '')
        if not content_type.lower().startswith('multipart/form-data'):
            raise HTTPException(status_code=400, detail='Expected a multipart backup upload.')
        directory = Path(db.database_path).parent
        await run_in_threadpool(_require_space_for_upload, request, directory)
        try:
            filename = await receive_backup_upload(
                content_type, _bounded_backup_stream(request), directory, on_created=_created,
            )
        except InvalidUpload as exc:
            raise HTTPException(status_code=400, detail='Invalid multipart backup upload.') from exc
        except OSError as exc:
            raise HTTPException(status_code=507, detail='The backup could not be saved on the data drive. Check its free space.') from exc
        if not filename or restore_temp is None:
            raise HTTPException(status_code=400, detail='Choose a SQLite database or full ZIP backup file to restore.')

        def _upload_info(path: Path) -> tuple[int, bool]:
            return path.stat().st_size, zipfile.is_zipfile(path)

        upload_size, is_full_backup = await run_in_threadpool(_upload_info, restore_temp)
        if upload_size == 0:
            raise HTTPException(status_code=400, detail='Uploaded backup is empty.')
        if is_full_backup:
            await run_in_threadpool(validate_full_backup, restore_temp)
            safety_backup = await run_in_threadpool(
                create_full_backup, 'pre-restore-daygle-full', restore_upload=restore_temp, keep=True,
            )
        else:
            await run_in_threadpool(validate_restore_database, restore_temp)
            safety_backup = await run_in_threadpool(create_database_backup, 'pre-restore-daygle-database', keep=True)
        try:
            if is_full_backup:
                restore_result = await run_in_threadpool(restore_full_backup, restore_temp)
            else:
                await run_in_threadpool(overwrite_database_from_file, restore_temp)
                restore_result = None
        except FullRestoreRollbackError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        except sqlite3.Error as exc:
            raise HTTPException(status_code=500, detail=f'Backup restore failed: {exc}') from exc
        await run_in_threadpool(refresh_runtime_after_database_restore)
        resource = 'database.full' if is_full_backup else 'database'
        audit_details = {'source_filename': filename, 'safety_backup': str(safety_backup)}
        await run_in_threadpool(lambda: write_audit_log(request, db, 'restore', resource, details=audit_details))
        message = 'Full backup restored successfully (database, media, and models).' if is_full_backup else 'Database restored successfully.'
        return {'ok': True, 'message': message, 'source_filename': filename, 'safety_backup': str(safety_backup), 'restore': restore_result}
    finally:
        DATABASE_RESTORE_LOCK.release()
        if restore_temp is not None:
            restore_temp.unlink(missing_ok=True)
            for sidecar_suffix in ('-wal', '-shm', '-journal'):
                restore_temp.with_name(restore_temp.name + sidecar_suffix).unlink(missing_ok=True)


def _boolean_setting(payload: dict[str, Any], key: str, default: bool) -> bool:
    if key not in payload:
        return default
    value = payload[key]
    if not isinstance(value, bool):
        raise HTTPException(status_code=400, detail=f'{key} must be a boolean.')
    return value


def _cloudflared_updater():
    return get_cloudflared_updater(lambda: _state.config, lambda: _state.cloudflare_tunnel_manager)


def _tunnel_status(db=None):
    """Tunnel manager status plus the effective ``tunnel_loopback_only`` value.

    The bind-mode toggle is persisted in ``app_settings`` (UI) and falls back
    to the ``server.tunnel_loopback_only`` YAML bootstrap value (default
    false: LAN serving stays on when a tunnel token is configured) when it
    has never been saved from the dashboard.
    """
    manager = _state.cloudflare_tunnel_manager
    if manager is None:
        status = {'configured': False, 'running': False, 'source': 'none', 'autostart': False, 'pid': None, 'binary': 'cloudflared', 'error': None}
    else:
        status = manager.status()
    default_loopback = bool(_state.config.get('server', {}).get('tunnel_loopback_only', False))
    persisted = db.get_setting('cloudflare_tunnel') if db is not None else None
    persisted = persisted if isinstance(persisted, dict) else {}
    status['tunnel_loopback_only'] = bool(persisted.get('tunnel_loopback_only', default_loopback))
    return status


@router.get('/api/settings/system/cloudflare-tunnel')
def get_cloudflare_tunnel_settings(request: Request, db=Depends(get_database)):
    require_admin(request)
    return _tunnel_status(db)


@router.put('/api/settings/system/cloudflare-tunnel')
def update_cloudflare_tunnel_settings(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    token_supplied = 'token' in payload
    raw_token = payload.get('token')
    if token_supplied and raw_token is not None and not isinstance(raw_token, str):
        raise HTTPException(status_code=400, detail='Cloudflare Tunnel token must be a string or null.')
    token = raw_token.strip() if isinstance(raw_token, str) else None
    if token is not None and len(token) > MAX_TUNNEL_TOKEN_LENGTH:
        raise HTTPException(status_code=400, detail='Cloudflare Tunnel token is too long.')
    manager = _state.cloudflare_tunnel_manager
    if manager is None:
        raise HTTPException(status_code=503, detail='Cloudflare Tunnel manager is not ready.')
    token_store = CloudflareTunnelSecretStore(db.database_path)
    # An explicitly empty token clears the stored token; an omitted token
    # preserves it for clients updating other settings.
    token = token or None
    current_persisted = db.get_setting('cloudflare_tunnel') or {}
    if not isinstance(current_persisted, dict):
        current_persisted = {}
    autostart = _boolean_setting(payload, 'autostart', bool(current_persisted.get('autostart', False)))
    # Fall back through UI-saved value -> ``server.tunnel_loopback_only``
    # bootstrap default -> False, mirroring ``_tunnel_status`` exactly. A body
    # that omits the field must never silently flip the LAN bind mode, so an
    # omitted field always resolves to the bootstrap default (LAN serving).
    default_loopback = bool(_state.config.get('server', {}).get('tunnel_loopback_only', False))
    tunnel_loopback_only = _boolean_setting(
        payload, 'tunnel_loopback_only',
        bool(current_persisted.get('tunnel_loopback_only', default_loopback)),
    )
    if token_supplied:
        if token:
            try:
                token_store.write(token)
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f'Could not securely store Cloudflare Tunnel token: {type(exc).__name__}.') from exc
        else:
            try:
                token_store.clear()
            except (OSError, ValueError) as exc:
                raise HTTPException(status_code=400, detail=f'Could not clear the stored Cloudflare Tunnel token: {type(exc).__name__}.') from exc
    saved_token = token_store.read() if not token_supplied else None
    stored_token = token if token_supplied else saved_token or current_persisted.get('token')
    # SQLite stores only non-secret metadata; the secret lives in a 0600 file.
    if not token_supplied and stored_token and not saved_token:
        # Migrate a legacy SQLite token before removing it from metadata.
        try:
            token_store.write(stored_token)
        except (OSError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=f'Could not securely store Cloudflare Tunnel token: {type(exc).__name__}.') from exc
    persisted = {'configured': bool(stored_token), 'autostart': autostart, 'tunnel_loopback_only': tunnel_loopback_only}
    db.set_setting('cloudflare_tunnel', persisted, utc_now())
    effective = resolve_cloudflare_tunnel_settings(_state.config, persisted, persisted_token=stored_token)
    manager.configure(effective.token, source=effective.source, autostart=effective.autostart)
    write_audit_log(request, db, 'update', 'settings.cloudflare_tunnel', details={'configured': bool(effective.token), 'autostart': effective.autostart})
    # Report the value that was actually persisted (like the GET handler),
    # not the bootstrap default derived from an empty read.
    return _tunnel_status(db)


@router.post('/api/settings/system/cloudflare-tunnel/start')
def start_cloudflare_tunnel(request: Request):
    require_admin(request)
    manager = _state.cloudflare_tunnel_manager
    if manager is None:
        raise HTTPException(status_code=503, detail='Cloudflare Tunnel manager is not ready.')
    return manager.start()


@router.post('/api/settings/system/cloudflare-tunnel/stop')
def stop_cloudflare_tunnel(request: Request):
    require_admin(request)
    manager = _state.cloudflare_tunnel_manager
    if manager is None:
        raise HTTPException(status_code=503, detail='Cloudflare Tunnel manager is not ready.')
    return manager.stop()


@router.post('/api/settings/system/cloudflare-tunnel/restart')
def restart_cloudflare_tunnel(request: Request):
    require_admin(request)
    manager = _state.cloudflare_tunnel_manager
    if manager is None:
        raise HTTPException(status_code=503, detail='Cloudflare Tunnel manager is not ready.')
    return manager.restart()


@router.get('/api/settings/system/cloudflare-tunnel/connector')
def get_cloudflared_connector_update(request: Request):
    """Version and update state of the connector binary (no network call)."""
    require_admin(request)
    return _cloudflared_updater().status()


@router.post('/api/settings/system/cloudflare-tunnel/connector/check')
def check_cloudflared_connector_update(request: Request):
    """Look up the newest published cloudflared release.

    The version and digest are cached server-side; the browser never supplies
    either, and neither is trusted from a release check that failed.
    """
    require_admin(request)
    return _cloudflared_updater().check()


@router.post('/api/settings/system/cloudflare-tunnel/connector/update')
def update_cloudflared_connector(request: Request, db=Depends(get_database)):
    """Install the newest release that the last check found.

    Runs the pinned installer script so the download is verified against the
    digest GitHub published; the connector is restarted afterwards when it was
    running, because a live process keeps the binary it started with.
    """
    require_admin(request)
    updater = _cloudflared_updater()
    before = updater.status()
    try:
        result = updater.start_update()
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    write_audit_log(
        request, db, 'update', 'settings.cloudflare_tunnel.binary',
        details={
            'from': before.get('installed_version'),
            'to': before.get('latest_version'),
            'install_path': before.get('install_path'),
        },
    )
    return result


@router.put('/api/settings/system/gpu')
def update_gpu_health_settings(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    """GPU health card thermal thresholds (warn / critical temperature)."""
    require_admin(request)
    settings = validate_system_settings(payload)
    db.set_setting('system', settings, utc_now())
    write_audit_log(request, db, 'update', 'settings.system.gpu')
    return settings


@router.put('/api/settings/system/live')
def update_live_settings(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    settings = validate_live_settings(payload)
    db.set_setting('live', settings, utc_now())
    write_audit_log(request, db, 'update', 'settings.live')
    return settings


@router.put('/api/settings/system/recording')
def update_recording_settings(
    request: Request,
    db=Depends(get_database),
    payload: dict[str, Any] = Depends(admin_json_object),
):
    require_admin(request)
    settings = validate_recording_settings(payload)
    db.set_setting('recording', settings, utc_now())
    write_audit_log(request, db, 'update', 'settings.recording')
    # Defer the expensive service restart to a background thread so the
    # HTTP response returns immediately. The internal
    # ``_apply_settings_lock`` serialises concurrent apply calls safely.
    threading.Thread(target=apply_storage_and_recording_settings, daemon=True).start()
    return settings


@router.put('/api/settings/system/storage')
def update_storage_settings(
    request: Request,
    db=Depends(get_database),
    payload: dict[str, Any] = Depends(admin_json_object),
):
    require_admin(request)
    settings = validate_storage_settings(payload)
    # Create directories synchronously so callers (including the test)
    # can rely on them existing immediately after the PUT returns.
    # The full service restart (stopping old ffmpegs, starting new ones)
    # is still deferred to the background thread below.
    for key in ('data_dir', 'snapshots_dir', 'events_dir', 'recordings_dir'):
        path = settings.get(key)
        if path:
            try:
                Path(path).mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise HTTPException(status_code=400, detail=f'Could not create storage directory for {key}: {exc.strerror or type(exc).__name__}.') from exc
    db.set_setting('storage', settings, utc_now())
    write_audit_log(request, db, 'update', 'settings.storage')
    # Defer the expensive service restart to a background thread so the
    # HTTP response returns immediately. The internal
    # ``_apply_settings_lock`` serialises concurrent apply calls safely.
    threading.Thread(target=apply_storage_and_recording_settings, daemon=True).start()
    return settings


@router.put('/api/settings/system/network')
def update_network_settings(request: Request, db=Depends(get_database), auth=Depends(get_auth), payload: dict[str, Any] = Depends(admin_json_object)):
    """LAN & Proxy Access card: LAN serving while a tunnel runs, plus the
    trusted reverse-proxy peers.

    ``tunnel_loopback_only`` lives in the ``cloudflare_tunnel`` settings row
    (it only affects binding once a token is configured); ``trusted_proxies``
    lives in the ``auth`` settings row. Each missing field falls back to its
    current persisted value, so a partial save cannot disturb the other
    setting -- and this endpoint never touches the stored tunnel token.
    """
    require_admin(request)
    current_persisted = db.get_setting('cloudflare_tunnel') or {}
    if not isinstance(current_persisted, dict):
        current_persisted = {}
    default_loopback = bool(_state.config.get('server', {}).get('tunnel_loopback_only', False))
    tunnel_loopback_only = _boolean_setting(
        payload, 'tunnel_loopback_only',
        bool(current_persisted.get('tunnel_loopback_only', default_loopback)),
    )
    # Validate all fields before writing either settings row.
    auth_payload = {'trusted_proxies': payload['trusted_proxies']} if 'trusted_proxies' in payload else {}
    validated = validate_auth_settings(auth_payload)
    db.set_settings({
        'cloudflare_tunnel': {**current_persisted, 'tunnel_loopback_only': tunnel_loopback_only},
        'auth': validated,
    }, utc_now())
    auth.apply_config(validated)
    write_audit_log(
        request, db, 'update', 'settings.network',
        details={'tunnel_loopback_only': tunnel_loopback_only, 'trusted_proxies': validated.get('trusted_proxies')},
    )
    return {'tunnel_loopback_only': tunnel_loopback_only, 'trusted_proxies': validated.get('trusted_proxies')}


@router.put('/api/settings/system/auth')
def update_auth_settings(request: Request, db=Depends(get_database), auth=Depends(get_auth), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    settings = validate_auth_settings(payload)
    db.set_setting('auth', settings, utc_now())
    auth.apply_config(settings)
    write_audit_log(request, db, 'update', 'settings.auth')
    return settings
