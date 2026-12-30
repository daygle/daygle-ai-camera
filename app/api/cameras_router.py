"""Cameras APIRouter.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from app.auth import utc_now
from app.auth_gates import require_admin, require_user
from app.camera_config import (
    _migrate_camera_id,
    _redact_camera,
    camera_id_renames,
    normalize_camera_id,
    viewer_camera_settings,
)
from app.config_facades import effective_cameras_config, get_camera_config
from app.media_utils import ffmpeg_decoder_available, is_hevc_codec, video_codec_label
from app.rtsp_broker import RtspBrokerError, start_camera_broker
from app.utils import build_stream_url, camera_stream_input_options
from app.state import _camera_health_lock, _camera_health_state
import app.state as _state
from app.deps import (
    get_apply_cameras_settings,
    get_database,
    get_recording_service,
)
from app.payload_validators import validate_camera_settings, validate_camera_stream_source, validate_cameras_settings
from app.ptz import ptz_connection, ptz_presets, send_ptz_command, VALID_COMMANDS as PTZ_VALID_COMMANDS
from app.ptz_tracking import note_manual_ptz
from app.detection_state import clear_camera_motion, mark_camera_motion
from app.profile_automation import (
    forget_onvif_probe,
    forget_onvif_probe_if_changed,
    profile_status,
    suggest_solar_schedule,
)
from app.profile_presets import (
    cameras_using_profile,
    create_preset,
    custom_presets,
    get_preset,
    link_camera_profiles,
    list_presets,
    normalize_preset,
)
from app.request_helpers import admin_json_body, admin_json_object, read_json_object, write_audit_log

logger = logging.getLogger('daygle.ai.cameras')

router = APIRouter()


@router.get('/api/cameras')
def list_cameras(request: Request):
    # M1 fix: handler-level gate (defence-in-depth alongside the middleware's
    # session requirement) because the response body now depends on the
    # caller's role.
    user = require_user(request)
    is_admin = str(user.get('role') or '').strip().lower() == 'admin'
    cameras = []
    for camera in effective_cameras_config():
        redacted = _redact_camera(camera) if is_admin else viewer_camera_settings(camera)
        cameras.append(
            {**redacted, 'profile_status': profile_status(str(camera.get('id') or ''))}
        )
    return {'cameras': cameras}


@router.get('/api/cameras/health')
def cameras_health():
    with _camera_health_lock:
        states = dict(_camera_health_state)
    online_count = 0
    offline_count = 0
    result = {}
    for cam_id, state in states.items():
        online = state.get('online', True)
        result[cam_id] = {'online': online}
        if online:
            online_count += 1
        else:
            offline_count += 1
    return {
        'cameras': result,
        'summary': {
            'online': online_count,
            'offline': offline_count,
            'total': online_count + offline_count,
        },
    }


@router.put('/api/cameras')
def update_cameras(
    request: Request,
    db=Depends(get_database),
    apply_cameras_settings=Depends(get_apply_cameras_settings),
    payload: Any = Depends(admin_json_body),
):
    require_admin(request)
    settings = _persist_and_apply_cameras(payload, db, apply_cameras_settings)
    write_audit_log(request, db, 'update', 'settings.cameras', details={'count': len(settings)})
    return {
        'cameras': [
            {**_redact_camera(camera), 'profile_status': profile_status(str(camera.get('id') or ''))}
            for camera in settings
        ],
    }


def _persist_and_apply_cameras(payload, db, apply_cameras_settings) -> list:
    # Serialize the whole validate-read-rename-persist-apply section against the other
    # camera-config writers (single-camera PUT, profile monitor, model/label
    # routers): a concurrent writer must not read the same old list and then
    # overwrite this edit with a stale snapshot, and two bulk saves must not
    # migrate the same camera id twice.
    with _state._cameras_config_write_lock:
        # Validation fills fields the payload leaves out from the current
        # config, so it must read that inside the lock too.
        settings = validate_cameras_settings(payload)
        old_configs = list(effective_cameras_config())
        # Only migrate state/dirs for unambiguous single renames. See
        # ``camera_id_renames``: pairing the two lists positionally would migrate a
        # camera's state onto an unrelated camera whenever the list length changes.
        for old_id, new_id in camera_id_renames(old_configs, settings):
            # Stop the OLD camera's ingest workers BEFORE renaming its on-disk
            # dirs. The running ffmpeg writes via precomputed path strings and
            # never re-mkdirs mid-run, so renaming underneath it makes every
            # segment/frame/audio write fail ENOENT until the stall detector
            # kill-loops the worker -- destroying that camera's rolling
            # prebuffer right when an operator renames it.
            stop_workers = getattr(
                getattr(_state, 'recording_service', None),
                'stop_camera_workers',
                None,
            )
            if callable(stop_workers):
                try:
                    stop_workers(str(old_id))
                except Exception as exc:  # noqa: BLE001 - sentinel / mid-swap: rename is still safe
                    logger.debug('Could not stop workers before camera id rename: %s', exc)
            _migrate_camera_id(old_id, new_id)
        # Linked Day/Night profiles: copy each camera's chosen profile in.
        settings, _changed = link_camera_profiles(settings, db.get_setting('camera_profile_presets'))
        db.set_setting('cameras', settings, utc_now())
        apply_cameras_settings(settings)
    # A saved host/credential edit must take effect now, not when the probe
    # cache entry expires; an unrelated edit keeps the entry. Ids that are gone
    # (removed or renamed) are dropped too so their entries do not linger.
    old_by_id = {str(camera.get('id') or ''): camera for camera in old_configs}
    known_ids = {str(camera.get('id') or '') for camera in settings}
    for old in old_configs:
        old_id = str(old.get('id') or '')
        if old_id and old_id not in known_ids:
            forget_onvif_probe(old_id)
    for camera in settings:
        previous = old_by_id.get(str(camera.get('id') or ''))
        if previous is None:
            # A new (or reused) id has no usable cache entry.
            forget_onvif_probe(camera.get('id'))
        else:
            forget_onvif_probe_if_changed(previous, camera)
    return settings


@router.put('/api/cameras/{camera_id}')
def update_camera(
    camera_id: str,
    request: Request,
    db=Depends(get_database),
    apply_cameras_settings=Depends(get_apply_cameras_settings),
    payload: dict[str, Any] = Depends(admin_json_object),
):
    require_admin(request)
    return _upsert_camera(normalize_camera_id(camera_id), payload, request, db, apply_cameras_settings)


def _upsert_camera(normalized, payload, request, db, apply_cameras_settings):
    # Serialize the read-validate-persist section against the other writers
    # (bulk settings API and the profile monitor's persist): a concurrent
    # monitor persist must not overwrite this request's edit with a stale
    # snapshot taken before it, and two API writes must not interleave.
    with _state._cameras_config_write_lock:
        settings_list = list(effective_cameras_config())
        for index, current in enumerate(settings_list):
            if current.get('id') == normalized:
                settings_list[index] = validate_camera_settings({**payload, 'id': normalized}, current=current, index=index + 1)
                settings_list, _changed = link_camera_profiles(settings_list, db.get_setting('camera_profile_presets'))
                db.set_setting('cameras', settings_list, utc_now())
                apply_cameras_settings(settings_list)
                forget_onvif_probe_if_changed(current, settings_list[index])
                write_audit_log(request, db, 'update', 'settings.camera', normalized, {'camera_name': settings_list[index].get('name')})
                return {
                    **_redact_camera(settings_list[index]),
                    'profile_status': profile_status(normalized),
                }
        # Upsert: a PUT to an unknown id creates the camera
        created = validate_camera_settings({**payload, 'id': normalized}, index=len(settings_list) + 1)
        settings_list.append(created)
        settings_list, _changed = link_camera_profiles(settings_list, db.get_setting('camera_profile_presets'))
        created = settings_list[-1]
        db.set_setting('cameras', settings_list, utc_now())
        apply_cameras_settings(settings_list)
        forget_onvif_probe(normalized)
        write_audit_log(request, db, 'create', 'settings.camera', normalized, {'camera_name': created.get('name')})
        return {
            **_redact_camera(created),
            'profile_status': profile_status(normalized),
        }


@router.get('/api/camera-profile-presets')
def list_camera_profile_presets(request: Request, db=Depends(get_database)):
    """List built-in and user-created mode-specific camera presets."""
    require_admin(request)
    cameras = effective_cameras_config()
    return {'presets': [
        {**preset, 'used_by': cameras_using_profile(cameras, preset['id'])}
        for preset in list_presets(db.get_setting('camera_profile_presets'))
    ]}


@router.post('/api/camera-profile-presets')
def create_camera_profile_preset(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    # The list is saved whole, so read and write it under one lock hold: two
    # simultaneous edits would otherwise each drop the other's change.
    with _state._cameras_config_write_lock:
        existing = list_presets(db.get_setting('camera_profile_presets'))
        try:
            preset = create_preset(payload, existing)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        db.set_setting('camera_profile_presets', custom_presets(existing) + [preset], utc_now())
    write_audit_log(request, db, 'create', 'settings.camera_profile_preset', preset['id'], {'name': preset['name']})
    return preset


@router.put('/api/camera-profile-presets/{preset_id}')
def update_camera_profile_preset(
    preset_id: str,
    request: Request,
    db=Depends(get_database),
    apply_cameras_settings=Depends(get_apply_cameras_settings),
    payload: dict[str, Any] = Depends(admin_json_object),
):
    require_admin(request)
    with _state._cameras_config_write_lock:
        stored = db.get_setting('camera_profile_presets')
        current = _custom_preset_or_error(stored, preset_id, 'modified')
        try:
            updated = normalize_preset({**current, **payload}, preset_id=preset_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        customs = [preset for preset in custom_presets(stored) if preset['id'] != preset_id] + [updated]
        db.set_setting('camera_profile_presets', customs, utc_now())
        # Linked profiles: every camera using this one picks up the change.
        cameras, changed = link_camera_profiles(list(effective_cameras_config()), customs)
        if changed:
            db.set_setting('cameras', cameras, utc_now())
            apply_cameras_settings(cameras)
    used_by = cameras_using_profile(cameras, preset_id)
    write_audit_log(request, db, 'update', 'settings.camera_profile_preset', preset_id, {'name': updated['name']})
    return {**updated, 'used_by': used_by}


def _custom_preset_or_error(stored: Any, preset_id: str, action: str) -> dict[str, Any]:
    """The user-created preset ``preset_id``, or a 404 / 400 for a missing or built-in one."""
    preset = get_preset(stored, preset_id)
    if preset is None:
        raise HTTPException(status_code=404, detail='Profile preset not found.')
    if preset['builtin']:
        raise HTTPException(status_code=400, detail=f'Built-in profile presets cannot be {action}.')
    return preset


@router.delete('/api/camera-profile-presets/{preset_id}')
def delete_camera_profile_preset(preset_id: str, request: Request, db=Depends(get_database)):
    require_admin(request)
    # The same lock the camera saves take, so no camera can be given this
    # profile between the in-use check and the delete.
    with _state._cameras_config_write_lock:
        stored = db.get_setting('camera_profile_presets')
        _custom_preset_or_error(stored, preset_id, 'removed')
        used_by = cameras_using_profile(effective_cameras_config(), preset_id)
        if used_by:
            raise HTTPException(
                status_code=409,
                detail=f"This profile is used by {', '.join(used_by)}. Choose another profile for "
                       f"{'that camera' if len(used_by) == 1 else 'those cameras'} first.",
            )
        remaining = [preset for preset in custom_presets(stored) if preset['id'] != preset_id]
        db.set_setting('camera_profile_presets', remaining, utc_now())
    write_audit_log(request, db, 'delete', 'settings.camera_profile_preset', preset_id)
    return {'deleted': preset_id}


@router.get('/api/cameras/{camera_id}/profile-schedule-suggestion')
def camera_profile_schedule_suggestion(
    camera_id: str,
    request: Request,
    latitude: float | None = None,
    longitude: float | None = None,
    timezone: str | None = None,
):
    """Suggest sunrise/sunset profile times for the camera's location.

    ``latitude`` / ``longitude`` / ``timezone`` query parameters override the
    stored camera configuration per key, so the Cameras page can suggest
    times from freshly typed coordinates before the camera is saved (an
    unknown ``camera_id`` with explicit parameters is fine).
    """
    require_admin(request)
    try:
        cam = get_camera_config(camera_id)
    except HTTPException:
        cam = {}
    if latitude is None:
        latitude = cam.get('latitude')
    if longitude is None:
        longitude = cam.get('longitude')
    timezone_name = str(timezone or '').strip() or str(cam.get('timezone') or '').strip() or 'UTC'
    try:
        return suggest_solar_schedule(latitude, longitude, timezone_name)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post('/api/cameras/test-connection')
async def test_camera_connection(request: Request, recording_service=Depends(get_recording_service)):
    require_admin(request)
    payload = await read_json_object(request)
    # The connection test hands this straight to ffprobe; apply the same
    # network-scheme / host rules a saved camera must pass.
    validate_camera_stream_source(payload)
    stream_url = build_stream_url(payload)
    if not stream_url:
        raise HTTPException(status_code=400, detail='Provide a stream_url or host to test.')
    ffprobe = shutil.which('ffprobe')
    if not ffprobe:
        raise HTTPException(status_code=503, detail='ffprobe is not installed - cannot test connection.')
    # The test must go through the same loopback RTSP broker as live
    # capture, or it would itself be a redirect side-channel (and would
    # report a redirected internal service as "reachable").
    broker = None
    try:
        # Starting and closing the broker block briefly (closing joins a thread).
        broker = await run_in_threadpool(start_camera_broker, stream_url)
        input_url = broker.url if broker is not None else stream_url
        try:
            command = [ffprobe, '-v', 'error', *camera_stream_input_options(input_url), '-i', input_url,
                       '-show_entries', 'stream=codec_type,codec_name', '-of', 'json']
            result = await run_in_threadpool(
                subprocess.run, command, capture_output=True, timeout=8, check=False
            )
        finally:
            if broker is not None:
                await run_in_threadpool(broker.close)
        broker_error = broker.last_error if broker is not None else None
        if result.returncode == 0:
            video_codec = None
            try:
                streams = (json.loads(result.stdout or '{}') or {}).get('streams', [])
                video_stream = next((stream for stream in streams if stream.get('codec_type') == 'video'), {})
                video_codec = str(video_stream.get('codec_name') or '').strip().lower() or None
            except (TypeError, ValueError, json.JSONDecodeError):
                # A reachable stream is still useful even if a camera returns
                # unusual/incomplete ffprobe JSON.
                video_codec = None
            codec_label = video_codec_label(video_codec)
            decoder_available = (
                await run_in_threadpool(ffmpeg_decoder_available, video_codec)
                if video_codec else None
            )
            message = 'Stream is reachable.'
            if codec_label:
                message = f'Stream is reachable ({codec_label}).'
            if is_hevc_codec(video_codec) and decoder_available is False:
                message = (
                    f'Stream is reachable ({codec_label}), but the installed FFmpeg does not '
                    'advertise an HEVC decoder. Recording may fail until FFmpeg is updated.'
                )
            return {
                'online': True,
                'message': message,
                'video_codec': video_codec,
                'video_codec_label': codec_label,
                'hevc_decode_supported': decoder_available if is_hevc_codec(video_codec) else None,
            }
        # Show the camera address, not the broker's loopback one, in the reason.
        stderr = result.stderr.decode('utf-8', errors='replace').replace(input_url, stream_url).strip()
        if broker_error:
            # The broker could not reach the camera; that is the real reason.
            stderr = broker_error
        stderr = recording_service.redact_stream_credentials(stderr)
        return {'online': False, 'message': f'Stream unreachable: {stderr[:300]}' if stderr else 'Stream unreachable.'}
    except RtspBrokerError:
        return {'online': False, 'message': 'Stream unreachable: RTSP redirect broker unavailable.'}
    except subprocess.TimeoutExpired:
        if broker is not None and broker.last_error:
            reason = recording_service.redact_stream_credentials(broker.last_error)
            return {'online': False, 'message': f'Stream unreachable: {reason[:300]}'}
        return {'online': False, 'message': 'Connection timed out (8 s). Check host, port, and credentials.'}
    except OSError as exc:
        reason = recording_service.redact_stream_credentials(str(exc)) or type(exc).__name__
        return {'online': False, 'message': f'Stream test failed: {reason[:300]}'}


def _ptz_connection_or_400(cam: dict):
    if not (cam.get('ptz') or {}).get('enabled'):
        raise HTTPException(status_code=400, detail='PTZ is not enabled for this camera.')
    conn = ptz_connection(cam)
    if conn is None:
        raise HTTPException(status_code=400, detail='Cannot determine camera host for PTZ.')
    return conn


@router.get('/api/cameras/{camera_id}/ptz/presets')
def camera_ptz_presets(camera_id: str, request: Request):
    """The camera's saved PTZ presets (ONVIF; Pelco-D cannot list them).

    The Live page also calls this when it shows a PTZ camera, which warms the
    ONVIF service / profile caches so the first button press is not slowed by
    the discovery round-trips.
    """
    require_admin(request)
    conn = _ptz_connection_or_400(get_camera_config(camera_id))
    try:
        presets = ptz_presets(conn)
    except OSError as exc:
        raise HTTPException(status_code=502, detail=f'Could not read PTZ presets: {exc}') from exc
    return {'protocol': conn.protocol, 'presets': presets}


@router.post('/api/cameras/{camera_id}/ptz')
def camera_ptz(camera_id: str, request: Request, payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    command = str(payload.get('command', '')).strip().lower()
    if command not in PTZ_VALID_COMMANDS:
        raise HTTPException(status_code=400, detail=f'Invalid PTZ command. Valid: {sorted(PTZ_VALID_COMMANDS)}')

    cam = get_camera_config(camera_id)
    # PTZ tracking and motion state are keyed by the stored (normalized)
    # camera id, not by the raw path parameter.
    resolved_id = str(cam.get('id') or normalize_camera_id(camera_id))
    conn = _ptz_connection_or_400(cam)

    # A person driving the camera always wins over auto-tracking: pause it
    # before the command goes out so a tracking pulse cannot fight the press.
    note_manual_ptz(resolved_id)
    try:
        send_ptz_command(
            conn.host, command, conn.speed, conn.protocol,
            http_port=conn.http_port, tcp_port=conn.tcp_port, address=conn.address,
            username=conn.username, password=conn.password,
            # Per-camera step duration: every ContinuousMove carries an ONVIF
            # ``<Timeout>`` of ``step_duration`` seconds, so the camera
            # self-stops even if the explicit ``stop`` call is dropped.
            timeout_seconds=conn.step_duration,
        )
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f'PTZ connection failed: {exc}') from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if command == 'stop':
        clear_camera_motion(resolved_id)
    else:
        mark_camera_motion(resolved_id, conn.step_duration)
    return {'ok': True, 'command': command}
