"""Prompts and reply parsing for AI alert verification.

Extracted from ``app/ai_verification.py``. This module owns the words sent to the
vision model (the alert check and the event description) and the parsing of what
comes back, including the two errors raised when a reply cannot be used. It has
no dependency on the rest of ``app.ai_verification``, so the caller imports the
names back and every ``app.ai_verification.<name>`` reference keeps working.
"""
from __future__ import annotations

import json
import re
from typing import Any


DESCRIBE_CONTENTS = ('off', 'tags', 'description', 'both')

MAX_DESCRIPTION_CHARS = 300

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

# Vehicles a person- or animal-sized box sits *inside* rather than *is*. A
# rejected person box on a car seat came back "instead: car" (the close-up is
# mostly car interior), and the event was reclassified as a car at the
# person's score. Bicycles and motorcycles are left out: a parked bike really
# can be read as a person.
_ENCLOSING_VEHICLES = frozenset({'car', 'truck', 'bus'})


class VerificationError(RuntimeError):
    """The model could not produce a usable verdict."""


class ModelUnavailableError(VerificationError):
    """The model could not be asked at all (unreachable, timed out, busy).

    Unlike a reply that could not be parsed, asking again at once would only
    wait out the same timeout, so the alert path stops asking and delivers.
    """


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


def _instead_clause(candidates: list[str] | None) -> str:
    """The relabel question: what a rejected object really is, from ``candidates``."""
    if not candidates:
        return ''
    names = ', '.join(f'"{name}"' for name in candidates)
    return (f'"instead": when it is not real, the thing the detector actually mistook for it, when that '
            f'thing is clearly one of {names}: that name exactly; otherwise "none". Name the mistaken thing '
            'itself, never something larger it is part of or inside: a seat or headrest inside a car is '
            'not a car, so answer "none" for it. ')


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
