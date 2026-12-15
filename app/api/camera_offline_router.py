"""Camera Offline Alert Settings APIRouter.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.request_helpers import admin_json_object, write_audit_log
from app.auth import utc_now
from app.auth_gates import require_admin
from app.camera_health import effective_camera_offline_alert_settings
from app.deps import get_database
from app.utils import normalize_bool_setting, normalize_email_recipients, normalize_push_recipients

router = APIRouter()


@router.get('/api/settings/camera-offline')
def get_camera_offline_alert_settings(request: Request):
    # Admin-only like every other settings GET. The middleware admin list only
    # covers mutating methods for this path, and the payload carries the alert
    # recipients' email addresses and ``user:<id>`` references, which viewers
    # must not be able to enumerate (same rule as the admin-only /api/users).
    require_admin(request)
    return effective_camera_offline_alert_settings()


@router.put('/api/settings/camera-offline')
def update_camera_offline_alert_settings(request: Request, db=Depends(get_database), payload: dict[str, Any] = Depends(admin_json_object)):
    require_admin(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='Invalid settings payload')
    validated = {'enabled': normalize_bool_setting(payload.get('enabled', False), False)}
    raw_delay = payload.get('offline_delay_minutes', 1)
    try:
        if isinstance(raw_delay, bool) or (isinstance(raw_delay, float) and not raw_delay.is_integer()):
            raise ValueError
        delay = int(raw_delay)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=400, detail='offline_delay_minutes must be an integer between 1 and 60.') from exc
    if not 1 <= delay <= 60:
        raise HTTPException(status_code=400, detail='offline_delay_minutes must be an integer between 1 and 60.')
    validated['offline_delay_minutes'] = delay
    # Email addresses and ``user:<id>`` references (resolved at send time).
    validated['recipients'] = normalize_email_recipients(payload.get('recipients') or [])
    # Users whose own ntfy topic gets the offline/online pushes.
    validated['push_recipients'] = normalize_push_recipients(payload.get('push_recipients') or [])
    result = db.set_setting('camera_offline_alert', validated, utc_now())
    write_audit_log(request, db, 'update', 'settings.camera_offline')
    return result
