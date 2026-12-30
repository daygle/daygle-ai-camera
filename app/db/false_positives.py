"""False-positive marking for events, snapshots and recordings.

An event is a false positive when what it detected was not really there (a
shadow read as a person, a bush read as a dog). Each event row carries:

* ``false_positive``: NULL (not judged yet), 1 (false positive) or 0 (real);
* ``false_positive_by``: who decided, ``'ai'`` (the background check in
  app.false_positives) or ``'user'`` (marked on the Events, Snapshots or
  Recordings page);
* ``false_positive_at`` and ``false_positive_reason``;
* ``false_positive_user`` and ``false_positive_role``: for a mark by hand,
  the username and their role then (``admin`` or ``viewer``). Marks from
  before roles were stored count as an admin's (only admins could mark).

A user's decision always wins: the AI only ever writes rows that are still
unjudged, so un-marking an AI false positive sticks.

Snapshots are events, so they use the event columns directly. A recording
spans many events, so it has no column of its own: it is a false positive
when at least one linked event is a false positive and no linked event says
otherwise (see :func:`recording_false_positive_status`, and
:func:`recording_false_positive_condition` for the same rule in SQL).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from app.db.batching import batched as _batched
from app.detection_status import GENERIC_TRIGGER_LABELS
from app.utils import _normalize_iso_to_utc, parse_json_object

FALSE_POSITIVE_SOURCES = ('ai', 'user')
# A detection's AI verdict (detections.ai_status).
DETECTION_VERDICTS = ('confirmed', 'rejected', 'reclassified', 'unsure')
MAX_REASON_CHARS = 300

# Detection labels that are not objects: an unjudged event with only these
# (a motion blip inside a clip) never stops its recording counting as a
# false positive. Anything else (an object, a face, a sound) has to be judged.
_NON_OBJECT_LABELS = tuple(sorted(GENERIC_TRIGGER_LABELS - {''}))
_NON_OBJECT_SQL = ', '.join(f"'{label}'" for label in _NON_OBJECT_LABELS)

# Recordings an event belongs to (the same two direct links the retention
# purge uses).
_LINK = '(e.recording_id = {r}.id OR {r}.event_id = e.id)'


def _counts_sql(alias: str, include_ai: bool, include_viewers: bool = True) -> str:
    """SQL true when event ``alias`` counts as a false positive."""
    sql = f'COALESCE({alias}.false_positive, 0) = 1'
    if not include_ai:
        sql += f" AND {alias}.false_positive_by = 'user'"
    if not include_viewers:
        sql += f" AND NOT ({alias}.false_positive_by = 'user' AND COALESCE({alias}.false_positive_role, '') = 'viewer')"
    return f'({sql})'


def _needs_judging_sql(alias: str) -> str:
    """SQL true when an unjudged event ``alias`` keeps its recording real:
    it alerted, is a sound, or detected something other than motion."""
    return (
        f"({alias}.alert_triggered = 1 OR {alias}.source = 'sound' OR EXISTS ("
        f'SELECT 1 FROM detections dfp WHERE dfp.event_id = {alias}.id '
        f"AND lower(dfp.label) NOT IN ({_NON_OBJECT_SQL})))"
    )


def event_false_positive_condition(alias: str, mode: str | None) -> tuple[str, list[Any]] | None:
    """List filter for events/snapshots: ``only`` false positives, or ``hide`` them."""
    if mode == 'only':
        return _counts_sql(alias, True), []
    if mode == 'hide':
        return f'COALESCE({alias}.false_positive, 0) != 1', []
    return None


def recording_false_positive_condition(alias: str, *, include_ai: bool = True, include_viewers: bool = True) -> str:
    """SQL true when recording ``alias`` is a false positive.

    At least one linked event counts as a false positive, and no linked
    event is real, a false positive that does not count (an AI's with
    ``include_ai`` off, a viewer's with ``include_viewers`` off), or unjudged
    but needing a judgement.
    """
    link = _LINK.format(r=alias)
    counts = _counts_sql('e', include_ai, include_viewers)
    blocking = f'(e.false_positive IS NOT NULL OR {_needs_judging_sql("e")})'
    return (
        f'(EXISTS (SELECT 1 FROM events e WHERE {link} AND {counts}) '
        f'AND NOT EXISTS (SELECT 1 FROM events e WHERE {link} AND NOT {counts} AND {blocking}))'
    )


def recording_false_positive_filter(alias: str, mode: str | None) -> tuple[str, list[Any]] | None:
    """List filter for recordings: ``only`` false positives, or ``hide`` them."""
    if mode == 'only':
        return recording_false_positive_condition(alias), []
    if mode == 'hide':
        return f'NOT {recording_false_positive_condition(alias)}', []
    return None


def _event_needs_judging(event: dict[str, Any], detections: list[dict[str, Any]] | None) -> bool:
    if event.get('alert_triggered') or str(event.get('source') or '') == 'sound':
        return True
    return any(
        str(detection.get('label') or '').strip().lower() not in GENERIC_TRIGGER_LABELS
        for detection in detections or []
    )


def _viewer_mark(event: dict[str, Any]) -> bool:
    return event.get('false_positive_by') == 'user' and event.get('false_positive_role') == 'viewer'


def recording_false_positive_status(
    events: list[dict[str, Any]], *, include_ai: bool = True, include_viewers: bool = True,
) -> dict[str, Any] | None:
    """``{'by': 'user'|'ai'|'mixed', 'reason': ..., 'users': [...]}`` (who marked
    it by hand) when the recording whose
    linked ``events`` (each with its ``detections``) these are is a false
    positive, else None. Python twin of recording_false_positive_condition."""
    counted: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for event in events or []:
        key = event.get('id')
        if key in seen:
            continue
        seen.add(key)
        value = event.get('false_positive')
        counts = (value == 1 and (include_ai or event.get('false_positive_by') == 'user')
                  and (include_viewers or not _viewer_mark(event)))
        if counts:
            counted.append(event)
        elif value is not None or _event_needs_judging(event, event.get('detections')):
            return None
    if not counted:
        return None
    sources = {str(event.get('false_positive_by') or 'user') for event in counted}
    by = sources.pop() if len(sources) == 1 else 'mixed'
    reason = next((str(event.get('false_positive_reason')) for event in counted
                   if event.get('false_positive_reason')), '')
    users = sorted({str(event['false_positive_user']) for event in counted
                    if event.get('false_positive_by') == 'user' and event.get('false_positive_user')})
    return {'by': by, 'reason': reason, 'users': users}


def _clean_reason(reason: str | None) -> str | None:
    text = ' '.join(str(reason or '').split())[:MAX_REASON_CHARS]
    return text or None


_DECISION_COLUMNS = ('false_positive = ?, false_positive_by = ?, false_positive_at = ?, '
                     'false_positive_reason = ?, false_positive_user = ?, false_positive_role = ?')


def _decision_params(value: bool | None, by: str, at: str | None, reason: str | None,
                     user: str | None, role: str | None) -> list[Any]:
    """Values for _DECISION_COLUMNS; who marked it is kept for marks by hand only."""
    if value is None:
        return [None] * 6
    by_hand = by == 'user'
    return [int(bool(value)), by, _normalize_iso_to_utc(at) if at else None, _clean_reason(reason),
            (str(user)[:150] or None) if by_hand and user else None,
            str(role) if by_hand and role in ('admin', 'viewer') else None]


def _rows_to_events(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    events = []
    for row in rows:
        event = dict(row)
        event['metadata'] = parse_json_object(event.get('metadata'))
        events.append(event)
    return events


class FalsePositivesMixin:
    """Mark, find and purge false positives (see the module docstring)."""

    @staticmethod
    def reopen_unasked_ai_false_positives(db: sqlite3.Connection) -> int:
        """Return AI false positives judged without the relabel question to undecided.

        Early AI checks only asked "is it really a <label>?", so a cat the
        detector read as a dog was marked a false positive and could be
        purged. Those verdicts (no ``asked_instead`` on their check record)
        are cleared: an undecided object event is never purged, and recent
        ones are checked again with the question. Users' marks are kept.
        Idempotent; runs on every ``init()``.
        """
        cursor = db.execute(
            """UPDATE events
               SET false_positive = NULL, false_positive_by = NULL,
                   false_positive_at = NULL, false_positive_reason = NULL
               WHERE false_positive = 1 AND false_positive_by = 'ai'
                 AND (CASE WHEN json_valid(metadata)
                      THEN json_extract(metadata, '$.ai_false_positive_check.asked_instead')
                      ELSE NULL END) IS NULL"""
        )
        return int(cursor.rowcount)

    def ai_judged_detections(self, since: str) -> list[dict[str, Any]]:
        """Detections the AI confirmed or rejected since ``since``, with their
        camera, label, zone and confidence (app.ai_insights)."""
        since = _normalize_iso_to_utc(since) or since
        with self.connect() as db:
            rows = db.execute(
                """SELECT d.label, d.confidence, d.zone_name, d.ai_status,
                          d.x, d.y, d.width, d.height, e.id AS event_id, e.created_at,
                          CASE WHEN json_valid(e.metadata)
                               THEN CAST(json_extract(e.metadata, '$.camera_id') AS TEXT) END AS camera_id
                   FROM detections d JOIN events e ON e.id = d.event_id
                   WHERE e.created_at >= ? AND d.ai_status IN ('confirmed', 'rejected')""",
                [since],
            ).fetchall()
        return [dict(row) for row in rows]

    def ai_tag_counts(self, since: str) -> list[dict[str, Any]]:
        """How many events per camera the AI tagged with each tag since
        ``since``, most frequent first (app.ai_insights)."""
        since = _normalize_iso_to_utc(since) or since
        with self.connect() as db:
            rows = db.execute(
                """SELECT CAST(json_extract(e.metadata, '$.camera_id') AS TEXT) AS camera_id,
                          lower(tag.value) AS tag, COUNT(DISTINCT e.id) AS count
                   FROM events e, json_each(CASE WHEN json_valid(e.metadata)
                       THEN json_extract(e.metadata, '$.ai_description.tags') END) AS tag
                   WHERE e.created_at >= ? AND tag.type = 'text'
                   GROUP BY camera_id, lower(tag.value)
                   ORDER BY count DESC""",
                [since],
            ).fetchall()
        return [dict(row) for row in rows]

    def set_detection_verdicts(
        self, event_id: int, verdicts: dict[str, dict[str, Any]], *, source: str,
    ) -> int:
        """Record the AI's verdict on an event's detections, per detected label.

        ``verdicts`` maps a detection label to ``{'status': ..., 'reason': ...}``
        with status ``confirmed``, ``rejected`` or ``unsure``. ``source`` is
        which check gave it (``verification`` or ``check``). A reclassified
        detection keeps its verdict (see reclassify_event_detections).
        """
        changed = 0
        with self.write_slot(), self.connect() as db:
            for label, verdict in (verdicts or {}).items():
                status = str((verdict or {}).get('status') or '')
                if status not in DETECTION_VERDICTS or status == 'reclassified':
                    continue
                cursor = db.execute(
                    "UPDATE detections SET ai_status = ?, ai_reason = ?, ai_source = ? "
                    "WHERE event_id = ? AND lower(label) = ? AND COALESCE(ai_status, '') != 'reclassified'",
                    (status, _clean_reason((verdict or {}).get('reason')), source, int(event_id),
                     str(label).strip().lower()),
                )
                changed += int(cursor.rowcount)
        return changed

    def reclassify_event_detections(self, event_id: int, mapping: dict[str, str],
                                    reason: str | None = None) -> int:
        """Relabel an event's detections, e.g. ``{'dog': 'cat'}`` for a cat the
        detector called a dog, and keep its recordings' labels in step.

        Each recording linked to the event gains the new label (as a detection,
        with the best confidence the event had for the old one). The old label
        is dropped from a recording only when no other event in it still has
        it. The recording trigger stays as it was at capture. Returns how
        many detection rows changed.
        """
        pairs = {
            str(old).strip().lower(): str(new).strip().lower()
            for old, new in (mapping or {}).items()
            if str(old).strip() and str(new).strip() and str(old).strip().lower() != str(new).strip().lower()
        }
        if not pairs:
            return 0
        with self.write_slot(), self.connect() as db:
            changed = 0
            confidences: dict[str, float] = {}
            for old, new in pairs.items():
                best = db.execute(
                    'SELECT MAX(confidence) AS best FROM detections WHERE event_id = ? AND lower(label) = ?',
                    (int(event_id), old),
                ).fetchone()['best']
                cursor = db.execute(
                    "UPDATE detections SET label = ?, original_label = COALESCE(original_label, label), "
                    "ai_status = 'reclassified', ai_reason = ?, ai_source = 'check' "
                    'WHERE event_id = ? AND lower(label) = ?',
                    (new, _clean_reason(reason), int(event_id), old),
                )
                if cursor.rowcount:
                    changed += cursor.rowcount
                    if best is not None:
                        confidences[new] = max(float(best), confidences.get(new, 0.0))
            if not changed:
                return 0
            recording_ids = [int(row['id']) for row in db.execute(
                'SELECT r.id FROM recordings r JOIN events e ON e.id = ? WHERE r.id = e.recording_id OR r.event_id = e.id',
                (int(event_id),),
            ).fetchall()]
            for recording_id in recording_ids:
                for old in pairs:
                    still_there = db.execute(
                        """SELECT 1 FROM detections d JOIN events e ON e.id = d.event_id
                           WHERE (e.recording_id = ? OR e.id = (SELECT event_id FROM recordings WHERE id = ?))
                             AND lower(d.label) = ? LIMIT 1""",
                        (recording_id, recording_id, old),
                    ).fetchone()
                    if not still_there:
                        db.execute(
                            "DELETE FROM recording_labels WHERE recording_id = ? AND label = ? AND source != 'ai'",
                            (recording_id, old),
                        )
                self._insert_recording_labels(db, recording_id, sorted(set(pairs.values())),
                                              source='detection', confidences=confidences)
            return changed

    def set_event_false_positive(
        self,
        event_id: int,
        value: bool | None,
        *,
        by: str,
        at: str | None = None,
        reason: str | None = None,
        only_if_unjudged: bool = False,
        user: str | None = None,
        role: str | None = None,
    ) -> bool:
        """Mark (True), un-mark (False) or clear (None) one event.

        ``only_if_unjudged`` is how the AI writes: it never overrides a
        decision already made (in particular, a user's). ``user`` and
        ``role`` say who marked it by hand.
        """
        if by not in FALSE_POSITIVE_SOURCES:
            raise ValueError(f'by must be one of {FALSE_POSITIVE_SOURCES}')
        condition = 'id = ?' + (' AND false_positive IS NULL' if only_if_unjudged else '')
        params = _decision_params(value, by, at, reason, user, role)
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                f'UPDATE events SET {_DECISION_COLUMNS} WHERE {condition}',
                [*params, int(event_id)],
            )
            return cursor.rowcount > 0

    def set_recording_false_positive(
        self,
        recording_id: int,
        value: bool | None,
        *,
        by: str,
        at: str | None = None,
        reason: str | None = None,
        user: str | None = None,
        role: str | None = None,
    ) -> int:
        """Apply one decision to every event linked to a recording.

        Returns how many events changed; 0 when the recording has none (a
        recording on its own has nothing to mark).
        """
        if by not in FALSE_POSITIVE_SOURCES:
            raise ValueError(f'by must be one of {FALSE_POSITIVE_SOURCES}')
        params = _decision_params(value, by, at, reason, user, role)
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                f'UPDATE events SET {_DECISION_COLUMNS} WHERE recording_id = ? '
                'OR id = (SELECT event_id FROM recordings WHERE id = ?)',
                [*params, int(recording_id), int(recording_id)],
            )
            return int(cursor.rowcount)

    def false_positive_candidates(
        self,
        *,
        since: str,
        until: str,
        labels_excluded: list[str] | tuple[str, ...],
        camera_ids: list[str] | None = None,
        before_id: int | None = None,
        limit: int = 20,
        flagged_only: bool = False,
    ) -> list[dict[str, Any]]:
        """Unjudged live-camera events with a snapshot and an object to check,
        newest first, created between ``since`` and ``until``. ``flagged_only``
        keeps those whose AI tags contradict a detection (``ai_tag_evidence``)."""
        excluded = [str(label).strip().lower() for label in labels_excluded if str(label).strip()]
        conditions = [
            'e.false_positive IS NULL',
            'e.created_at >= ?',
            'e.created_at <= ?',
            "e.snapshot_path IS NOT NULL AND e.snapshot_path != ''",
            "e.source = 'rtsp'",
        ]
        params: list[Any] = [_normalize_iso_to_utc(since) or since, _normalize_iso_to_utc(until) or until]
        label_filter = 'SELECT 1 FROM detections d WHERE d.event_id = e.id'
        if excluded:
            label_filter += f" AND lower(d.label) NOT IN ({','.join('?' * len(excluded))})"
            params.extend(excluded)
        conditions.append(f'EXISTS ({label_filter})')
        if camera_ids:
            conditions.append(
                "(CASE WHEN json_valid(e.metadata) THEN CAST(json_extract(e.metadata, '$.camera_id') AS TEXT) "
                f"ELSE NULL END) IN ({','.join('?' * len(camera_ids))})"
            )
            params.extend(str(camera_id) for camera_id in camera_ids)
        if flagged_only:
            conditions.append(
                "(CASE WHEN json_valid(e.metadata) THEN json_type(e.metadata, '$.ai_tag_evidence.contradicts') "
                "ELSE NULL END) = 'object'"
            )
        if before_id is not None:
            conditions.append('e.id < ?')
            params.append(int(before_id))
        with self.connect() as db:
            rows = db.execute(
                f"SELECT e.* FROM events e WHERE {' AND '.join(conditions)} ORDER BY e.id DESC LIMIT ?",
                [*params, max(1, int(limit))],
            ).fetchall()
            return self._events_with_detections(db, rows)

    def false_positive_stats(self, since: str, *, include_ai: bool = True, include_viewers: bool = True,
                             older_than: str | None = None) -> dict[str, Any]:
        """Counts for the AI page: false positives by source since ``since``,
        events judged real, and what a purge with ``older_than`` would remove."""
        since = _normalize_iso_to_utc(since) or since
        with self.connect() as db:
            rows = db.execute(
                'SELECT false_positive, false_positive_by, COUNT(*) AS total FROM events '
                'WHERE created_at >= ? AND false_positive IS NOT NULL GROUP BY false_positive, false_positive_by',
                [since],
            ).fetchall()
            stats: dict[str, Any] = {'ai': 0, 'user': 0, 'real': 0, 'purgeable_recordings': None,
                                     'purgeable_events': None}
            for row in rows:
                if int(row['false_positive']) == 1:
                    key = 'ai' if row['false_positive_by'] == 'ai' else 'user'
                    stats[key] += int(row['total'])
                else:
                    stats['real'] += int(row['total'])
            if older_than is not None:
                # Counts only: the previous form loaded every purgeable id into
                # two lists just to take ``len()``, which allocated hundreds of
                # thousands of ints per poll on a large library.
                recordings, events = self._purgeable_false_positive_counts(
                    db, _normalize_iso_to_utc(older_than) or older_than, include_ai=include_ai,
                    include_viewers=include_viewers,
                )
                stats['purgeable_recordings'] = recordings
                stats['purgeable_events'] = events
        return stats

    @staticmethod
    def _purgeable_false_positive_counts(
        db: sqlite3.Connection, older_than: str, *, include_ai: bool, include_viewers: bool = True,
    ) -> tuple[int, int]:
        """How many ``(recordings, standalone events)`` a purge would remove.

        The same predicates as :meth:`_purgeable_false_positive_ids`, counted in
        SQL instead of materialised as id lists; keep the two in step.
        """
        recording_count = db.execute(
            f"""SELECT COUNT(*) AS count FROM recordings r
                WHERE r.ended_at < ? AND r.source != 'upload' AND r.is_saved = 0
                  AND {recording_false_positive_condition('r', include_ai=include_ai, include_viewers=include_viewers)}""",
            [older_than],
        ).fetchone()['count']
        event_count = db.execute(
            f"""SELECT COUNT(*) AS count FROM events e
                WHERE e.created_at < ? AND {_counts_sql('e', include_ai, include_viewers)}
                  AND NOT EXISTS (SELECT 1 FROM recordings r WHERE {_LINK.format(r='r')})""",
            [older_than],
        ).fetchone()['count']
        return int(recording_count or 0), int(event_count or 0)

    @staticmethod
    def _purgeable_false_positive_ids(
        db: sqlite3.Connection, older_than: str, *, include_ai: bool, limit: int | None,
        include_viewers: bool = True,
    ) -> tuple[list[int], list[int]]:
        """``(recording_ids, standalone_event_ids)`` a purge would remove."""
        limit_sql = '' if limit is None else f' LIMIT {max(1, int(limit))}'
        recording_ids = [int(row['id']) for row in db.execute(
            f"""SELECT r.id FROM recordings r
                WHERE r.ended_at < ? AND r.source != 'upload' AND r.is_saved = 0
                  AND {recording_false_positive_condition('r', include_ai=include_ai, include_viewers=include_viewers)}
                ORDER BY r.started_at ASC, r.id ASC{limit_sql}""",
            [older_than],
        ).fetchall()]
        event_ids = [int(row['id']) for row in db.execute(
            f"""SELECT e.id FROM events e
                WHERE e.created_at < ? AND {_counts_sql('e', include_ai, include_viewers)}
                  AND NOT EXISTS (SELECT 1 FROM recordings r WHERE {_LINK.format(r='r')})
                ORDER BY e.created_at ASC, e.id ASC{limit_sql}""",
            [older_than],
        ).fetchall()]
        return recording_ids, event_ids

    def purge_false_positives(
        self, *, older_than: str, include_ai: bool = True, include_viewers: bool = True, limit: int = 500,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Delete false-positive recordings and events older than ``older_than``.

        A false-positive recording goes with every event linked to it (they
        are false positives or motion blips inside it, see
        recording_false_positive_condition), except an event that another clip
        also shows and that clip stays (saved, or not old enough yet). A
        false-positive event with no recording (a snapshot only) goes on its
        own. Uploaded clips are never purged. Returns the deleted ``(recordings, events)`` rows so
        the caller can remove their files; at most ``limit`` of each per call.
        """
        older_than = _normalize_iso_to_utc(older_than) or older_than
        with self.write_slot(), self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            recording_ids, standalone_ids = self._purgeable_false_positive_ids(
                db, older_than, include_ai=include_ai, include_viewers=include_viewers, limit=limit,
            )
            recordings: list[dict[str, Any]] = []
            event_ids: list[int] = list(standalone_ids)
            for batch in _batched(recording_ids):
                placeholders = ','.join('?' * len(batch))
                recordings.extend(dict(row) for row in db.execute(
                    f'SELECT * FROM recordings WHERE id IN ({placeholders})', batch,
                ).fetchall())
                event_ids.extend(int(row['id']) for row in db.execute(
                    f'SELECT e.id FROM events e WHERE (e.recording_id IN ({placeholders}) '
                    f'OR e.id IN (SELECT event_id FROM recordings WHERE id IN ({placeholders})))',
                    [*batch, *batch],
                ).fetchall())
            shared: set[int] = set()
            purged = set(recording_ids)
            for batch in _batched(sorted(set(event_ids))):
                placeholders = ','.join('?' * len(batch))
                shared.update(int(row['event_id']) for row in db.execute(
                    f'SELECT e.id AS event_id, r.id AS recording_id FROM events e JOIN recordings r '
                    f'ON {_LINK.format(r="r")} WHERE e.id IN ({placeholders})', batch,
                ).fetchall() if int(row['recording_id']) not in purged)
            event_ids = sorted(set(event_ids) - shared)
            events: list[dict[str, Any]] = []
            for batch in _batched(event_ids):
                placeholders = ','.join('?' * len(batch))
                events.extend(_rows_to_events(db.execute(
                    f'SELECT * FROM events WHERE id IN ({placeholders})', batch,
                ).fetchall()))
            # Children first, mirroring the declared CASCADE / SET NULL
            # (foreign_keys is off per connection).
            self._purge_recording_children(db, recording_ids)
            for batch in _batched(recording_ids):
                placeholders = ','.join('?' * len(batch))
                db.execute(f'DELETE FROM recordings WHERE id IN ({placeholders})', batch)
            self._purge_event_children(db, event_ids)
            for batch in _batched(event_ids):
                placeholders = ','.join('?' * len(batch))
                db.execute(f'DELETE FROM events WHERE id IN ({placeholders})', batch)
            return recordings, events
