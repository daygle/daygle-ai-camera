"""SQL fragments shared by the Events, Snapshots and Recordings list queries.

The three library pages share one filter bar (web/library_filters.js), so the
filters that bar sends - a keyword search, a camera, a time window - must mean
the same thing against every list. Keeping the SQL here stops the three
queries from drifting apart.

Every helper returns ``(sql, params)`` with ``?`` placeholders; callers AND the
SQL into their own ``WHERE`` clause.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

# A keyword query is split on whitespace and every word must match (AND), so
# "red car driveway" narrows rather than widens. The cap bounds the SQL a
# single request can build.
MAX_QUERY_WORDS = 8

# Event metadata fields a keyword can hit: camera, the sound class, the AI
# write-up and its tags, and recognised face names. Matching named JSON paths
# (not the raw metadata blob) keeps a word like "camera" from matching every
# row through the "camera_id" key itself.
_EVENT_METADATA_PATHS = (
    '$.camera_name',
    '$.camera_id',
    '$.label',
    '$.class_label',
    '$.ai_description.text',
    '$.ai_description.tags',
    '$.face_identities',
)


def query_words(query: str | None) -> list[str]:
    """Lower-cased search words from a free-text query, capped."""
    words = [word for word in str(query or '').strip().lower().split() if word]
    return words[:MAX_QUERY_WORDS]


def _like_pattern(word: str) -> str:
    escaped = word.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return f'%{escaped}%'


def _id_match(alias: str, word: str) -> tuple[str, list[Any]]:
    """SQL true when ``word`` is row ``alias``'s id as the pages show it:
    ``117582`` or ``#117582``. Exact, so ``12`` does not list every id with a
    12 in it. False for a word that is no id (or too long for SQLite)."""
    digits = word.removeprefix('#')
    if not (digits.isascii() and digits.isdigit() and len(digits) <= 18):
        return '0', []
    return f'{alias}.id = ?', [int(digits)]


def event_word_match(alias: str, word: str) -> tuple[str, list[Any]]:
    """SQL true when event ``alias`` mentions ``word`` anywhere searchable:
    its id, a detection label or zone, the event source, or a metadata field
    above."""
    pattern = _like_pattern(word)
    metadata_clauses = [
        f"lower(COALESCE(json_extract({alias}.metadata, '{path}'), '')) LIKE ? ESCAPE '\\'"
        for path in _EVENT_METADATA_PATHS
    ]
    # CASE (not AND) guarantees json_extract never runs on a malformed blob,
    # which would raise and fail the whole list request.
    id_sql, id_params = _id_match(alias, word)
    clauses = [
        id_sql,
        f"(CASE WHEN json_valid({alias}.metadata) THEN ({' OR '.join(metadata_clauses)}) ELSE 0 END)",
        f"lower(COALESCE({alias}.source, '')) LIKE ? ESCAPE '\\'",
        f'EXISTS (SELECT 1 FROM detections dq WHERE dq.event_id = {alias}.id AND '
        "(lower(dq.label) LIKE ? ESCAPE '\\' OR lower(COALESCE(dq.zone_name, '')) LIKE ? ESCAPE '\\'))",
    ]
    return '(' + ' OR '.join(clauses) + ')', [*id_params, *[pattern] * (len(metadata_clauses) + 3)]


def event_query_condition(alias: str, query: str | None) -> tuple[str, list[Any]] | None:
    """Every word of ``query`` must match event ``alias``; None for no query."""
    words = query_words(query)
    if not words:
        return None
    parts: list[str] = []
    params: list[Any] = []
    for word in words:
        sql, word_params = event_word_match(alias, word)
        parts.append(sql)
        params.extend(word_params)
    return '(' + ' AND '.join(parts) + ')', params


def recording_query_condition(alias: str, query: str | None) -> tuple[str, list[Any]] | None:
    """Every word of ``query`` must match recording ``alias``: its id, camera,
    trigger, a detection or AI label, or any event linked to the clip."""
    words = query_words(query)
    if not words:
        return None
    parts: list[str] = []
    params: list[Any] = []
    for word in words:
        pattern = _like_pattern(word)
        event_sql, event_params = event_word_match('eq', word)
        id_sql, id_params = _id_match(alias, word)
        parts.append(
            '('
            f'{id_sql} OR '
            f"lower(COALESCE({alias}.camera_id, '')) LIKE ? ESCAPE '\\'"
            f" OR lower(COALESCE({alias}.trigger_label, '')) LIKE ? ESCAPE '\\'"
            f" OR EXISTS (SELECT 1 FROM recording_labels rlq WHERE rlq.recording_id = {alias}.id"
            " AND lower(rlq.label) LIKE ? ESCAPE '\\')"
            f' OR EXISTS (SELECT 1 FROM events eq WHERE (eq.id = {alias}.event_id OR eq.recording_id = {alias}.id)'
            f' AND {event_sql})'
            ')'
        )
        params.extend([*id_params, pattern, pattern, pattern, *event_params])
    return '(' + ' AND '.join(parts) + ')', params


def event_camera_condition(alias: str, camera_id: str | None) -> tuple[str, list[Any]] | None:
    """Events carry their camera in metadata; match the configured id."""
    if not camera_id:
        return None
    return (
        f"(CASE WHEN json_valid({alias}.metadata) THEN json_extract({alias}.metadata, '$.camera_id') END) = ?",
        [str(camera_id)],
    )


def event_alerted_condition(alias: str) -> str:
    return f'EXISTS (SELECT 1 FROM alert_history ah WHERE ah.event_id = {alias}.id)'


# The Events page's AI Check filter: the AI verification verdict stored in
# event metadata (app.ai_verification). 'unverified' is every alert that went
# out without a verdict: the model errored, was unsure, or was skipped.
AI_CHECK_STATUSES = {
    'filtered': ('filtered',),
    'confirmed': ('confirmed',),
    'unverified': ('error', 'skipped', 'unsure'),
}


# AI Check values over the per-detection verdict (detections.ai_status, see
# app.db.false_positives) rather than the alert verification record: an event
# whose object the AI confirmed (or reclassified to what it really is), or
# one where it rejected a detected object.
DETECTION_AI_CHECKS: dict[str, tuple[str, ...]] = {
    'object_confirmed': ('confirmed', 'reclassified'),
    'object_rejected': ('rejected',),
}


def event_ai_check_condition(alias: str, ai_check: str | None) -> tuple[str, list[Any]] | None:
    detection_statuses = DETECTION_AI_CHECKS.get(str(ai_check or '').strip().lower())
    if detection_statuses:
        placeholders = ', '.join('?' for _ in detection_statuses)
        return (
            f'EXISTS (SELECT 1 FROM detections dai WHERE dai.event_id = {alias}.id '
            f'AND dai.ai_status IN ({placeholders}))',
            list(detection_statuses),
        )
    statuses = AI_CHECK_STATUSES.get(str(ai_check or '').strip().lower())
    if not statuses:
        return None
    status = f"json_extract({_safe_metadata(alias)}, '$.ai_verification.status')"
    return f"{status} IN ({', '.join('?' for _ in statuses)})", list(statuses)


def _safe_metadata(alias: str) -> str:
    """The event's metadata, or an empty object when the blob is malformed,
    so json_each / json_extract over it can never raise."""
    return f"(CASE WHEN json_valid({alias}.metadata) THEN {alias}.metadata ELSE '{{}}' END)"


# One row of a ``json_each`` over the recognised people, aliased ``fp``. An entry
# that is no object (hand-edited or restored data) counts as empty: json_extract
# on it would fail the whole request.
_FACE_ENTRY = "(CASE WHEN fp.type = 'object' THEN fp.value ELSE '{}' END)"


def event_face_condition(alias: str, face: str | None) -> tuple[str, list[Any]] | None:
    """Match the Face filter values the UI sends (see matchesFaceFilter in
    web/utils.js): ``any``, ``unknown``, ``id:<person_id>`` or ``name:<lower>``."""
    value = str(face or '').strip()
    if not value:
        return None
    metadata = _safe_metadata(alias)
    people = f"json_each({metadata}, '$.face_identities.people')"
    unknown = f"COALESCE(CAST(json_extract({metadata}, '$.face_identities.unknown') AS INTEGER), 0) > 0"
    if value == 'any':
        return f'({unknown} OR EXISTS (SELECT 1 FROM {people}))', []
    if value == 'unknown':
        return unknown, []
    if value.startswith('id:'):
        return (
            f"EXISTS (SELECT 1 FROM {people} fp WHERE CAST(json_extract({_FACE_ENTRY}, '$.person_id') AS TEXT) = ?)",
            [value[3:]],
        )
    if value.startswith('name:'):
        return (
            f"EXISTS (SELECT 1 FROM {people} fp WHERE json_extract({_FACE_ENTRY}, '$.person_id') IS NULL"
            f" AND lower(trim(COALESCE(json_extract({_FACE_ENTRY}, '$.name'), ''))) = ?)",
            [value[5:].strip().lower()],
        )
    # Unknown token: match nothing rather than silently ignoring the filter.
    return '0', []


def recording_face_condition(alias: str, face: str | None) -> tuple[str, list[Any]] | None:
    """A recording matches when any event linked to the clip matches."""
    inner = event_face_condition('ef', face)
    if inner is None:
        return None
    return (
        f'EXISTS (SELECT 1 FROM events ef WHERE (ef.id = {alias}.event_id OR ef.recording_id = {alias}.id)'
        f' AND {inner[0]})',
        inner[1],
    )


def _ai_tags(alias: str) -> str:
    """The tags the AI model gave event ``alias``, one row each as ``value``."""
    return f"json_each({_safe_metadata(alias)}, '$.ai_description.tags')"


def event_ai_tag_condition(alias: str, tag: str | None) -> tuple[str, list[Any]] | None:
    """Events the AI model gave ``tag``, whatever the detector called them."""
    value = str(tag or '').strip().lower()
    if not value:
        return None
    return f'EXISTS (SELECT 1 FROM {_ai_tags(alias)} ft WHERE lower(trim(ft.value)) = ?)', [value]


def recording_ai_tag_condition(alias: str, tag: str | None) -> tuple[str, list[Any]] | None:
    """A recording matches when any event linked to the clip has the tag.

    Its own AI labels count too, which outlive the event. They can't be used
    alone: a tag that names a detected object is stored as the detection only.
    """
    inner = event_ai_tag_condition('et', tag)
    if inner is None:
        return None
    return (
        f"(EXISTS (SELECT 1 FROM recording_labels rlt WHERE rlt.recording_id = {alias}.id"
        " AND rlt.source = 'ai' AND rlt.label = ?)"
        f' OR EXISTS (SELECT 1 FROM events et WHERE (et.id = {alias}.event_id OR et.recording_id = {alias}.id)'
        f' AND {inner[0]}))',
        [*inner[1], *inner[1]],
    )


def ai_tag_facet_rows(db, kind: str, scope_sql: str, params: list[Any]) -> list[dict[str, Any]]:
    """Count the rows each AI tag matches, by the same rule as the filter.

    ``scope_sql`` selects the page's recording ids for ``recordings``, else its
    event ids.
    """
    if kind == 'recordings':
        source = f'''SELECT rl.recording_id AS item, rl.label AS tag FROM recording_labels rl
                     WHERE rl.source = 'ai' AND rl.recording_id IN ({scope_sql})
                     UNION ALL SELECT te.recording_id, ft.value FROM events te, {_ai_tags('te')} ft
                     WHERE te.recording_id IN ({scope_sql})
                     UNION ALL SELECT tr.id, ft.value FROM recordings tr JOIN events te ON te.id = tr.event_id, {_ai_tags('te')} ft
                     WHERE tr.id IN ({scope_sql})'''
        params = [*params, *params, *params]
    else:
        source = f'SELECT te.id AS item, ft.value AS tag FROM events te, {_ai_tags("te")} ft WHERE te.id IN ({scope_sql})'
    rows = db.execute(
        f'''SELECT lower(trim(tag)) AS value, COUNT(DISTINCT item) AS count FROM ({source})
            GROUP BY lower(trim(tag)) ORDER BY 1''',
        params,
    ).fetchall()
    return [{'value': str(row['value']), 'count': int(row['count'] or 0)} for row in rows if row['value']]


def label_group_facet_rows(
    db,
    groups: Mapping[str, Collection[str]] | None,
    present_labels: Iterable[Any],
    table: str,
    id_column: str,
    scope_sql: str,
    params: list[Any],
) -> list[dict[str, Any]]:
    """Count the rows showing any member of each object group.

    ``table``/``id_column`` name the label table of the page (``detections`` by
    ``event_id``, ``recording_labels`` by ``recording_id``). A row with a cat and
    a dog counts once for a group holding both, so member counts can't just be
    added up. Only members in ``present_labels`` are looked up; a group with
    none of them is left out. AI tags are not detections, so they never count.
    """
    present = {str(label or '') for label in present_labels}
    pairs = [
        (name, member)
        for name, members in (groups or {}).items()
        for member in sorted(members) if member in present
    ]
    if not pairs:
        return []
    values = ','.join(['(?, ?)'] * len(pairs))
    detected = " AND item.source != 'ai'" if table == 'recording_labels' else ''
    rows = db.execute(
        f'''WITH wanted(name, label) AS (VALUES {values})
            SELECT wanted.name AS name, COUNT(DISTINCT item.{id_column}) AS count
            FROM {table} item JOIN wanted ON wanted.label = item.label
            WHERE item.{id_column} IN ({scope_sql}){detected}
            GROUP BY wanted.name ORDER BY wanted.name''',
        [*(value for pair in pairs for value in pair), *params],
    ).fetchall()
    return [{'value': str(row['name']), 'count': int(row['count'] or 0)} for row in rows]


def face_facet_rows(db, event_scope_sql: str, params: list[Any]) -> dict[str, Any]:
    """Count recognised people, unknown faces and any-face rows across the
    events selected by ``event_scope_sql`` (a SELECT of event ids)."""
    people_rows = db.execute(
        f'''SELECT json_extract({_FACE_ENTRY}, '$.person_id') AS person_id,
                   trim(COALESCE(json_extract({_FACE_ENTRY}, '$.name'), '')) AS name,
                   COUNT(DISTINCT fe.id) AS count
            FROM events fe, json_each({_safe_metadata('fe')}, '$.face_identities.people') fp
            WHERE fe.id IN ({event_scope_sql})
            GROUP BY person_id, CASE WHEN person_id IS NULL THEN lower(name) END''',
        params,
    ).fetchall()
    unknown_row = db.execute(
        f'''SELECT COUNT(*) AS count FROM events fe WHERE fe.id IN ({event_scope_sql})
            AND COALESCE(CAST(json_extract({_safe_metadata('fe')}, '$.face_identities.unknown') AS INTEGER), 0) > 0''',
        params,
    ).fetchone()
    people: dict[str, dict[str, Any]] = {}
    for row in people_rows:
        name = str(row['name'] or '').strip()
        if row['person_id'] is not None:
            key = f"id:{row['person_id']}"
        elif name:
            key = f'name:{name.lower()}'
        else:
            continue
        entry = people.setdefault(key, {'value': key, 'name': name or 'Unknown person', 'count': 0})
        entry['count'] += int(row['count'] or 0)
        if name and entry['name'] == 'Unknown person':
            entry['name'] = name
    return {
        'people': sorted(people.values(), key=lambda item: item['name'].lower()),
        'unknown': int(unknown_row['count'] or 0) if unknown_row else 0,
    }
