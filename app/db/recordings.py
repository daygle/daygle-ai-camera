from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import stat
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any

from app.db.batching import _SQLITE_BATCH_SIZE, batched as _batched
from app.db.false_positives import recording_false_positive_filter, recording_false_positive_status
from app.db.library_filters import recording_ai_tag_condition, recording_face_condition, recording_query_condition
from app.detection_status import GENERIC_TRIGGER_LABELS
from app.media_utils import _storage_roots, recording_playback_sidecar_path, safe_storage_path
from app.utils import _normalize_iso_to_utc, parse_json_object

logger = logging.getLogger('daygle.ai.recording')


def _recording_false_positive(recording: dict[str, Any]) -> dict[str, Any] | None:
    """The recording's false-positive status from its linked events (its
    trigger event too, which carries its detections apart)."""
    events = list(recording.get('events') or [])
    primary = recording.get('event')
    if primary and all(event.get('id') != primary.get('id') for event in events):
        events.append({**primary, 'detections': recording.get('detections') or []})
    return recording_false_positive_status(events)


class SavedRecordingError(ValueError):
    """A saved recording must be unsaved before deletion."""


def _recording_media_size(file_path: str) -> int:
    path = safe_storage_path(file_path, roots=('recordings_dir',))
    if path is None:
        raise OSError('recording path is outside configured storage')
    size = path.stat().st_size
    if size > 0:
        with contextlib.suppress(OSError):
            size += recording_playback_sidecar_path(path).stat().st_size
    return size


class RecordingsMixin:
    """CRUD + query helpers for the ``recordings`` and ``recording_labels`` tables.

    Also exposes ``_recording_row``, ``_recording_with_event``,
    ``_assemble_recordings`` and ``_fetch_labels_for_recordings`` helpers.
    ``EventsMixin._event_with_detections`` (app.db.events) reaches these via
    Python's MRO when the host class inherits both mixins, so the public API is
    preserved.
    """

    # Keeps the repeating retention sweep from logging the same warning each run.
    _unavailable_media_reported = False
    _saved_over_limit_reported = False

    def add_recording(
        self,
        *,
        event_id: int | None,
        camera_id: str | None,
        started_at: str,
        ended_at: str,
        duration_seconds: float,
        file_path: str,
        thumbnail_path: str | None,
        source: str,
        created_at: str,
        trigger_type: str = "motion",
        trigger_label: str | None = None,
        labels: list[str] | None = None,
        label_confidences: dict[str, float] | None = None,
    ) -> int:
        # SQLite compares ISO timestamps as strings. Normalise every
        # datetime column that participates in WHERE-clause comparisons
        # (started_at / ended_at / created_at) to canonical UTC ``+00:00``
        # form so events authored in a different timezone (e.g. EST
        # ``-05:00``) don't lexically sort before the cutoff strings
        # ``purge_recordings`` / ``list_recordings_for_camera_day`` /
        # the size-based grace window bind to -- which would otherwise
        # drop recordings well inside the retention / day boundaries.
        # Best-effort on parse failures: keeps the original string so
        # the DB layer can surface a useful error rather than silently
        # mis-normalising.
        started_at = _normalize_iso_to_utc(started_at) or started_at
        ended_at = _normalize_iso_to_utc(ended_at) or ended_at
        created_at = _normalize_iso_to_utc(created_at) or created_at
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                """
                INSERT INTO recordings (event_id, camera_id, started_at, ended_at, duration_seconds, file_path, thumbnail_path, source, trigger_type, trigger_label, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (event_id, camera_id, started_at, ended_at, duration_seconds, file_path, thumbnail_path, source, trigger_type, trigger_label, created_at),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("Failed to create recording row")
            recording_id = cursor.lastrowid
            # When no explicit labels are provided, seed recording_labels from
            # the linked event's detections and the trigger_label so the join
            # table filter is robust for recordings created without labels=[...].
            if labels is None and event_id is not None:
                detection_rows = db.execute(
                    "SELECT label, MAX(confidence) AS confidence FROM detections WHERE event_id = ? GROUP BY label",
                    (int(event_id),),
                ).fetchall()
                detection_labels = [str(row['label']).strip().lower() for row in detection_rows]
                if label_confidences is None:
                    label_confidences = {
                        str(row['label']).strip().lower(): float(row['confidence'])
                        for row in detection_rows
                        if row['confidence'] is not None
                    }
                normalized_trigger = str(trigger_label or '').strip().lower()
                labels = list(dict.fromkeys(detection_labels + ([normalized_trigger] if normalized_trigger else [])))
            if labels:
                self._insert_recording_labels(db, recording_id, labels, source='detection', confidences=label_confidences)
            if event_id is not None:
                # Description may finish before the asynchronous clip exists.
                self._copy_event_ai_tags(db, int(event_id), int(recording_id))
            return recording_id

    def _copy_event_ai_tags(self, db: sqlite3.Connection, event_id: int, recording_id: int) -> None:
        row = db.execute('SELECT metadata FROM events WHERE id = ?', (event_id,)).fetchone()
        if row is None:
            return
        try:
            metadata = json.loads(row['metadata'] or '{}')
            record = metadata.get('ai_description') or {}
            from app.ai_verification import clean_tags

            tags = clean_tags(record.get('tags'))
        except (TypeError, ValueError, AttributeError):
            return
        self._insert_recording_labels(db, recording_id, tags, source='ai')

    @staticmethod
    def _insert_recording_labels(
        db: sqlite3.Connection,
        recording_id: int,
        labels: list[str],
        *,
        source: str = 'detection',
        confidences: dict[str, float] | None = None,
    ) -> None:
        """Insert unique non-generic labels for a recording.

        Rows are keyed on the composite (recording_id, label). New labels are
        inserted; for labels that already exist the row's source is preserved but
        the stored confidence is raised to the best value ever seen, so callers
        can call this freely from extension / trigger-update paths without
        duplicating entries or losing a higher confidence captured later.
        """
        if not labels:
            return
        conf_map = {
            str(k or '').strip().lower(): float(v)
            for k, v in (confidences or {}).items()
            if v is not None
        }
        # An AI tag is the model's own word for the picture, so it is kept as is;
        # everywhere else these words only say what started the clip.
        generic = frozenset() if source == 'ai' else GENERIC_TRIGGER_LABELS
        seen: set[str] = set()
        rows: list[tuple[int, str, str, str, float | None]] = []
        # Defence-in-depth -- cosmetically identical coverage to the
        # recordings / events / camera_diagnostics lifecycle.
        # ``datetime.now(timezone.utc).isoformat()`` is canonical ``+00:00``
        # by construction so the helper is a no-op on the present source,
        # but routes any FUTURE change (third-party ingest script, naive
        # datetime assembled with ``.replace(tzinfo=...)``, f-string of local
        # time) through the same canonicaliser so the storage form stays
        # uniform. Idempotent on already-canonical input.
        _now_raw = datetime.now(UTC).isoformat()
        now = _normalize_iso_to_utc(_now_raw) or _now_raw
        for raw in labels:
            label = str(raw or '').strip().lower()
            if not label or label in seen or label in generic:
                continue
            seen.add(label)
            rows.append((int(recording_id), label, source, now, conf_map.get(label)))
        if not rows:
            return
        db.executemany(
            """
            INSERT INTO recording_labels (recording_id, label, source, created_at, confidence)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(recording_id, label) DO UPDATE SET
                -- A real detection promotes a label first seen as an AI tag;
                -- an AI tag never downgrades a detected label.
                source = CASE
                    WHEN recording_labels.source = 'ai' AND excluded.source != 'ai' THEN excluded.source
                    ELSE recording_labels.source
                END,
                confidence = CASE
                    WHEN excluded.confidence IS NOT NULL
                         AND (recording_labels.confidence IS NULL OR excluded.confidence > recording_labels.confidence)
                    THEN excluded.confidence
                    ELSE recording_labels.confidence
                END
            """,
            rows,
        )

    def add_recording_labels(
        self,
        recording_id: int,
        labels: list[str],
        *,
        source: str = 'detection',
        confidences: dict[str, float] | None = None,
    ) -> int:
        """Append unique labels to a recording's label set.

        Returns the number of rows newly inserted. Labels that already exist are
        not duplicated, but their stored confidence is still raised to any higher
        value supplied here. Safe to call from extension / trigger-update paths.
        """
        with self.write_slot(), self.connect() as db:
            existing = {
                str(row['label'])
                for row in db.execute(
                    "SELECT label FROM recording_labels WHERE recording_id = ?",
                    (int(recording_id),),
                ).fetchall()
            }
            normalized = [
                str(raw or '').strip().lower()
                for raw in labels
                if str(raw or '').strip()
            ]
            if source != 'ai':
                normalized = [label for label in normalized if label not in GENERIC_TRIGGER_LABELS]
            if not normalized:
                return 0
            # Upsert every supplied label so existing rows can pick up a higher
            # confidence, but only count the genuinely new ones.
            self._insert_recording_labels(db, int(recording_id), normalized, source=source, confidences=confidences)
            return len([label for label in dict.fromkeys(normalized) if label not in existing])

    def backfill_recording_labels(self, db: sqlite3.Connection | None = None) -> int:
        """One-shot migration: seed recording_labels from existing detections
        and trigger_label columns for installs upgrading from a pre-multi-label
        schema. Safe to call on every init() - does nothing if the join table
        is already populated for a recording.
        """
        own = db is None
        if own:
            with self.write_slot(), self.connect() as conn:
                return self.backfill_recording_labels(conn)
        rows = db.execute(
            """
            SELECT r.id AS recording_id,
                   r.event_id,
                   r.trigger_label,
                   (SELECT GROUP_CONCAT(DISTINCT lower(d.label))
                      FROM detections d
                     WHERE d.event_id = r.event_id) AS detection_labels
            FROM recordings r
            WHERE NOT EXISTS (
                SELECT 1 FROM recording_labels rl WHERE rl.recording_id = r.id
            )
            """
        ).fetchall()
        total = 0
        for row in rows:
            recording_id = int(row['recording_id'])
            labels: list[str] = []
            if row['detection_labels']:
                for label in str(row['detection_labels']).split(','):
                    normalized = label.strip().lower()
                    if normalized and normalized not in GENERIC_TRIGGER_LABELS:
                        labels.append(normalized)
            trigger_label = str(row['trigger_label'] or '').strip().lower()
            if trigger_label and trigger_label not in GENERIC_TRIGGER_LABELS and trigger_label not in labels:
                labels.append(trigger_label)
            if labels:
                confidences: dict[str, float] = {}
                if row['event_id'] is not None:
                    confidences = {
                        str(crow['label']).strip().lower(): float(crow['confidence'])
                        for crow in db.execute(
                            "SELECT label, MAX(confidence) AS confidence FROM detections WHERE event_id = ? GROUP BY label",
                            (int(row['event_id']),),
                        ).fetchall()
                        if crow['confidence'] is not None
                    }
                self._insert_recording_labels(db, recording_id, labels, source='backfill', confidences=confidences)
                total += len(labels)
        return total

    def list_recordings_page(
        self,
        label: str | None = None,
        labels: list[str] | None = None,
        camera_id: str | None = None,
        limit: int = 50,
        alerted_only: bool = False,
        started_after: str | None = None,
        started_before: str | None = None,
        sort: str = 'newest',
        source_type: str | None = None,
        *,
        cursor: tuple[str, int] | None = None,
        owner_user_id: int | None = None,
        query: str | None = None,
        face: str | None = None,
        false_positive: str | None = None,
        saved_only: bool = False,
        ai_tag: str | None = None,
        detected_only: bool = False,
    ) -> tuple[list[dict[str, Any]], tuple[str, int] | None]:
        """Return ``(recordings, next_raw_cursor)`` with stable keyset ordering.

        ``false_positive``: ``'only'`` lists just false-positive recordings,
        ``'hide'`` leaves them out (app.db.false_positives). ``labels`` match
        detected objects and AI tags alike unless ``detected_only``; ``ai_tag``
        matches what the AI model named.
        """
        started_after = _normalize_iso_to_utc(started_after) if started_after else None
        started_before = _normalize_iso_to_utc(started_before) if started_before else None
        page_size = max(1, int(limit))
        sort_normalized = (sort or 'newest').strip().lower()
        if sort_normalized not in {'newest', 'oldest'}:
            sort_normalized = 'newest'
        descending = sort_normalized == 'newest'
        order_by = (
            'r.started_at DESC, r.id DESC' if descending
            else 'r.started_at ASC, r.id ASC'
        )
        with self.connect() as db:
            conditions: list[str] = []
            params: list[Any] = []
            if saved_only:
                conditions.append('r.is_saved = 1')
            resolved_labels = [str(label).strip().lower()] if label else [
                str(item).strip().lower() for item in (labels or []) if str(item).strip()
            ]
            join = ''
            if resolved_labels:
                join = 'LEFT JOIN recording_labels rl ON rl.recording_id = r.id'
                placeholders = ','.join('?' * len(resolved_labels))
                conditions.append(f'rl.label IN ({placeholders})' + (" AND rl.source != 'ai'" if detected_only else ''))
                params.extend(resolved_labels)
            if camera_id:
                conditions.append('r.camera_id = ?')
                params.append(camera_id)
            if owner_user_id is not None:
                conditions.append('(r.owner_user_id IS NULL OR r.owner_user_id = ?)')
                params.append(int(owner_user_id))
            if alerted_only:
                conditions.append(
                    'EXISTS (SELECT 1 FROM alert_history ah WHERE ah.recording_id = r.id '
                    'OR (r.event_id IS NOT NULL AND ah.event_id = r.event_id))'
                )
            if started_after:
                conditions.append('r.started_at >= ?')
                params.append(started_after)
            if started_before:
                conditions.append('r.started_at <= ?')
                params.append(started_before)
            if source_type == 'sound':
                conditions.append("EXISTS (SELECT 1 FROM events e WHERE e.id = r.event_id AND e.source = 'sound')")
            elif source_type == 'object':
                # A clip a sound started counts too when an object was detected
                # in it: a cat must not be missed because a dog barked first.
                from app.sound_detector import SOUND_CLASSES
                not_objects = sorted({*GENERIC_TRIGGER_LABELS, *SOUND_CLASSES})
                conditions.append(
                    "(r.event_id IS NULL OR NOT EXISTS (SELECT 1 FROM events e WHERE e.id = r.event_id AND e.source = 'sound')"
                    " OR EXISTS (SELECT 1 FROM recording_labels ol WHERE ol.recording_id = r.id AND ol.source != 'ai'"
                    f" AND ol.label NOT IN ({','.join('?' * len(not_objects))})))"
                )
                params.extend(not_objects)
            for extra in (
                recording_query_condition('r', query),
                recording_face_condition('r', face),
                recording_false_positive_filter('r', false_positive),
                recording_ai_tag_condition('r', ai_tag),
            ):
                if extra is not None:
                    conditions.append(extra[0])
                    params.extend(extra[1])
            if cursor is not None:
                comparison = '<' if descending else '>'
                conditions.append(f'(r.started_at, r.id) {comparison} (?, ?)')
                params.extend((cursor[0], int(cursor[1])))

            distinct = 'DISTINCT ' if resolved_labels else ''
            rows = db.execute(
                f'''SELECT {distinct}r.* FROM recordings r {join}
                    {'WHERE ' + ' AND '.join(conditions) if conditions else ''}
                    ORDER BY {order_by} LIMIT ?''',
                [*params, page_size + 1],
            ).fetchall()
            has_more = len(rows) > page_size
            visible_rows = rows[:page_size]
            next_cursor = (
                (str(visible_rows[-1]['started_at']), int(visible_rows[-1]['id']))
                if has_more and visible_rows
                else None
            )
            return self._assemble_recordings(db, visible_rows), next_cursor

    def list_recordings_for_camera_day(self, camera_id: str, day_start: str, day_end: str) -> list[dict[str, Any]]:
        # Normalise the day bounds to canonical UTC +00:00 form so SQLite's
        # lexical comparison against ``started_at`` / ``ended_at`` rows -- which
        # ``add_recording`` already stores in the same form -- doesn't mis-sort
        # a same-instant recording as out-of-window. Defense in depth on top of
        # the timeline endpoint's own ``.astimezone(timezone.utc).isoformat()``
        # so any future caller (script, test, external client) is also covered.
        day_start = _normalize_iso_to_utc(day_start) or day_start
        day_end = _normalize_iso_to_utc(day_end) or day_end
        # Use json_extract over LIKE for metadata camera_id lookup.
        # The previous LIKE-on-text form was brittle to JSON serialisation
        # whitespace, escape characters (``%`` / ``_`` / ``\``), and
        # incidental format changes. json_extract is shape-agnostic and
        # returns NULL when the key is absent, cleanly excluding the row.
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT DISTINCT r.*
                FROM recordings r
                LEFT JOIN events e ON e.id = r.event_id
                WHERE (
                    r.camera_id = ?
                    OR (
                        r.camera_id IS NULL
                        -- prefer json_extract for metadata camera_id
                        AND json_extract(CASE WHEN json_valid(e.metadata) THEN e.metadata ELSE '{}' END, '$.camera_id') = ?
                    )
                )
                AND r.started_at < ?
                AND COALESCE(r.ended_at, r.started_at) >= ?
                ORDER BY r.started_at ASC, r.id ASC
                """,
                (camera_id, camera_id, day_end, day_start),
            ).fetchall()
            return self._assemble_recordings(db, rows)

    def alerted_recording_ids(self, recording_ids: list[int]) -> set[int]:
        """Recordings that fired an alert, by the same rule as the list's
        ``alerted_only`` filter: an alert on the clip itself or on its
        triggering event."""
        alerted: set[int] = set()
        with self.connect() as db:
            for batch in _batched([int(recording_id) for recording_id in recording_ids]):
                placeholders = ','.join('?' * len(batch))
                rows = db.execute(
                    f'''SELECT r.id FROM recordings r WHERE r.id IN ({placeholders}) AND EXISTS (
                            SELECT 1 FROM alert_history ah WHERE ah.recording_id = r.id
                            OR (r.event_id IS NOT NULL AND ah.event_id = r.event_id))''',
                    batch,
                ).fetchall()
                alerted.update(int(row['id']) for row in rows)
        return alerted

    def get_recording(self, recording_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM recordings WHERE id = ?", (recording_id,)).fetchone()
            return self._recording_with_event(db, row) if row else None

    def recording_events(self, recording_id: int) -> list[dict[str, Any]]:
        """Every event linked to a recording, oldest first, with its detections."""
        with self.connect() as db:
            return self._events_for_recordings(db, [int(recording_id)]).get(int(recording_id), [])

    def update_recording_timing(self, recording_id: int, *, ended_at: str, duration_seconds: float, started_at: str | None = None) -> bool:
        # Normalise timestamps to canonical UTC ``+00:00`` before binding
        # so the size-based purge grace window and timeline day-window
        # queries don't mis-classify an update whose source datetime was
        # in a different timezone.
        ended_at = _normalize_iso_to_utc(ended_at) or ended_at
        started_at_value = _normalize_iso_to_utc(started_at) if started_at is not None else None
        with self.write_slot(), self.connect() as db:
            if started_at_value is not None:
                cursor = db.execute(
                    "UPDATE recordings SET started_at = ?, ended_at = ?, duration_seconds = ? WHERE id = ?",
                    (started_at_value, ended_at, float(duration_seconds), recording_id),
                )
            else:
                cursor = db.execute(
                    "UPDATE recordings SET ended_at = ?, duration_seconds = ? WHERE id = ?",
                    (ended_at, float(duration_seconds), recording_id),
                )
            return cursor.rowcount > 0

    @staticmethod
    def _purge_recording_children(db: sqlite3.Connection, recording_ids: Iterable[int]) -> None:
        """Remove rows that reference the given recordings, mirroring the schema's
        declared ``ON DELETE CASCADE`` (recording_labels) and ``ON DELETE SET
        NULL`` (alert_history.recording_id). SQLite does not enforce those
        referential actions because ``PRAGMA foreign_keys`` is off per
        connection, so without this the labels would orphan and alert rows would
        keep a dangling recording_id. Call inside the same transaction, BEFORE
        deleting the ``recordings`` rows themselves."""
        for batch in _batched(int(recording_id) for recording_id in recording_ids):
            placeholders = ','.join('?' * len(batch))
            db.execute(f"DELETE FROM recording_labels WHERE recording_id IN ({placeholders})", batch)
            db.execute(f"UPDATE alert_history SET recording_id = NULL WHERE recording_id IN ({placeholders})", batch)
            db.execute(f"UPDATE events SET recording_id = NULL WHERE recording_id IN ({placeholders})", batch)

    def recording_file_paths(self) -> set[str]:
        """Every recording row's media path, for the start-up artifact sweep.

        The sweep needs to tell footage the database never learned about (an
        orphaned chunk, an abandoned audio-mux output) from one it did. Loading
        only the paths keeps that check to a narrow scan instead of assembling
        full recording rows for a large library.
        """
        with self.connect() as db:
            rows = db.execute(
                "SELECT file_path FROM recordings WHERE file_path IS NOT NULL AND file_path != ''"
            ).fetchall()
        return {str(row["file_path"]) for row in rows}

    def relink_moved_recordings(self) -> int:
        """Point rows from a previous recordings folder at files moved to this one.

        After the folder is changed the rows still name the old one. Clip names
        are unique, so a row outside the folder whose file is found inside it
        belongs to that file. Rows without one are left as they are.
        """
        roots = _storage_roots(('recordings_dir',))
        if not roots:
            return 0
        moved: list[tuple[str, int]] = []
        with self.connect() as db:
            for row in db.execute("SELECT id, file_path FROM recordings WHERE file_path != ''"):
                old = Path(os.path.abspath(row['file_path']))
                if any(old.is_relative_to(root) for root in roots):
                    continue
                # Continuous chunks sit in a folder per camera.
                parent = roots[0] / old.parent.name if old.parent.name.startswith('continuous-') else roots[0]
                new = parent / old.name
                if new.is_file() and safe_storage_path(new, roots=('recordings_dir',)) is not None:
                    moved.append((str(new), int(row['id'])))
        for batch in _batched(moved):
            with self.write_slot(), self.connect() as db:
                db.executemany('UPDATE recordings SET file_path = ? WHERE id = ?', batch)
        if moved:
            logger.info('Found %d recording(s) in the new recordings folder.', len(moved))
        return len(moved)

    def cleanup_incomplete_recordings(self) -> list[dict[str, Any]]:
        """Delete rows whose recordings are known to be incomplete.

        Scan and delete one bounded page of recordings at a time so startup
        cleanup does not load the full library into memory first. File stats run
        outside the write transaction so a slow or stalled check cannot block
        other database writers; each page delete commits in its own short
        transaction.
        """
        incomplete: list[dict[str, Any]] = []
        last_id: int | None = None
        while True:
            with self.connect() as db:
                if last_id is None:
                    rows = db.execute(
                        "SELECT * FROM recordings WHERE is_saved = 0 ORDER BY id ASC LIMIT ?",
                        (_SQLITE_BATCH_SIZE,),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT * FROM recordings WHERE id > ? AND is_saved = 0 ORDER BY id ASC LIMIT ?",
                        (last_id, _SQLITE_BATCH_SIZE),
                    ).fetchall()
            if not rows:
                break
            last_id = int(rows[-1]['id'])
            page_incomplete: list[dict[str, Any]] = []
            for row in rows:
                if not str(row['file_path'] or '').strip():
                    page_incomplete.append(dict(row))
                    continue
                path = safe_storage_path(row['file_path'], roots=('recordings_dir',))
                if path is None:
                    # Outside the recordings folder: that setting was changed.
                    # The footage may still be there, or be moved over later;
                    # until then the age limit applies, as to a missing file.
                    continue
                try:
                    media = path.stat()
                except OSError:
                    # A missing file is indistinguishable from an unmounted
                    # volume, even after startup recreated its mount directory.
                    continue
                if not stat.S_ISREG(media.st_mode) or media.st_size == 0:
                    page_incomplete.append(dict(row))
            if page_incomplete:
                ids = [int(r["id"]) for r in page_incomplete]
                with self.write_slot(), self.connect() as db:
                    incomplete.extend(self._purge_recording_batch(db, ids, None))
        return incomplete

    def set_recording_saved(self, recording_id: int, saved: bool) -> bool:
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                'UPDATE recordings SET is_saved = ? WHERE id = ?', (int(saved), recording_id),
            )
            return cursor.rowcount > 0

    def delete_all_recordings(self, *, include_saved: bool = False) -> list[dict[str, Any]]:
        with self.write_slot(), self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if include_saved:
                rows = db.execute('SELECT * FROM recordings').fetchall()
                db.execute('DELETE FROM recording_labels')
                db.execute('UPDATE alert_history SET recording_id = NULL')
                db.execute('UPDATE events SET recording_id = NULL')
                db.execute('DELETE FROM recordings')
                return [dict(row) for row in rows]
            rows = db.execute('SELECT * FROM recordings WHERE is_saved = 0').fetchall()
            unsaved_ids = 'SELECT id FROM recordings WHERE is_saved = 0'
            db.execute(f'DELETE FROM recording_labels WHERE recording_id IN ({unsaved_ids})')
            db.execute(f'UPDATE alert_history SET recording_id = NULL WHERE recording_id IN ({unsaved_ids})')
            db.execute(f'UPDATE events SET recording_id = NULL WHERE recording_id IN ({unsaved_ids})')
            db.execute('DELETE FROM recordings WHERE is_saved = 0')
            return [dict(row) for row in rows]

    def delete_recording(self, recording_id: int) -> dict[str, Any] | None:
        with self.write_slot(), self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute("SELECT * FROM recordings WHERE id = ?", (recording_id,)).fetchone()
            if row is None:
                return None
            if row['is_saved']:
                raise SavedRecordingError('Unsave this recording before deleting it.')
            self._purge_recording_children(db, [int(recording_id)])
            db.execute("DELETE FROM recordings WHERE id = ?", (recording_id,))
            return dict(row)

    def purge_recordings(
        self,
        *,
        older_than: str | None = None,
        max_storage_bytes: int | None = None,
        _linked_event_ids: list[int] | None = None,
        _on_purged_batch: Callable[[list[dict[str, Any]]], None] | None = None,
    ) -> list[dict[str, Any]]:
        # Normalise the age cutoff to canonical UTC ``+00:00`` form so the
        # SQLite string comparison against row ``started_at`` values (which
        # are also canonical UTC ``+00:00`` after ``add_recording``'s
        # normalisation) lands on the right side of the boundary. Without
        # this, ``datetime.now(timezone.utc) - timedelta(days=N)`` already
        # yields UTC ``+00:00`` but defensive normalisation also catches
        # any caller passing a non-canonical cutoff (e.g. one carrying a
        # a non-UTC tz suffix from upstream policy code).
        bound_older_than = _normalize_iso_to_utc(older_than) if older_than else None
        bound_grace_cutoff = _normalize_iso_to_utc(
            (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        )
        rows: list[dict[str, Any]] = []
        batch_size = _SQLITE_BATCH_SIZE

        def record_purged(batch: list[dict[str, Any]]) -> None:
            if not batch:
                return
            if _on_purged_batch is not None:
                _on_purged_batch(batch)
            else:
                rows.extend(batch)

        if bound_older_than and max_storage_bytes is None:
            # Age-only retention is fully index-filtered and needs no media
            # stats. Delete one bounded batch per transaction so a large first
            # sweep does not load every expired id and row into memory before
            # deleting any row, and other writers can run between batches.
            while True:
                with self.connect() as db:
                    candidate_ids = [
                        int(row["id"])
                        for row in db.execute(
                            "SELECT id FROM recordings WHERE started_at < ? AND is_saved = 0 "
                            "ORDER BY started_at ASC, id ASC LIMIT ?",
                            (bound_older_than, batch_size),
                        ).fetchall()
                    ]
                if not candidate_ids:
                    break
                with self.write_slot(), self.connect() as db:
                    purged = self._purge_recording_batch(
                        db, candidate_ids, _linked_event_ids,
                    )
                record_purged(purged)
        elif max_storage_bytes is not None:
            # Stream compact rows newest-first in bounded pages. File sizes are
            # checked on a read connection after closing it, and each page's
            # purge commits in its own transaction so slow storage checks do
            # not hold the SQLite write lock. Keyset paging keeps the scan valid
            # while each page's purge candidates are deleted.
            # Reserve disk space for saved clips before considering evictions.
            with self.connect() as db:
                saved_files = db.execute('SELECT file_path FROM recordings WHERE is_saved = 1').fetchall()
            retained_bytes = 0
            for row in saved_files:
                with contextlib.suppress(OSError):
                    retained_bytes += _recording_media_size(row['file_path'])
            storage_limit_crossed = retained_bytes > max_storage_bytes
            if storage_limit_crossed and not self._saved_over_limit_reported:
                logger.warning(
                    'Saved recordings alone are over the Max Storage limit, so every other recording is deleted '
                    'after ten minutes. Raise Max Storage or unsave some recordings.',
                )
            self._saved_over_limit_reported = storage_limit_crossed
            unavailable_count = 0
            last_started_at: str | None = None
            last_id: int | None = None
            while True:
                with self.connect() as db:
                    if last_id is None:
                        candidates = db.execute(
                            "SELECT id, started_at, created_at, file_path "
                            "FROM recordings WHERE is_saved = 0 ORDER BY started_at DESC, id DESC LIMIT ?",
                            (batch_size,),
                        ).fetchall()
                    else:
                        candidates = db.execute(
                            "SELECT id, started_at, created_at, file_path "
                            "FROM recordings "
                            "WHERE (started_at, id) < (?, ?) AND is_saved = 0 "
                            "ORDER BY started_at DESC, id DESC LIMIT ?",
                            (last_started_at, last_id, batch_size),
                        ).fetchall()
                if not candidates:
                    break
                page_purge_ids: list[int] = []
                for row in candidates:
                    recording_id = int(row["id"])
                    if bound_older_than and str(row["started_at"]) < bound_older_than:
                        page_purge_ids.append(recording_id)
                        continue
                    created_at = str(row["created_at"] or "")
                    is_within_grace = created_at >= bound_grace_cutoff
                    if storage_limit_crossed and is_within_grace:
                        # A row created inside the grace window is left for a
                        # later sweep even when its file already exists: an
                        # event capture inserts its row at trigger time and
                        # writes the media only after the post-event wait, so
                        # an existing file can still be the clip ffmpeg is
                        # growing.
                        continue
                    try:
                        size = _recording_media_size(row["file_path"])
                    except OSError:
                        # A missing file is indistinguishable from an unmounted
                        # drive, and it frees no space either way. Keep the row
                        # (also past the cap, where recordings written to the
                        # bare mount directory can fill it) and leave it to the
                        # age limit.
                        if not is_within_grace:
                            unavailable_count += 1
                        continue
                    if storage_limit_crossed:
                        page_purge_ids.append(recording_id)
                        continue
                    if size <= 0:
                        # A chunk row registered before its first byte
                        # landed (a crash between insert and the first
                        # write, or a stream that produced no data) is not
                        # media: reclaim it here instead of counting 0
                        # bytes and keeping it until the next start-up
                        # ``cleanup_incomplete_recordings``.
                        if not is_within_grace:
                            page_purge_ids.append(recording_id)
                        continue
                    retained_bytes += size
                    if retained_bytes > max_storage_bytes:
                        # Same grace rule as above: never evict the media
                        # of a capture that may still be writing it. Its
                        # size stays counted, so this sweep evicts an older
                        # clip instead and the next one removes the recent
                        # row once its grace window has passed.
                        if is_within_grace:
                            continue
                        page_purge_ids.append(recording_id)
                        storage_limit_crossed = True
                if page_purge_ids:
                    with self.write_slot(), self.connect() as db:
                        purged = self._purge_recording_batch(
                            db, page_purge_ids, _linked_event_ids,
                        )
                    record_purged(purged)
                last = candidates[-1]
                last_started_at = str(last["started_at"])
                last_id = int(last["id"])
                if len(candidates) < batch_size:
                    break
            self._report_unavailable_media(unavailable_count)
        else:
            # No active retention limits; preserve the previous no-op behavior.
            return []
        if _on_purged_batch is not None:
            return []
        rows.sort(key=lambda row: (str(row.get("started_at") or ""), int(row["id"])))
        return rows

    def purge_oldest_recordings_to_free(
        self,
        needed_bytes: int,
        *,
        drive: str | Path,
        _linked_event_ids: list[int],
        _on_purged_batch: Callable[[list[dict[str, Any]]], None],
    ) -> None:
        """Delete the oldest unsaved recordings until ``needed_bytes`` are freed.

        Only files on the same drive as ``drive`` count, and only they are
        deleted: removing clips from another drive would not make room here.
        Recordings of the last ten minutes may still be written and are kept.
        """
        device = os.stat(drive).st_dev
        grace_cutoff = _normalize_iso_to_utc((datetime.now(UTC) - timedelta(minutes=10)).isoformat())
        freed = 0
        last: tuple[str, int] = ('', 0)
        while freed < needed_bytes:
            with self.connect() as db:
                rows = db.execute(
                    "SELECT id, started_at, file_path FROM recordings "
                    "WHERE (started_at, id) > (?, ?) AND is_saved = 0 AND created_at < ? "
                    "ORDER BY started_at ASC, id ASC LIMIT ?",
                    (*last, grace_cutoff, _SQLITE_BATCH_SIZE),
                ).fetchall()
            if not rows:
                return
            last = (str(rows[-1]['started_at']), int(rows[-1]['id']))
            purge_ids: list[int] = []
            for row in rows:
                if freed >= needed_bytes:
                    break
                with contextlib.suppress(OSError):
                    size = _recording_media_size(row['file_path'])
                    if size > 0 and os.stat(row['file_path']).st_dev == device:
                        purge_ids.append(int(row['id']))
                        freed += size
            if purge_ids:
                with self.write_slot(), self.connect() as db:
                    purged = self._purge_recording_batch(db, purge_ids, _linked_event_ids)
                _on_purged_batch(purged)

    def _report_unavailable_media(self, count: int) -> None:
        """Warn once when size retention starts finding recordings without files."""
        if count and not self._unavailable_media_reported:
            logger.warning(
                'Storage-limit cleanup kept %d recording(s) whose files cannot be read. '
                'Check that the recordings drive is mounted.', count,
            )
        self._unavailable_media_reported = bool(count)

    def _purge_recording_batch(
        self,
        db: sqlite3.Connection,
        recording_ids: list[int],
        linked_event_ids: list[int] | None,
    ) -> list[dict[str, Any]]:
        """Delete one bounded batch of recordings and return the deleted rows."""
        if not recording_ids:
            return []
        if not db.in_transaction:
            db.execute('BEGIN IMMEDIATE')
        placeholders = ','.join('?' * len(recording_ids))
        rows = [dict(row) for row in db.execute(
            f"SELECT * FROM recordings WHERE id IN ({placeholders}) AND is_saved = 0",
            recording_ids,
        )]
        if not rows:
            return []
        recording_ids = [int(row['id']) for row in rows]
        placeholders = ','.join('?' * len(recording_ids))
        if linked_event_ids is not None:
            linked_ids: set[int] = set()
            # Each query uses at most one batch of placeholders, keeping the
            # bind count below SQLite's variable limit on older builds.
            for query in (
                f"SELECT DISTINCT id FROM events WHERE recording_id IN ({placeholders})",
                f"SELECT DISTINCT id FROM events WHERE id IN "
                f"(SELECT event_id FROM recordings WHERE id IN ({placeholders}))",
                f"SELECT DISTINCT id FROM events WHERE id IN "
                f"(SELECT event_id FROM alert_history WHERE recording_id IN ({placeholders}))",
            ):
                linked_ids.update(
                    int(row['id']) for row in db.execute(query, recording_ids)
                )
            linked_event_ids.extend(sorted(linked_ids))
        self._purge_recording_children(db, recording_ids)
        db.execute(
            f"DELETE FROM recordings WHERE id IN ({placeholders})",
            recording_ids,
        )
        return rows

    def update_recording_extensions(self, recording_id: int, extensions: dict[str, Any]) -> bool:
        """Store what kept a recording going past its first post-event window
        (built by ``app.recording_extension``; drawn on the playback bar)."""
        with self.write_slot(), self.connect() as db:
            cursor = db.execute(
                "UPDATE recordings SET extensions = ? WHERE id = ?",
                (json.dumps(extensions), int(recording_id)),
            )
            return cursor.rowcount > 0

    def _recording_row(self, row: sqlite3.Row) -> dict[str, Any]:
        recording = dict(row)
        recording['is_saved'] = bool(recording.get('is_saved'))
        # Parsed for the API; a missing or corrupt value reads as no extensions.
        try:
            parsed = json.loads(recording.get("extensions") or "null")
        except (TypeError, ValueError):
            parsed = None
        recording["extensions"] = parsed if isinstance(parsed, dict) else None
        file_path = safe_storage_path(recording.get("file_path"), roots=('recordings_dir',))
        # Retention (and an admin delete on another request) can unlink the file
        # between the existence check and the stat. That race used to raise
        # FileNotFoundError out of the list endpoint as an HTTP 500; a vanished
        # file simply means the recording is no longer playable.
        media_ready = False
        if file_path is not None:
            try:
                media_ready = file_path.is_file() and file_path.stat().st_size > 0
            except OSError:
                media_ready = False
        recording["media_ready"] = media_ready
        return recording

    def _recording_with_event(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        recording = self._recording_row(row)
        recording["event"] = None
        recording["detections"] = []
        label_rows = db.execute(
            "SELECT label, source, confidence FROM recording_labels WHERE recording_id = ? ORDER BY label ASC",
            (recording["id"],),
        ).fetchall()
        # AI tags (app.ai_verification) are reported apart from detected labels.
        recording["labels"] = [str(label_row["label"]) for label_row in label_rows if label_row["source"] != 'ai']
        recording["ai_labels"] = [str(label_row["label"]) for label_row in label_rows if label_row["source"] == 'ai']
        recording["label_confidences"] = {
            str(label_row["label"]): float(label_row["confidence"])
            for label_row in label_rows
            if label_row["confidence"] is not None
        }
        if recording.get("event_id") is not None:
            event_row = db.execute("SELECT * FROM events WHERE id = ?", (recording["event_id"],)).fetchone()
            detections = db.execute(
                "SELECT * FROM detections WHERE event_id = ? ORDER BY confidence DESC", (recording["event_id"],)
            ).fetchall()
            if event_row:
                event = dict(event_row)
                event["metadata"] = parse_json_object(event.get("metadata"))
                recording["event"] = event
            recording["detections"] = [dict(detection) for detection in detections]
        # A recording spans many events: attach every event linked to this clip.
        recording["events"] = self._events_for_recordings(db, [int(recording["id"])]).get(int(recording["id"]), [])
        recording["false_positive"] = _recording_false_positive(recording)
        return recording

    def _assemble_recordings(self, db: sqlite3.Connection, rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
        """Assemble recordings with labels, events, and detections using batch IN-clause queries."""
        if not rows:
            return []
        recordings = [self._recording_row(row) for row in rows]
        recording_ids = [int(r['id']) for r in recordings]

        labels_map, confidences_map, ai_labels_map = self._fetch_labels_for_recordings(db, recording_ids)
        events_by_recording = self._events_for_recordings(db, recording_ids)

        event_ids = [int(r['event_id']) for r in recordings if r.get('event_id') is not None]
        events_map: dict[int, Any] = {}
        detections_map: dict[int, list[dict[str, Any]]] = {}
        if event_ids:
            placeholders = ','.join('?' * len(event_ids))
            event_rows = db.execute(
                f"SELECT * FROM events WHERE id IN ({placeholders})",
                event_ids,
            ).fetchall()
            for event_row in event_rows:
                event = dict(event_row)
                event['metadata'] = parse_json_object(event.get('metadata'))
                events_map[int(event['id'])] = event
            det_rows = db.execute(
                f"SELECT * FROM detections WHERE event_id IN ({placeholders}) ORDER BY confidence DESC",
                event_ids,
            ).fetchall()
            for det_row in det_rows:
                eid = int(det_row['event_id'])
                detections_map.setdefault(eid, []).append(dict(det_row))

        for recording in recordings:
            recording['labels'] = labels_map.get(int(recording['id']), [])
            recording['ai_labels'] = ai_labels_map.get(int(recording['id']), [])
            recording['label_confidences'] = confidences_map.get(int(recording['id']), {})
            recording['event'] = None
            recording['detections'] = []
            recording['events'] = events_by_recording.get(int(recording['id']), [])
            if recording.get('event_id') is not None:
                eid = int(recording['event_id'])
                recording['event'] = events_map.get(eid)
                recording['detections'] = detections_map.get(eid, [])
            recording['false_positive'] = _recording_false_positive(recording)
        return recordings

    @staticmethod
    def _events_for_recordings(
        db: sqlite3.Connection, recording_ids: list[int]
    ) -> dict[int, list[dict[str, Any]]]:
        """Return the events linked to each recording (recording -> many events).

        Events are ordered oldest-first (the order they occurred within the clip)
        and each carries its own detections. Used to expose ``recording['events']``
        so the recordings list can show every object/sound the clip contains.
        """
        if not recording_ids:
            return {}
        placeholders = ','.join('?' * len(recording_ids))
        event_rows = db.execute(
            f"SELECT * FROM events WHERE recording_id IN ({placeholders}) ORDER BY created_at ASC, id ASC",
            [int(rid) for rid in recording_ids],
        ).fetchall()
        if not event_rows:
            return {}
        event_ids = [int(row['id']) for row in event_rows]
        det_placeholders = ','.join('?' * len(event_ids))
        detections_by_event: dict[int, list[dict[str, Any]]] = {}
        for det_row in db.execute(
            f"SELECT * FROM detections WHERE event_id IN ({det_placeholders}) ORDER BY confidence DESC",
            event_ids,
        ).fetchall():
            detections_by_event.setdefault(int(det_row['event_id']), []).append(dict(det_row))
        grouped: dict[int, list[dict[str, Any]]] = {}
        for row in event_rows:
            event = dict(row)
            event['metadata'] = parse_json_object(event.get('metadata'))
            event['detections'] = detections_by_event.get(int(event['id']), [])
            grouped.setdefault(int(row['recording_id']), []).append(event)
        return grouped

    @staticmethod
    def _fetch_labels_for_recordings(
        db: sqlite3.Connection, recording_ids: list[int]
    ) -> tuple[dict[int, list[str]], dict[int, dict[str, float]], dict[int, list[str]]]:
        """Detected labels, their confidences, and AI tags, per recording."""
        if not recording_ids:
            return {}, {}, {}
        placeholders = ','.join('?' * len(recording_ids))
        rows = db.execute(
            f"SELECT recording_id, label, source, confidence FROM recording_labels WHERE recording_id IN ({placeholders}) ORDER BY label ASC",
            [int(rid) for rid in recording_ids],
        ).fetchall()
        grouped: dict[int, list[str]] = {int(rid): [] for rid in recording_ids}
        confidences: dict[int, dict[str, float]] = {int(rid): {} for rid in recording_ids}
        ai_tags: dict[int, list[str]] = {int(rid): [] for rid in recording_ids}
        for row in rows:
            rid = int(row['recording_id'])
            if row['source'] == 'ai':
                ai_tags[rid].append(str(row['label']))
                continue
            grouped[rid].append(str(row['label']))
            if row['confidence'] is not None:
                confidences[rid][str(row['label'])] = float(row['confidence'])
        return grouped, confidences, ai_tags
