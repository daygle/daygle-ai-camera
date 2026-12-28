"""Durable retry queue for alert deliveries the transports could not hand over.

``app.alert_retry`` retries a transient failure for a second or two. When a mail
relay or ntfy server stays unreachable longer than that, the delivery is written
to ``alert_delivery_outbox`` instead of being only logged, and a background
worker re-sends it with a minutes-scale backoff until it succeeds or a day has
passed.

One row is one delivery (all the recipients of one rule's email, or all the
topics of one rule's push), narrowed to the recipients the server has not taken
it for: someone who already got the alert is not sent it again. A retried
email carries the annotated snapshot while the event's image is still on disk;
once it has been purged the alert goes as text.

``hold`` covers the time before that. A notification waiting in memory for the
AI check or for a free sender would be lost by a restart, so it is written here
too, and the row is deleted once the notification has been dealt with. Rows
still there at the next start are finished then. (A restart in the middle of
sending can therefore repeat an alert; it cannot lose one.)
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

import app.state as _state

logger = logging.getLogger('daygle.ai.alerts')

# An outage is ridden out for a day (an alert older than that is history, not
# news). A failure that waiting does not fix, such as a rejected password, gets
# five tries, so a mail account is not locked by a day of failed logins.
OUTBOX_RETENTION_SECONDS = 24 * 3600
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_RETRY_BASE_SECONDS = 60.0
OUTBOX_RETRY_MAX_SECONDS = 300.0
OUTBOX_POLL_SECONDS = 30.0
OUTBOX_BATCH_SIZE = 20

# After a server did not answer, new alerts for it go straight to the queue for
# this long. Each would otherwise hold a sender for half a minute of timeouts,
# and a dead mail server would delay every push notification behind it.
CHANNEL_DOWN_SECONDS = 60.0
_channel_down_until: dict[str, float] = {}

# The channel of a held notification (see ``hold``), and how far ahead its row
# is dated so the retry worker leaves it alone while this process has it.
PENDING = 'pending'
_HOLD_SECONDS = 24 * 3600.0

# Row ids a drainer in this process is delivering right now. The database
# lease in ``claim_due_alert_deliveries`` keeps two workers apart, but the
# admin "retry now" action reads a row by id without claiming it, so without
# this it could send a row the worker has claimed and is still sending.
_in_flight: set[int] = set()
_in_flight_lock = threading.Lock()

_worker: threading.Thread | None = None
_worker_stop = threading.Event()


class _ChannelDisabled(Exception):
    """The channel was switched off or unconfigured while the row waited."""


class _RecipientsGone(Exception):
    """Every chosen recipient is now deactivated or has no address / topic."""


def _begin_delivery(row_ids: list[int]) -> set[int]:
    """Mark rows as being delivered; returns the ids this caller now owns."""
    with _in_flight_lock:
        owned = {row_id for row_id in row_ids if row_id not in _in_flight}
        _in_flight.update(owned)
        return owned


def _end_delivery(row_id: int) -> None:
    with _in_flight_lock:
        _in_flight.discard(row_id)


def channel_is_down(channel: str) -> bool:
    return time.monotonic() < _channel_down_until.get(channel, 0.0)


def _note_result(channel: str, error: Exception | None) -> None:
    """Remember whether the channel's server answered."""
    if error is None:
        _channel_down_until.pop(channel, None)
    elif getattr(error, 'server_down', False):
        _channel_down_until[channel] = time.monotonic() + CHANNEL_DOWN_SECONDS


def _resolver(channel: str) -> Callable[[list[str]], list[str]]:
    from app.alert_recipients import resolve_email_recipients, resolve_push_topics

    return resolve_email_recipients if channel == 'email' else resolve_push_topics


def _entries_for(channel: str, entries: list[str], targets: list[str]) -> list[str]:
    """The recipient entries that resolve to one of ``targets``."""
    resolve = _resolver(channel)
    return [entry for entry in entries if set(resolve([entry])) & set(targets)]


def send_or_queue(
    channel: str, event_id: int, alert: dict[str, Any], send: Callable[[], None],
    *, targets: list[str], entries: list[str], **context: Any,
) -> bool:
    """Send one delivery, queueing whatever only a temporary failure stopped.

    ``targets`` are the addresses or topics it goes to and ``entries`` the
    rule's recipients they came from. Returns False when it was queued without
    trying, because the server is down. A failure is raised after queueing, for
    the caller to log.
    """
    def queue(targets: list[str], entries: list[str], error: str) -> bool:
        recipients = (
            {'recipients': targets, 'recipient_entries': entries} if channel == 'email'
            else {'topics': targets, 'push_entries': entries}
        )
        return enqueue(channel, event_id, alert, **recipients, **context, error=error)

    if channel_is_down(channel) and queue(targets, entries, 'The server did not answer a moment ago.'):
        return False
    try:
        send()
    except Exception as exc:
        _note_result(channel, exc)
        if getattr(exc, 'temporary', False):
            unsent = getattr(exc, 'unsent', None)
            if unsent is None:
                queue(targets, entries, str(exc))
            else:
                queue(unsent, _entries_for(channel, entries, unsent), str(exc))
        raise
    _note_result(channel, None)
    return True


def hold(kind: str, event_id: int, triggered: list[dict[str, Any]], **context: Any) -> int | None:
    """Record a notification that is about to wait in memory.

    ``kind`` names what ``_resume`` runs if this process stops first. Returns
    the row id for ``run_held`` or ``hand_over``, or None when it could not be
    recorded; the notification then goes ahead without the safety net.
    """
    db = getattr(_state, 'database', None)
    if db is None:
        return None
    try:
        row_id = db.enqueue_alert_delivery(
            created_at=datetime.now(UTC).isoformat(), event_id=int(event_id), channel=PENDING,
            dedupe_key=f'{PENDING}:{uuid4().hex}',
            payload=json.dumps({'kind': kind, 'triggered': triggered, **context}),
            next_attempt_at=time.time() + _HOLD_SECONDS,
        )
    except Exception:
        logger.warning('Could not record the notification for event %s before sending it', event_id, exc_info=True)
        return None
    if row_id is not None:
        _begin_delivery([row_id])
    return row_id


def run_held(row_id: int | None, job: Callable[..., None], *args: Any) -> None:
    """Run a held notification's job, then forget the row."""
    try:
        job(*args)
    finally:
        release(row_id)


def release(row_id: int | None) -> None:
    if row_id is None:
        return
    try:
        _state.database.delete_alert_delivery(row_id)
    except Exception:
        logger.warning('Could not clear the finished notification %s', row_id, exc_info=True)
    finally:
        _end_delivery(row_id)


def hand_over(row_id: int | None) -> bool:
    """Leave a held notification to the retry worker: no sender had room."""
    if row_id is None:
        return False
    try:
        _state.database.reschedule_alert_delivery(row_id, 0, time.time(), 'The notification queue was full.')
    except Exception:
        logger.warning('Could not hand notification %s to the retry worker', row_id, exc_info=True)
        return False
    finally:
        _end_delivery(row_id)
    return True


def recover_held() -> int:
    """Make the notifications an earlier run did not finish due now."""
    db = getattr(_state, 'database', None)
    if db is None:
        return 0
    with _in_flight_lock:
        left = [row_id for row_id in db.pending_alert_delivery_ids() if row_id not in _in_flight]
    for row_id in left:
        db.reschedule_alert_delivery(row_id, 0, time.time(), 'Daygle stopped before this was sent.')
    if left:
        logger.info('Finishing %d notification(s) the last run did not get to', len(left))
    return len(left)


def _resume(event_id: int, payload: dict[str, Any]) -> None:
    """Carry on with a held notification from where it was waiting."""
    from app import alert_dispatch

    triggered, rules = payload.get('triggered') or [], payload.get('rules') or []
    if payload.get('kind') == 'verify':
        from app.ai_verification import submit_alert_notification_with_verification

        submit_alert_notification_with_verification(
            triggered, event_id, rules,
            camera_id=payload.get('camera_id'), camera_name=str(payload.get('camera_name') or ''),
        )
    elif payload.get('kind') == 'sound':
        alert_dispatch.deliver_sound_alert_notifications(triggered, event_id, rules[0] if rules else {})
    elif payload.get('kind') == 'camera':
        from app.camera_health import _deliver_camera_offline_notification

        _deliver_camera_offline_notification(
            str(payload.get('camera_id')), str(payload.get('camera_name')), str(payload.get('event_type')),
        )
    else:
        alert_dispatch.deliver_alert_notifications(triggered, event_id, rules)


def enqueue(
    channel: str,
    event_id: int,
    alert: dict[str, Any],
    *,
    recipients: list[str] | None = None,
    recipient_entries: list[str] | None = None,
    topics: list[str] | None = None,
    push_entries: list[str] | None = None,
    camera_name: str | None = None,
    camera_id: str | None = None,
    triggered_labels: list[str] | None = None,
    detected_at: str | None = None,
    error: str = '',
) -> bool:
    """Persist one delivery the transport could not make.

    Returns False when there is no database yet, an email has no recipient,
    or the same event/rule/label is already queued for this channel (a
    re-dispatch then adds nothing). A push with no ``topics`` is queued: that
    is the shared Settings topic, which the retry resolves when it runs.

    ``recipients`` are the addresses resolved now (shown in the queue);
    ``recipient_entries`` are the rule's own entries, kept so the retry can
    resolve them again and skip a user disabled while the row waited. The same
    pair applies to push: ``topics`` are the topics resolved now,
    ``push_entries`` the rule's ``user:<id>`` recipients.
    """
    db = getattr(_state, 'database', None)
    if db is None:
        return False
    if channel == 'email' and not recipients:
        return False
    rule_name = str(alert.get('rule_name') or '')
    label = str(alert.get('label') or '')
    payload = {
        'alert': alert,
        'recipients': list(recipients or []),
        'recipient_entries': list(recipient_entries or []),
        'topics': list(topics or []),
        'push_entries': list(push_entries or []),
        'camera_name': camera_name,
        'camera_id': camera_id,
        'triggered_labels': list(triggered_labels or []),
        'detected_at': detected_at,
    }
    try:
        queued = bool(db.enqueue_alert_delivery(
            created_at=datetime.now(UTC).isoformat(),
            event_id=int(event_id),
            channel=channel,
            dedupe_key=f'{channel}:{int(event_id)}:{rule_name}:{label}',
            payload=json.dumps(payload),
            next_attempt_at=time.time(),
        ))
    except Exception:
        logger.exception('Could not queue the %s alert for event %s', channel, event_id)
        return False
    if queued:
        logger.info(
            'Queued the %s alert for event %s rule %r for a later retry: %s',
            channel, event_id, rule_name, error,
        )
    return queued


def _deliver_row(row: dict[str, Any]) -> None:
    """Re-send one queued delivery, raising whatever the transport raises."""
    payload = json.loads(row.get('payload') or '{}')
    alert = payload.get('alert') if isinstance(payload.get('alert'), dict) else {}
    event_id = int(row.get('event_id') or 0)
    channel = str(row.get('channel') or '')
    if channel == PENDING:
        _resume(event_id, payload)
        return
    if channel == 'email':
        from app.config_facades import effective_email_alert_settings
        from app.email_alerts import EmailAlertService
        settings = effective_email_alert_settings()
        service = EmailAlertService(settings)
        if not settings.get('enabled') or not service.configured():
            raise _ChannelDisabled('email alerts are disabled or not configured')
        # Imported lazily: app.alert_dispatch imports this module.
        from app.alert_dispatch import _email_snapshot_bytes
        from app.alert_recipients import resolve_email_recipients
        database = getattr(_state, 'database', None)
        event = (database.get_event(event_id) or {}) if database is not None else {}
        # Resolve again instead of reusing the addresses frozen at enqueue
        # time: a user disabled (or deleted, or whose address changed) while
        # the row waited must not get the email. Rows queued before
        # ``recipient_entries`` existed fall back to their resolved addresses,
        # which is still filtered against deactivated accounts.
        recipients = resolve_email_recipients(
            payload.get('recipient_entries') or payload.get('recipients') or [],
        )
        if not recipients:
            raise _RecipientsGone('every chosen recipient is deactivated or has no address')
        if alert.get('notice'):
            _resend_notice(channel, service, alert['notice'], recipients, payload)
            return
        service.send_alert(
            alert,
            event_id=event_id,
            recipients=recipients,
            camera_name=payload.get('camera_name'),
            snapshot_bytes=_email_snapshot_bytes(event, event_id),
            triggered_labels=payload.get('triggered_labels'),
            detected_at=payload.get('detected_at'),
        )
        return
    from app.config_facades import effective_push_notification_settings
    from app.push_notifications import PushNotificationService
    from app.alert_recipients import filter_inactive_push_topics, resolve_push_topics
    settings = effective_push_notification_settings()
    service = PushNotificationService(settings)
    if not settings.get('enabled') or not service.configured():
        raise _ChannelDisabled('push notifications are disabled or not configured')
    # Resolve again, as for email: a user disabled (or whose topic changed, or
    # who was deleted) while the row waited must not be pushed to.
    push_entries = list(payload.get('push_entries') or [])
    if push_entries:
        topics = resolve_push_topics(push_entries)
        if not topics:
            raise _RecipientsGone('every chosen user is deactivated or has no push topic')
    elif payload.get('topics'):
        # Rows queued before the rule's entries were kept carry only the topics
        # resolved then; a deactivated user's topic still identifies them. An
        # empty topic list means the shared Settings topic and is left alone.
        topics = filter_inactive_push_topics(payload.get('topics'))
        if not topics:
            raise _RecipientsGone('every chosen user is deactivated or has no push topic')
    else:
        topics = []
    if alert.get('notice'):
        _resend_notice(channel, service, alert['notice'], topics, payload)
        return
    service.send_alert(
        alert,
        event_id=event_id,
        camera_name=payload.get('camera_name'),
        camera_id=payload.get('camera_id'),
        triggered_labels=payload.get('triggered_labels'),
        detected_at=payload.get('detected_at'),
        topics=topics,
    )


def _resend_notice(
    channel: str, service: Any, notice: dict[str, Any], targets: list[str], payload: dict[str, Any],
) -> None:
    """Send a queued camera offline/online notice, saying when it happened."""
    from app.camera_health import send_camera_notice

    body = f"{notice.get('body')}\nThis happened at {payload.get('detected_at')}. The notification was delayed."
    send_camera_notice(channel, service, str(notice.get('title') or ''), body, targets)


def _is_expired(row: dict[str, Any], now: float) -> bool:
    try:
        created = datetime.fromisoformat(str(row.get('created_at'))).timestamp()
    except ValueError:
        return False
    return now - created >= OUTBOX_RETENTION_SECONDS


def _narrowed_payload(row: dict[str, Any], unsent: list[str]) -> str:
    """The row's payload with only the recipients a retry should still try."""
    payload = json.loads(row.get('payload') or '{}')
    channel = str(row.get('channel') or '')
    targets, entries = ('recipients', 'recipient_entries') if channel == 'email' else ('topics', 'push_entries')
    payload[targets] = unsent
    if payload.get(entries):
        payload[entries] = _entries_for(channel, payload[entries], unsent)
    return json.dumps(payload)


def _retry_delay(attempts: int) -> float:
    return min(OUTBOX_RETRY_BASE_SECONDS * (2 ** min(attempts - 1, 10)), OUTBOX_RETRY_MAX_SECONDS)


def _retry_row(row: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Attempt one queued delivery; returns its new status for the UI."""
    db = _state.database
    row_id = int(row.get('id') or 0)
    channel = str(row.get('channel') or '')
    event_id = row.get('event_id')
    attempts = int(row.get('attempts') or 0) + 1
    try:
        _deliver_row(row)
    except (_ChannelDisabled, _RecipientsGone) as exc:
        # The operator turned the channel off (or left it unconfigured) or
        # disabled every chosen recipient while the row waited: dropping is the
        # honest outcome, not a week of rows.
        db.delete_alert_delivery(row_id)
        logger.info(
            'Dropping the queued %s alert for event %s: %s', channel, event_id, exc,
        )
        return {'status': 'dropped', 'error': str(exc)}
    except Exception as exc:  # noqa: BLE001 - any transport failure reschedules the row
        _note_result(channel, exc)
        unsent = getattr(exc, 'unsent', None)
        temporary = getattr(exc, 'temporary', False)
        # An empty ``unsent``: each recipient has it now, or never will.
        out_of_tries = (
            unsent == [] or _is_expired(row, time.time() if now is None else now)
            or (not temporary and attempts >= OUTBOX_MAX_ATTEMPTS)
        )
        if out_of_tries:
            db.delete_alert_delivery(row_id)
            logger.warning(
                'Giving up on the queued %s alert for event %s after %d attempt(s): %s',
                channel, event_id, attempts, exc,
            )
            return {'status': 'gave_up', 'error': str(exc)}
        delay = _retry_delay(attempts)
        next_at = (time.time() if now is None else now) + delay
        db.reschedule_alert_delivery(
            row_id, attempts, next_at, str(exc)[:500],
            payload=_narrowed_payload(row, unsent) if unsent else None,
        )
        logger.warning(
            'Queued %s alert for event %s still failing (attempt %d): %s; next try in %.0f min',
            channel, event_id, attempts, exc, delay / 60,
        )
        return {'status': 'rescheduled', 'error': str(exc)}
    _note_result(channel, None)
    db.delete_alert_delivery(row_id)
    logger.info(
        'Queued %s alert for event %s delivered on retry %d',
        channel, event_id, attempts,
    )
    return {'status': 'delivered'}


def retry_due(now: float | None = None, limit: int = OUTBOX_BATCH_SIZE) -> int:
    """Re-attempt up to ``limit`` due rows; returns how many were attempted."""
    db = getattr(_state, 'database', None)
    if db is None:
        return 0
    # Claim (not just list) the rows: the admin retry endpoint and the
    # background worker can run concurrently, and a second drainer must not
    # re-deliver a batch this one is already sending.
    rows = db.claim_due_alert_deliveries(time.time() if now is None else now, limit)
    # Own the whole batch up front, so a manual retry of a row further down
    # the list cannot deliver it before this loop gets there. A row already
    # being retried manually is left to that attempt.
    owned = _begin_delivery([int(row.get('id') or 0) for row in rows])
    # Channels whose server did not answer in this pass, with the reason. Their
    # other rows are put off untried rather than each waiting out the timeouts.
    down: dict[str, str] = {}
    for row in rows:
        row_id = int(row.get('id') or 0)
        if row_id not in owned:
            continue
        channel = str(row.get('channel') or '')
        try:
            if channel in down:
                db.reschedule_alert_delivery(
                    row_id, int(row.get('attempts') or 0),
                    (time.time() if now is None else now) + OUTBOX_RETRY_BASE_SECONDS, down[channel],
                )
                continue
            result = _retry_row(row, now)
            if result['status'] == 'rescheduled' and channel_is_down(channel):
                down[channel] = result['error'][:500]
        except Exception:
            # A failed bookkeeping write must not abort the rest of the batch.
            logger.exception('Alert outbox retry failed for row %s', row.get('id'))
        finally:
            _end_delivery(row_id)
    return len(rows)


def public_entries(limit: int = 100) -> list[dict[str, Any]]:
    """Queued deliveries shaped for the admin settings view.

    Deliberately excludes the raw payload (the alert dict and any snapshot
    reference): the UI needs the rule, channel and reason, not the internals.
    """
    db = getattr(_state, 'database', None)
    if db is None:
        return []
    entries: list[dict[str, Any]] = []
    for row in db.alert_deliveries(limit):
        try:
            payload = json.loads(row.get('payload') or '{}')
        except ValueError:
            payload = {}
        alert = payload.get('alert') if isinstance(payload.get('alert'), dict) else {}
        entries.append({
            'id': int(row.get('id') or 0),
            'created_at': row.get('created_at'),
            'event_id': row.get('event_id'),
            'channel': row.get('channel'),
            'rule_name': str(alert.get('rule_name') or ''),
            'label': str(alert.get('label') or ''),
            'recipients': list(payload.get('recipients') or []),
            'topics': list(payload.get('topics') or []),
            'attempts': int(row.get('attempts') or 0),
            'last_error': row.get('last_error'),
            'next_attempt_at': float(row.get('next_attempt_at') or 0),
        })
    return entries


def pending_count() -> int:
    db = getattr(_state, 'database', None)
    return db.count_alert_deliveries() if db is not None else 0


def retry_now(row_id: int) -> dict[str, Any] | None:
    """Retry one queued delivery immediately; None when the row is gone."""
    db = getattr(_state, 'database', None)
    if db is None:
        return None
    row_id = int(row_id)
    if not _begin_delivery([row_id]):
        return {'status': 'in_progress', 'error': 'This delivery is already being retried.'}
    try:
        # Read after taking ownership: a worker pass that just finished this
        # row has deleted it, and it must not be sent again from a stale copy.
        row = db.alert_delivery(row_id)
        if row is None:
            return None
        return _retry_row(row)
    except Exception as exc:
        # A failed bookkeeping write must not surface as a 500 to the UI.
        logger.exception('Manual alert outbox retry failed for row %s', row_id)
        return {'status': 'error', 'error': str(exc)}
    finally:
        _end_delivery(row_id)


def retry_all_now(now: float | None = None) -> int:
    """Make every queued delivery due so the worker drains them.

    Deliberately not attempted inline: while the server is still down each row
    costs its transports' retry budget, which would hang the request.
    """
    db = getattr(_state, 'database', None)
    if db is None:
        return 0
    return db.request_all_alert_delivery_retries(time.time() if now is None else now)


def prune(now: float | None = None) -> int:
    """Drop rows older than the retention window; returns how many went."""
    db = getattr(_state, 'database', None)
    if db is None:
        return 0
    current = time.time() if now is None else now
    cutoff = datetime.fromtimestamp(current - OUTBOX_RETENTION_SECONDS, UTC)
    removed = db.prune_alert_deliveries(cutoff.isoformat())
    if removed:
        logger.info('Pruned %d expired queued alert delivery row(s)', removed)
    return removed


def _worker_loop() -> None:
    try:
        prune()
        recover_held()
    except Exception:
        logger.warning('Alert outbox start-up pass failed', exc_info=True)
    while not _worker_stop.wait(OUTBOX_POLL_SECONDS):
        try:
            retry_due()
        except Exception:
            logger.warning('Alert outbox retry pass failed', exc_info=True)


def start_worker() -> None:
    """Start the background retry thread (idempotent)."""
    global _worker
    if _worker is not None and _worker.is_alive():
        return
    _worker_stop.clear()
    _worker = threading.Thread(target=_worker_loop, name='alert-outbox', daemon=True)
    _worker.start()


def stop_worker() -> None:
    """Stop the retry thread, letting an in-flight pass finish briefly."""
    _worker_stop.set()
    worker = _worker
    if worker is not None:
        worker.join(timeout=2.0)
