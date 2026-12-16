"""Recording retention purges in bounded batches without hoarding all ids."""

from __future__ import annotations

import importlib
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from tests.support import add_event

_BATCH_SIZE = 400


def _new_database(tmp_path, name: str):
    database_module = importlib.import_module('app.database')
    return database_module.EventDatabase(str(tmp_path / name))


def _bulk_add_recordings(
    database,
    rows: list[tuple[str, str, int | None]],
) -> list[int]:
    """Insert ``(started_at, file_path, event_id)`` rows in one transaction."""
    ids: list[int] = []
    with database.connect() as connection:
        for started_at, file_path, event_id in rows:
            cursor = connection.execute(
                """
                INSERT INTO recordings (
                    event_id, camera_id, started_at, ended_at, duration_seconds,
                    file_path, thumbnail_path, source, trigger_type, trigger_label,
                    created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id, 'front', started_at, started_at, 1.0,
                    file_path, None, 'camera', 'motion', None, started_at,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError('Failed to insert test recording')
            ids.append(cursor.lastrowid)
    return ids


def _record_child_batch_sizes(database, monkeypatch) -> list[int]:
    batch_sizes: list[int] = []
    original = database._purge_recording_children

    def record(db, recording_ids):
        ids = list(recording_ids)
        batch_sizes.append(len(ids))
        original(db, ids)

    monkeypatch.setattr(database, '_purge_recording_children', record)
    return batch_sizes


def test_batched_yields_chunks_lazily() -> None:
    batching = importlib.import_module('app.db.batching')
    chunks = batching.batched(range(batching._SQLITE_BATCH_SIZE + 1))

    assert iter(chunks) is chunks
    assert len(next(chunks)) == batching._SQLITE_BATCH_SIZE
    assert next(chunks) == [batching._SQLITE_BATCH_SIZE]
    assert list(chunks) == []


def test_age_purge_deletes_in_bounded_batches(tmp_path, monkeypatch) -> None:
    database = _new_database(tmp_path, 'age.sqlite3')
    batch_sizes = _record_child_batch_sizes(database, monkeypatch)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    count = _BATCH_SIZE + 7

    first_event = add_event(
        database,
        created_at=(base - timedelta(minutes=1)).isoformat(),
        source='motion',
        snapshot_path=None,
        detections=[],
    )
    last_event = add_event(
        database,
        created_at=(base + timedelta(seconds=count)).isoformat(),
        source='motion',
        snapshot_path=None,
        detections=[],
    )
    old_ids = _bulk_add_recordings(database, [
        (
            (base + timedelta(seconds=index)).isoformat(),
            str(tmp_path / f'old-{index}.mp4'),
            first_event if index == 0 else last_event if index == count - 1 else None,
        )
        for index in range(count)
    ])
    database.add_recording_labels(old_ids[0], ['person'])
    recent_id = _bulk_add_recordings(database, [
        ('2026-06-01T00:00:00+00:00', str(tmp_path / 'recent.mp4'), None),
    ])[0]
    linked_event_ids: list[int] = []

    purged = database.purge_recordings(
        older_than='2026-02-01T00:00:00+00:00',
        _linked_event_ids=linked_event_ids,
    )

    assert [row['id'] for row in purged] == old_ids
    assert [row['started_at'] for row in purged] == sorted(
        row['started_at'] for row in purged
    )
    assert batch_sizes == [_BATCH_SIZE, count - _BATCH_SIZE]
    assert max(batch_sizes) <= _BATCH_SIZE
    assert set(linked_event_ids) == {first_event, last_event}
    assert database.get_recording(recent_id) is not None
    assert all(database.get_recording(recording_id) is None for recording_id in old_ids)
    with database.connect() as connection:
        assert connection.execute(
            'SELECT COUNT(*) FROM recording_labels WHERE recording_id = ?',
            (old_ids[0],),
        ).fetchone()[0] == 0


def test_size_purge_scans_and_deletes_in_bounded_batches(tmp_path, monkeypatch) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(
        recordings_repo,
        'safe_storage_path',
        lambda raw, **_kwargs: Path(raw) if raw else None,
    )
    database = _new_database(tmp_path, 'size.sqlite3')
    batch_sizes = _record_child_batch_sizes(database, monkeypatch)
    count = _BATCH_SIZE + 30
    keep = 20
    base = datetime.now(timezone.utc) - timedelta(days=2)
    oldest_event = add_event(
        database,
        created_at=(base - timedelta(minutes=1)).isoformat(),
        source='motion',
        snapshot_path=None,
        detections=[],
    )
    rows: list[tuple[str, str, int | None]] = []
    for index in range(count):
        clip = tmp_path / f'clip-{index}.mp4'
        clip.write_bytes(b'x' * 100)
        rows.append((
            (base + timedelta(minutes=index)).isoformat(),
            str(clip),
            oldest_event if index == 0 else None,
        ))
    ids = _bulk_add_recordings(database, rows)
    linked_event_ids: list[int] = []

    purged = database.purge_recordings(
        max_storage_bytes=keep * 100,
        _linked_event_ids=linked_event_ids,
    )

    old_ids = ids[:-keep]
    kept_ids = ids[-keep:]
    assert [row['id'] for row in purged] == old_ids
    assert [row['started_at'] for row in purged] == sorted(
        row['started_at'] for row in purged
    )
    assert len(batch_sizes) >= 2
    assert max(batch_sizes) <= _BATCH_SIZE
    assert sum(batch_sizes) == len(old_ids)
    assert linked_event_ids == [oldest_event]
    assert all(database.get_recording(recording_id) is None for recording_id in old_ids)
    assert all(database.get_recording(recording_id) is not None for recording_id in kept_ids)


def test_size_purge_continuation_seeks_and_keeps_tied_order(
    tmp_path, monkeypatch,
) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(
        recordings_repo,
        'safe_storage_path',
        lambda raw, **_kwargs: Path(raw) if raw else None,
    )
    database = _new_database(tmp_path, 'ties.sqlite3')
    count = _BATCH_SIZE + 30
    keep = 20
    started_at = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    rows = []
    for index in range(count):
        clip = tmp_path / f'tied-{index}.mp4'
        clip.write_bytes(b'x' * 100)
        rows.append((started_at, str(clip), None))
    ids = _bulk_add_recordings(database, rows)
    traced_sql: list[str] = []
    original_connect = database.connect

    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(traced_sql.append)
            yield connection
            connection.set_trace_callback(None)

    monkeypatch.setattr(database, 'connect', traced_connect)

    purged = database.purge_recordings(max_storage_bytes=keep * 100)

    old_ids = ids[:-keep]
    kept_ids = ids[-keep:]
    assert [row['id'] for row in purged] == old_ids
    assert all(database.get_recording(recording_id) is None for recording_id in old_ids)
    assert all(database.get_recording(recording_id) is not None for recording_id in kept_ids)
    continuation = [
        sql for sql in traced_sql
        if 'FROM recordings' in sql
        and 'WHERE' in sql
        and 'ORDER BY started_at DESC, id DESC' in sql
    ]
    assert len(continuation) == 1
    with original_connect() as connection:
        plan = [
            str(row['detail'])
            for row in connection.execute(
                f'EXPLAIN QUERY PLAN {continuation[0]}',
            ).fetchall()
        ]
    assert any('SEARCH' in detail and 'idx_recordings_started_at' in detail for detail in plan)
    assert not any(detail.startswith('SCAN') for detail in plan)
