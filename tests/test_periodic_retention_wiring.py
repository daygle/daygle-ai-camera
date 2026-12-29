"""The periodic maintenance tick runs the session and retention purges.

Also covers the retention policy's handling of non-positive bounds, which the
settings API clamps to >= 1 but a hand-edited YAML / restored database can
still carry.
"""

from tests.support import _load_app, _server


def test_maintenance_tick_runs_session_and_retention_cleanup(tmp_path, monkeypatch):
    app, _db = _load_app(tmp_path, monkeypatch)
    import app.state as state

    captured = {}
    monkeypatch.setattr(
        state.database, 'start_maintenance',
        lambda interval_seconds=900.0, callback=None: captured.setdefault('callback', callback),
    )
    server, thread, _base_url = _server(app)
    try:
        assert captured.get('callback') is not None
        calls = []
        monkeypatch.setattr(state.auth, 'cleanup_expired_sessions', lambda: calls.append('auth'))
        monkeypatch.setattr('app.backup.purge_recordings_by_policy', lambda: calls.append('recordings'))
        # Outside the retention policy, which does nothing with Auto Purge off.
        monkeypatch.setattr(state.database, 'relink_moved_recordings', lambda: calls.append('relink'))
        captured['callback']()
        assert calls == ['relink', 'recordings', 'auth']
    finally:
        server.should_exit = True
        thread.join(timeout=5)


class _RecordingDatabase:
    def __init__(self) -> None:
        self.purge_kwargs: dict = {}
        self.event_cutoffs: list = []

    def purge_recordings(self, **kwargs):
        self.purge_kwargs = kwargs
        return []

    def purge_events_without_recordings(self, _event_ids):
        return []

    def purge_expired_events_without_recordings(self, older_than):
        self.event_cutoffs.append(older_than)
        return []


def _run_policy(monkeypatch, recording_settings):
    import app.backup as backup
    import app.state as state

    database = _RecordingDatabase()
    monkeypatch.setattr(backup, 'effective_recording_config', lambda: recording_settings)
    monkeypatch.setattr(state, 'database', database)
    monkeypatch.setattr(backup, 'delete_recording_files', lambda _rows: None)
    monkeypatch.setattr(backup, 'delete_snapshot_files', lambda _rows: (0, 0))
    backup.purge_recordings_by_policy()
    return database


def test_non_positive_retention_bounds_mean_unlimited(monkeypatch):
    """A hand-edited ``0`` must not mean "cutoff now, cap zero bytes".

    Taken literally, ``retention_days: 0`` computes a cutoff of the current
    instant and ``max_storage_gb: 0`` a zero-byte cap, so one sweep would
    delete every recording. The settings API clamps both to >= 1, but this
    policy also reads config YAML and a restored database, where 0 is how the
    rest of the codebase spells "no limit" (storage_metrics reports a missing
    cap as None for ``max_gb <= 0``; face-recognition ``retention_days`` is
    documented as "0 = keep indefinitely").
    """
    database = _run_policy(monkeypatch, {
        'retention_days': 0, 'max_storage_gb': 0, 'auto_purge_enabled': True,
    })
    assert database.purge_kwargs['older_than'] is None
    assert database.purge_kwargs['max_storage_bytes'] is None
    # No age bound means no age sweep at all (a NULL cutoff matches nothing).
    assert database.event_cutoffs == []


def test_negative_retention_bounds_mean_unlimited(monkeypatch):
    database = _run_policy(monkeypatch, {
        'retention_days': -5, 'max_storage_gb': -1, 'auto_purge_enabled': True,
    })
    assert database.purge_kwargs['older_than'] is None
    assert database.purge_kwargs['max_storage_bytes'] is None


def test_positive_retention_bounds_are_passed_through(monkeypatch):
    database = _run_policy(monkeypatch, {
        'retention_days': 7, 'max_storage_gb': 5, 'auto_purge_enabled': True,
    })
    assert database.purge_kwargs['max_storage_bytes'] == 5 * 1024 ** 3
    assert database.purge_kwargs['older_than'] is not None
    assert len(database.event_cutoffs) == 1


def test_failed_later_batch_does_not_orphan_events_from_earlier_batch(
    tmp_path, monkeypatch,
):
    import importlib
    from datetime import datetime, timezone

    import app.backup as backup
    import app.state as state
    from tests.support import add_event

    recordings_repo = importlib.import_module('app.db.recordings')
    database_module = importlib.import_module('app.database')
    database = database_module.EventDatabase(str(tmp_path / 'retention.sqlite3'))
    monkeypatch.setattr(recordings_repo, '_SQLITE_BATCH_SIZE', 2)
    event_id = add_event(
        database,
        created_at=datetime.now(timezone.utc).isoformat(),
        source='motion',
        snapshot_path=None,
        detections=[],
    )
    old_started = '2000-01-01T00:00:00+00:00'
    with database.connect() as connection:
        for index in range(3):
            connection.execute(
                """
                INSERT INTO recordings (
                    event_id, camera_id, started_at, ended_at, duration_seconds,
                    file_path, source, trigger_type, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id if index == 0 else None,
                    'front', old_started, old_started, 1.0,
                    str(tmp_path / f'old-{index}.mp4'), 'camera', 'motion', old_started,
                ),
            )
    real_batch = database._purge_recording_batch
    batch_calls = {'count': 0}

    def fail_second_batch(db, recording_ids, linked_event_ids):
        batch_calls['count'] += 1
        if batch_calls['count'] == 2:
            raise RuntimeError('second batch failed')
        return real_batch(db, recording_ids, linked_event_ids)

    monkeypatch.setattr(database, '_purge_recording_batch', fail_second_batch)
    monkeypatch.setattr(backup, 'effective_recording_config', lambda: {
        'retention_days': 7, 'max_storage_gb': 0, 'auto_purge_enabled': True,
    })
    monkeypatch.setattr(state, 'database', database)
    monkeypatch.setattr(backup, 'delete_recording_files', lambda _rows: None)
    monkeypatch.setattr(backup, 'delete_snapshot_files', lambda _rows: (0, 0))
    monkeypatch.setattr(backup, '_sweep_orphans_after_retention', lambda: {})

    import pytest

    with pytest.raises(RuntimeError, match='second batch failed'):
        backup.purge_recordings_by_policy()
    assert database.get_event(event_id) is None

    monkeypatch.setattr(database, '_purge_recording_batch', real_batch)
    result = backup.purge_recordings_by_policy()
    assert result['purged'] == 1
    assert database.get_event(event_id) is None
    with database.connect() as connection:
        assert connection.execute('SELECT COUNT(*) FROM recordings').fetchone()[0] == 0


def test_manual_purge_returns_recordings_oldest_first(monkeypatch):
    import app.backup as backup
    import app.state as state

    class _OutOfOrderDatabase(_RecordingDatabase):
        def purge_recordings(self, **kwargs):
            self.purge_kwargs = kwargs
            callback = kwargs['_on_purged_batch']
            callback([
                {'id': 3, 'started_at': '2026-01-01T00:03:00+00:00'},
                {'id': 4, 'started_at': '2026-01-01T00:04:00+00:00'},
            ])
            callback([
                {'id': 1, 'started_at': '2026-01-01T00:01:00+00:00'},
                {'id': 2, 'started_at': '2026-01-01T00:02:00+00:00'},
            ])
            return []

    database = _OutOfOrderDatabase()
    monkeypatch.setattr(backup, 'effective_recording_config', lambda: {
        'retention_days': 7, 'max_storage_gb': 5, 'auto_purge_enabled': True,
    })
    monkeypatch.setattr(backup, 'safe_storage_path', lambda _raw, **_kwargs: None)
    monkeypatch.setattr(state, 'database', database)
    monkeypatch.setattr(backup, 'delete_recording_files', lambda _rows: None)
    monkeypatch.setattr(backup, 'delete_snapshot_files', lambda _rows: (0, 0))
    monkeypatch.setattr(backup, '_sweep_orphans_after_retention', lambda: {})

    result = backup.purge_recordings_by_policy(force=True)

    assert [row['id'] for row in result['recordings']] == [1, 2, 3, 4]
    assert backup.purge_recordings_by_policy()['recordings'] == []


def _stub_retention(monkeypatch, calls, *, record_paths=None):
    import app.backup as backup
    import app.recording_files as recording_files

    class _Database(_RecordingDatabase):
        def recording_file_paths(self):
            return record_paths or set()

        def get_setting(self, _key):
            return None

    class _Service:
        recordings_dir = 'unused-root'

    monkeypatch.setattr(backup, 'effective_recording_config', lambda: {
        'retention_days': 7, 'max_storage_gb': 5, 'auto_purge_enabled': True,
    })
    monkeypatch.setattr(backup._state, 'database', _Database())
    monkeypatch.setattr(backup._state, 'recording_service', _Service(), raising=False)
    monkeypatch.setattr(backup, 'delete_recording_files', lambda _rows: None)
    monkeypatch.setattr(backup, 'delete_snapshot_files', lambda _rows: (0, 0))
    monkeypatch.setattr(
        recording_files, 'sweep_orphaned_recording_artifacts',
        lambda root, **kwargs: calls.append((root, kwargs)) or {
            'files_deleted': 0, 'bytes_deleted': 0,
        },
    )
    monkeypatch.setattr(backup, '_orphan_sweep_last_started', None)
    return backup


def test_retention_reclaims_files_whose_unlink_failed(monkeypatch):
    """A file locked during purge must be reclaimed without a restart."""
    calls = []
    backup = _stub_retention(monkeypatch, calls, record_paths={'/rec/kept.mp4'})
    backup.purge_recordings_by_policy()
    assert calls and calls[0][0] == 'unused-root'
    assert calls[0][1]['referenced_paths'] == {'/rec/kept.mp4'}


def test_the_after_retention_sweep_is_throttled(monkeypatch):
    calls = []
    backup = _stub_retention(monkeypatch, calls)
    clock = {'now': 100.0}
    monkeypatch.setattr(backup.time, 'monotonic', lambda: clock['now'])
    backup._sweep_orphans_after_retention()
    backup._sweep_orphans_after_retention()
    assert len(calls) == 1
    clock['now'] += backup._ORPHAN_SWEEP_INTERVAL_SECONDS
    backup._sweep_orphans_after_retention()
    assert len(calls) == 2
