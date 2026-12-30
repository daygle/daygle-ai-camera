"""Camera offline/online health tracking and its notifications.

``_check_cameras_health`` runs every cycle of the live-alert monitor thread.
For each configured camera it records whether detection is available
(``_update_camera_health``), then queues an offline notification once the
camera has been down for ``offline_delay_minutes``, or a recovery notification
once a camera that was reported offline is back.

State lives in ``app.state``: ``_camera_health_state`` maps a camera id to
``{'online', 'offline_since', 'offline_notified', 'recovery_notified',
'recovery_pending'}`` and every read or write holds ``_camera_health_lock``.
The lock is released before any side effect (a diagnostic row, a settings
read), so a slow SQLite write never happens under it.

Delivery (``_deliver_camera_offline_notification``) runs on the notification
pool, not the monitor thread, and sends through the same email and push
services as rule alerts.
"""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from email.mime.text import MIMEText
from typing import Any

import app.state as _state
from app import alert_outbox
from app.alert_dispatch import _format_alert_datetime
from app.alert_recipients import resolve_email_recipients, resolve_push_topics
from app.config_facades import effective_email_alert_settings, effective_push_notification_settings
from app.diagnostics import log_camera_diagnostic
from app.email_alerts import EmailAlertService
from app.push_notifications import PushNotificationService
from app.utils import normalize_email_recipients, normalize_push_recipients

logger = logging.getLogger('daygle.ai.cameras')


def effective_camera_offline_alert_settings() -> dict[str, Any]:
    settings = {'enabled': False, 'offline_delay_minutes': 1, 'recipients': [], 'push_recipients': []}
    db = _state.database
    override = db.get_setting('camera_offline_alert') if db is not None else None
    if isinstance(override, dict):
        settings.update(override)

    raw_enabled = settings.get('enabled', False)
    if isinstance(raw_enabled, str):
        settings['enabled'] = raw_enabled.strip().lower() in {'1', 'true', 'yes', 'on'}
    else:
        settings['enabled'] = bool(raw_enabled)
    try:
        settings['offline_delay_minutes'] = max(1, int(settings.get('offline_delay_minutes', 1)))
    except (TypeError, ValueError):
        settings['offline_delay_minutes'] = 1
    settings['recipients'] = normalize_email_recipients(settings.get('recipients'))
    settings['push_recipients'] = normalize_push_recipients(settings.get('push_recipients'))
    return settings


# How long a due retry may take to report a picture (it queues behind the other
# cameras) before the camera stops counting as offline.
RETRY_RESULT_GRACE_SECONDS = 60.0


def _update_camera_health(camera_id: str, online: bool) -> None:
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id, {'online': True, 'offline_since': None, 'offline_notified': False, 'recovery_notified': False, 'recovery_pending': False})
        was_online = state.get('online', True)
        state['online'] = online
        transition: str | None = None
        if not online and was_online:
            state['offline_since'] = state.get('offline_since') or time.time()
            state['recovery_notified'] = False
            state['recovery_pending'] = False
            transition = 'offline'
        elif online and (not was_online):
            state['offline_since'] = None
            # Snapshot the offline-notified flag BEFORE resetting it so the
            # next eligibility check can fire the recovery notification.
            # Without this, recovery notifications were never delivered:
            # `_camera_recovery_notification_eligible` would observe
            # `offline_notified=False` immediately after the reset.
            if state.get('offline_notified', False):
                state['recovery_pending'] = True
            state['offline_notified'] = False
            transition = 'online'
        _state._camera_health_state[camera_id] = state
    if transition == 'offline':
        log_camera_diagnostic(camera_id, 'camera_offline', 'Camera went offline (detection unavailable).', severity='warning')
    elif transition == 'online':
        log_camera_diagnostic(camera_id, 'camera_online', 'Camera recovered and is back online.', severity='info')


def _camera_offline_notification_eligible(camera_id: str) -> bool:
    # Most health checks are online. Reject those without hitting the settings
    # store; recheck under lock after the settings read for state transitions.
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id)
        if not state or state.get('online', True) or state.get('offline_notified'):
            return False
        if state.get('offline_since') is None:
            return False
    delay_minutes = int(effective_camera_offline_alert_settings().get('offline_delay_minutes', 1))
    delay_seconds = max(0, delay_minutes * 60)
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id)
        if not state or state.get('online', True):
            return False
        if state.get('offline_notified'):
            return False
        offline_since = state.get('offline_since')
        if offline_since is None:
            return False
        return time.time() - offline_since >= delay_seconds


def _camera_recovery_notification_eligible(camera_id: str) -> bool:
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id)
        if not state or not state.get('online', True):
            return False
        if state.get('recovery_notified'):
            return False
        # Eligible iff the prior offline streak had a notification OR
        # `_update_camera_health` snapshotted `recovery_pending=True` on
        # the online edge. Both are accepted so already-seeded callers
        # (tests, migrations) still trigger the recovery path.
        return bool(state.get('recovery_pending', False)) or bool(state.get('offline_notified', False))


def _mark_camera_offline_notified(camera_id: str) -> None:
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id)
        if state:
            state['offline_notified'] = True


def _mark_camera_recovery_notified(camera_id: str) -> None:
    with _state._camera_health_lock:
        state = _state._camera_health_state.get(camera_id)
        if state:
            state['recovery_notified'] = True
            state['recovery_pending'] = False


def send_camera_notice(channel: str, service: Any, title: str, body: str, targets: list[str]) -> None:
    """Send one offline/online notice to email addresses or ntfy topics."""
    if channel == 'email':
        service.send_to_each(targets, title, lambda: MIMEText(body, 'plain', 'utf-8'))
    else:
        service._deliver_to_topics(title, body, topics=targets)


def _deliver_camera_offline_notification(camera_id: str, camera_name: str, event_type: str) -> None:
    settings = effective_camera_offline_alert_settings()
    if not settings.get('enabled'):
        return
    if event_type == 'offline':
        title = f'Camera Offline: {camera_name}'
        body = f'Camera {camera_name} ({camera_id}) has gone offline.'
    else:
        title = f'Camera Online: {camera_name}'
        body = f'Camera {camera_name} ({camera_id}) is back online.'
    send_admin_notice(settings, title, body, key=camera_id, name=camera_name, camera_id=camera_id)


def send_admin_notice(
    settings: dict[str, Any], title: str, body: str, *, key: str, name: str, camera_id: str = '',
) -> None:
    """Send a notice to the recipients in ``settings`` (the camera offline ones), by push and email."""
    now = datetime.now(UTC).isoformat()

    def send(channel: str, service: Any, targets: list[str], entries: list[str]) -> None:
        # The internet connection is often what took the camera down, so a
        # notice that cannot be sent now is queued like any other alert. The
        # label keeps one outage's notices apart from the next one's.
        alert = {
            'rule_name': title, 'label': f'{key}:{now}', 'notice': {'title': title, 'body': body},
        }
        try:
            alert_outbox.send_or_queue(
                channel, 0, alert, lambda: send_camera_notice(channel, service, title, body, targets),
                targets=targets, entries=entries, camera_name=name, camera_id=camera_id,
                detected_at=_format_alert_datetime(now),
            )
        except Exception as exc:  # noqa: BLE001 - one channel's failure must not stop the other
            logger.warning('Could not send the notice "%s" by %s: %s', title, channel, exc)

    push_settings_obj = effective_push_notification_settings()
    if push_settings_obj.get('enabled'):
        # Chosen users' own ntfy topics; the shared Settings topic only
        # when nobody is chosen (as for the email From-address fallback).
        push_recipients = settings.get('push_recipients') or []
        topics = resolve_push_topics(push_recipients)
        if topics or not push_recipients:
            send('push', PushNotificationService(push_settings_obj), topics, push_recipients)
    email_settings_obj = effective_email_alert_settings()
    if email_settings_obj.get('enabled'):
        # Entries are addresses or ``user:<id>`` references, resolved to
        # each user's current address. The From address is the fallback
        # only when no recipients are configured at all: if every chosen
        # user is deactivated or has no address, nobody is emailed, the
        # same as rule alerts.
        configured = [r for r in settings.get('recipients') or [] if isinstance(r, str) and r.strip()]
        if not configured:
            configured = [str(email_settings_obj.get('from_address') or '').strip()]
        recipients = resolve_email_recipients(configured)
        if recipients:
            send('email', EmailAlertService(email_settings_obj), recipients, configured)


def _check_cameras_health() -> None:
    for cfg in list(_state.cameras_config):
        cam_id = str(cfg.get('id') or '')
        cam_name = str(cfg.get('name') or cam_id or 'Unknown')
        if not cam_id:
            continue
        if cfg.get('enabled') is False:
            # Switched off on purpose: neither online nor offline, no alerts.
            with _state._camera_health_lock:
                _state._camera_health_state.pop(cam_id, None)
            continue
        retry_after = _state.live_detection_retry_after.get(cam_id, 0)
        now = time.time()
        # A due retry has not succeeded yet: a picture clears ``retry_after``.
        # Calling the camera online as soon as the timer ran out reported a dead
        # one as recovered, then as offline again, on every retry.
        camera_online = not (retry_after and now < retry_after + RETRY_RESULT_GRACE_SECONDS)
        _update_camera_health(cam_id, camera_online)
        if _camera_offline_notification_eligible(cam_id):
            _submit_camera_notification(cam_id, cam_name, 'offline')
        elif _camera_recovery_notification_eligible(cam_id):
            _submit_camera_notification(cam_id, cam_name, 'recovery')


def _submit_camera_notification(camera_id: str, camera_name: str, event_type: str) -> None:
    """Queue an offline/recovery notification without blocking the caller.

    ``_check_cameras_health`` runs on the live-alert monitor thread, which
    schedules detection for every camera. Delivering inline meant an SMTP
    connect/login/send plus an ntfy POST (10s timeouts each) stalled detection
    on all cameras -- typically during a network problem, which is exactly
    when a camera goes offline and the mail server is slow to answer.

    The notified flag is claimed once the job is queued so the next monitor
    cycle (every ~0.5s) does not queue the same notification again. A rejected
    submit leaves it unclaimed: the queue was full or shutting down, nothing
    will be delivered, and the next cycle has to be able to retry instead of
    the notification being lost for the whole outage. While alerts are
    disabled nothing is claimed, so enabling them during an outage still
    notifies, exactly as before.

    This is the ONLY place the flags are claimed. Delivery must not stamp them
    again when it finishes: it can take tens of seconds, and by then the camera
    may have recovered. A late stamp then marked the NEXT outage as already
    notified, so its alert was never sent.
    """
    if not effective_camera_offline_alert_settings().get('enabled'):
        return
    from app.postprocess_pool import notification_pool

    # A camera still offline after a restart is noticed again, but nothing would
    # repeat a lost recovery notice: record that one until it has been sent.
    held = alert_outbox.hold(
        'camera', 0, [], camera_id=camera_id, camera_name=camera_name, event_type=event_type,
    ) if event_type == 'recovery' else None
    job = _deliver_camera_offline_notification, camera_id, camera_name, event_type
    accepted = notification_pool().submit(
        *(job if held is None else (alert_outbox.run_held, held, *job)),
        block=False, label=f'camera-{event_type}-{camera_id}',
    ) or alert_outbox.hand_over(held)
    if not accepted:
        # Claim the flag only after the job is queued. Claiming it first lost
        # the notification for the whole outage when the queue was full or
        # shutting down: nothing was delivered, and the flag stopped every
        # later health check from retrying.
        logger.warning(
            'Notification queue full or shutting down; the %s notification for camera %s '
            'stays unclaimed and will be retried on the next health check.',
            event_type, camera_id,
        )
        return
    if event_type == 'offline':
        _mark_camera_offline_notified(camera_id)
    else:
        _mark_camera_recovery_notified(camera_id)
