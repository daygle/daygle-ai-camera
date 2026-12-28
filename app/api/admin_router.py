"""Admin APIRouter.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, UTC

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.ai_settings import ai_status_payload
from app.auth_gates import require_admin, require_session, require_user
from app.camera_config import redact_camera_secrets, viewer_camera_settings
from app.config_facades import (
    effective_ai_config,
    effective_auth_config,
    effective_cameras_config,
    effective_live_config,
    effective_recording_config,
    effective_storage_config,
    get_camera_config,
)
from app.deps import get_auth_enabled, get_database, get_detector
from app.detector import DetectorUnavailableError
from app.label_groups import cached_label_groups
from app.request_helpers import SQLITE_MAX_INT, write_audit_log, _read_uploaded_image
from app.utils import _parse_iso_datetime
from app.alert_dispatch import compute_minimum_rule_confidence
from app.profile_presets import list_presets
from app.recording_extension import clear_runtime_media_directory, delete_recording_files
import app.state as _state
active_rtsp_recordings = _state.active_rtsp_recordings
active_rtsp_recordings_lock = _state.active_rtsp_recordings_lock

router = APIRouter()

# Secret-bearing keys inside ``config['alerts']``. ``runtime_config`` serves
# this block to EVERY signed-in user (viewer role included), so the SMTP and
# ntfy credentials an operator may have bootstrapped via config.yaml must be
# stripped before the block crosses a role boundary -- mirroring the
# ``_redact_camera`` password contract for camera records. Each secret is
# replaced by a ``has_password``/``has_username`` hint pair so the frontend
# can still show a configured/not-configured state.
_ALERTS_SECRET_KEYS = ('password', 'username')
_ALERTS_SECRET_SECTIONS = ('email', 'push_notification')


def _redact_alerts_block(alerts: dict) -> dict:
    """Return a copy of ``config['alerts']`` with credential values removed."""
    redacted = {**alerts}
    for section_key in _ALERTS_SECRET_SECTIONS:
        section = redacted.get(section_key)
        if not isinstance(section, dict):
            continue
        section = dict(section)
        for secret_key in _ALERTS_SECRET_KEYS:
            section[f'has_{secret_key}'] = bool(section.get(secret_key))
            if secret_key in section:
                section[secret_key] = ''
        redacted[section_key] = section
    return redacted


@router.get('/api/audit')
def list_audit_log(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, le=SQLITE_MAX_INT),
    action: str | None = None,
    username: str | None = None,
    resource: str | None = None,
    db=Depends(get_database),
):
    require_admin(request)
    entries = db.list_audit_logs(
        limit=limit,
        offset=offset,
        action=action or None,
        username=username or None,
        resource=resource or None,
    )
    total = db.count_audit_logs(
        action=action or None,
        username=username or None,
        resource=resource or None,
    )
    return {'entries': entries, 'total': total, 'limit': limit, 'offset': offset}


@router.get('/api/auth/me')
def me(request: Request):
    session = require_session(request)
    # NOTE: this endpoint deliberately does NOT rotate the CSRF token.
    # An earlier version rotated on every poll, which silently invalidated
    # the token cached by any other concurrent /api/auth/me caller -- another
    # open tab, or two overlapping refreshes in the SAME tab (scheduled
    # refresh racing a visibilitychange/focus refresh). The loser of that
    # race kept a now-dead token, its next mutating request failed the CSRF
    # check, and the UI flipped to "signed out" while GETs kept working
    # (the "partially logged out" state). The per-session token already has
    # strong protections around it: SameSite=lax + httponly cookies, the
    # same-origin Origin/Referer guard, constant-time comparison, and the
    # admin mutation rate limiter.
    return {'user': session['user'], 'csrf_token': session['csrf_token'], 'expires_at': session['expires_at']}


@router.get('/api/auth/session-remaining')
def session_remaining(request: Request):
    """Return the current session's remaining lifetime in seconds.

    The server-side sliding window (``_renew_session_if_stale``) extends
    ``expires_at`` on each authenticated request, so this endpoint always
    reflects the most up-to-date expiry. A lightweight GET (no CSRF needed)
    that the frontend can poll on a 10-30 s interval for the countdown.

    ``expires_at`` is stored as canonical UTC, but legacy/restored rows can
    carry a naive timestamp. Parsing through ``_parse_iso_datetime`` treats a
    naive value as UTC (the auth layer's storage contract); calling
    ``datetime.fromisoformat(...).timestamp()`` directly would read it in the
    host's local timezone and shift the countdown by the UTC offset. An
    unparseable value (including the anonymous session's empty string when
    auth is disabled) reports 0 remaining instead of raising.
    """
    session = require_session(request)
    expires_dt = _parse_iso_datetime(session.get('expires_at'))
    remaining = 0
    if expires_dt is not None:
        remaining = max(0, int((expires_dt - datetime.now(UTC)).total_seconds()))
    return {'remaining_seconds': remaining, 'expires_at': session['expires_at']}


@router.get('/api/config')
def runtime_config(
    request: Request,
    auth_enabled: bool = Depends(get_auth_enabled),
    db=Depends(get_database),
):
    user = require_user(request)
    ai_state = ai_status_payload()
    ai_cfg = effective_ai_config()
    payload = {
        'server': {'host': _state.config.get('server', {}).get('host'), 'port': _state.config.get('server', {}).get('port')},
        # Credentials are redacted even for admins, who read the raw values
        # through the admin-gated /api/settings/system endpoint. Viewers get
        # less still: see the end of this function.
        'camera': redact_camera_secrets(get_camera_config(None)),
        'cameras': [redact_camera_secrets(camera) for camera in effective_cameras_config()],
        'ai': {
            'enabled': ai_cfg.get('enabled'),
            'backend': ai_cfg.get('backend'),
            'confidence': ai_cfg.get('confidence'),
            'iou_threshold': ai_cfg.get('iou_threshold'),
            'input_size': ai_cfg.get('input_size'),
            'model_path': ai_cfg.get('model_path'),
            'labels_path': ai_cfg.get('labels_path'),
            'active_backend': ai_state['active_backend'],
            'mode': ai_state['mode'],
            'available': ai_state['inference_available'],
            'model_loaded': ai_state['model_loaded'],
            'error': ai_state['error'],
            'categories': ai_cfg.get('categories', []),
        },
        'alerts': _redact_alerts_block(_state.config.get('alerts', {})),
        'auth': {
            'enabled': auth_enabled,
            'session_timeout_hours': effective_auth_config().get('session_timeout_hours'),
            'max_login_attempts': effective_auth_config().get('max_login_attempts'),
            'lockout_minutes': effective_auth_config().get('lockout_minutes'),
        },
        'storage': {
            'database': effective_storage_config().get('database'),
            'snapshots_dir': effective_storage_config().get('snapshots_dir'),
            'recordings_dir': effective_storage_config().get('recordings_dir'),
        },
        'live': effective_live_config(),
        'recording': effective_recording_config(),
        # The playback pages expand a rule on a group (``animal``) to its members;
        # /api/settings/label_groups is admin-only.
        'label_groups': {name: sorted(members) for name, members in cached_label_groups().items()},
        # Profile presets carry detection parameters, not credentials, so they
        # are viewer-safe. Admin-only pages read the same list through the
        # admin-gated /api/settings/system endpoint.
        'profile_presets': list_presets(db.get_setting('camera_profile_presets')),
    }
    if user.get('role') != 'admin':
        # Server paths, mail and push settings and the lockout policy are of no
        # use to a viewer's pages.
        for section in ('server', 'storage', 'alerts'):
            del payload[section]
        for key in ('model_path', 'labels_path'):
            del payload['ai'][key]
        payload['auth'] = {'enabled': auth_enabled}
        payload['camera'] = viewer_camera_settings(get_camera_config(None))
        payload['cameras'] = [viewer_camera_settings(camera) for camera in effective_cameras_config()]
    return payload


@router.post('/api/detect/frame')
async def detect_frame(request: Request, detector=Depends(get_detector)):
    require_admin(request)
    image_bytes, _filename, _content_type = await _read_uploaded_image(request)
    if not image_bytes:
        raise HTTPException(status_code=400, detail='Uploaded image is empty')
    ai_settings = effective_ai_config()
    ai_state = ai_status_payload(ai_settings)
    ai_error: str | None = None
    min_confidence = compute_minimum_rule_confidence()

    def _run_detection() -> list:
        if getattr(detector, 'available', True):
            from app.media_utils import validate_uploaded_image_dimensions
            validate_uploaded_image_dimensions(image_bytes)
        return detector.detect_image(image_bytes, confidence=min_confidence)

    try:
        detections = await asyncio.get_running_loop().run_in_executor(None, _run_detection)
    except DetectorUnavailableError:
        detections = []
        ai_error = 'Detector unavailable.'
    except ValueError as exc:
        raise HTTPException(status_code=400, detail='Invalid detector input.') from exc
    return {'detections': detections, 'count': len(detections), 'ai_backend': ai_state['active_backend'], 'ai_error': ai_error}


@router.post('/api/system/runtime-data/preview')
def preview_delete_runtime_data(request: Request, db=Depends(get_database)):
    """M2 fix preview half.

    Returns a JSON body listing how many rows would be deleted by the
    full wipe (recordings, events, alerts/detections, camera
    diagnostics) and emits a single-use ``confirm_token`` that must be
    echoed in the ``X-Runtime-Data-Confirm`` header of the next
    ``DELETE /api/system/runtime-data?confirm=true`` call within
    ``_RUNTIME_DELETE_TOKEN_TTL_SECONDS`` (30s by default).

    The preview query is non-destructive: SELECT COUNT(*) against the
    same five tables the wipe removes. The audit log records the
    preview request itself (``preview_delete_all:runtime_data``) so a
    denied intent is still forensic.
    """
    require_admin(request)
    user = getattr(request.state, 'user', None) or {}
    user_id = user.get('id') if isinstance(user, dict) else None
    counts: dict[str, int] = {}
    with db.connect() as conn:
        for source, sql in (
            ('recordings', 'SELECT COUNT(*) FROM recordings'),
            ('events', 'SELECT COUNT(*) FROM events'),
            ('alerts', 'SELECT COUNT(*) FROM alert_history'),
            ('objects', 'SELECT COUNT(*) FROM detections'),
            ('camera_diagnostics', 'SELECT COUNT(*) FROM camera_diagnostics'),
            ('ai_diagnostics', 'SELECT COUNT(*) FROM ai_diagnostics'),
        ):
            row = conn.execute(sql).fetchone()
            counts[source] = int(row[0]) if row else 0
    token = _state.issue_runtime_delete_token(user_id)
    write_audit_log(
        request, db, 'preview_delete_all', 'runtime_data',
        # NB: use a key WITHOUT the substring "token" so the audit-log
        # redactor (which safely over-matches any *token*/secret key name)
        # does not blank this non-sensitive boolean flag to '***'.
        details={**counts, 'confirm_challenge_issued': True},
    )
    return {
        'ok': True,
        'confirm_token': token,
        'expires_in': int(_state._RUNTIME_DELETE_TOKEN_TTL_SECONDS),
        'counts': counts,
        'preserved': ['settings', 'users', 'sessions', 'rules'],
        'warning': 'This preview shows counts only; the actual wipe still happens via DELETE /api/system/runtime-data?confirm=true.',
    }


@router.delete('/api/system/runtime-data')
def delete_runtime_data(
    request: Request,
    confirm: str | None = Query(None, description='Must be the literal string "true" to confirm the destructive wipe.'),
    db=Depends(get_database),
):
    """M2 fix wipe half.

    Requires:
    - admin session (via ``require_admin`` + middleware)
    - ``?confirm=true`` query param (belt-and-braces against a
      silent DELETE-with-no-opts being accepted as "confirmed")
    - a still-valid ``X-Runtime-Data-Confirm`` header matching a token
      the SAME admin received from the preview endpoint within
      ``_RUNTIME_DELETE_TOKEN_TTL_SECONDS``
    - middleware's CSRF gate (X-CSRF-Token header)

    On any of the above failing, the response is HTTP 400 with a
    short "what to do next" detail. No audit-log row is written for
    the rejected attempts - only attempted wipes that PASS the
    confirm gate go to the audit log, so a noisy fail-counter can't
    be correlated to a compromised admin by an attacker who can
    read the DB.
    """
    require_admin(request)
    if confirm != 'true':
        raise HTTPException(
            status_code=400,
            detail='Missing or wrong ?confirm=true. Send ?confirm=true to confirm the destructive wipe.',
        )
    presented_token = request.headers.get('X-Runtime-Data-Confirm')
    if not presented_token:
        raise HTTPException(
            status_code=400,
            detail='Missing X-Runtime-Data-Confirm header. POST /api/system/runtime-data/preview to receive a token first.',
        )
    user = getattr(request.state, 'user', None) or {}
    user_id = user.get('id') if isinstance(user, dict) else None
    err = _state.consume_runtime_delete_token(user_id, presented_token)
    if err is not None:
        raise HTTPException(status_code=400, detail=err)
    recordings = db.delete_all_recordings(include_saved=True)
    delete_recording_files(recordings)
    # Order matters for accurate per-category counts: ``delete_all_events`` now
    # mirrors the schema's ON DELETE CASCADE and clears alert_history +
    # detections along with the events, so count/clear alerts and objects FIRST
    # -- otherwise those calls would report 0 (already consumed by the events
    # wipe). The final ``delete_all_events`` then wipes the (now empty) child
    # tables as a no-op. The end state is identical either way; only the
    # reported counts depend on the order.
    deleted_alerts = db.delete_all_alerts()
    deleted_objects = db.delete_all_objects()
    deleted_events = db.delete_all_events()
    deleted_diagnostics = db.delete_all_camera_diagnostics()
    deleted_ai_diagnostics = db.delete_all_ai_diagnostics()
    storage_config = effective_storage_config()
    deleted_snapshots = clear_runtime_media_directory(storage_config.get('snapshots_dir'))
    deleted_event_artifacts = clear_runtime_media_directory(storage_config.get('events_dir'))
    with active_rtsp_recordings_lock:
        active_rtsp_recordings.clear()
    result = {
        'ok': True,
        'deleted': {
            'recordings': len(recordings),
            'events': deleted_events,
            'alerts': deleted_alerts,
            'objects': deleted_objects,
            'camera_diagnostics': deleted_diagnostics,
            'ai_diagnostics': deleted_ai_diagnostics,
            'snapshot_files': deleted_snapshots,
            'event_artifacts': deleted_event_artifacts,
        },
        'preserved': ['settings', 'users', 'sessions', 'rules'],
    }
    write_audit_log(request, db, 'delete_all', 'runtime_data', details=result['deleted'])
    return result
