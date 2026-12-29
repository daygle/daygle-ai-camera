from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping
from typing import Any

from app.db.library_filters import (
    ai_tag_facet_rows,
    event_ai_check_condition,
    event_ai_tag_condition,
    event_alerted_condition,
    event_camera_condition,
    event_face_condition,
    event_query_condition,
    face_facet_rows,
    label_group_facet_rows,
)
from app.db.false_positives import event_false_positive_condition
from app.detection_status import GENERIC_TRIGGER_LABELS
from app.db.event_metadata import patch_event_metadata
from app.db.batching import batched as _batched
from app.utils import _normalize_iso_to_utc, parse_json_object


def _motion_fraction(detection: dict[str, Any]) -> float | None:
    """The changed-pixel share of a motion detection, clamped to 0-1, or None."""
    try:
        value = float(detection.get('motion_fraction'))
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return max(0.0, min(1.0, value))


# Recordings an event belongs to: its own recording_id, a recording that
# names it as the trigger, or one linked through an alert.
_EVENT_RECORDING_LINKS = """
    r.id = e.recording_id
    OR r.event_id = e.id
    OR EXISTS (
        SELECT 1 FROM alert_history ah
        WHERE ah.event_id = e.id AND ah.recording_id = r.id
    )
"""


class EventsMixin:
    """CRUD + query helpers for the ``events`` and ``detections`` tables.

    Lives in app.db.events so the EventDatabase class in app.database.py stays
    small. Public method names + signatures are unchanged; any method already on
    EventDatabase is still callable with the same arguments.
    """

    def add_event_with_alerts(
        self,
        *,
        created_at: str,
        source: str,
        snapshot_path: str | None,
        detections: list[dict[str, Any]],
        alerts: list[dict[str, Any]],
        alert_triggered: bool = False,
        metadata: dict[str, Any] | None = None,
        thumbnail_path: str | None = None,
    ) -> int:
        """Atomically persist an event, its detections, and alert history."""
        created_at = _normalize_iso_to_utc(created_at) or created_at
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                """INSERT INTO events (created_at, source, snapshot_path, thumbnail_path, alert_triggered, metadata)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (created_at, source, snapshot_path, thumbnail_path, int(alert_triggered), json.dumps(metadata or {})),
            )
            event_id = int(cursor.lastrowid)
            for detection in detections:
                box = detection.get('box', {})
                db.execute(
                    """INSERT INTO detections (event_id, label, confidence, x, y, width, height, zone_name, still_alert, still_alert_minutes, motion_fraction)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, detection['label'], float(detection['confidence']), float(box.get('x', 0)), float(box.get('y', 0)), float(box.get('width', 0)), float(box.get('height', 0)), detection.get('zone_name') or None, int(bool(detection.get('still_alert'))), detection.get('still_alert_minutes') or None, _motion_fraction(detection)),
                )
            for alert in alerts:
                db.execute(
                    """INSERT INTO alert_history (created_at, rule_name, event_id, label, confidence, message)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    (_normalize_iso_to_utc(str(alert.get('created_at') or created_at)) or created_at, str(alert['rule_name']), event_id, str(alert['label']), float(alert['confidence']), str(alert['message'])),
                )
            return event_id

    def set_event_recording(self, event_id: int, recording_id: int | None) -> bool:
        """Stamp an event with the recording (clip) it belongs to.

        A recording spans many events, so the live-detection path creates the
        event first (with the snapshot) and then, once the clip is resolved by
        ``attach_event_recording``, links it back here. Idempotent.
        """
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                "UPDATE events SET recording_id = ? WHERE id = ?",
                (int(recording_id) if recording_id is not None else None, int(event_id)),
            )
            if recording_id is not None:
                db.execute("UPDATE alert_history SET recording_id = ? WHERE event_id = ?", (int(recording_id), int(event_id)))
                if cursor.rowcount > 0:
                    self._copy_event_ai_tags(db, int(event_id), int(recording_id))
            return cursor.rowcount > 0

    def backfill_event_recording_links(self, db: sqlite3.Connection | None = None) -> int:
        """One-shot migration: populate ``events.recording_id`` for installs
        upgrading from the pre-link schema, then re-aggregate each recording's
        object labels from ALL of its linked events.

        Non-destructive: only fills rows where ``recording_id`` is NULL and never
        deletes or merges recording rows/media. Safe to call on every ``init()``
        - it is a no-op once every event that can be linked has been.

        Cross-mixin helper ``_insert_recording_labels`` is reached via MRO
        (EventDatabase inherits both EventsMixin and RecordingsMixin).
        """
        own = db is None
        if own:
            with self.write_slot(), self.connect() as conn:
                return self.backfill_event_recording_links(conn)
        # 1) The recording's declared "primary" event.
        db.execute(
            """
            UPDATE events
            SET recording_id = (
                SELECT r.id FROM recordings r
                WHERE r.event_id = events.id
                ORDER BY r.id ASC LIMIT 1
            )
            WHERE recording_id IS NULL
              AND EXISTS (SELECT 1 FROM recordings r WHERE r.event_id = events.id)
            """
        )
        # 2) An event that fired an alert tied to a recording.
        db.execute(
            """
            UPDATE events
            SET recording_id = (
                SELECT ah.recording_id FROM alert_history ah
                WHERE ah.event_id = events.id AND ah.recording_id IS NOT NULL
                ORDER BY ah.id ASC LIMIT 1
            )
            WHERE recording_id IS NULL
              AND EXISTS (
                SELECT 1 FROM alert_history ah
                WHERE ah.event_id = events.id AND ah.recording_id IS NOT NULL
              )
            """
        )
        # 3) Time-window overlap on the same camera: an event whose created_at
        #    falls inside a recording's [started_at, ended_at] and whose camera
        #    matches is treated as belonging to that clip.
        self._link_events_by_time_window(db)
        linked = db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE recording_id IS NOT NULL"
        ).fetchone()["c"]
        # Re-aggregate recording_labels from every linked event's detections so
        # the recordings list shows all objects across the clip, not just those
        # from its primary event. Generic markers (motion/alert/...) are skipped
        # to mirror ``backfill_recording_labels``.
        rows = db.execute(
            """
            SELECT e.recording_id AS recording_id, d.label AS label, MAX(d.confidence) AS confidence
            FROM events e
            JOIN detections d ON d.event_id = e.id
            WHERE e.recording_id IS NOT NULL
            GROUP BY e.recording_id, d.label
            """
        ).fetchall()
        by_rec_labels: dict[int, list[str]] = defaultdict(list)
        by_rec_conf: dict[int, dict[str, float]] = defaultdict(dict)
        for row in rows:
            label = str(row["label"] or "").strip().lower()
            if not label or label in GENERIC_TRIGGER_LABELS:
                continue
            rid = int(row["recording_id"])
            by_rec_labels[rid].append(label)
            if row["confidence"] is not None:
                by_rec_conf[rid][label] = float(row["confidence"])
        for rid, labels in by_rec_labels.items():
            self._insert_recording_labels(db, rid, labels, source="backfill", confidences=by_rec_conf.get(rid))
        return int(linked)

    @staticmethod
    def _link_events_by_time_window(db: sqlite3.Connection) -> None:
        """Link each unlinked event to the latest-started recording that covers it.

        A recording without a camera matches any event; one that names a camera
        matches only that camera's events. Both tables are walked once in time
        order, because a lookup per event scans every earlier recording and made
        start-up slower with the square of the library size.
        """
        events = db.execute(
            """
            SELECT id, created_at,
                   CAST(json_extract(CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END, '$.camera_id') AS TEXT)
                       AS camera_id
            FROM events WHERE recording_id IS NULL ORDER BY created_at
            """
        ).fetchall()
        if not events:
            return
        recordings = iter(db.execute(
            "SELECT id, camera_id, started_at, COALESCE(ended_at, started_at) AS ended_at"
            " FROM recordings ORDER BY started_at, id"
        ).fetchall())
        upcoming = next(recordings, None)
        # Started recordings per camera, latest last. One that ended before the
        # current event also ended before every later event, so it is dropped.
        started: dict[str | None, list[sqlite3.Row]] = defaultdict(list)
        links: list[tuple[int, int]] = []
        for event in events:
            moment = event["created_at"]
            while upcoming is not None and upcoming["started_at"] <= moment:
                started[upcoming["camera_id"]].append(upcoming)
                upcoming = next(recordings, None)
            covering = []
            for camera_id in {event["camera_id"], None}:
                candidates = started[camera_id]
                while candidates and candidates[-1]["ended_at"] < moment:
                    candidates.pop()
                if candidates:
                    covering.append(candidates[-1])
            if covering:
                best = max(covering, key=lambda row: (row["started_at"], row["id"]))
                links.append((best["id"], event["id"]))
        db.executemany("UPDATE events SET recording_id = ? WHERE id = ?", links)

    @staticmethod
    def _purge_event_children(db: sqlite3.Connection, event_ids: list[int]) -> None:
        """Remove rows that reference the given events, mirroring the schema's
        declared ``ON DELETE CASCADE`` (detections, alert_history) and
        ``ON DELETE SET NULL`` (recordings.event_id). SQLite does not enforce
        those actions because ``PRAGMA foreign_keys`` is off per connection, so
        without this a deleted event orphans its detections and leaves its
        alert_history rows -- which still surface in ``/api/alerts``. Call inside
        the same transaction, BEFORE deleting the ``events`` rows."""
        for batch in _batched([int(event_id) for event_id in event_ids]):
            placeholders = ','.join('?' * len(batch))
            db.execute(f"DELETE FROM detections WHERE event_id IN ({placeholders})", batch)
            db.execute(f"DELETE FROM alert_delivery_outbox WHERE event_id IN ({placeholders})", batch)
            db.execute(f"DELETE FROM alert_history WHERE event_id IN ({placeholders})", batch)
            db.execute(f"UPDATE recordings SET event_id = NULL WHERE event_id IN ({placeholders})", batch)

    def delete_event(self, event_id: int) -> dict[str, Any] | None:
        with self.write_slot(), self.connect() as db:
            row = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return None
            event = dict(row)
            event["metadata"] = parse_json_object(event.get("metadata"))
            self._purge_event_children(db, [int(event_id)])
            db.execute("DELETE FROM events WHERE id = ?", (event_id,))
            return event

    def delete_all_events(self, *, media_paths: list[str] | None = None) -> int:
        """Delete every event (and its detections / alert rows).

        When ``media_paths`` is given it is filled, inside the same
        transaction, with each deleted event's stored snapshot and thumbnail
        paths so the caller can remove those files; otherwise a bulk delete
        would orphan every image on disk.
        """
        with self.write_slot(), self.connect() as db:
            count = db.execute("SELECT COUNT(*) AS count FROM events").fetchone()["count"]
            if media_paths is not None:
                for row in db.execute(
                    "SELECT snapshot_path, thumbnail_path FROM events "
                    "WHERE snapshot_path IS NOT NULL OR thumbnail_path IS NOT NULL"
                ):
                    media_paths.extend(value for value in (row["snapshot_path"], row["thumbnail_path"]) if value)
            # Mirror the declared CASCADE / SET NULL (foreign_keys is off): every
            # detection and alert_history row references an event, so clear them,
            # and detach any recordings that pointed at a now-deleted event.
            db.execute("DELETE FROM detections")
            db.execute("DELETE FROM alert_delivery_outbox")
            db.execute("DELETE FROM alert_history")
            db.execute("UPDATE recordings SET event_id = NULL")
            db.execute("DELETE FROM events")
            return int(count)

    def ai_verification_stats(self, since: str) -> dict[str, Any]:
        """AI verification outcomes for events since ``since`` (app.ai_verification).

        ``statuses`` counts events per verdict; ``stopped`` is how many
        filtered events had every notification stopped; ``avg_latency_ms`` is
        the mean model time of the checks that got an answer.
        """
        since = _normalize_iso_to_utc(since)
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT json_extract(m, '$.ai_verification.status') AS status,
                       COUNT(*) AS total,
                       SUM(CASE WHEN json_extract(m, '$.ai_verification.delivered') = 0 THEN 1 ELSE 0 END) AS stopped,
                       AVG(json_extract(m, '$.ai_verification.latency_ms')) AS avg_latency
                FROM (
                    SELECT CASE WHEN json_valid(metadata) THEN metadata ELSE '{}' END AS m
                    FROM events WHERE created_at >= ?
                )
                WHERE json_type(m, '$.ai_verification') = 'object'
                GROUP BY status
                """,
                [since],
            ).fetchall()
        statuses: dict[str, int] = {}
        stopped = 0
        latency_sum = latency_count = 0.0
        for row in rows:
            status = str(row['status'] or 'unknown')
            statuses[status] = statuses.get(status, 0) + int(row['total'])
            stopped += int(row['stopped'] or 0)
            if status in ('confirmed', 'filtered', 'unsure') and row['avg_latency'] is not None:
                latency_sum += float(row['avg_latency']) * int(row['total'])
                latency_count += int(row['total'])
        return {
            'statuses': statuses,
            'stopped': stopped,
            'avg_latency_ms': int(latency_sum / latency_count) if latency_count else None,
        }

    def search_events(
        self,
        label: str | None = None,
        limit: int = 50,
        alerted_only: bool = False,
        with_recording: bool = False,
        since: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return one event page using the historical list-only contract."""
        items, _next = self.search_events_page(
            label=label,
            limit=limit,
            alerted_only=alerted_only,
            with_recording=with_recording,
            since=since,
        )
        return items

    def search_events_page(
        self,
        label: str | list[str] | None = None,
        limit: int = 50,
        alerted_only: bool = False,
        with_recording: bool = False,
        since: str | None = None,
        *,
        cursor: tuple[str, int] | None = None,
        owner_user_id: int | None = None,
        until: str | None = None,
        camera_id: str | None = None,
        query: str | None = None,
        face: str | None = None,
        sort: str = 'newest',
        ai_check: str | None = None,
        false_positive: str | None = None,
        ai_tag: str | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[str, int] | None]:
        """Return ``(events, next_raw_cursor)`` ordered by ``(created_at, id)``.

        Fetching one extra row keeps cursor generation independent of whether the
        requested page happens to end exactly at a filter boundary. ``owner_user_id``
        applies the viewer's recording scope in SQL so a full page is never shortened
        after privacy filtering (which would look like the end of the list).
        """
        conditions = []
        params: list[Any] = []
        if with_recording:
            conditions.append(f'EXISTS (SELECT 1 FROM recordings r WHERE {_EVENT_RECORDING_LINKS})')
        ai_condition = event_ai_check_condition('e', ai_check)
        if ai_condition is not None:
            conditions.append(ai_condition[0])
            params.extend(ai_condition[1])
        return self._event_list_page(
            conditions, params,
            label=label, limit=limit, alerted_only=alerted_only, since=since, until=until,
            camera_id=camera_id, query=query, face=face, sort=sort, cursor=cursor, owner_user_id=owner_user_id,
            false_positive=false_positive, ai_tag=ai_tag,
        )

    def list_snapshots_page(
        self,
        limit: int = 10000,
        since: str | None = None,
        *,
        cursor: tuple[str, int] | None = None,
        owner_user_id: int | None = None,
        until: str | None = None,
        label: str | list[str] | None = None,
        camera_id: str | None = None,
        query: str | None = None,
        alerted_only: bool = False,
        face: str | None = None,
        sort: str = 'newest',
        false_positive: str | None = None,
        ai_tag: str | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[str, int] | None]:
        """Return a stable snapshot page (newest first by default) and its next raw cursor."""
        conditions = [
            'e.snapshot_path IS NOT NULL',
            "e.snapshot_path != ''",
        ]
        return self._event_list_page(
            conditions, [],
            label=label, limit=limit, alerted_only=alerted_only, since=since, until=until,
            camera_id=camera_id, query=query, face=face, sort=sort, cursor=cursor, owner_user_id=owner_user_id,
            false_positive=false_positive, ai_tag=ai_tag,
        )

    def _event_list_page(
        self,
        conditions: list[str],
        params: list[Any],
        *,
        label: str | list[str] | None,
        limit: int,
        alerted_only: bool,
        since: str | None,
        until: str | None,
        camera_id: str | None,
        query: str | None,
        face: str | None,
        sort: str,
        cursor: tuple[str, int] | None,
        owner_user_id: int | None,
        false_positive: str | None = None,
        ai_tag: str | None = None,
    ) -> tuple[list[dict[str, Any]], tuple[str, int] | None]:
        """Keyset-paged event list shared by the Events and Snapshots libraries.

        Both pages send the same filter bar (web/library_filters.js), so the
        filters are applied identically here: detection label, AI tag, camera, the
        ``since``/``until`` window, a keyword ``query``, a recognised ``face``,
        alerted-only, and newest/oldest order.
        """
        since = _normalize_iso_to_utc(since) if since else None
        until = _normalize_iso_to_utc(until) if until else None
        page_size = max(1, int(limit))
        descending = str(sort or 'newest').strip().lower() != 'oldest'
        conditions = list(conditions)
        params = list(params)
        if label:
            wanted = [label] if isinstance(label, str) else list(label)
            placeholders = ','.join('?' * len(wanted))
            conditions.append(f'EXISTS (SELECT 1 FROM detections d WHERE d.event_id = e.id AND d.label IN ({placeholders}))')
            params.extend(wanted)
        if since:
            conditions.append('e.created_at >= ?')
            params.append(since)
        if until:
            conditions.append('e.created_at <= ?')
            params.append(until)
        if alerted_only:
            conditions.append(event_alerted_condition('e'))
        for extra in (
            event_camera_condition('e', camera_id),
            event_query_condition('e', query),
            event_face_condition('e', face),
            event_false_positive_condition('e', false_positive),
            event_ai_tag_condition('e', ai_tag),
        ):
            if extra is not None:
                conditions.append(extra[0])
                params.extend(extra[1])
        if owner_user_id is not None:
            conditions.append(
                'NOT EXISTS (SELECT 1 FROM recordings r '
                f'WHERE ({_EVENT_RECORDING_LINKS}) AND r.owner_user_id IS NOT NULL '
                'AND r.owner_user_id != ?)'
            )
            params.append(int(owner_user_id))
        if cursor is not None:
            conditions.append(f"(e.created_at, e.id) {'<' if descending else '>'} (?, ?)")
            params.extend((cursor[0], int(cursor[1])))
        order = 'DESC' if descending else 'ASC'
        # An unfiltered page (no label/window/camera/query/face/alert/cursor and
        # no viewer scope) can legitimately leave ``conditions`` empty, so the
        # WHERE fragment must be dropped entirely instead of emitting a bare
        # "... FROM events e WHERE ORDER BY ..." syntax error.
        where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with self.connect() as db:
            rows = db.execute(
                f"""
                SELECT e.* FROM events e
                {where_sql}
                ORDER BY e.created_at {order}, e.id {order}
                LIMIT ?
                """,
                [*params, page_size + 1],
            ).fetchall()
            has_more = len(rows) > page_size
            visible_rows = rows[:page_size]
            next_cursor = (
                (str(visible_rows[-1]['created_at']), int(visible_rows[-1]['id']))
                if has_more and visible_rows
                else None
            )
            return self._events_with_detections(db, visible_rows), next_cursor

    def library_facets(
        self,
        kind: str,
        *,
        since: str | None = None,
        until: str | None = None,
        owner_user_id: int | None = None,
        label_groups: Mapping[str, Collection[str]] | None = None,
    ) -> dict[str, Any]:
        """Label, group, AI tag and face options (with counts) for one library page's window.

        ``kind`` is ``events``, ``snapshots`` or ``recordings``. The filter
        bar's Label and Face dropdowns are built from this so they list what
        exists in the selected time range, not only the rows already loaded.
        ``label_groups`` are the operator's object groups; one is listed when the
        range holds any of its members, counting each row once however many of
        them it shows. ``ai_tags`` are what the AI model named, counted apart from
        the detector's ``labels``. Recordings also keep their tag-only entries in
        ``labels`` (``ai: true``) for apps that predate ``ai_tags``.
        """
        since = _normalize_iso_to_utc(since) if since else None
        until = _normalize_iso_to_utc(until) if until else None
        params: list[Any] = []
        if kind == 'recordings':
            conditions = ['1 = 1']
            if since:
                conditions.append('r.started_at >= ?')
                params.append(since)
            if until:
                conditions.append('r.started_at <= ?')
                params.append(until)
            if owner_user_id is not None:
                conditions.append('(r.owner_user_id IS NULL OR r.owner_user_id = ?)')
                params.append(int(owner_user_id))
            scope = f"SELECT r.id FROM recordings r WHERE {' AND '.join(conditions)}"
            with self.connect() as db:
                label_rows = db.execute(
                    f'''SELECT lower(rl.label) AS label, rl.source AS source, COUNT(DISTINCT rl.recording_id) AS count
                        FROM recording_labels rl WHERE rl.recording_id IN ({scope})
                        GROUP BY lower(rl.label), rl.source''',
                    params,
                ).fetchall()
                groups = label_group_facet_rows(
                    db, label_groups, [row['label'] for row in label_rows],
                    'recording_labels', 'recording_id', scope, params,
                )
                event_scope = (
                    f'SELECT e.id FROM events e WHERE e.recording_id IN ({scope}) '
                    f'OR e.id IN (SELECT r2.event_id FROM recordings r2 WHERE r2.id IN ({scope}))'
                )
                ai_tags = ai_tag_facet_rows(db, kind, scope, params)
                faces = face_facet_rows(db, event_scope, [*params, *params])
            labels: dict[str, dict[str, Any]] = {}
            for row in label_rows:
                label = str(row['label'] or '').strip()
                if not label or label in GENERIC_TRIGGER_LABELS:
                    continue
                entry = labels.setdefault(label, {'value': label, 'count': 0, 'ai': True})
                # Once anything detected it, count only what the detector saw.
                if (row['source'] == 'ai') == entry['ai']:
                    entry['count'] += int(row['count'] or 0)
                elif row['source'] != 'ai':
                    entry.update(ai=False, count=int(row['count'] or 0))
            return {
                'labels': sorted(labels.values(), key=lambda item: item['value']),
                'groups': groups, 'ai_tags': ai_tags, 'faces': faces,
            }

        conditions = []
        if kind == 'snapshots':
            conditions.extend(['e.snapshot_path IS NOT NULL', "e.snapshot_path != ''"])
        if since:
            conditions.append('e.created_at >= ?')
            params.append(since)
        if until:
            conditions.append('e.created_at <= ?')
            params.append(until)
        if owner_user_id is not None:
            conditions.append(
                'NOT EXISTS (SELECT 1 FROM recordings r '
                f'WHERE ({_EVENT_RECORDING_LINKS}) AND r.owner_user_id IS NOT NULL '
                'AND r.owner_user_id != ?)'
            )
            params.append(int(owner_user_id))
        # Same empty-out safety as _event_list_page: with no window and no
        # viewer scope every event is in scope for the facet counts.
        conditions_sql = ' AND '.join(conditions) if conditions else '1 = 1'
        scope = f"SELECT e.id FROM events e WHERE {conditions_sql}"
        with self.connect() as db:
            label_rows = db.execute(
                f'''SELECT d.label AS label, COUNT(DISTINCT d.event_id) AS count
                    FROM detections d WHERE d.event_id IN ({scope})
                    GROUP BY d.label ORDER BY d.label''',
                params,
            ).fetchall()
            groups = label_group_facet_rows(
                db, label_groups, [row['label'] for row in label_rows], 'detections', 'event_id', scope, params,
            )
            ai_tags = ai_tag_facet_rows(db, kind, scope, params)
            faces = face_facet_rows(db, scope, params)
        labels_out = []
        for row in label_rows:
            label = str(row['label'] or '').strip()
            # 'motion' stays: motion-only events are a real, filterable kind.
            if not label or (label.lower() in GENERIC_TRIGGER_LABELS and label.lower() != 'motion'):
                continue
            labels_out.append({'value': label, 'count': int(row['count'] or 0), 'ai': False})
        return {'labels': labels_out, 'groups': groups, 'ai_tags': ai_tags, 'faces': faces}

    def clear_event_snapshot(self, event_id: int) -> bool:
        """Detach a stored snapshot from its event (Snapshots-library delete).

        Only clears the ``snapshot_path`` / ``thumbnail_path`` columns; the
        router removes the image file itself via ``safe_storage_path``. The
        event row (and any linked recording) is left intact, so after this the
        event simply stops advertising ``has_snapshot`` and the snapshot
        endpoint returns 404 - distinct from ``delete_event`` which removes
        the whole event.
        """
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                "UPDATE events SET snapshot_path = NULL, thumbnail_path = NULL WHERE id = ?",
                (int(event_id),),
            )
            return cursor.rowcount > 0

    def purge_events_without_recordings(self, event_ids: list[int]) -> list[dict[str, Any]]:
        """Delete supplied events when no surviving recording still backs them."""
        if not event_ids:
            return []
        with self.write_slot(), self.connect() as db:
            events: list[dict[str, Any]] = []
            for candidate_ids in _batched([int(event_id) for event_id in event_ids]):
                placeholders = ','.join('?' * len(candidate_ids))
                rows = db.execute(
                    f"""
                    SELECT e.*
                    FROM events e
                    WHERE e.id IN ({placeholders})
                      AND NOT EXISTS (
                          SELECT 1 FROM recordings r
                          WHERE r.id = e.recording_id OR r.event_id = e.id
                      )
                      AND NOT EXISTS (
                          SELECT 1
                          FROM alert_history ah
                          JOIN recordings r ON r.id = ah.recording_id
                          WHERE ah.event_id = e.id
                      )
                    ORDER BY e.created_at ASC, e.id ASC
                    """,
                    candidate_ids,
                ).fetchall()
                for row in rows:
                    event = dict(row)
                    event['metadata'] = parse_json_object(event.get('metadata'))
                    events.append(event)
            purged_ids = [int(event['id']) for event in events]
            self._purge_event_children(db, purged_ids)
            for batch in _batched(purged_ids):
                placeholders = ','.join('?' * len(batch))
                db.execute(f"DELETE FROM events WHERE id IN ({placeholders})", batch)
            return events

    def purge_expired_events_without_recordings(self, older_than: str) -> list[dict[str, Any]]:
        """Delete old events that no longer have any associated recording media.

        This handles frameless sound events and snapshot-only events after the
        corresponding recording rows have already been removed by retention.
        """
        older_than = _normalize_iso_to_utc(older_than) or older_than
        with self.write_slot(), self.connect() as db:
            rows = [dict(row) for row in db.execute(
                """
                SELECT e.*
                FROM events e
                WHERE e.created_at < ?
                  AND NOT EXISTS (
                      SELECT 1 FROM recordings r
                      WHERE r.id = e.recording_id OR r.event_id = e.id
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM alert_history ah
                      JOIN recordings r ON r.id = ah.recording_id
                      WHERE ah.event_id = e.id
                  )
                ORDER BY e.created_at ASC, e.id ASC
                """,
                (older_than,),
            ).fetchall()]
            if not rows:
                return []
            events = []
            for row in rows:
                event = dict(row)
                event['metadata'] = parse_json_object(event.get('metadata'))
                events.append(event)
            event_ids = [int(event['id']) for event in events]
            self._purge_event_children(db, event_ids)
            for batch in _batched(event_ids):
                placeholders = ','.join('?' * len(batch))
                db.execute(f"DELETE FROM events WHERE id IN ({placeholders})", batch)
            return events

    def get_event(self, event_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
            if row is None:
                return None
            return self._event_with_detections(db, row)

    def merge_event_metadata(self, event_id: int, patch: dict[str, Any]) -> bool:
        """Merge top-level keys into an event's metadata JSON (RFC 7396 patch).

        Used by work that finishes after the event row is written, such as AI
        alert verification. Returns False when the event no longer exists.
        """
        with self.write_slot(), self.connect() as db:
            return patch_event_metadata(db, event_id, patch)

    def stats(self, since: str | None = None) -> dict[str, Any]:
        # Same normalisation as ``search_events`` / ``alerts``: the frontend
        # sends local-day-start bounds (``Date.toISOString()`` ``Z`` suffix)
        # that must be canonicalised to ``+00:00`` before the lexical compare
        # against stored rows so the day-boundary counts land on the right side.
        since = _normalize_iso_to_utc(since) if since else None
        with self.connect() as db:
            since_clause = "AND e.created_at >= ?" if since else ""
            # ``total_events`` has no other predicate, so unlike the queries
            # below (which all open with WHERE and share the AND-shaped
            # ``since_clause``) it builds its own full where-clause.
            events_since_where = "WHERE e.created_at >= ?" if since else ""
            since_clause_ah = "AND ah.created_at >= ?" if since else ""
            since_clause_det = "AND e.created_at >= ?" if since else ""

            # Helper to build params tuple for a given since value
            def _params(base: tuple[Any, ...] = ()) -> tuple[Any, ...]:
                return base + ((since,) if since else ())

            total_events = db.execute(
                f"SELECT COUNT(*) AS count FROM events e {events_since_where}",
                _params(),
            ).fetchone()["count"]
            # ``alert_history`` has no other predicate, so the shared
            # ``AND ...`` since-clause needs a WHERE of its own here (every
            # other query below already opens with WHERE).
            alert_where = "WHERE ah.created_at >= ?" if since else ""
            total_alerts = db.execute(
                f"SELECT COUNT(*) AS count FROM alert_history ah {alert_where}",
                _params(),
            ).fetchone()["count"]
            sound_detection_events = db.execute(
                f"SELECT COUNT(*) AS count FROM events e WHERE e.source = 'sound' {since_clause}",
                _params(),
            ).fetchone()["count"]
            # Motion-only events, mirroring the frontend's isMotionOnlyEvent():
            # not a sound event, at least one detection, and EVERY detection
            # label inside GENERIC_TRIGGER_LABELS. An event with no detections
            # (or only blank labels) is not counted - it is an under-recorded
            # sample, not a motion trigger. Previously the dashboard counted
            # these client-side over the fully drained event list, which is why
            # it had to fetch the entire history to render one stat card.
            #
            # The label set is built from the canonical frozenset imported at
            # the top of this module (minus the blank entry, which the
            # non-empty EXISTS below already excludes) so it cannot drift from
            # the rest of the backend when a label is added or removed.
            generic_labels = sorted(
                label for label in GENERIC_TRIGGER_LABELS if label.strip()
            )
            generic_placeholders = ', '.join('?' for _ in generic_labels)
            motion_sql = f"""
                SELECT COUNT(*) AS count
                FROM events e WHERE e.source != 'sound'
                  AND EXISTS (
                    SELECT 1 FROM detections d
                    WHERE d.event_id = e.id
                      AND TRIM(COALESCE(d.label, '')) != ''
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM detections d
                    WHERE d.event_id = e.id
                      AND TRIM(COALESCE(d.label, '')) != ''
                      AND LOWER(TRIM(d.label)) NOT IN ({generic_placeholders})
                  )
                  {since_clause}
            """
            motion_detection_events = db.execute(
                motion_sql,
                tuple(generic_labels) + _params(),
            ).fetchone()["count"]
            matched_object_events = db.execute(
                f"""
                SELECT COUNT(DISTINCT e.id) AS count
                FROM detections d
                JOIN events e ON e.id = d.event_id
                WHERE d.label != 'motion'
                  AND e.source != 'sound'
                  AND (
                      EXISTS (SELECT 1 FROM recordings WHERE recordings.event_id = e.id OR recordings.id = e.recording_id)
                      OR EXISTS (
                          SELECT 1 FROM alert_history ah
                          JOIN recordings r ON r.id = ah.recording_id
                          WHERE ah.event_id = e.id
                      )
                  )
                  {since_clause}
                """,
                _params(),
            ).fetchone()["count"]
            object_alerts = db.execute(
                f"""
                SELECT COUNT(*) AS count
                FROM alert_history ah
                -- Parenthesised so the trailing ``AND created_at >= ?`` binds to
                -- both branches (``event_id`` is NOT NULL today, but the OR
                -- must not silently bypass the date filter if that changes).
                WHERE (
                    ah.event_id IS NULL
                    OR ah.event_id NOT IN (SELECT id FROM events WHERE source = 'sound')
                )
                {since_clause_ah}
                """,
                _params(),
            ).fetchone()["count"]
            sound_alerts = db.execute(
                f"""
                SELECT COUNT(*) AS count
                FROM alert_history ah
                WHERE ah.event_id IN (SELECT id FROM events WHERE source = 'sound')
                {since_clause_ah}
                """,
                _params(),
            ).fetchone()["count"]
            labels = db.execute(
                f"""
                SELECT d.label, COUNT(*) AS count, MAX(d.confidence) AS max_confidence
                FROM detections d
                JOIN events e ON e.id = d.event_id
                {since_clause_det}
                GROUP BY d.label
                ORDER BY count DESC
                """,
                _params(),
            ).fetchall()
            return {
                "total_events": total_events,
                "total_alerts": total_alerts,
                "matched_object_events": matched_object_events,
                "sound_detection_events": sound_detection_events,
                "motion_detection_events": motion_detection_events,
                "object_alerts": object_alerts,
                "sound_alerts": sound_alerts,
                "objects": [dict(row) for row in labels],
            }

    def _event_with_detections(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        """Hydrate one event through the shared batched list hydrator."""
        return self._events_with_detections(db, [row])[0]

    def _events_with_detections(
        self,
        db: sqlite3.Connection,
        rows: list[sqlite3.Row],
    ) -> list[dict[str, Any]]:
        """Hydrate event lists with a fixed number of batched queries.

        The previous per-row implementation issued several queries for every
        event. These IN-clause batches keep list cost constant as pages grow and
        preserve the existing payload shape, including strongest alert and all
        directly/alert-linked recordings.
        """
        if not rows:
            return []
        events = {int(row['id']): dict(row) for row in rows}
        for event in events.values():
            event['metadata'] = parse_json_object(event.get('metadata'))
            event['detections'] = []
            event['has_snapshot'] = bool(event.get('snapshot_path'))
            event['alert'] = None
            event['recordings'] = []
            event['recording_status'] = 'none'

        event_ids = list(events)
        recording_ids_by_event: dict[int, set[int]] = defaultdict(set)
        for row in rows:
            if row['recording_id'] is not None:
                recording_ids_by_event[int(row['id'])].add(int(row['recording_id']))

        for event_ids_batch in _batched(event_ids):
            placeholders = ','.join('?' * len(event_ids_batch))
            for detection in db.execute(
                f'SELECT * FROM detections WHERE event_id IN ({placeholders}) ORDER BY confidence DESC',
                event_ids_batch,
            ).fetchall():
                events[int(detection['event_id'])]['detections'].append(dict(detection))

            strongest_alerts: dict[int, sqlite3.Row] = {}
            for alert in db.execute(
                f'SELECT * FROM alert_history WHERE event_id IN ({placeholders}) ORDER BY confidence DESC, id ASC',
                event_ids_batch,
            ).fetchall():
                strongest_alerts.setdefault(int(alert['event_id']), alert)
            for event_id, alert in strongest_alerts.items():
                events[event_id]['alert'] = dict(alert)

            for linked in db.execute(
                f'SELECT id AS recording_id, event_id FROM recordings WHERE event_id IN ({placeholders})',
                event_ids_batch,
            ).fetchall():
                if linked['recording_id'] is not None:
                    recording_ids_by_event[int(linked['event_id'])].add(int(linked['recording_id']))
            for linked in db.execute(
                f'''SELECT DISTINCT event_id, recording_id FROM alert_history
                    WHERE event_id IN ({placeholders}) AND recording_id IS NOT NULL''',
                event_ids_batch,
            ).fetchall():
                recording_ids_by_event[int(linked['event_id'])].add(int(linked['recording_id']))

        all_recording_ids = sorted({
            recording_id
            for linked_ids in recording_ids_by_event.values()
            for recording_id in linked_ids
        })
        recordings_by_id: dict[int, dict[str, Any]] = {}
        for recording_ids in _batched(all_recording_ids):
            placeholders = ','.join('?' * len(recording_ids))
            label_map, confidence_map, ai_label_map = self._fetch_labels_for_recordings(db, recording_ids)
            for recording in db.execute(
                f'SELECT * FROM recordings WHERE id IN ({placeholders}) ORDER BY started_at DESC, id DESC',
                recording_ids,
            ).fetchall():
                recording_id = int(recording['id'])
                item = self._recording_row(recording)
                item['labels'] = label_map.get(recording_id, [])
                item['label_confidences'] = confidence_map.get(recording_id, {})
                item['ai_labels'] = ai_label_map.get(recording_id, [])
                recordings_by_id[recording_id] = item

        for event_id in event_ids:
            event = events[event_id]
            # Filter dangling links before sorting: a row from a restored backup
            # (where SQLite foreign keys are not enforced) can name a missing
            # recording, and looking it up in the sort key would raise KeyError.
            linked_recording_ids = [
                recording_id
                for recording_id in recording_ids_by_event.get(event_id, set())
                if recording_id in recordings_by_id
            ]
            event['recordings'] = [
                recordings_by_id[recording_id]
                for recording_id in sorted(
                    linked_recording_ids,
                    key=lambda rid: (str(recordings_by_id[rid].get('started_at') or ''), rid),
                    reverse=True,
                )
            ]
            event['recording_status'] = 'linked' if event['recordings'] else 'none'
        return [events[event_id] for event_id in event_ids]
