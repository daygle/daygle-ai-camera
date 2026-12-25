"""Recording retention purges in bounded batches without hoarding all ids."""

from __future__ import annotations

import importlib
import sqlite3
import threading
from contextlib import closing, contextmanager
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


def test_purge_streams_batches_to_callback_without_collecting_rows(
    tmp_path, monkeypatch,
) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(
        recordings_repo,
        'safe_storage_path',
        lambda raw, **_kwargs: Path(raw) if raw else None,
    )
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    database = _new_database(tmp_path, 'stream.sqlite3')
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    for index in range(5):
        clip = tmp_path / f'old-{index}.mp4'
        clip.write_bytes(b'x')
        rows.append(((base + timedelta(seconds=index)).isoformat(), str(clip), None))
    ids = _bulk_add_recordings(database, rows)
    seen: list[list[int]] = []

    def on_purged_batch(batch) -> None:
        seen.append([row['id'] for row in batch])
        with closing(sqlite3.connect(str(database.database_path), timeout=0.2)) as conn:
            conn.execute(
                'INSERT OR REPLACE INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)',
                ('batch-check', 'ok', '2026-01-01T00:00:00+00:00'),
            )
            conn.commit()

    result = database.purge_recordings(
        older_than='2026-02-01T00:00:00+00:00',
        _on_purged_batch=on_purged_batch,
    )

    assert result == []
    assert [recording_id for batch in seen for recording_id in batch] == ids
    assert all(len(batch) <= 2 for batch in seen)


def test_size_purge_does_not_hold_write_lock_while_checking_later_files(
    tmp_path, monkeypatch,
) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    database = _new_database(tmp_path, 'lock.sqlite3')
    base = datetime.now(timezone.utc) - timedelta(days=2)
    paths = []
    for index in range(4):
        clip = tmp_path / f'clip-{index}.mp4'
        if index == 2:
            clip.touch()
        else:
            clip.write_bytes(b'x' * 100)
        paths.append(clip)
    ids = _bulk_add_recordings(database, [
        ((base + timedelta(minutes=index)).isoformat(), str(paths[index]), None)
        for index in range(4)
    ])
    blocked = threading.Event()
    release = threading.Event()

    def blocking_safe_path(raw, **_kwargs):
        if str(raw) == str(paths[1]):
            blocked.set()
            assert release.wait(5)
        return Path(raw) if raw else None

    monkeypatch.setattr(recordings_repo, 'safe_storage_path', blocking_safe_path)
    errors: list[BaseException] = []
    purged_ids: list[int] = []

    def run_purge() -> None:
        try:
            purged_ids.extend(
                row['id'] for row in database.purge_recordings(max_storage_bytes=1000)
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_purge)
    worker.start()
    try:
        assert blocked.wait(5), 'purge did not reach the later file check'
        write_error = None
        try:
            with closing(sqlite3.connect(str(database.database_path), timeout=0.5)) as conn:
                conn.execute(
                    'INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)',
                    ('concurrent-write', 'ok', '2026-01-01T00:00:00+00:00'),
                )
                conn.commit()
        except sqlite3.OperationalError as exc:
            write_error = exc
    finally:
        release.set()
        worker.join(5)

    assert write_error is None, f'concurrent write blocked during purge file scan: {write_error}'
    assert not worker.is_alive()
    assert errors == []
    assert purged_ids == [ids[2]]


def test_cleanup_incomplete_recordings_scans_and_deletes_in_bounded_pages(
    tmp_path, monkeypatch,
) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(
        recordings_repo,
        'safe_storage_path',
        lambda raw, **_kwargs: Path(raw) if raw else None,
    )
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    database = _new_database(tmp_path, 'cleanup.sqlite3')
    batch_sizes = _record_child_batch_sizes(database, monkeypatch)
    now = '2026-01-01T00:00:00+00:00'
    paths = [
        tmp_path / 'empty-1.mp4',
        tmp_path / 'empty-2.mp4',
        tmp_path / 'good.mp4',
        tmp_path / 'empty-4.mp4',
        tmp_path / 'missing.mp4',
    ]
    for path in (paths[0], paths[1], paths[3]):
        path.touch()
    paths[2].write_bytes(b'video')
    ids = _bulk_add_recordings(database, [
        (now, str(path), None) for path in paths
    ])
    database.add_recording_labels(ids[0], ['person'])
    traced_sql: list[str] = []
    original_connect = database.connect

    @contextmanager
    def traced_connect():
        with original_connect() as connection:
            connection.set_trace_callback(traced_sql.append)
            yield connection
            connection.set_trace_callback(None)

    monkeypatch.setattr(database, 'connect', traced_connect)

    removed = database.cleanup_incomplete_recordings()
    monkeypatch.setattr(database, 'connect', original_connect)

    assert [row['id'] for row in removed] == [ids[0], ids[1], ids[3]]
    assert batch_sizes == [2, 1]
    assert max(batch_sizes) <= 2
    assert database.get_recording(ids[2]) is not None
    assert database.get_recording(ids[4]) is not None
    assert all(database.get_recording(recording_id) is None for recording_id in (ids[0], ids[1], ids[3]))
    with database.connect() as connection:
        assert connection.execute(
            'SELECT COUNT(*) FROM recording_labels WHERE recording_id = ?',
            (ids[0],),
        ).fetchone()[0] == 0
    cleanup_queries = [
        sql for sql in traced_sql
        if 'SELECT * FROM recordings' in sql and 'ORDER BY id ASC' in sql
    ]
    assert len(cleanup_queries) >= 4
    assert any(
        'WHERE id >' in sql and 'ORDER BY id ASC LIMIT' in sql
        for sql in cleanup_queries
    )
    assert all('LIMIT' in sql for sql in cleanup_queries)


def test_cleanup_does_not_hold_write_lock_while_file_scan_is_blocked(
    tmp_path, monkeypatch,
) -> None:
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    database = _new_database(tmp_path, 'cleanup-lock.sqlite3')
    now = '2026-01-01T00:00:00+00:00'
    paths = [
        tmp_path / 'empty-1.mp4',
        tmp_path / 'good-2.mp4',
        tmp_path / 'empty-3.mp4',
        tmp_path / 'good-4.mp4',
    ]
    paths[0].touch()
    paths[1].write_bytes(b'video')
    paths[2].touch()
    paths[3].write_bytes(b'video')
    ids = _bulk_add_recordings(database, [
        (now, str(path), None) for path in paths
    ])
    blocked = threading.Event()
    release = threading.Event()

    def blocking_safe_path(raw, **_kwargs):
        if str(raw) == str(paths[3]):
            blocked.set()
            assert release.wait(5)
        return Path(raw) if raw else None

    monkeypatch.setattr(recordings_repo, 'safe_storage_path', blocking_safe_path)
    errors: list[BaseException] = []
    removed: list[dict] = []

    def run_cleanup() -> None:
        try:
            removed.extend(database.cleanup_incomplete_recordings())
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_cleanup)
    worker.start()
    try:
        assert blocked.wait(5), 'cleanup did not reach the blocked file check'
        write_error = None
        try:
            with closing(sqlite3.connect(str(database.database_path), timeout=0.5)) as conn:
                assert conn.execute(
                    'SELECT 1 FROM recordings WHERE id = ?', (ids[0],),
                ).fetchone() is None, 'the earlier page was not deleted before the block'
                conn.execute(
                    'INSERT INTO app_settings(key, value, updated_at) VALUES (?, ?, ?)',
                    ('cleanup-concurrent-write', 'ok', '2026-01-01T00:00:00+00:00'),
                )
                conn.commit()
        except sqlite3.OperationalError as exc:
            write_error = exc
    finally:
        release.set()
        worker.join(5)

    assert write_error is None, f'concurrent write blocked during cleanup scan: {write_error}'
    assert not worker.is_alive()
    assert errors == []
    assert [row['id'] for row in removed] == [ids[0], ids[2]]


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
        and 'WHERE (started_at, id) <' in sql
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


def test_saved_recordings_survive_age_size_and_stale_cleanup_candidates(tmp_path, monkeypatch):
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(recordings_repo, 'safe_storage_path', lambda raw, **_kwargs: Path(raw))
    database = _new_database(tmp_path, 'saved.sqlite3')
    saved_path, expired_path, recent_path = [
        tmp_path / name for name in ('saved.mp4', 'expired.mp4', 'recent.mp4')
    ]
    for path in (saved_path, expired_path, recent_path):
        path.write_bytes(b'x' * 100)
    saved, expired, recent = _bulk_add_recordings(database, [
        ('2026-01-01T00:00:00+00:00', str(saved_path), None),
        ('2026-01-01T00:00:00+00:00', str(expired_path), None),
        ('2026-02-01T00:00:00+00:00', str(recent_path), None),
    ])
    assert database.set_recording_saved(saved, True)
    assert [r['id'] for r in database.purge_recordings(older_than='2026-02-01T00:00:00+00:00')] == [expired]
    # Saved media uses the same capacity, so both 100-byte clips cannot fit.
    assert [r['id'] for r in database.purge_recordings(max_storage_bytes=150)] == [recent]
    # A cleanup pass can have selected the row before the user saved it.
    with database.connect() as connection:
        assert database._purge_recording_batch(connection, [saved], None) == []
    assert database.get_recording(saved)['is_saved'] is True


def test_saved_column_migrates_existing_recordings(tmp_path):
    database = _new_database(tmp_path, 'legacy.sqlite3')
    existing, = _bulk_add_recordings(database, [
        ('2026-01-01T00:00:00+00:00', str(tmp_path / 'existing.mp4'), None),
    ])
    with database.connect() as connection:
        connection.execute('DROP INDEX idx_recordings_saved')
        connection.execute('ALTER TABLE recordings DROP COLUMN is_saved')

    migrated = _new_database(tmp_path, 'legacy.sqlite3')
    assert migrated.get_recording(existing)['is_saved'] is False
    assert migrated.set_recording_saved(existing, True)
    reopened = _new_database(tmp_path, 'legacy.sqlite3')
    assert reopened.get_recording(existing)['is_saved'] is True


def test_size_purge_keeps_recordings_on_an_unmounted_drive(tmp_path, monkeypatch, caplog):
    """An unmounted drive leaves an empty directory that new clips then fill.

    Neither the missing files nor crossing the cap with the new clips may delete
    the rows of footage that is still on the drive.
    """
    recordings_repo = importlib.import_module('app.db.recordings')
    monkeypatch.setattr(recordings_repo, 'safe_storage_path', lambda raw, **_kwargs: Path(raw))
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    database = _new_database(tmp_path, 'unmounted.sqlite3')
    mount, drive = tmp_path / 'recordings', tmp_path / 'drive'
    mount.mkdir()
    base = datetime.now(timezone.utc) - timedelta(days=2)

    def add(start: int, count: int) -> list[int]:
        rows = []
        for index in range(start, start + count):
            clip = mount / f'clip-{index}.mp4'
            clip.write_bytes(b'x' * 100)
            rows.append(((base + timedelta(minutes=index)).isoformat(), str(clip), None))
        return _bulk_add_recordings(database, rows)

    on_drive = add(0, 5)
    mount.rename(drive)
    mount.mkdir()

    with caplog.at_level('WARNING', logger='daygle.ai.recording'):
        assert database.purge_recordings(max_storage_bytes=250) == []
        local = add(10, 4)
        purged = database.purge_recordings(max_storage_bytes=250)
    assert [row['id'] for row in purged] == local[:2]
    assert all(database.get_recording(recording_id) for recording_id in on_drive)
    # One warning for the whole outage, not one per sweep.
    assert [r.args for r in caplog.records if 'drive is mounted' in r.getMessage()] == [(5,)]

    # Mounted again: the newest drive clips count toward the cap as before.
    mount.rename(tmp_path / 'local')
    drive.rename(mount)
    purged = database.purge_recordings(max_storage_bytes=250)
    assert [row['id'] for row in purged] == on_drive[:3]

    # The age limit still applies while the files are missing.
    mount.rename(drive)
    purged = database.purge_recordings(
        older_than=(base + timedelta(days=1)).isoformat(), max_storage_bytes=250,
    )
    assert [row['id'] for row in purged] == on_drive[3:] + local[2:]
