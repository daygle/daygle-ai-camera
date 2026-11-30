"""AI alert verification: a local vision model double-checks object alerts.

Before an object alert's email/push notification goes out, the event snapshot
is sent to a vision-language model with one question per alerted label: "is
there really a <label> here?" A "no" suppresses that alert's notification; the
event, its recording and its alert rows are kept and the verdict is stored in
the event's metadata (``ai_verification``), so a wrongly filtered alert is
still visible in the Events list.

The model is reached over the OpenAI-compatible ``/chat/completions`` API, so
Ollama, llama.cpp's server, LM Studio, vLLM or OpenLLM all work.

Verification is chosen per alert rule on the Alerts page (``ai_verify`` on a
zone object rule, carried onto each alert it fires by app.alerts); this
module's settings hold the model server and the description options.

Everything fails open: when the model is unreachable, slow, returns
something unparseable, or the verification queue is full, notifications are
delivered exactly as they would be without this feature. Verification runs on
its own single-worker pool, never on the detection loop, and face, motion and
sound alerts are never verified.
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import math
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, UTC
from typing import Any

from fastapi import HTTPException

import app.state as _state
from app.detection_status import GENERIC_TRIGGER_LABELS
from app.diagnostics import log_ai_diagnostic
from app.runtime_config import cached_snapshot
from app.zone_schema import label_matches

logger = logging.getLogger('daygle.ai.analysis')

SETTINGS_KEY = 'ai_verification'

DEFAULT_AI_VERIFICATION_SETTINGS: dict[str, Any] = {
    # Ollama's OpenAI-compatible endpoint on the same host.
    'server_url': 'http://127.0.0.1:11434/v1',
    'model': 'gemma3:4b',
    'api_key': '',
    'timeout_seconds': 20,
    # Cameras whose events are described (Describe Events). Empty = every
    # camera. Alert verification is per alert rule and ignores this.
    'camera_ids': [],
    # Crop around the detected object before asking; small models judge a
    # small, distant object far better from a close-up.
    'focus_crop': True,
    # What the model writes for events that send an alert ('describe_alerts')
    # and for every other event with a snapshot ('describe_other_events'):
    # 'off', 'tags' (object tags only, the shortest reply), 'description'
    # (one plain-English sentence) or 'both'. The sentence leads email and
    # push notifications; both show in the Events list and are searchable.
    # Cameras with AI tag alert rules always get what their rules match on.
    'describe_alerts': 'off',
    'describe_other_events': 'off',
}
DESCRIBE_CONTENTS = ('off', 'tags', 'description', 'both')
MAX_DESCRIPTION_CHARS = 300

# Labels that are never sent to the model: face alerts are identity rules
# (verified by face recognition itself) and motion has no object to check.
_UNVERIFIABLE_LABELS = frozenset(GENERIC_TRIGGER_LABELS | {'face'})
MAX_LABELS_PER_EVENT = 3
_MAX_IMAGE_BYTES = 8 * 1024 * 1024
_MAX_RESPONSE_BYTES = 256 * 1024
# Newer local models (Qwen 3.5, Gemma 4) "think" before answering, and Ollama
# turns that on by default. The short reply budgets here would be spent on
# thinking and the answer would come back empty, so every request asks for no
# reasoning. Servers that reject the field are remembered and asked without it.
_NO_REASONING = {'reasoning_effort': 'none'}
_servers_without_reasoning_effort: set[str] = set()


class _ModelGate:
    """One model request at a time, foreground work first.

    Catch-up/backfill/test/search share the model with live verification, and
    pool idleness alone is not atomic admission, so every completion holds
    this gate. Background requests (captions nobody is waiting on) never take
    the gate while a foreground request (an alert, a search, a test) waits
    for it, and a foreground request's wait does not run down its timeout
    while a background request holds the model: an abandoned request keeps
    the model busy anyway, so giving up on it would only send the alert
    unverified. The background request's own timeout bounds that wait.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._held = False
        self._holder_background = False
        self._foreground_waiting = 0

    def acquire(self, blocking: bool = True, timeout: float = -1, *, background: bool = False) -> bool:
        budget = None if timeout is None or timeout < 0 else float(timeout)
        deadline = None if budget is None else time.monotonic() + budget
        with self._cond:
            if not background:
                self._foreground_waiting += 1
            try:
                while self._held or (background and self._foreground_waiting):
                    if not blocking:
                        return False
                    if self._held and self._holder_background and not background:
                        # Waiting out a background request costs no budget.
                        self._cond.wait()
                        if budget is not None:
                            deadline = time.monotonic() + budget
                        continue
                    remaining = None if deadline is None else deadline - time.monotonic()
                    if remaining is not None and remaining <= 0:
                        return False
                    self._cond.wait(remaining)
                self._held, self._holder_background = True, background
                return True
            finally:
                if not background:
                    self._foreground_waiting -= 1

    def release(self) -> None:
        with self._cond:
            self._held, self._holder_background = False, False
            self._cond.notify_all()


_model_request_lock = _ModelGate()
# The shortest request an alert is given once it has waited for the model, so
# a long wait never leaves it a request too short to be answered.
_MIN_REQUEST_SECONDS = 5.0
_description_lock = threading.Lock()
_descriptions_inflight: set[tuple[int, int]] = set()
_MODEL_NAME_RE = re.compile(r'^[A-Za-z0-9._:/@+-]{1,200}$')
_JSON_OBJECT_RE = re.compile(r'\{.*?\}', re.DOTALL)

SYSTEM_PROMPT = (
    'You check security camera alerts for false alarms. '
    'Answer only with a JSON object and nothing else.'
)
# Night frames are infrared: grey, grainy and low-contrast. Small models read
# that as "nothing clear" and reject real people, so say so up front.
_NIGHT_HINT = ('Night images may be grainy black-and-white infrared with glowing eyes or washed-out faces; '
               'judge by shape, size and posture, not colour. ')
# Each verdict writes its reason before its answer, so the model looks
# before it decides rather than justifying a first-word guess. "unsure"
# is for a real-looking shape too dark, blurred or small to tell: it is
# delivered (an unclear real intruder must not be silently dropped).
_VERDICT_RULES = (
    '"present": true when it is really there; false when there is no {thing} at all (an empty or plain '
    'scene) or it is clearly something else; "unsure" only when something that could be {article} {thing} '
    'is there but too dark, blurry or small to tell. '
)
UNSURE = 'unsure'


DESCRIBE_SYSTEM_PROMPT = (
    'You write short, factual captions for home security camera snapshots. '
    'Answer only with a JSON object and nothing else.'
)
MAX_AI_TAGS = 8
_TAG_RE = re.compile(r'^[a-z][a-z0-9\- ]{1,29}$')
# Words that say nothing a detection label or the caption does not already.
_TAG_NOISE = frozenset({
    'image', 'photo', 'picture', 'camera', 'security camera', 'scene', 'view', 'frame', 'snapshot',
    'daytime', 'nighttime', 'night', 'day', 'outdoor', 'outdoors', 'indoor', 'background', 'nothing',
})


_EXAMPLE_DESCRIPTION = '"description": "A courier in a hi-vis vest leaves a parcel at the front door."'
_EXAMPLE_TAGS = '"tags": ["courier", "hi-vis vest", "parcel"]'
_DESCRIPTION_FIELD = (
    '"description": one sentence of at most 25 words for a notification, mentioning the people, '
    'vehicles and animals, what they are doing, and notable colours, clothing or objects they carry. '
    'Do not guess who anyone is. If nothing notable is visible, say so briefly. '
)
_TAGS_FIELD = (
    '"tags": up to 8 short lowercase nouns (1-3 words) for the notable objects clearly visible, '
    'including things like tools, bags, parcels, bins or clothing; an empty list if none. '
)


def _describe_context(detected: list[str] | None, close_up: bool) -> str:
    # A small model shown a wide frame (resized to under 1000 px) will guess
    # at a distant blob, e.g. call a magpie "a black cat". Tell it what the
    # detector found and, with a close-up, where to look.
    context = ''
    if detected:
        context = f'An object detector flagged: {", ".join(detected)}. It can be wrong. '
    if close_up:
        context += 'The image is a close-up around what the detector found, with some of its surroundings. '
    return context


def _describe_examples(content: str) -> list[str]:
    return ([_EXAMPLE_DESCRIPTION] if content != 'tags' else []) + ([_EXAMPLE_TAGS] if content != 'description' else [])


def _describe_fields(content: str) -> str:
    return (_DESCRIPTION_FIELD if content != 'tags' else '') + (_TAGS_FIELD if content != 'description' else '')


def build_describe_prompt(camera_name: str = '', detected: list[str] | None = None, close_up: bool = False,
                          content: str = 'both') -> str:
    where = f' from the camera "{camera_name}"' if camera_name else ''
    task = (f'List the notable things in this security camera image{where}. ' if content == 'tags'
            else f'Describe what is happening in this security camera image{where}. ')
    return (
        f'{task}{_describe_context(detected, close_up)}'
        'Only name people, animals and objects you can clearly make out; if something is too small '
        'or blurry to identify, call it "a small animal" or "an object" rather than guessing. '
        f'Reply with JSON exactly like {{{", ".join(_describe_examples(content))}}}. '
        f'{_describe_fields(content)}'
    ).strip()


def clean_tags(raw: Any, exclude: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Keep short, plain, de-duplicated object tags; drop ones in ``exclude``."""
    tags: list[str] = []
    if not isinstance(raw, list):
        return tags
    for item in raw:
        if not isinstance(item, str):
            continue
        tag = ' '.join(item.strip().lower().replace('_', ' ').split())
        if (not _TAG_RE.match(tag) or len(tag.split()) > 3 or tag in _TAG_NOISE
                or tag in exclude or tag in tags):
            continue
        tags.append(tag)
        if len(tags) >= MAX_AI_TAGS:
            break
    return tags


def _reply_object(text: str) -> dict[str, Any] | None:
    """The outermost JSON object in a reply (also fenced or wrapped in prose)."""
    content = str(text or '')
    start = content.find('{')
    if start < 0:
        return None
    try:
        # raw_decode stops at the object's end, so prose after it (even with
        # a brace of its own) does not throw the whole answer away.
        data, _end = json.JSONDecoder().raw_decode(content, start)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _description_from(data: dict[str, Any], content: str) -> tuple[str, list[str]] | None:
    """``(text, tags)`` for ``content`` from a parsed reply, or None if missing."""
    if content == 'tags':
        return ('', clean_tags(data['tags'])) if isinstance(data.get('tags'), list) else None
    if not isinstance(data.get('description'), str):
        return None
    tags = clean_tags(data.get('tags')) if content == 'both' else []
    return clean_description(data['description']), tags


def parse_description_reply(text: str, content: str = 'both') -> tuple[str, list[str]]:
    """``(description, tags)`` from the model reply.

    Accepts the requested JSON (also fenced or wrapped in prose); a reply that
    is not JSON is taken as a bare caption with no tags, so a model that
    ignores the format still produces a description. In ``tags`` mode the
    description is empty and a tag list is required; in ``description`` mode
    tags are dropped.
    """
    data = _reply_object(text)
    if data is not None:
        result = _description_from(data, content)
        if result is not None:
            return result
    if content == 'tags':
        raise VerificationError('model returned no tag list')
    if str(text or '').lstrip().startswith(('{', '[', '```')):
        raise VerificationError('model returned an invalid description object')
    return clean_description(text), []


def clean_description(text: str) -> str:
    """Normalise a model caption: one line, no quotes or markdown, bounded."""
    caption = ' '.join(str(text or '').replace('*', ' ').replace('`', ' ').split())
    for prefix in ('caption:', 'description:'):
        if caption.lower().startswith(prefix):
            caption = caption[len(prefix):].strip()
    caption = caption.strip('"\'“”‘’ ')
    if len(caption) > MAX_DESCRIPTION_CHARS:
        cut = caption[:MAX_DESCRIPTION_CHARS]
        caption = (cut[: cut.rfind(' ')] if ' ' in cut else cut).rstrip(',;:') + '…'
    if not caption:
        raise VerificationError('model returned an empty description')
    return caption


class VerificationError(RuntimeError):
    """The model could not produce a usable verdict."""


class ModelUnavailableError(VerificationError):
    """The model could not be asked at all (unreachable, timed out, busy).

    Unlike a reply that could not be parsed, asking again at once would only
    wait out the same timeout, so the alert path stops asking and delivers.
    """


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

def effective_ai_verification_settings() -> dict[str, Any]:
    return cached_snapshot(_state.database, SETTINGS_KEY, _build_effective_settings)


def _build_effective_settings() -> dict[str, Any]:
    settings = dict(DEFAULT_AI_VERIFICATION_SETTINGS)
    database = getattr(_state, 'database', None)
    stored = None
    if database is not None:
        try:
            stored = database.get_setting(SETTINGS_KEY)
        except Exception:  # noqa: BLE001 - a settings read must not break alerts
            stored = None
    if isinstance(stored, dict):
        # Only known keys are read; anything else stored is ignored.
        settings.update({key: value for key, value in stored.items() if key in DEFAULT_AI_VERIFICATION_SETTINGS})
    return settings


def _bad(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def _string_list(value: Any, field: str) -> list[str]:
    if value in (None, ''):
        return []
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        raise _bad(f'{field} must be a list of strings.')
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _bad(f'{field} must be a list of strings.')
        item = item.strip()
        if item and item not in items:
            items.append(item)
    if len(items) > 200:
        raise _bad(f'{field} may contain at most 200 entries.')
    return items


def validate_ai_verification_settings(payload: dict[str, Any]) -> dict[str, Any]:
    """Validate a settings payload on top of the current effective settings."""
    settings = {**effective_ai_verification_settings(), **payload}
    settings = {key: settings[key] for key in DEFAULT_AI_VERIFICATION_SETTINGS}

    focus_crop = settings['focus_crop']
    if isinstance(focus_crop, str):
        focus_crop = focus_crop.strip().lower() in {'1', 'true', 'yes', 'on'}
    settings['focus_crop'] = bool(focus_crop)

    server_url = str(settings['server_url'] or '').strip().rstrip('/')
    try:
        parsed = urllib.parse.urlparse(server_url)
        valid = parsed.scheme in ('http', 'https') and parsed.hostname and (parsed.port is None or parsed.port > 0)
    except ValueError:
        valid = False
    if not valid or any(ch.isspace() or ord(ch) < 32 for ch in server_url):
        raise _bad('server_url must be an http:// or https:// URL, e.g. http://127.0.0.1:11434/v1.')
    if parsed.username is not None or parsed.password is not None:
        raise _bad('Use api_key rather than credentials in server_url.')
    if parsed.query or parsed.fragment:
        raise _bad('server_url must not contain a query string or fragment.')
    settings['server_url'] = server_url

    model = str(settings['model'] or '').strip()
    if not _MODEL_NAME_RE.match(model):
        raise _bad('model must be a model name such as gemma3:4b.')
    settings['model'] = model

    api_key = settings['api_key']
    if not isinstance(api_key, str) or len(api_key) > 500 or any(ch in api_key for ch in '\r\n'):
        raise _bad('api_key must be a single-line string.')
    settings['api_key'] = api_key.strip()

    try:
        timeout = int(settings['timeout_seconds'])
    except (TypeError, ValueError, OverflowError) as exc:
        raise _bad('timeout_seconds must be an integer between 3 and 120.') from exc
    if isinstance(settings['timeout_seconds'], bool) or not 3 <= timeout <= 120:
        raise _bad('timeout_seconds must be an integer between 3 and 120.')
    settings['timeout_seconds'] = timeout

    for key in ('describe_alerts', 'describe_other_events'):
        content = str(settings[key] or 'off').strip().lower()
        if content not in DESCRIBE_CONTENTS:
            raise _bad(f"{key} must be 'off', 'tags', 'description' or 'both'.")
        settings[key] = content

    settings['camera_ids'] = _string_list(settings['camera_ids'], 'camera_ids')
    return settings


def _camera_in_scope(camera_id: Any, settings: dict[str, Any]) -> bool:
    camera_ids = settings.get('camera_ids') or []
    return not camera_ids or str(camera_id or '') in camera_ids


def _resolve_content(settings: dict[str, Any], key: str) -> str:
    """One of DESCRIBE_CONTENTS for ``key`` (anything unrecognised is 'off')."""
    content = str(settings.get(key) or 'off').strip().lower()
    return content if content in DESCRIBE_CONTENTS else 'off'


def describe_mode(settings: dict[str, Any]) -> str:
    """Which events go to the model: 'all' (any event can be described),
    'alerts' (only events that alert) or 'off'."""
    if _resolve_content(settings, 'describe_other_events') != 'off':
        return 'all'
    return 'alerts' if _resolve_content(settings, 'describe_alerts') != 'off' else 'off'


def camera_describe_mode(camera_id: Any, settings: dict[str, Any]) -> str:
    """The describe mode that applies to one camera.

    A camera with an enabled AI tag alert rule (app.ai_tag_alerts) needs every
    event described, or the rule could never see anything, so it gets 'all'
    whatever the global mode and camera scope. Otherwise the global mode
    applies to in-scope cameras.
    """
    from app.ai_tag_alerts import camera_has_rules

    if camera_id is not None and camera_has_rules(camera_id):
        return 'all'
    return describe_mode(settings) if _camera_in_scope(camera_id, settings) else 'off'


def camera_describe_content(camera_id: Any, settings: dict[str, Any], *, alerted: bool,
                            event: dict[str, Any] | None = None) -> str:
    """What the model writes for one camera's alerted or other events.

    The matching setting for in-scope cameras ('off' for the rest). An event
    an AI tag alert rule could fire on is always described (a rule only sees
    described events) and gets at least what its rules match on: 'off'
    becomes 'both', and a tags-only rule under 'description' or a
    description-only rule under 'tags' widens it to 'both'.

    With ``event`` (its detections are what matter), only the rules whose
    zone the event is in count: an event outside every rule's zone could
    fire none, so it costs no model call the settings did not ask for.
    Without it, every rule on the camera counts.
    """
    content = _resolve_content(settings, 'describe_alerts' if alerted else 'describe_other_events')
    if not _camera_in_scope(camera_id, settings):
        content = 'off'
    if content == 'both' or camera_id is None:
        return content
    from app.ai_tag_alerts import camera_has_rules, camera_rule_match_modes

    if not camera_has_rules(camera_id):
        return content
    modes = camera_rule_match_modes(camera_id, event)
    if not modes:
        return content  # the event is in no rule's zone
    if content == 'off' or (content == 'description' and 'tags' in modes) or (
            content == 'tags' and 'description' in modes):
        return 'both'
    return content


def _written_content(content: str) -> str:
    # Describing was asked for, so 'off' (the settings changed meanwhile, or
    # a backfill of an event its setting no longer covers) writes the default.
    return content if content in DESCRIBE_CONTENTS and content != 'off' else 'both'


def _alert_delivered(event: dict[str, Any]) -> bool:
    """An event that alerted and whose alerts were not all rejected by verification."""
    if not event.get('alert_triggered'):
        return False
    verification = (event.get('metadata') or {}).get('ai_verification') or {}
    return verification.get('delivered') is not False


def event_describe_content(event: dict[str, Any], settings: dict[str, Any]) -> str:
    """What the model writes for a stored event (catch-up, backfill, background)."""
    camera_id = (event.get('metadata') or {}).get('camera_id')
    return camera_describe_content(camera_id, settings, alerted=_alert_delivered(event), event=event)


def describes_camera(camera_id: Any, settings: dict[str, Any] | None = None) -> bool:
    settings = settings if settings is not None else effective_ai_verification_settings()
    return camera_describe_mode(camera_id, settings) != 'off'


def _is_verifiable(alert: dict[str, Any]) -> bool:
    """True when the alert's rule asked for AI verification and it applies."""
    from app.utils import normalize_bool_setting

    if not normalize_bool_setting(alert.get('ai_verify'), False):
        return False
    label = str(alert.get('label') or '').strip().lower()
    if not label or label in _UNVERIFIABLE_LABELS:
        return False
    if alert.get('face_rule_id') or alert.get('face_rule_ids') or alert.get('motion_event'):
        return False
    try:
        confidence = float(alert.get('confidence') or 0.0)
        skip_above = float(alert.get('ai_verify_skip_above', 1.0))
    except (TypeError, ValueError):
        return True
    return not (skip_above < 1.0 and confidence >= skip_above)


def _verify_label(alert: dict[str, Any]) -> str:
    """What the model is asked about for this alert: the rule's group
    (``animal``) when a group rule matched, else the detected label."""
    return str(alert.get('ai_verify_label') or alert.get('label') or '').strip().lower()


def _alert_confidence(alert: dict[str, Any]) -> float:
    try:
        value = float(alert.get('confidence') or 0.0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return value if math.isfinite(value) else 0.0


def labels_to_verify(triggered: list[dict[str, Any]]) -> list[str]:
    """Distinct alert labels to ask about, strongest alert first.

    ``ai_required`` alerts come first: they deliver only on the model's yes,
    so one pushed past ``MAX_LABELS_PER_EVENT`` by stronger ordinary alerts
    was dropped without ever being asked. Ordinary alerts past the cap are
    still delivered (unverified), so they lose nothing by going last.
    """
    ordered = sorted(
        (alert for alert in triggered if _is_verifiable(alert)),
        key=lambda alert: (not alert.get('ai_required'), -_alert_confidence(alert)),
    )
    labels: list[str] = []
    for alert in ordered:
        label = _verify_label(alert)
        if label not in labels:
            labels.append(label)
    return labels[:MAX_LABELS_PER_EVENT]


# ---------------------------------------------------------------------------
# Model client
# ---------------------------------------------------------------------------

def _instead_clause(candidates: list[str] | None) -> str:
    """The relabel question: what a rejected object really is, from ``candidates``."""
    if not candidates:
        return ''
    names = ', '.join(f'"{name}"' for name in candidates)
    return (f'"instead": when it is not real, the thing the detector actually mistook for it, when that '
            f'thing is clearly one of {names}: that name exactly; otherwise "none". Name the mistaken thing '
            'itself, never something larger it is part of or inside: a seat or headrest inside a car is '
            'not a car, so answer "none" for it. ')


# Vehicles a person- or animal-sized box sits *inside* rather than *is*. A
# rejected person box on a car seat came back "instead: car" (the close-up is
# mostly car interior), and the event was reclassified as a car at the
# person's score. Bicycles and motorcycles are left out: a parked bike really
# can be read as a person.
_ENCLOSING_VEHICLES = frozenset({'car', 'truck', 'bus'})


def _is_living_label(label: str) -> bool:
    """A person or animal class, or a group (``animal``/``pet``) of them."""
    from app.label_groups import cached_label_groups
    from app.label_vocabulary import family

    key = str(label or '').strip().lower()
    if family(key) in ('person', 'animal'):
        return True
    members = cached_label_groups().get(key) or ()
    return any(family(member) in ('person', 'animal') for member in members)


def _drop_enclosing_instead(labels: dict[str, dict[str, Any]]) -> None:
    """Forget an ``instead`` that names a vehicle around a person/animal box.

    The answer then stays a plain "not there", so the event counts as a
    false positive instead of being reclassified (and drawn) as a vehicle.
    """
    for label, result in labels.items():
        if (isinstance(result, dict) and str(result.get('instead') or '').strip().lower() in _ENCLOSING_VEHICLES
                and _is_living_label(label)):
            result.pop('instead', None)


def _kinds(label: str) -> list[str]:
    """The members of ``label`` when it is a label group a rule verifies.

    A group rule (``animal``) asks whether an animal is there, so a yes alone
    left the alert reading as the detector's guess ("bird detected" for a
    cat). The question also asks which member it is (``kind``).
    """
    from app.label_groups import cached_label_groups

    return sorted(cached_label_groups().get(str(label or '').strip().lower()) or ())


def _kind_clause(kinds: list[str]) -> str:
    if not kinds:
        return ''
    names = ', '.join(f'"{name}"' for name in kinds)
    return f'"kind": when it is real and clearly one of {names}, that name exactly; otherwise "none". '


def _kind_of(answer: Any, kinds: list[str]) -> str | None:
    """The member a confirming answer names, when it is one of ``kinds``."""
    if not kinds or not isinstance(answer, dict) or _present_value(answer.get('present')) is not True:
        return None
    name = ' '.join(str(answer.get('kind') or '').strip().lower().split())
    return next((kind for kind in kinds if kind.lower() == name), None)


def build_prompt(label: str, camera_name: str = '', source: str = 'An object detector',
                 candidates: list[str] | None = None) -> str:
    where = f' from the camera "{camera_name}"' if camera_name else ''
    kinds = _kinds(label)
    label = _spoken(label)
    article = _article(label)
    example = ('{"reason": "short reason", "present": true' + (', "instead": "none"' if candidates else '')
               + (', "kind": "none"' if kinds else '') + '}')
    return (
        f'{source} reported {article} "{label}" in this security camera image{where}. '
        f'Is a real {label} actually visible? It is NOT a real {label} if it is only a shadow, '
        f'reflection, picture, poster, statue, toy, plant, rubbish bin, or another object that '
        f'looks like {article} {label}. {_NIGHT_HINT}'
        f'Reply with JSON exactly like {example} '
        'with a reason of at most 15 words first, then "present". '
        f'{_VERDICT_RULES.format(thing=label, article=article)}'
        f'{_instead_clause(candidates)}'
        f'{_kind_clause(kinds)}'
    ).strip()


def _spoken(label: str) -> str:
    """A label as words (``fire_hydrant`` -> ``fire hydrant``) for a prompt."""
    return ' '.join(str(label or '').replace('_', ' ').split())


def _article(label: str) -> str:
    # "an animal", not "a animal": a group rule asks about ``animal``.
    return 'an' if label[:1].lower() in ('a', 'e', 'i', 'o', 'u') else 'a'


def build_check_prompt(labels: list[str], camera_name: str = '', *, content: str | None = None,
                       detected: list[str] | None = None, close_up: bool = False,
                       source: str = 'An object detector', candidates: list[str] | None = None) -> str:
    """One request that verifies every label and, with ``content``, describes.

    Asking once instead of once per label plus once for the description
    saves whole model calls on the alert path: the image is the slow part of
    a request, the extra reply text is cheap.
    """
    where = f' from the camera "{camera_name}"' if camera_name else ''
    reported = ', '.join(f'"{_spoken(label)}"' for label in labels)
    instead = ', "instead": "none"' if candidates else ''
    kinds = {label: _kinds(label) for label in labels}
    kind_field = ', "kind": "none"'
    checks = ', '.join(
        f'"{_spoken(label)}": {{"reason": "short reason", "present": true{instead}'
        f'{kind_field if kinds[label] else ""}}}'
        for label in labels
    )
    kind_clause = ''.join(
        f'For "{_spoken(label)}", {_kind_clause(members)}' for label, members in kinds.items() if members
    )
    example = [f'"checks": {{{checks}}}']
    describe = ''
    if content:
        example += _describe_examples(content)
        describe = (
            ('Then list the notable things in the image. ' if content == 'tags'
             else 'Then describe what is happening in the image. ')
            + _describe_context(detected, close_up)
            + 'Only name people, animals and objects you can clearly make out; if something is too small '
            'or blurry to identify, call it "a small animal" or "an object" rather than guessing. '
        )
    return (
        f'{source} reported {reported} in this security camera image{where}. '
        'For each, decide whether a real one is actually visible. It is NOT real if it is only a shadow, '
        'reflection, picture, poster, statue, toy, plant, rubbish bin, or another object that looks like it. '
        f'{_NIGHT_HINT}'
        f'{describe}'
        f'Reply with JSON exactly like {{{", ".join(example)}}}. '
        '"checks": one entry for each reported object, keyed by its name as given, with a reason of at most '
        '15 words first, then "present". '
        '"present": true when it is really there; false when it is not there at all (an empty or plain '
        'scene) or is clearly something else; "unsure" only when something that could be it is there but too '
        'dark, blurry or small to tell. '
        f'{_instead_clause(candidates)}'
        f'{kind_clause}'
        f'{_describe_fields(content) if content else ""}'
    ).strip()


def parse_instead(answer: dict[str, Any], candidates: list[str] | None) -> str | None:
    """The relabel a rejecting answer gives, when it is one of ``candidates``."""
    if not candidates or _present_value(answer.get('present')) is not False:
        return None
    name = ' '.join(str(answer.get('instead') or '').strip().lower().split())
    return next((candidate for candidate in candidates if candidate.lower() == name), None)


def _verdict(answer: dict[str, Any], present: bool, reason: str,
             candidates: list[str] | None) -> tuple[Any, ...]:
    # A third item (the relabel, or None) only when a relabel was asked for.
    return (present, reason, parse_instead(answer, candidates)) if candidates else (present, reason)


def parse_check_reply(
    text: str, labels: list[str], content: str | None = None,
    candidates: dict[str, list[str]] | None = None,
) -> tuple[dict[str, tuple[Any, ...]], tuple[str, list[str]] | None]:
    """``(verdicts, description)`` from a combined reply.

    Never raises: a label the reply does not answer clearly is left out of
    ``verdicts`` and a missing or unusable description is None, so the caller
    asks for just those parts separately. With ``candidates`` (per label),
    each verdict carries a third item: what a rejected object is instead.
    """
    data = _reply_object(text)
    if data is None:
        return {}, None
    verdicts: dict[str, tuple[Any, ...]] = {}
    checks = data.get('checks')
    if isinstance(checks, dict):
        by_name = {str(key).strip().lower(): value for key, value in checks.items()}
        for label in labels:
            answer = by_name.get(label.lower(), by_name.get(_spoken(label).lower()))
            if not isinstance(answer, dict):
                continue
            present = _present_value(answer.get('present'))
            if present is not None:
                reason = ' '.join(str(answer.get('reason') or '').split())[:200]
                verdicts[label] = _verdict(answer, present, reason, (candidates or {}).get(label))
    description = None
    if content:
        try:
            description = _description_from(data, content)
        except VerificationError:
            description = None
    return verdicts, description


def _present_value(value: Any) -> bool | str | None:
    """True, False, UNSURE, or None for an answer that is none of those."""
    if isinstance(value, bool):
        return value
    # Small models often punctuate a bare word ("Yes.", "false!").
    text = value.strip().rstrip('.!').strip().lower() if isinstance(value, str) else ''
    if text in {'true', 'false', 'yes', 'no'}:
        return text in {'true', 'yes'}
    return UNSURE if text in {UNSURE, 'uncertain'} else None


def parse_verdict(text: str, candidates: list[str] | None = None) -> tuple[Any, ...]:
    """Parse the model reply into ``(present, reason)``.

    Accepts the requested JSON (also inside code fences or surrounding prose)
    and falls back to a leading yes/no. Raises VerificationError otherwise, so
    an unusable reply fails open. With ``candidates``, a third item is the
    relabel a rejection names (None when it names none, or no JSON came back).
    """
    content = str(text or '').strip()
    # The outermost object first: a reason containing a brace would cut the
    # non-greedy match below short.
    data = _reply_object(content)
    candidates_json = [json.dumps(data)] if isinstance(data, dict) and 'present' in data else []
    for candidate in candidates_json + _JSON_OBJECT_RE.findall(content):
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and 'present' in data:
            present = _present_value(data.get('present'))
            if present is not None:
                reason = ' '.join(str(data.get('reason') or '').split())[:200]
                return _verdict(data, present, reason, candidates)
    match = re.match(r'^\W*(yes|no|true|false|unsure|uncertain)\b[\s.,:;-]*(.*)$', content,
                     re.IGNORECASE | re.DOTALL)
    if match:
        word = match.group(1).lower()
        # 'uncertain' reads as unsure, as it does inside the JSON answer.
        present = UNSURE if word in {UNSURE, 'uncertain'} else word in {'yes', 'true'}
        reason = ' '.join(match.group(2).split())[:200]
        return (present, reason, None) if candidates else (present, reason)
    raise VerificationError(f'unrecognised model reply: {content[:120]!r}')


class VisionVerifier:
    """Minimal OpenAI-compatible chat client for yes/no image questions."""

    def __init__(self, settings: dict[str, Any], *, timeout: float | None = None, background: bool = False):
        self.server_url = str(settings.get('server_url') or '').rstrip('/')
        self.model = str(settings.get('model') or '')
        self.api_key = str(settings.get('api_key') or '')
        self.timeout = float(timeout or settings.get('timeout_seconds') or 20)
        # Background requests (captions nobody waits on) yield the model to
        # alerts, searches and tests; see _ModelGate.
        self.background = background
        # The image of the last request, for the settings page's test preview.
        self.last_image: bytes | None = None

    def _request(self, path: str, body: dict[str, Any] | None = None, *,
                 timeout: float | None = None) -> dict[str, Any]:
        timeout = float(timeout or self.timeout)
        headers = {'Accept': 'application/json'}
        data = None
        if body is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(body).encode('utf-8')
        if self.api_key:
            headers['Authorization'] = f'Bearer {self.api_key}'
        request = urllib.request.Request(
            f'{self.server_url}{path}', data=data, headers=headers,
            method='POST' if body is not None else 'GET',
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - admin-configured http(s) URL
                raw = response.read(_MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            detail = ''
            with contextlib.suppress(Exception):
                detail = exc.read(500).decode('utf-8', 'replace')
            raise VerificationError(f'HTTP {exc.code} from model server {detail[:200]}'.strip()) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            reason = getattr(exc, 'reason', exc)
            if isinstance(reason, TimeoutError) or 'timed out' in str(reason).lower():
                # The server keeps working on a request we give up on, so the
                # next one queues behind it: let background work back off.
                _note_model_timeout()
                raise ModelUnavailableError(
                    f'model did not answer within {timeout:.0f}s (busy or slow)'
                ) from exc
            raise ModelUnavailableError(f'model server unreachable: {reason}') from exc
        if len(raw) > _MAX_RESPONSE_BYTES:
            raise VerificationError('model server response too large')
        try:
            payload = json.loads(raw.decode('utf-8'))
        except ValueError as exc:
            raise VerificationError('model server returned invalid JSON') from exc
        if not isinstance(payload, dict):
            raise VerificationError('model server returned an unexpected response')
        return payload

    def list_models(self) -> list[str]:
        payload = self._request('/models')
        data = payload.get('data')
        if not isinstance(data, list):
            return []
        return [str(item.get('id')) for item in data if isinstance(item, dict) and item.get('id')]

    def chat(self, messages: list[dict[str, Any]], *, max_tokens: int = 80) -> str:
        """One non-streaming chat completion; returns the reply text."""
        body = {
            'model': self.model,
            'temperature': 0,
            'max_tokens': max_tokens,
            'stream': False,
            'messages': messages,
        }
        waited_from = time.monotonic()
        if not _model_request_lock.acquire(timeout=self.timeout, background=self.background):
            error = ModelUnavailableError('model is busy with another request')
            _note_model_result(error)
            raise error
        # Waiting for the gate counts toward the timeout (an alert is held at
        # most about one timeout), but the request always gets a usable share.
        request_timeout = max(self.timeout - (time.monotonic() - waited_from), min(self.timeout, _MIN_REQUEST_SECONDS))
        try:
            payload = self._chat_request(body, timeout=request_timeout)
            content = self._reply_content(payload)
        except VerificationError as exc:
            _note_model_result(exc)
            raise
        finally:
            _model_request_lock.release()
        _note_model_result(None)
        return content

    @staticmethod
    def _reply_content(payload: dict[str, Any]) -> str:
        try:
            message = payload['choices'][0]['message']
            content = message['content']
        except (KeyError, IndexError, TypeError) as exc:
            raise VerificationError('model server reply had no message content') from exc
        if isinstance(content, list):  # some servers return content parts
            content = ' '.join(str(part.get('text') or '') for part in content if isinstance(part, dict))
        if not str(content or '').strip() and isinstance(message, dict) and (
                message.get('reasoning') or message.get('reasoning_content')):
            raise VerificationError(
                'model spent its whole reply thinking and gave no answer; '
                'use a non-thinking model or update the model server'
            )
        if not isinstance(content, str) or not content.strip():
            raise VerificationError('model server returned empty or invalid message content')
        return content

    def _chat_request(self, body: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        if self.server_url in _servers_without_reasoning_effort:
            return self._request('/chat/completions', body, timeout=timeout)
        try:
            return self._request('/chat/completions', {**body, **_NO_REASONING}, timeout=timeout)
        except VerificationError as exc:
            text = str(exc).lower()
            if not (text.startswith('http 4') and 'reasoning' in text):
                raise
        # This server does not accept reasoning_effort: ask without it from now on.
        _servers_without_reasoning_effort.add(self.server_url)
        return self._request('/chat/completions', body, timeout=timeout)

    def _image_part(self, image_bytes: bytes) -> dict[str, Any]:
        self.last_image = _shrink_for_model(image_bytes)
        encoded = base64.b64encode(self.last_image).decode('ascii')
        return {'type': 'image_url', 'image_url': {'url': f'data:image/jpeg;base64,{encoded}'}}

    def ask(self, image_bytes: bytes, label: str, camera_name: str = '',
            source: str = 'An object detector', candidates: list[str] | None = None) -> tuple[Any, ...]:
        """``(present, reason)``; with ``candidates`` also what it is instead."""
        kinds = _kinds(label)
        reply = self.chat([
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': build_prompt(label, camera_name, source, candidates)},
                self._image_part(image_bytes),
            ]},
        ], max_tokens=(100 if candidates else 80) + (20 if kinds else 0))
        verdict = parse_verdict(reply, candidates)
        kind = _kind_of(_reply_object(reply), kinds)
        # Read back by verify_and_describe_event (see _kinds).
        self.last_kinds = {label: kind} if kind else {}
        return verdict

    def describe(self, image_bytes: bytes, camera_name: str = '', *, detected: list[str] | None = None,
                 close_up: bool = False, content: str = 'both') -> tuple[str, list[str]]:
        # One image per request: a second image roughly doubled the model's
        # time on a small GPU and pushed descriptions past the timeout.
        parts: list[dict[str, Any]] = [
            {'type': 'text', 'text': build_describe_prompt(camera_name, detected, close_up, content)},
            self._image_part(image_bytes),
        ]
        reply = self.chat([
            {'role': 'system', 'content': DESCRIBE_SYSTEM_PROMPT},
            {'role': 'user', 'content': parts},
        ], max_tokens=120 if content == 'tags' else 200)
        return parse_description_reply(reply, content)

    def check(self, image_bytes: bytes, labels: list[str], camera_name: str = '', *,
              content: str | None = None, detected: list[str] | None = None,
              close_up: bool = False, candidates: dict[str, list[str]] | None = None,
              ) -> tuple[dict[str, tuple[Any, ...]], tuple[str, list[str]] | None]:
        """Verify every label (and describe, with ``content``) in one request.

        Raises VerificationError only when the model could not be asked
        (unreachable, busy, timed out); see parse_check_reply for a reply
        that answers only part of the question.
        """
        reply = self.chat([
            {'role': 'system', 'content': SYSTEM_PROMPT},
            {'role': 'user', 'content': [
                {'type': 'text', 'text': build_check_prompt(
                    labels, camera_name, content=content, detected=detected, close_up=close_up,
                    candidates=_all_candidates(candidates, labels),
                )},
                self._image_part(image_bytes),
            ]},
        ], max_tokens=(75 if candidates else 60) * len(labels) + (200 if content else 0)
           + 20 * sum(1 for label in labels if _kinds(label)))
        self.last_kinds = {}
        checks = (_reply_object(reply) or {}).get('checks')
        if isinstance(checks, dict):
            by_name = {str(key).strip().lower(): value for key, value in checks.items()}
            for label in labels:
                kind = _kind_of(by_name.get(label.lower(), by_name.get(_spoken(label).lower())), _kinds(label))
                if kind:
                    self.last_kinds[label] = kind
        return parse_check_reply(reply, labels, content, candidates)


def _all_candidates(candidates: dict[str, list[str]] | None, labels: list[str]) -> list[str]:
    """Every relabel candidate of ``labels``, once each, for one shared prompt."""
    names: list[str] = []
    for label in labels:
        for name in (candidates or {}).get(label) or []:
            if name not in names:
                names.append(name)
    return names


# ---------------------------------------------------------------------------
# Image preparation
# ---------------------------------------------------------------------------

# Longest side sent to the model. Vision models resize internally (gemma3 to
# 896 px), so a 2560 px camera frame only costs upload and decode time.
MAX_MODEL_IMAGE_SIDE = 1280
# Objects whose boxes span at most this fraction of the frame are described
# from a close-up (with context) rather than the whole frame.
SMALL_OBJECT_FRACTION = 0.2


def _shrink_for_model(image_bytes: bytes) -> bytes:
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return image_bytes
    height, width = frame.shape[:2]
    scale = MAX_MODEL_IMAGE_SIDE / max(height, width)
    if scale >= 1:
        return image_bytes
    frame = cv2.resize(frame, (max(1, int(width * scale)), max(1, int(height * scale))), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    return encoded.tobytes() if ok else image_bytes


# ---------------------------------------------------------------------------
# Model timeouts
# ---------------------------------------------------------------------------

# Background descriptions wait this long for an answer (alert-path requests
# keep the configured timeout so notifications are never held up).
BACKGROUND_DESCRIBE_TIMEOUT_SECONDS = 90.0
# After a timeout the model is still busy with the abandoned request; hold
# background work this long so it can drain instead of piling up behind it.
MODEL_TIMEOUT_COOLDOWN_SECONDS = 30.0
_model_cooldown_until = 0.0


def _note_model_timeout() -> None:
    global _model_cooldown_until
    _model_cooldown_until = time.monotonic() + MODEL_TIMEOUT_COOLDOWN_SECONDS


def model_cooling_down() -> bool:
    return time.monotonic() < _model_cooldown_until


# ---------------------------------------------------------------------------
# Model health: what the AI and Alerts pages show about the model server
# ---------------------------------------------------------------------------

_health_lock = threading.Lock()
_model_health: dict[str, Any] = {'last_success_at': None, 'last_error': None, 'last_error_at': None}


def _note_model_result(error: Exception | None) -> None:
    now = datetime.now(UTC).isoformat()
    with _health_lock:
        if error is None:
            _model_health['last_success_at'] = now
        else:
            _model_health.update(last_error=str(error)[:200], last_error_at=now)


def model_health(settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """The model server's recent state in this process.

    ``state`` is 'ok' when the last request was answered, 'error' when the
    last one failed, and 'unknown' before any request since startup.
    """
    with _health_lock:
        health = dict(_model_health)
    success, error = health['last_success_at'], health['last_error_at']
    if success is None and error is None:
        state = 'unknown'
    elif error is None or (success is not None and success >= error):
        state = 'ok'
    else:
        state = 'error'
    settings = settings if settings is not None else effective_ai_verification_settings()
    return {**health, 'state': state, 'model': settings.get('model'), 'server_url': settings.get('server_url')}


# ---------------------------------------------------------------------------
# Verification queue backlog
# ---------------------------------------------------------------------------

# Seconds the AI pool has spent on background captions, so an alert waiting
# behind one is not mistaken for a backlog of alerts (see _queue_wait).
_background_pool_seconds = 0.0
_background_pool_lock = threading.Lock()


def _background_pool_clock() -> float:
    with _background_pool_lock:
        return _background_pool_seconds


def _add_background_pool_time(seconds: float) -> None:
    global _background_pool_seconds
    with _background_pool_lock:
        _background_pool_seconds += max(0.0, seconds)


def _queue_wait(submitted_at: float, background_clock: float | None) -> float:
    """How long an alert job has waited behind other alert work."""
    waited = time.monotonic() - submitted_at
    if background_clock is not None:
        waited -= _background_pool_clock() - background_clock
    return waited


def _shows_label(detection: dict[str, Any], label: str) -> bool:
    """Whether a detection is one of ``label``: the label itself, or a
    member when ``label`` is a group a rule verifies (``animal``)."""
    name = str(detection.get('label') or '').strip().lower()
    return name == label or label_matches(name, label)


def _label_box(detections: list[dict[str, Any]], label: str | None) -> tuple[float, float, float, float] | None:
    """Union of this label's boxes (every object's when ``label`` is None),
    in normalized [0, 1] coordinates. Motion boxes are never objects."""
    boxes = []
    for detection in detections or []:
        name = str(detection.get('label') or '').strip().lower()
        if (label is not None and not _shows_label(detection, label)) or (label is None and name in ('', 'motion')):
            continue
        # Stored events carry flat x/y/width/height columns; live detections
        # nest them under ``box``. Accept both, as ai_tag_alerts does.
        source = detection.get('box') if isinstance(detection.get('box'), dict) else detection
        try:
            x, y = float(source['x']), float(source['y'])
            w, h = float(source['width']), float(source['height'])
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(value) for value in (x, y, w, h)):
            continue
        if w <= 0 or h <= 0 or x + w <= 0 or y + h <= 0 or x >= 1 or y >= 1 or max(x, y, w, h) > 1.5:
            continue
        boxes.append((x, y, x + w, y + h))
    if not boxes:
        return None
    return (
        max(0.0, min(box[0] for box in boxes)), max(0.0, min(box[1] for box in boxes)),
        min(1.0, max(box[2] for box in boxes)), min(1.0, max(box[3] for box in boxes)),
    )


def focus_image(image_bytes: bytes, detections: list[dict[str, Any]], label: str | None) -> bytes:
    """Crop around the label's boxes with generous context; else the frame.

    The crop keeps a margin of one box size on every side (and at least a
    quarter of the frame) so the model still sees what surrounds the object,
    which is what separates a person from their reflection or a shadow.
    """
    box = _label_box(detections, label)
    if box is None:
        return image_bytes
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if frame is None:
        return image_bytes
    height, width = frame.shape[:2]
    x0, y0, x1, y1 = box
    # The box plus one box size on every side, never less than 35% of the
    # frame, shifted (not shrunk) to stay inside it.
    size = min(1.0, max(3.0 * max(x1 - x0, y1 - y0), 0.35))
    if size >= 0.9:
        return image_bytes
    left = min(max(0.0, (x0 + x1) / 2 - size / 2), 1.0 - size)
    top = min(max(0.0, (y0 + y1) / 2 - size / 2), 1.0 - size)
    right, bottom = left + size, top + size
    crop = frame[int(top * height):int(bottom * height), int(left * width):int(right * width)]
    if crop.size == 0:
        return image_bytes
    ok, encoded = cv2.imencode('.jpg', crop, [int(cv2.IMWRITE_JPEG_QUALITY), 90])
    return encoded.tobytes() if ok else image_bytes


def _read_snapshot(event: dict[str, Any]) -> bytes | None:
    # Event rows can come from a restored backup: only read a snapshot that
    # really lives in the snapshots directory, as the snapshot endpoint does.
    from app.media_utils import safe_storage_path

    snapshot = safe_storage_path(event.get('snapshot_path'), roots=('snapshots_dir',))
    if snapshot is None:
        return None
    try:
        if not snapshot.is_file() or snapshot.stat().st_size > _MAX_IMAGE_BYTES:
            return None
        return snapshot.read_bytes()
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Verification flow
# ---------------------------------------------------------------------------

def _crops(box: tuple[float, float, float, float] | None) -> bool:
    """Whether focus_image crops around ``box`` (see its size rule)."""
    return box is not None and max(3.0 * max(box[2] - box[0], box[3] - box[1]), 0.35) < 0.9


def _object_labels(detections: list[dict[str, Any]]) -> list[str]:
    return sorted({str(d.get('label') or '').strip().lower() for d in detections} - {'', 'motion'})


def _check_image(
    image: bytes, detections: list[dict[str, Any]], labels: list[str], settings: dict[str, Any],
    *, describing: bool, camera_id: Any,
) -> tuple[bytes, bool] | None:
    """``(image, close_up)`` for one combined request, or None when one image
    would serve some part worse than separate requests do.

    The image is the close-up around all the checked labels' boxes, as
    verification of a single label uses. Separate requests are kept when
    that union is the whole frame but a label on its own would have had a
    close-up (two small objects at opposite edges), and when an AI tag rule
    needs the whole frame described but verification wants a close-up.
    """
    if not settings.get('focus_crop', True):
        return image, False
    wanted = [d for d in detections if any(_shows_label(d, label) for label in labels)]
    union_crops = _crops(_label_box(wanted, None))
    if not union_crops and any(_crops(_label_box(detections, label)) for label in labels):
        return None
    if not union_crops:
        return image, False
    if describing:
        from app.ai_tag_alerts import camera_has_rules

        if camera_id is not None and camera_has_rules(camera_id):
            return None
    focused = focus_image(image, wanted, None)
    return focused, focused is not image


def _description_record(text: str, tags: list[str], detections: list[dict[str, Any]],
                        settings: dict[str, Any], started: float) -> dict[str, Any]:
    # Tags are stored in the detector's vocabulary ("kitten" -> "cat", see
    # app.label_vocabulary), so they merge with detections in the label
    # filter and can confirm or contradict them. A tag that repeats a real
    # detection label adds nothing: the detection already shows it.
    from app.label_vocabulary import canonical_tag

    detected = {str(d.get('label') or '').strip().lower() for d in detections}
    canonical = list(dict.fromkeys(canonical_tag(tag) for tag in tags))
    return {
        'text': text,
        'tags': [tag for tag in canonical if tag not in detected],
        # Ephemeral: tags-only zone rules must still see model tags that repeat
        # detector labels, in the model's own words and the detector's (a
        # "kitten" rule and a "cat" rule both match). Hidden from display only.
        '_model_tags': list(dict.fromkeys([*tags, *canonical])),
        'model': settings.get('model'),
        'created_at': datetime.now(UTC).isoformat(),
        'latency_ms': int((time.monotonic() - started) * 1000),
    }


def verify_event(
    event: dict[str, Any],
    labels: list[str],
    settings: dict[str, Any],
    *,
    camera_name: str = '',
    verifier: VisionVerifier | None = None,
) -> dict[str, Any]:
    """Ask the model about each label; return the ``ai_verification`` record."""
    record, _description = verify_and_describe_event(event, labels, settings, camera_name=camera_name,
                                                     verifier=verifier)
    record.pop('_model_unavailable', None)
    return record


def verify_and_describe_event(
    event: dict[str, Any],
    labels: list[str],
    settings: dict[str, Any],
    *,
    camera_name: str = '',
    content: str | None = None,
    camera_id: Any = None,
    verifier: VisionVerifier | None = None,
    candidates: dict[str, list[str]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Verify each label and, with ``content``, describe the event.

    ``candidates`` (per label) are what a rejected object may be instead: a
    rejection that names one stores it as the label's ``instead``.

    Returns the ``ai_verification`` record and the description record (as
    describe_event builds it) or None when the event was not described here.
    Whenever it saves a model call (several labels, or a label plus a
    description) the questions go in one request; a label the reply leaves
    unanswered is then asked on its own, and a missing description is left
    to the caller.
    """
    record: dict[str, Any] = {
        'model': settings.get('model'),
        'checked_at': datetime.now(UTC).isoformat(),
        'labels': {},
    }
    started = time.monotonic()
    image = _read_snapshot(event)
    if image is None:
        record.update(status='skipped', reason='No snapshot to check.')
        return record, None
    verifier = verifier or VisionVerifier(settings)
    detections = event.get('detections') or []
    description = None
    # Set once the model could not be asked: later questions in this job
    # would each wait out the same timeout, so they are not asked.
    unavailable, unavailable_error = False, ''
    plan = None
    if len(labels) > 1 or (labels and content):
        plan = _check_image(image, detections, labels, settings, describing=bool(content), camera_id=camera_id)
    if plan is not None:
        try:
            verdicts, described = verifier.check(
                plan[0], labels, camera_name, content=content,
                detected=[label.replace('_', ' ') for label in _object_labels(detections)], close_up=plan[1],
                **({'candidates': candidates} if candidates else {}),
            )
        except VerificationError as exc:
            # The model could not be asked at all: asking again per label
            # would only wait out the same timeout once more.
            verdicts, described = {}, None
            unavailable, unavailable_error = isinstance(exc, ModelUnavailableError), str(exc)[:200]
            for label in labels:
                record['labels'][label] = {'present': None, 'error': str(exc)[:200]}
        except Exception as exc:  # noqa: BLE001 - fail open on anything unexpected
            logger.exception('Combined AI check failed unexpectedly')
            verdicts, described = {}, None
            for label in labels:
                record['labels'][label] = {'present': None, 'error': f'unexpected error: {exc}'[:200]}
        for label, verdict in verdicts.items():
            record['labels'][label] = _label_result(*verdict)
        _note_kinds(record, verifier)
        record['combined'] = True
        if described is not None:
            description = _description_record(*described, detections, settings, started)
    for label in labels:
        if label in record['labels']:
            continue
        if unavailable:
            record['labels'][label] = {'present': None, 'error': unavailable_error}
            continue
        try:
            focused = focus_image(image, detections, label) if settings.get('focus_crop', True) else image
            label_candidates = (candidates or {}).get(label)
            verdict = verifier.ask(focused, label, camera_name,
                                   **({'candidates': label_candidates} if label_candidates else {}))
            record['labels'][label] = _label_result(*verdict)
            _note_kinds(record, verifier)
        except VerificationError as exc:
            record['labels'][label] = {'present': None, 'error': str(exc)[:200]}
            if isinstance(exc, ModelUnavailableError):
                unavailable, unavailable_error = True, str(exc)[:200]
        except Exception as exc:  # noqa: BLE001 - fail open on anything unexpected
            logger.exception('AI verification failed unexpectedly for label %s', label)
            record['labels'][label] = {'present': None, 'error': f'unexpected error: {exc}'[:200]}
    _drop_enclosing_instead(record['labels'])
    record['latency_ms'] = int((time.monotonic() - started) * 1000)
    results = list(record['labels'].values())
    if any(result.get('present') is False for result in results):
        record['status'] = 'filtered'
    elif results and all(result.get('present') is True for result in results):
        record['status'] = 'confirmed'
    elif results and all(result.get('present') is True or result.get('unsure') for result in results):
        record['status'] = 'unsure'
    else:
        record['status'] = 'error'
    if unavailable:
        # Internal: tells the caller not to ask for a description now either.
        record['_model_unavailable'] = True
    return record, description


def _note_kinds(record: dict[str, Any], verifier: Any) -> None:
    """Store which group member a confirmed group label is (see _kinds)."""
    for label, kind in (getattr(verifier, 'last_kinds', None) or {}).items():
        result = record['labels'].get(label)
        if isinstance(result, dict) and result.get('present') is True and kind:
            result['kind'] = kind


def _label_result(present: bool | str, reason: str, instead: str | None = None) -> dict[str, Any]:
    if present == UNSURE:
        # Not a rejection: the alert is delivered, marked as unverified.
        return {'present': None, 'unsure': True, 'reason': reason}
    result: dict[str, Any] = {'present': present, 'reason': reason}
    if instead:
        result['instead'] = instead
    return result


def _unverified_ok(alerts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The alerts that may go out without the model's answer.

    An ``ai_required`` alert exists only because the model was to confirm it
    (the detector read the object as another label, see
    ``app.zone_detection.ai_check_rule_label``), so every fail-open path drops
    it instead of delivering it unverified.
    """
    return [alert for alert in alerts if not alert.get('ai_required')]


def _forward(triggered: list[dict[str, Any]], event_id: int, rules: list[dict[str, Any]] | None) -> None:
    from app.alert_dispatch import deliver_alert_notifications, submit_alert_notification

    if triggered:
        submit_alert_notification(deliver_alert_notifications, triggered, event_id, rules)


def detection_verdicts(answers: dict[str, Any], detections: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per detected label, the AI's verdict from a check's per-label ``answers``.

    An answer for a group (``animal``) applies to every detection in it. A
    confirmation is ``confirmed``, a rejection ``rejected`` (with what the
    object is instead, if named), an unsure answer ``unsure``; errors leave
    the detection unjudged.
    """
    verdicts: dict[str, dict[str, Any]] = {}
    # Detections already judged by an answer about their own label: a group
    # answer (``animal``) must not overwrite it, whatever order the answers
    # came in (previously the last answer won).
    exact: set[str] = set()
    for asked, answer in (answers or {}).items():
        if not isinstance(answer, dict):
            continue
        if answer.get('present') is True:
            status = 'confirmed'
        elif answer.get('present') is False:
            status = 'rejected'
        elif answer.get('unsure'):
            status = 'unsure'
        else:
            continue
        reason = str(answer.get('reason') or '')
        if status == 'rejected' and answer.get('instead'):
            reason = f"looks like {answer['instead']}" + (f': {reason}' if reason else '')
        asked_label = str(asked).strip().lower()
        for detection in detections or []:
            name = str(detection.get('label') or '').strip().lower()
            if not name or name in _UNVERIFIABLE_LABELS or not _shows_label(detection, asked_label):
                continue
            if name == asked_label:
                exact.add(name)
            elif name in exact:
                continue
            verdicts[name] = {'status': status, 'reason': reason}
    return verdicts


def _record(event_id: int, record: dict[str, Any], camera_id: Any = None) -> None:
    try:
        database = _state.database
        if callable(getattr(database, 'set_detection_verdicts', None)):
            event = database.get_event(event_id) or {}
            verdicts = detection_verdicts(record.get('labels') or {}, event.get('detections') or [])
            if verdicts:
                database.set_detection_verdicts(event_id, verdicts, source='verification')
    except Exception:  # noqa: BLE001 - the per-detection verdict is a detail; the event record matters
        logger.warning('Could not store detection verdicts for event %s', event_id, exc_info=True)
    try:
        _state.database.merge_event_metadata(event_id, {'ai_verification': record})
    except Exception as exc:  # noqa: BLE001 - recording the verdict is best effort
        log_ai_diagnostic(
            'ai_verification_store_failed',
            f'Could not store AI verification result for event #{event_id}: {exc}',
            severity='warning', camera_id=camera_id, details={'event_id': event_id},
        )


def describe_event(
    event: dict[str, Any],
    settings: dict[str, Any],
    *,
    camera_name: str = '',
    verifier: VisionVerifier | None = None,
    background: bool = False,
    content: str | None = None,
) -> dict[str, Any]:
    """Caption an event's snapshot. Raises VerificationError when it can't.

    ``content`` is what to write ('tags', 'description' or 'both'); by
    default what the settings give this event (see event_describe_content).

    ``background`` (events nobody is waiting on: describe-all, catch-up,
    backfill) waits up to BACKGROUND_DESCRIBE_TIMEOUT_SECONDS: abandoning a
    slow request does not stop the model working on it, so a short timeout
    only wastes the answer and delays the next request.
    """
    image = _read_snapshot(event)
    if image is None:
        raise VerificationError('no snapshot to describe')
    started = time.monotonic()
    detections = event.get('detections') or []
    labels = _object_labels(detections)
    camera_id = (event.get('metadata') or {}).get('camera_id')
    # A small object (a bird on a wide lawn) is a few pixels once the frame
    # is resized for the model, so describe a close-up with context instead;
    # a large one is described from the whole frame.
    close_up = False
    from app.ai_tag_alerts import camera_has_rules

    tag_rules_active = camera_has_rules(camera_id)
    if labels and settings.get('focus_crop', True) and not tag_rules_active:
        box = _label_box(detections, None)
        if box and max(box[2] - box[0], box[3] - box[1]) <= SMALL_OBJECT_FRACTION:
            crop = focus_image(image, detections, None)
            if crop is not image:
                image, close_up = crop, True
    if verifier is None:
        timeout = None
        if background:
            timeout = max(float(settings.get('timeout_seconds') or 20), BACKGROUND_DESCRIBE_TIMEOUT_SECONDS)
        verifier = VisionVerifier(settings, timeout=timeout, background=background)
    text, tags = verifier.describe(
        image, camera_name, detected=[label.replace('_', ' ') for label in labels], close_up=close_up,
        content=_written_content(content or event_describe_content(event, settings)),
    )
    return _description_record(text, tags, detections, settings, started)


def _describe_and_store(
    event: dict[str, Any], event_id: int, settings: dict[str, Any], camera_name: str,
    *, evaluate_rules: bool = True, background: bool = False, record: dict[str, Any] | None = None,
    content: str | None = None,
) -> str | None:
    """Describe (or store the given ``record``) and run the AI tag rules.

    Returns the description text ('' for a tags-only description), or None
    when the event was not described.
    """
    database = _state.database
    key = (id(database), int(event_id))
    with _description_lock:
        if key in _descriptions_inflight:
            return None
        _descriptions_inflight.add(key)
    try:
        # A queued job/backfill list may contain a stale pre-description row.
        if callable(getattr(database, 'get_event', None)):
            current = database.get_event(event_id)
            if current is None:
                return None
            event = current
        existing = (event.get('metadata') or {}).get('ai_description')
        if isinstance(existing, dict) and (existing.get('text') or existing.get('created_at')):
            return str(existing.get('text') or '')
        return _describe_and_store_claimed(event, event_id, settings, camera_name,
                                           evaluate_rules=evaluate_rules, background=background, record=record,
                                           content=content)
    except Exception:
        logger.exception('AI description job failed for event %s', event_id)
        return None
    finally:
        with _description_lock:
            _descriptions_inflight.discard(key)


def _describe_and_store_claimed(
    event: dict[str, Any], event_id: int, settings: dict[str, Any], camera_name: str,
    *, evaluate_rules: bool = True, background: bool = False, record: dict[str, Any] | None = None,
    content: str | None = None,
) -> str | None:
    """Describe and persist; returns the text, or None (logged) on failure.

    ``evaluate_rules`` runs the zone AI tag alert rules on the result; the
    backfill of past events turns it off so old events never alert.
    ``record`` is a description already made (by the combined alert check).
    """
    camera_id = (event.get('metadata') or {}).get('camera_id')
    try:
        if record is None:
            # With the AI false-positive check on, ask it in this same
            # request: the image is the slow part, so one request instead of
            # two (the checker would otherwise send this snapshot again).
            from app.false_positives import check_with_description, combined_check_applies

            if combined_check_applies({**event, 'id': event_id}):
                record = check_with_description(
                    {**event, 'id': event_id}, settings, background=background,
                    content=_written_content(content or event_describe_content(event, settings)),
                )
        if record is None:
            record = describe_event(event, settings, camera_name=camera_name, background=background,
                                    content=content)
    except VerificationError as exc:
        log_ai_diagnostic(
            'ai_description_unavailable',
            f'AI description unavailable for event #{event_id}: {exc}',
            severity='warning', camera_id=camera_id, details={'event_id': event_id},
        )
        return None
    except Exception:  # noqa: BLE001 - never break notification delivery
        logger.exception('AI description failed unexpectedly for event %s', event_id)
        return None
    model_tags = record.pop('_model_tags', record.get('tags') or [])
    try:
        stored = _state.database.set_event_description(event_id, record)
        if stored is False:
            return None  # event was removed while the model was working
        if record.get('tags'):
            _state.database.add_ai_recording_tags(event_id, record['tags'])
    except Exception as exc:  # noqa: BLE001
        log_ai_diagnostic(
            'ai_description_store_failed',
            f'Could not store AI description for event #{event_id}: {exc}',
            severity='warning', camera_id=camera_id, details={'event_id': event_id},
        )
        return None
    # Tags that contradict a detection (a "cat" tag on a "dog" event) are
    # evidence of a misread: the false-positive check looks at it first.
    try:
        from app.false_positives import note_tag_evidence

        note_tag_evidence(event_id, event, model_tags)
    except Exception:  # noqa: BLE001 - a hint; never break the description path
        logger.warning('Could not weigh AI tags for event %s', event_id, exc_info=True)
    if evaluate_rules:
        from app.ai_tag_alerts import evaluate_event

        evaluate_event(event_id, {**event, 'id': event_id}, {**record, 'tags': model_tags})
    return record['text']


def verify_and_forward(
    triggered: list[dict[str, Any]], event_id: int, rules: list[dict[str, Any]] | None,
    camera_name: str = '', submitted_at: float | None = None, camera_id: Any = None,
    background_clock: float | None = None,
) -> None:
    try:
        _verify_and_forward(triggered, event_id, rules, camera_name, submitted_at, camera_id, background_clock)
    except Exception:
        # Settings/database/model exceptions must not silently discard a job
        # in PostProcessPool. Verification is an optional, fail-open filter.
        logger.exception('AI alert processing failed for event %s; forwarding unverified', event_id)
        _forward(_unverified_ok(triggered), event_id, rules)


def _verify_and_forward(
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None,
    camera_name: str = '',
    submitted_at: float | None = None,
    camera_id: Any = None,
    background_clock: float | None = None,
) -> None:
    """AI-pool job: verify the alerts, describe the event, queue what survives.

    Verification drops alerts the model rejects; the description (when
    enabled) is attached to the surviving alerts so email and push show it.
    Every failure path still forwards the alerts.
    """
    settings = effective_ai_verification_settings()
    labels = labels_to_verify(triggered)
    mode = camera_describe_mode(camera_id, settings) if camera_id is not None else describe_mode(settings)
    if not labels and mode == 'off':
        # Nothing to ask, so nothing is confirmed: an ``ai_required`` alert
        # (deliverable only on the model's yes) must not slip out here when
        # every other path drops it.
        _forward(_unverified_ok(triggered), event_id, rules)
        return
    # A backlog of alerts means they are already late; deliver rather than
    # add more. Time spent behind a background caption is not a backlog: the
    # caption cannot be cut short, and skipping verification for it would
    # only turn its delay into a false alarm.
    max_wait = max(60.0, 3.0 * float(settings.get('timeout_seconds') or 20))
    if submitted_at is not None and _queue_wait(submitted_at, background_clock) > max_wait:
        unverified = _unverified_ok(triggered)
        if labels:
            _record(event_id, {
                'status': 'skipped',
                'reason': ('Verification queue backlog; delivered unverified.' if len(unverified) == len(triggered)
                           else 'Verification queue backlog; alerts that need the AI to confirm them were not sent.'),
                'delivered': bool(unverified),
            }, camera_id=camera_id)
        _forward(unverified, event_id, rules)
        if mode != 'off':
            # Not described now; the catch-up captions it once the model is idle.
            start_description_catch_up()
        return
    try:
        event = _state.database.get_event(event_id) or {}
    except Exception:  # noqa: BLE001
        event = {}
    kept = list(triggered)
    described = None
    model_unavailable = False
    # An event that could not be read is checked against every tag rule.
    alert_content = camera_describe_content(camera_id, settings, alerted=True, event=event or None)
    if labels:
        from app.ai_relabel import relabel_alerts, relabel_candidates

        # Relabels raise alerts through the camera's presence gate, which a
        # job without a camera cannot reach.
        candidates = relabel_candidates(triggered, labels, rules) if camera_id is not None else {}
        # With the false-positive check on, also ask what a rejected object
        # is from every detector class, so this answer settles that check
        # too and the event needs no second request. Only rule labels ever
        # raise a relabelled alert (relabel_alerts matches the zone's rules).
        from app.false_positives import widen_relabel_candidates

        asked_instead = False
        if camera_id is not None:
            candidates, asked_instead = widen_relabel_candidates(candidates, labels)
        record, described = verify_and_describe_event(
            event, labels, settings, camera_name=camera_name,
            content=alert_content if alert_content != 'off' else None, camera_id=camera_id,
            candidates=candidates or None,
        )
        if asked_instead:
            record['asked_instead'] = True
        model_unavailable = bool(record.pop('_model_unavailable', False))
        rejected = {label for label, result in record['labels'].items() if result.get('present') is False}
        kept = [
            alert for alert in triggered
            if not (_is_verifiable(alert) and _verify_label(alert) in rejected)
            # Only the model's yes delivers an alert that needs it: unsure or
            # unanswered is not a confirmation.
            and not (alert.get('ai_required')
                     and (record['labels'].get(_verify_label(alert)) or {}).get('present') is not True)
        ]
        if rejected and candidates:
            kept += relabel_alerts(triggered, record, rules, event, event_id, camera_id)
        # 'filtered' means some label was rejected; whether any alert still
        # went out decides whether the event is described as an alert or as
        # any other event.
        # A group the model confirmed and named (an ``animal`` that is a cat)
        # alerts as what it is, not as the detector's guess ("bird").
        kept = [
            {**alert, 'label': kind, 'detector_label': alert.get('label'),
             'message': str(alert.get('message') or '').replace(str(alert.get('label')), kind, 1)}
            if _is_verifiable(alert) and alert.get('rule_label')
            and (kind := (record['labels'].get(_verify_label(alert)) or {}).get('kind'))
            and kind != alert.get('label')
            else alert
            for alert in kept
        ]
        record['delivered'] = bool(kept)
        _record(event_id, record, camera_id=camera_id)
        if rejected:
            log_ai_diagnostic(
                'ai_verification_filtered',
                'AI verification filtered event #{event_id} ({labels}): {reasons}'.format(
                    event_id=event_id, labels=', '.join(sorted(rejected)),
                    reasons='; '.join(
                        f"{label}: {record['labels'][label].get('reason') or 'not present'}" for label in sorted(rejected)
                    ),
                ),
                camera_id=camera_id,
                details={'event_id': event_id, 'labels': sorted(rejected), 'delivered': bool(kept)},
            )
        if rejected and camera_id is not None:
            _reopen_rejected(camera_id, triggered, kept, event)
        if camera_id is not None:
            _remember_answers(camera_id, triggered, record)
        unsure = sorted(label for label, result in record['labels'].items() if result.get('unsure'))
        if unsure:
            log_ai_diagnostic(
                'ai_verification_unsure',
                'AI verification could not tell for event #{event_id} ({labels}): {reasons}; alert delivered.'.format(
                    event_id=event_id, labels=', '.join(unsure),
                    reasons='; '.join(f"{label}: {record['labels'][label].get('reason') or 'unclear'}" for label in unsure),
                ),
                camera_id=camera_id, details={'event_id': event_id, 'labels': unsure},
            )
        for label, result in record['labels'].items():
            if result.get('error'):
                log_ai_diagnostic(
                    'ai_verification_unavailable',
                    f'AI verification unavailable for event #{event_id} ({label}): {result["error"]}; alert delivered unverified.',
                    severity='warning', camera_id=camera_id,
                    details={'event_id': event_id, 'label': label},
                )
    # An event whose every alert was rejected is described as any other event.
    content = alert_content if kept else camera_describe_content(camera_id, settings, alerted=False,
                                                                 event=event or None)
    if content != 'off' and model_unavailable:
        # The model just failed to answer: asking it to describe now would
        # hold the alert for another timeout. The catch-up describes it later.
        start_description_catch_up()
    elif content != 'off':
        # A description from the combined check is stored as is when it was
        # written for this content; otherwise describe now.
        if content != alert_content:
            described = None
        text = _describe_and_store(event, event_id, settings, camera_name, record=described, content=content)
        if text:
            kept = [{**alert, 'ai_description': text} for alert in kept]
        elif text is None:
            # Usually a timeout during a burst of events: the alert goes out
            # now and the catch-up tags the event once the model is idle.
            start_description_catch_up()
    _forward(kept, event_id, rules)


def _remember_answers(camera_id: Any, triggered: list[dict[str, Any]], record: dict[str, Any]) -> None:
    """Keep what the model said each checked object is on its track.

    The live view and recording track then show the model's label for the
    rest of the visit (a "person" it called a cat is drawn as a cat; an
    ``animal`` it confirmed as a cat is drawn as a cat), and an object it
    already answered for is not checked again. See note_ai_label.
    """
    from app.object_tracking import note_ai_label

    for label, result in (record.get('labels') or {}).items():
        sources = [alert for alert in triggered if _is_verifiable(alert) and _verify_label(alert) == label]
        track_ids = sorted({
            track_id for alert in sources for track_id in alert.get('track_ids') or ()
            if isinstance(track_id, int)
        })
        if not track_ids:
            continue
        answer = None
        if result.get('present') is False:
            answer = result.get('instead') or ('' if any(alert.get('ai_required') for alert in sources) else None)
        elif result.get('present') is True:
            answer = result.get('kind') or (label if any(alert.get('ai_required') for alert in sources) else None)
        if answer is not None:
            try:
                note_ai_label(str(camera_id), track_ids, answer)
            except Exception:  # noqa: BLE001 - display memory only; the verdict is recorded
                logger.debug('Could not remember the AI answer for %s', label, exc_info=True)


def _reopen_rejected(camera_id: Any, triggered: list[dict[str, Any]], kept: list[dict[str, Any]],
                     event: dict[str, Any]) -> None:
    """Give the rejected objects one re-check: their next sighting opens a new
    event instead of being covered by this filtered one."""
    from app.event_presence import reopen_rejected

    def detected(alerts: list[dict[str, Any]]) -> set[str]:
        return {str(alert.get('label') or '').strip().lower() for alert in alerts} - {''}

    # The presence gate counts detected labels, not a group rule's label. A
    # relabelled object is known for what it is, so it is not re-checked.
    relabelled = {str(alert.get('ai_relabel_from') or '') for alert in kept}
    labels = detected([alert for alert in triggered if alert not in kept]) - detected(kept) - relabelled
    try:
        reopened = reopen_rejected(str(camera_id), labels, recording_id=event.get('recording_id'))
    except Exception:  # noqa: BLE001 - the verdict is recorded; a re-check is optional
        logger.exception('Could not reopen rejected labels for event %s', event.get('id'))
        return
    if reopened:
        log_ai_diagnostic(
            'ai_verification_recheck',
            'AI verification will re-check {labels} on their next sighting on camera {camera}'.format(
                labels=', '.join(sorted(reopened)), camera=camera_id,
            ),
            camera_id=camera_id,
            details={'labels': sorted(reopened), 'event_id': event.get('id')},
        )


def describe_only(event_id: int, camera_name: str = '', camera_id: Any = None) -> None:
    """AI-pool job for an event that notifies nobody (other events described for its camera)."""
    settings = effective_ai_verification_settings()
    try:
        event = _state.database.get_event(event_id)
    except Exception:  # noqa: BLE001
        event = None
    if not event or (event.get('metadata') or {}).get('ai_description'):
        return
    if camera_describe_content(camera_id, settings, alerted=False, event=event) == 'off':
        return
    if model_cooling_down():
        # The model just timed out and is still working through it; leave
        # this one to the catch-up instead of queueing behind it.
        start_description_catch_up()
        return
    started = time.monotonic()
    try:
        _describe_and_store(event, event_id, settings, camera_name, background=True)
    finally:
        _add_background_pool_time(time.monotonic() - started)


def submit_event_description(event_id: int, *, camera_id: Any = None, camera_name: str = '',
                             detections: list[dict[str, Any]] | None = None) -> bool:
    """Queue a background description for an event without alerts.

    Only when other events are described for its camera, behind alert work
    (lower priority), and never blocking the live monitor: when the AI pool's
    queue is full the event is left for the catch-up below, which describes
    it once the model is idle. ``detections`` (the event's) let an event in
    no AI tag rule's zone skip the queue when the settings describe nothing.
    """
    settings = effective_ai_verification_settings()
    event = {'detections': detections} if detections is not None else None
    if camera_describe_content(camera_id, settings, alerted=False, event=event) == 'off':
        return False
    from app.postprocess_pool import PRIORITY_BACKGROUND, verification_pool

    queued = verification_pool().submit(
        describe_only, event_id, camera_name, camera_id,
        priority=PRIORITY_BACKGROUND, block=False, label=f'describe-event-{event_id}',
    )
    if not queued:
        start_description_catch_up()
    return queued


# ---------------------------------------------------------------------------
# Catch-up: describe events skipped while the model was busy
# ---------------------------------------------------------------------------

# A burst of events (a car parking, five detections in a second) outruns a
# small model at several seconds per caption, so the AI queue fills and new
# events are skipped. Once that happens, one thread waits for the pool to go
# idle and describes the recent undescribed events, newest first, then exits.
CATCH_UP_WINDOW_HOURS = 3
CATCH_UP_BATCH = 50
# A caught-up event younger than this still runs its AI tag alert rules; an
# older one would alert too late to be useful, as with the backfill.
CATCH_UP_ALERT_MAX_AGE_SECONDS = 120
_catch_up_lock = threading.Lock()
_catch_up_running = False
_catch_up_attempted: set[int] = set()


def start_description_catch_up() -> bool:
    """Start the catch-up thread unless it (or a backfill) is already running."""
    global _catch_up_running
    with _catch_up_lock:
        if _catch_up_running:
            return False
        _catch_up_running = True
    try:
        threading.Thread(target=_run_catch_up, name='ai-description-catch-up', daemon=True).start()
    except Exception:
        with _catch_up_lock:
            _catch_up_running = False
        logger.exception('Could not start AI description catch-up')
        return False
    return True


def _run_catch_up(idle_poll_seconds: float = 1.0) -> None:
    global _catch_up_running
    try:
        while True:
            while _ai_pool_busy() or model_cooling_down() or description_backfill_status().get('running'):
                time.sleep(idle_poll_seconds)
            if not catch_up_once():
                return
    except Exception:  # noqa: BLE001 - a background helper must never crash the app
        logger.exception('AI description catch-up failed')
    finally:
        with _catch_up_lock:
            _catch_up_running = False


def _catch_up_describes(event: dict[str, Any], settings: dict[str, Any]) -> bool:
    return event_describe_content(event, settings) != 'off'


def _undescribed_events(since: str):
    """Every undescribed event since ``since``, newest first, a page at a time.

    Paged so that events the catch-up skips (already tried, or not described
    in their camera's mode) cannot hide older ones behind a full batch.
    """
    before_id = None
    while True:
        page = _state.database.events_without_description(since=since, limit=CATCH_UP_BATCH, before_id=before_id)
        yield from page
        if len(page) < CATCH_UP_BATCH:
            return
        before_id = int(page[-1]['id'])


def catch_up_once() -> bool:
    """Describe the newest skipped event; False when none is left.

    Only events from the last few hours that the settings describe (an
    event counts as an alert when its alert went out, i.e. verification did
    not reject every alert), each tried at most once per process (so an
    event that cannot be described, e.g. a missing snapshot, is not retried
    forever).
    """
    settings = effective_ai_verification_settings()
    since = datetime.now(UTC) - timedelta(hours=CATCH_UP_WINDOW_HOURS)
    for event in _undescribed_events(since.isoformat()):
        event_id = int(event['id'])
        metadata = event.get('metadata') or {}
        if not _catch_up_describes(event, settings):
            continue
        with _catch_up_lock:
            if event_id in _catch_up_attempted:
                continue
            if len(_catch_up_attempted) > 10000:
                _catch_up_attempted.clear()
            _catch_up_attempted.add(event_id)
        from app.utils import _parse_iso_datetime

        created = _parse_iso_datetime(event.get('created_at'))
        age = (datetime.now(UTC) - created).total_seconds() if created else float('inf')
        _describe_and_store(event, event_id, settings, str(metadata.get('camera_name') or ''),
                            evaluate_rules=0 <= age <= CATCH_UP_ALERT_MAX_AGE_SECONDS, background=True)
        return True
    return False


def submit_alert_notification_with_verification(
    triggered: list[dict[str, Any]],
    event_id: int,
    rules: list[dict[str, Any]] | None,
    *,
    camera_id: Any = None,
    camera_name: str = '',
    detections: list[dict[str, Any]] | None = None,
) -> bool:
    """Queue an alert's notifications, via AI verification when it applies.

    Never blocks the caller. When no alert's rule asks for verification and
    the camera's alert events are not described, or the queue is full,
    notifications are queued directly, exactly as without this feature.
    """
    from app.alert_dispatch import deliver_alert_notifications, submit_alert_notification

    try:
        settings = effective_ai_verification_settings()
        # Other-event descriptions alone never hold an alert in the AI queue,
        # nor does an AI tag rule whose zone the event is not in.
        event = {'detections': detections} if detections is not None else None
        needs_ai = bool(labels_to_verify(triggered)
                        or camera_describe_content(camera_id, settings, alerted=True, event=event) != 'off')
    except Exception:
        logger.exception('AI settings unavailable; forwarding event %s unverified', event_id)
        unverified = _unverified_ok(triggered)
        return bool(unverified) and submit_alert_notification(deliver_alert_notifications, unverified, event_id, rules)
    if needs_ai:
        from app.postprocess_pool import PRIORITY_CLIP, verification_pool

        # Alert jobs run ahead of background describe-only jobs.
        try:
            accepted = verification_pool().submit(
                verify_and_forward, list(triggered), event_id, rules, camera_name, time.monotonic(), camera_id,
                _background_pool_clock(),
                priority=PRIORITY_CLIP, block=False, label=f'verify-event-{event_id}',
            )
        except Exception:
            logger.exception('AI queue unavailable for event %s; forwarding unverified', event_id)
            accepted = False
        if accepted:
            return True
        log_ai_diagnostic(
            'ai_verification_queue_full',
            f'AI verification queue full; delivering event #{event_id} notification unverified',
            severity='warning', camera_id=camera_id, details={'event_id': event_id},
        )
        if describes_camera(camera_id, settings):
            start_description_catch_up()
        unverified = _unverified_ok(triggered)
        if len(unverified) < len(triggered):
            _record(event_id, {
                'status': 'skipped', 'delivered': bool(unverified),
                'reason': 'Verification queue full; alerts that need the AI to confirm them were not sent.',
            }, camera_id=camera_id)
        triggered = unverified
        if not triggered:
            return False
        return submit_alert_notification(deliver_alert_notifications, triggered, event_id, rules)
    # No AI work: an ``ai_required`` alert has nothing that could confirm it.
    triggered = _unverified_ok(triggered)
    return bool(triggered) and submit_alert_notification(deliver_alert_notifications, triggered, event_id, rules)


def run_connection_test(settings: dict[str, Any], *, event_id: int | None = None) -> dict[str, Any]:
    """Check the server and model, and optionally verify a stored event.

    Raises VerificationError with a user-facing message on failure.
    """
    verifier = VisionVerifier(settings)
    result: dict[str, Any] = {'ok': True, 'model': settings.get('model')}
    try:
        models = verifier.list_models()
    except VerificationError:
        models = []  # /models is optional on some servers; the chat call decides
    result['model_listed'] = (settings.get('model') in models) if models else None
    event = None
    if event_id is not None:
        event = _state.database.get_event(int(event_id))
        if event is None:
            raise VerificationError(f'event {event_id} not found')
    else:
        event = _latest_object_event()
    if event is None:
        # No stored object event yet: prove the model answers at all.
        started = time.monotonic()
        verifier.chat([{'role': 'user', 'content': 'Reply with the single word OK.'}], max_tokens=5)
        result['latency_ms'] = int((time.monotonic() - started) * 1000)
        result['message'] = 'No object event with a snapshot exists yet, so only a text reply was tested.'
        return result
    labels = sorted({
        str(detection.get('label') or '').strip().lower()
        for detection in event.get('detections') or []
        if str(detection.get('label') or '').strip().lower() not in _UNVERIFIABLE_LABELS
    })[:MAX_LABELS_PER_EVENT] or ['person']
    record = verify_event(event, labels, settings,
                          camera_name=str((event.get('metadata') or {}).get('camera_name') or ''),
                          verifier=verifier)
    if record['status'] == 'skipped':
        raise VerificationError(record.get('reason') or 'No usable snapshot was tested.')
    errors = [value['error'] for value in record['labels'].values() if value.get('error')]
    if errors and record['status'] == 'error':
        raise VerificationError(errors[0])
    result.update(event_id=event.get('id'), verification=record, latency_ms=record.get('latency_ms'))
    if verifier.last_image:
        # What the model was shown (the close-up, when one was used), so the
        # admin can see whether the crop and size suit the camera.
        result['image'] = 'data:image/jpeg;base64,' + base64.b64encode(verifier.last_image).decode('ascii')
    return result


def verification_stats(days: int = 7) -> dict[str, Any]:
    """Verdict counts and model health for the AI page's overview card."""
    since = (datetime.now(UTC) - timedelta(days=max(1, int(days)))).isoformat()
    stats = _state.database.ai_verification_stats(since)
    statuses = stats.get('statuses') or {}
    return {
        'days': int(days),
        'confirmed': int(statuses.get('confirmed', 0)),
        'filtered': int(statuses.get('filtered', 0)),
        'stopped': int(stats.get('stopped') or 0),
        'unverified': sum(int(statuses.get(key, 0)) for key in ('error', 'skipped', 'unsure')),
        'unsure': int(statuses.get('unsure', 0)),
        'avg_latency_ms': stats.get('avg_latency_ms'),
        'health': model_health(),
    }


def _latest_object_event() -> dict[str, Any] | None:
    try:
        events = _state.database.search_events(limit=50)
    except Exception:  # noqa: BLE001
        return None
    for event in events or []:
        if not event.get('snapshot_path'):
            continue
        labels = {str(d.get('label') or '').strip().lower() for d in event.get('detections') or []}
        if labels - _UNVERIFIABLE_LABELS:
            return event
    return None


# ---------------------------------------------------------------------------
# Backfill: describe events recorded before descriptions were enabled
# ---------------------------------------------------------------------------

MAX_BACKFILL_EVENTS = 500
_backfill_lock = threading.Lock()
_backfill_state: dict[str, Any] = {'running': False, 'total': 0, 'done': 0, 'failed': 0,
                                   'started_at': None, 'finished_at': None}


def description_backfill_status() -> dict[str, Any]:
    with _backfill_lock:
        return dict(_backfill_state)


def start_description_backfill(hours: int, *, limit: int = MAX_BACKFILL_EVENTS) -> dict[str, Any]:
    """Describe up to ``limit`` undescribed events from the last ``hours``.

    Runs on its own thread, one event at a time, and waits whenever the AI
    pool has live work so alerts are never delayed. Stops when descriptions
    are switched off. Returns the status (``running`` is False if nothing to do).
    """
    settings = effective_ai_verification_settings()
    if describe_mode(settings) == 'off':
        raise VerificationError('turn on event descriptions first')
    since = (datetime.now(UTC) - timedelta(hours=max(1, int(hours)))).isoformat()
    with _backfill_lock:
        if _backfill_state['running']:
            return dict(_backfill_state)
        wanted = max(1, min(int(limit), MAX_BACKFILL_EVENTS))
        events = []
        for event in _undescribed_events(since):
            if not _catch_up_describes(event, settings):
                continue
            events.append(event)
            if len(events) >= wanted:
                break
        _backfill_state.update(running=bool(events), total=len(events), done=0, failed=0,
                               started_at=datetime.now(UTC).isoformat(), finished_at=None)
        if not events:
            _backfill_state['finished_at'] = _backfill_state['started_at']
            return dict(_backfill_state)
    try:
        threading.Thread(target=_run_backfill, args=(events,), name='ai-description-backfill', daemon=True).start()
    except Exception as exc:
        with _backfill_lock:
            _backfill_state.update(running=False, finished_at=datetime.now(UTC).isoformat())
        raise VerificationError('could not start description backfill') from exc
    return description_backfill_status()


def _ai_pool_busy() -> bool:
    import app.postprocess_pool as pools

    with pools._pool_lock:
        pool = pools._verification_pool
    if pool is None:
        return False
    stats = pool.stats()
    return bool(stats.get('pending') or stats.get('inflight'))


def _run_backfill(events: list[dict[str, Any]]) -> None:
    try:
        for event in events:
            while _ai_pool_busy() or model_cooling_down():
                time.sleep(0.5)
            settings = effective_ai_verification_settings()
            if describe_mode(settings) == 'off':
                break
            if not _catch_up_describes(event, settings):
                continue
            camera_name = str((event.get('metadata') or {}).get('camera_name') or '')
            text = _describe_and_store(event, int(event['id']), settings, camera_name, evaluate_rules=False,
                                       background=True)
            with _backfill_lock:
                _backfill_state['done' if text is not None else 'failed'] += 1
    finally:
        with _backfill_lock:
            _backfill_state.update(running=False, finished_at=datetime.now(UTC).isoformat())
