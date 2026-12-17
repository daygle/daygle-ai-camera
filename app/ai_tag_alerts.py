"""AI tag alerts: alert when the vision model names something in a zone.

A zone's ``ai_tags`` rule (configured on the Zones page, delivery on the Alerts
page) lists terms such as ``ladder`` or ``parcel``. After the local model has
described an event (app.ai_verification), the rule fires when the event is in
the zone and the model named one of the terms:

* ``tags``        - in its tag list,
* ``description`` - in its sentence (whole words, plural forms included),
* ``both``        - in either.

Before a rule fires, each matched term gets a second, independent check: the
model is asked the same yes/no question alert verification uses ("is a real
cat visible?"), on a close-up when the detector boxed that object. A caption
from a small model can misname a distant blob (a magpie became "a black
cat"); a term it then answers "no" to does not alert. If that check cannot
run, the alert is sent, as with verification.

The alert is attached to the described event (an alert_history row, and the
event is flagged as alerted) and delivered through the normal notification
queue, led by the description. Its line says *AI confirmed* when that second
look agreed for every term, and *unconfirmed* when it could not run: unlike
object detection, nothing but the language model saw the object, so the
label reports the check rather than a detector score.

Cameras with an enabled rule have every event in a rule's zone described,
whatever the global Alert Events / Other Events settings, because a rule can
only see described events, and get at least what their rules match on. An
event in no rule's zone could fire no rule, so it is described only as the
global settings say.
Backfilled (past) events never fire rules.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, UTC
from typing import Any

from app.diagnostics import log_ai_diagnostic
import app.state as _state

logger = logging.getLogger('daygle.ai.alerts')

_cooldowns: dict[str, float] = {}
_cooldown_lock = threading.Lock()


def _camera_settings(camera_id: Any) -> dict[str, Any] | None:
    if not camera_id:
        return None
    try:
        from app.config_facades import effective_cameras_config

        for camera in effective_cameras_config():
            if str(camera.get('id') or '') == str(camera_id):
                return camera
    except Exception:  # noqa: BLE001 - a settings read must not break describing
        return None
    return None


def zone_rules(camera: dict[str, Any] | None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """``(zone, rule)`` for every enabled AI tag rule with terms on a camera."""
    pairs = []
    for zone in ((camera or {}).get('detection') or {}).get('zones') or []:
        rule = zone.get('ai_tags')
        if zone.get('enabled', True) and isinstance(rule, dict) and rule.get('enabled', True) and rule.get('tags'):
            pairs.append((zone, rule))
    return pairs


def camera_has_rules(camera_id: Any) -> bool:
    return bool(zone_rules(_camera_settings(camera_id)))


def camera_rule_match_modes(camera_id: Any, event: dict[str, Any] | None = None) -> set[str]:
    """What the camera's rules match on: 'tags', 'description' and/or 'both'.

    With ``event``, only the rules whose zone the event is in (see
    event_in_zone); empty when it is in none, so no rule could fire on it.
    """
    return {str(rule.get('match') or 'both') for zone, rule in zone_rules(_camera_settings(camera_id))
            if event is None or event_in_zone(event, zone)}


def _singular(word: str) -> str:
    if len(word) > 4 and word.endswith('ies'):
        return word[:-3] + 'y'
    if len(word) > 3 and word.endswith('es') and word[-3] in 'sxz':
        return word[:-2]
    if len(word) > 3 and word.endswith('s') and not word.endswith('ss'):
        return word[:-1]
    return word


def _normalise(term: str) -> str:
    return ' '.join(_singular(word) for word in str(term or '').lower().replace('_', ' ').split())


def _in_text(term: str, text: str) -> bool:
    """Whole-word (or phrase) match, tolerant of plurals: "ladder" ~ "ladders"."""
    # Normalize both sides equally (battery/batteries, box/boxes), rather
    # than appending a generic s suffix that misses -ies plural forms.
    def words(value: str) -> list[str]:
        return [_singular(word) for word in re.findall(r'[a-z0-9]+(?:-[a-z0-9]+)*', value.lower())]

    wanted, available = words(term), words(text)
    return bool(wanted) and any(available[index:index + len(wanted)] == wanted
                               for index in range(len(available) - len(wanted) + 1))


def matched_terms(rule: dict[str, Any], tags: list[str], description: str) -> list[str]:
    """The rule's terms that the model named, in rule order."""
    mode = str(rule.get('match') or 'both')
    tag_set = {_normalise(tag) for tag in tags or []}
    hits = []
    for term in rule.get('tags') or []:
        in_tags = _normalise(term) in tag_set
        in_description = _in_text(term, description or '')
        if (mode == 'tags' and in_tags) or (mode == 'description' and in_description) or (
                mode == 'both' and (in_tags or in_description)):
            hits.append(term)
    return hits


def _full_frame(zone: dict[str, Any]) -> bool:
    points = zone.get('points') or []
    if isinstance(points, list) and len(points) >= 3:
        # A polygon's bounding rectangle is not its coverage: a triangular
        # zone can have full-frame bounds while covering only half the image.
        try:
            # Conservatively recognize only the four-corner frame rectangle.
            # A concave polygon can contain all corners and still exclude an
            # interior strip; it must keep its mask in the confirmation image.
            corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
            return len(points) == 4 and all(
                any(abs(float(p['x']) - x) <= 0.02 and abs(float(p['y']) - y) <= 0.02 for p in points)
                for x, y in corners
            )
        except (TypeError, ValueError, KeyError):
            return False
    try:
        x, y = float(zone.get('x') or 0), float(zone.get('y') or 0)
        width, height = float(zone.get('width') or 0), float(zone.get('height') or 0)
    except (TypeError, ValueError):
        return False
    return x <= 0.02 and y <= 0.02 and x + width >= 0.98 and y + height >= 0.98


def event_in_zone(event: dict[str, Any], zone: dict[str, Any]) -> bool:
    """True when any of the event's detections (objects or motion) was in the
    zone, or the zone covers the whole frame."""
    if _full_frame(zone):
        return True
    names = {str(zone.get('name') or '').strip().lower(), str(zone.get('id') or '').strip().lower()} - {''}
    from app.zone_detection import detection_matches_zone

    for detection in event.get('detections') or []:
        # Persisted events only retain the FIRST matched zone name. Geometry
        # remains authoritative for overlapping zones or a renamed zone.
        box = detection.get('box') or {key: detection.get(key) for key in ('x', 'y', 'width', 'height')}
        try:
            if float(box.get('width') or 0) > 0 and float(box.get('height') or 0) > 0:
                if detection_matches_zone({'box': box}, zone):
                    return True
                continue
        except (TypeError, ValueError):
            continue
        if any(str(detection.get(key) or '').strip().lower() in names for key in ('zone_name', 'zone_id')):
            return True
    return False


def _cooldown_ok(key: str, seconds: int, *, spend: bool = True) -> bool:
    now = time.monotonic()
    with _cooldown_lock:
        last = _cooldowns.get(key)
        if last is not None and now - last < seconds:
            return False
        if spend:
            _cooldowns[key] = now
        return True


def _zone_image(image: bytes, zone: dict[str, Any]) -> bytes:
    """Restrict the independent term check to the configured area, not the scene."""
    if _full_frame(zone):
        return image
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return image
    height, width = frame.shape[:2]
    points = zone.get('points') or []
    mask = np.zeros((height, width), dtype=np.uint8)
    if isinstance(points, list) and len(points) >= 3:
        polygon = np.array([[round(float(p['x']) * (width - 1)), round(float(p['y']) * (height - 1))]
                            for p in points], dtype=np.int32)
        cv2.fillPoly(mask, [polygon], 255)
    else:
        x, y = float(zone.get('x') or 0), float(zone.get('y') or 0)
        w, h = float(zone.get('width') or 0), float(zone.get('height') or 0)
        left, top = max(0, int(x * width)), max(0, int(y * height))
        right, bottom = min(width, int((x + w) * width)), min(height, int((y + h) * height))
        mask[top:bottom, left:right] = 255
    coords = cv2.findNonZero(mask)
    if coords is None:
        raise ValueError('AI tag zone has no visible area')
    left, top, w, h = cv2.boundingRect(coords)
    masked = cv2.bitwise_and(frame, frame, mask=mask)[top:top + h, left:left + w]
    ok, encoded = cv2.imencode('.jpg', masked, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    if not ok:
        raise ValueError('Could not encode AI tag zone image')
    return encoded.tobytes()


def _confirm_terms(event: dict[str, Any], terms: list[str], camera_name: str,
                   cache: dict[Any, tuple[bool, bool]],
                   zone: dict[str, Any] | None = None) -> tuple[list[str], set[str]]:
    """``(terms the model still sees, terms it gave a real verdict on)``.

    Fails open: a term whose check could not run (no snapshot, or a model
    failure) is still returned in the first set, but not in the second, so the
    notification can say it went out unchecked."""
    from app import ai_verification as av

    # Different zones must not share a term verdict: a ladder on the porch
    # is not evidence of a ladder in the driveway. Identical image regions may
    # still reuse the same answer within an event.
    import hashlib

    image = av._read_snapshot(event)
    if image is not None and zone is not None:
        image = _zone_image(image, zone)
    region = hashlib.sha256(image).digest() if image is not None else b''
    keys = {term: (region, term) for term in terms}
    pending = [term for term in terms if keys[term] not in cache]
    if pending:
        settings = av.effective_ai_verification_settings()
        if image is None:
            cache.update(dict.fromkeys((keys[term] for term in pending), (True, False)))
        else:
            verifier = av.VisionVerifier(settings)
            detections = event.get('detections') or []
            for term in pending:
                try:
                    # Detector coordinates refer to the original image, not
                    # the zone crop; apply object focus only to whole frames.
                    focused = av.focus_image(image, detections, term.lower()) if (
                        settings.get('focus_crop', True) and (zone is None or _full_frame(zone))
                    ) else image
                    present, reason = verifier.ask(focused, term, camera_name, source='An automatic caption')
                except Exception as exc:  # noqa: BLE001 - the AI check is optional: alert unchecked rather than drop the alert
                    log_ai_diagnostic(
                        'ai_tag_check_unavailable',
                        f'AI tag check unavailable for event #{event.get("id")} ({term}): {exc}; alerting unchecked.',
                        severity='warning',
                        camera_id=(event.get('metadata') or {}).get('camera_id'),
                        details={'event_id': event.get('id'), 'term': term},
                    )
                    cache[keys[term]] = (True, False)
                    continue
                if present is False:
                    log_ai_diagnostic(
                        'ai_tag_alert_suppressed',
                        f'AI tag alert suppressed for event #{event.get("id")}: {term} not confirmed ({reason or "not present"})',
                        camera_id=(event.get('metadata') or {}).get('camera_id'),
                        details={'event_id': event.get('id'), 'term': term, 'reason': reason},
                    )
                    cache[keys[term]] = (False, True)
                elif present is True:
                    cache[keys[term]] = (True, True)
                else:
                    # UNSURE / unclear: fail open (keep the term) but do not
                    # claim the model confirmed it.
                    cache[keys[term]] = (True, False)
    return ([term for term in terms if cache[keys[term]][0]],
            {term for term in terms if cache[keys[term]][1]})


def _ai_rejections(event_id: int, event: dict[str, Any]) -> list[tuple[str, str]]:
    """``(label asked about, reason)`` for each object the AI already said is
    not there on this event: alert verification's answers, then the
    false-positive check's. Read fresh, because verification stores its
    verdict after the event was loaded for describing."""
    metadata = event.get('metadata') or {}
    try:
        stored = _state.database.get_event(int(event_id)) if callable(
            getattr(_state.database, 'get_event', None)) else None
        if isinstance(stored, dict) and isinstance(stored.get('metadata'), dict):
            metadata = stored['metadata']
    except Exception:  # noqa: BLE001 - fall back to what the caller loaded
        logger.debug('Could not re-read event %s for AI verdicts', event_id, exc_info=True)
    rejections = []
    for key in ('ai_verification', 'ai_false_positive_check'):
        answers = (metadata.get(key) or {}).get('labels') if isinstance(metadata.get(key), dict) else None
        for label, answer in (answers or {}).items():
            if isinstance(answer, dict) and answer.get('present') is False:
                rejections.append((str(label).strip().lower(), str(answer.get('reason') or 'not present')))
    return rejections


def _rejected_term(term: str, rejections: list[tuple[str, str]]) -> tuple[str, str] | None:
    """The AI's earlier "no" that covers ``term``: the same object, or a group
    it belongs to ("pet" not there rules out a cat)."""
    from app.zone_schema import label_matches

    for label, reason in rejections:
        if label_matches(_normalise(term), label):
            return label, reason
    return None


def evaluate_event(event_id: int, event: dict[str, Any], record: dict[str, Any]) -> int:
    """Fire every matching AI tag rule for a freshly described event.

    Returns the number of alerts fired. Never raises.
    """
    try:
        metadata = event.get('metadata') or {}
        camera = _camera_settings(metadata.get('camera_id'))
        fired = 0
        confirmed: dict[Any, tuple[bool, bool]] = {}
        rejections: list[tuple[str, str]] | None = None
        for zone, rule in zone_rules(camera):
            if not event_in_zone(event, zone):
                continue
            hits = matched_terms(rule, record.get('tags') or [], record.get('text') or '')
            if not hits:
                continue
            # An object the AI already said is not there (it filtered the
            # object alert) cannot alert again because the caption named it.
            if rejections is None:
                rejections = _ai_rejections(event_id, event)
            kept = []
            for term in hits:
                rejected = _rejected_term(term, rejections)
                if rejected is None:
                    kept.append(term)
                    continue
                log_ai_diagnostic(
                    'ai_tag_alert_suppressed',
                    f'AI tag alert suppressed for event #{event_id}: {term} was already rejected by the AI '
                    f'({rejected[0]}: {rejected[1]})',
                    camera_id=metadata.get('camera_id'),
                    details={'event_id': event_id, 'term': term, 'rejected_label': rejected[0],
                             'reason': rejected[1]},
                )
            hits = kept
            if not hits:
                continue
            try:
                if _fire(event_id, event, camera, zone, rule, hits, record, confirmed):
                    fired += 1
            except Exception:
                # One broken zone/rule must not suppress independent policies.
                logger.exception('AI tag rule failed for event %s zone %s', event_id, zone.get('id'))
        return fired
    except Exception:  # noqa: BLE001 - alerts must never break the AI pool job
        logger.exception('AI tag alert evaluation failed for event %s', event_id)
        return 0


def _fire(event_id: int, event: dict[str, Any], camera: dict[str, Any], zone: dict[str, Any],
          rule: dict[str, Any], hits: list[str], record: dict[str, Any],
          confirmed: dict[Any, tuple[bool, bool]]) -> bool:
    from app.alert_dispatch import (
        _rule_notify_active_now,
        deliver_alert_notifications,
        submit_alert_notification,
    )
    from app.utils import normalize_bool_setting, normalize_email_recipients, normalize_push_recipients

    zone_name = str(zone.get('name') or zone.get('id') or 'zone')
    camera_name = str(camera.get('name') or camera.get('id') or 'camera')
    rule_name = f"{zone_name} · {rule.get('name') or 'AI tag alert'}"
    notify_rule = {
        'name': rule_name,
        'email_enabled': normalize_bool_setting(rule.get('email_enabled'), False),
        'push_enabled': normalize_bool_setting(rule.get('push_enabled'), False),
        'email_recipients': normalize_email_recipients(rule.get('email_recipients') or []),
        'push_recipients': normalize_push_recipients(rule.get('push_recipients') or []),
        'notify_start': str(rule.get('notify_start') or '').strip() or None,
        'notify_end': str(rule.get('notify_end') or '').strip() or None,
    }
    if not (notify_rule['email_enabled'] or notify_rule['push_enabled']):
        return False
    if not _rule_notify_active_now(notify_rule):
        return False
    # Cooldown is spent only by an alert that is actually sent, and checked
    # before the confirming model call so a cooling-down rule costs nothing.
    key = f"{camera.get('id')}::{zone.get('id') or zone.get('name')}::ai_tags"
    cooldown = int(rule.get('cooldown_seconds') or 0)
    if not _cooldown_ok(key, cooldown, spend=False):
        return False
    hits, checked = _confirm_terms({**event, 'id': event_id}, hits, camera_name, confirmed, zone)
    if not hits or not _cooldown_ok(key, cooldown):
        return False
    label = hits[0]
    terms = ', '.join(term.title() for term in hits)
    # The model was asked directly about every term here and agreed, so the
    # notification says so. Only a term whose check could not run falls back
    # to "unconfirmed" (the alert is still sent, as with verification).
    status = 'AI confirmed' if all(term in checked for term in hits) else 'unconfirmed'
    message = f'AI tag alert ({status}): {terms} on {camera_name} ({zone_name})'
    database = _state.database
    database.add_alert(
        created_at=datetime.now(UTC).isoformat(), rule_name=rule_name, event_id=int(event_id),
        label=label, confidence=0.0, message=message,
    )
    database.mark_event_alert_triggered(int(event_id))
    payload = {
        'rule_name': rule_name, 'label': label, 'confidence': 0.0, 'message': message,
        'ai_description': f"{message}. {record.get('text') or ''}".strip(),
        'ai_tag_alert': True,
    }
    accepted = submit_alert_notification(deliver_alert_notifications, [payload], int(event_id), [notify_rule])
    if not accepted:
        with _cooldown_lock:
            _cooldowns.pop(key, None)
        return False
    log_ai_diagnostic(
        'ai_tag_alert_fired',
        f'AI tag alert on {camera_name}/{zone_name} for event #{event_id}: {terms}',
        camera_id=camera.get('id'), camera_name=camera_name,
        details={'event_id': int(event_id), 'zone': zone_name, 'terms': hits, 'status': status},
    )
    return True
