"""Recordings survive a changed or symlinked recordings folder, playback copies
do not outlive their clip, and a full backup never fills the drive."""

from __future__ import annotations

import logging
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.recording_files import sweep_orphaned_recording_artifacts
from tests.support import symlink_or_skip

CLIP = 'event_1_20260101_000000_000000.mp4'
CHUNK = 'continuous-front/continuous_front_20260101T000000.mp4'
NOW = '2026-01-01T00:00:00+00:00'


@pytest.fixture
def library(tmp_path, monkeypatch):
    """A database plus ``use(folder)`` to set the recordings folder."""
    # Imported here: other tests reload the app modules.
    from app import backup, state
    from app.database import EventDatabase

    database = EventDatabase(str(tmp_path / 'events.sqlite3'))
    monkeypatch.setattr(state, 'database', database)

    def use(folder: Path) -> None:
        # As the Settings page saves it.
        database.set_setting('storage', {'data_dir': str(tmp_path), 'recordings_dir': str(folder)}, NOW)
        monkeypatch.setattr(state, 'recording_service', SimpleNamespace(recordings_dir=folder))
        monkeypatch.setattr(backup, '_orphan_sweep_last_started', None)

    return SimpleNamespace(database=database, use=use, sweep=backup._sweep_orphans_after_retention)


def _old_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'video')
    then = time.time() - 7200
    os.utime(path, (then, then))
    return path


def _add(database, path: Path) -> int:
    return database.add_recording(
        event_id=None, camera_id='front', started_at=NOW, ended_at=NOW, duration_seconds=5,
        file_path=str(path), thumbnail_path=None, source='rtsp', created_at=NOW,
    )


def test_recordings_copied_to_a_new_folder_are_kept_and_play(library, tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    library.use(old)
    ids = [_add(library.database, _old_file(old / name)) for name in (CLIP, CHUNK)]
    shutil.copytree(old, new)
    library.use(new)

    library.sweep()
    library.database.relink_moved_recordings()

    assert library.database.cleanup_incomplete_recordings() == []
    for recording_id, name in zip(ids, (CLIP, CHUNK), strict=True):
        recording = library.database.get_recording(recording_id)
        assert recording['media_ready'] is True
        assert recording['file_path'] == str(new / name)
        assert (new / name).exists()


def test_recordings_left_in_the_old_folder_return_when_it_is_set_again(library, tmp_path):
    old, new = tmp_path / 'old', tmp_path / 'new'
    new.mkdir()
    library.use(old)
    recording_id = _add(library.database, _old_file(old / CLIP))

    library.use(new)
    library.sweep()
    assert library.database.cleanup_incomplete_recordings() == []
    library.use(old)
    library.sweep()

    assert library.database.get_recording(recording_id)['media_ready'] is True


def test_sweep_keeps_a_known_clip_whose_row_names_another_folder(tmp_path):
    clip = _old_file(tmp_path / 'new' / CLIP)
    sweep_orphaned_recording_artifacts(tmp_path / 'new', referenced_paths={str(tmp_path / 'old' / CLIP)})
    assert clip.exists()


def test_a_symlinked_recordings_folder_works(library, tmp_path):
    from app import media_utils

    (tmp_path / 'drive').mkdir()
    link = tmp_path / 'recordings'
    symlink_or_skip(tmp_path / 'drive', link)
    library.use(link)
    recording_id = _add(library.database, _old_file(link / CLIP))

    assert library.database.get_recording(recording_id)['media_ready'] is True
    assert library.database.cleanup_incomplete_recordings() == []
    # The folder itself is trusted, links inside it are still refused.
    secret = _old_file(tmp_path / 'secret.mp4')
    symlink_or_skip(secret, link / 'planted.mp4')
    assert media_utils.safe_storage_path(link / 'planted.mp4') is None


def test_a_clip_deleted_during_its_conversion_leaves_no_copy(tmp_path, monkeypatch):
    from app import media_utils

    clip = _old_file(tmp_path / CLIP)
    copy = media_utils.recording_playback_sidecar_path(clip)

    def convert(source, output, **_kwargs):
        output.write_bytes(b'copy')
        source.unlink()

    monkeypatch.setattr(media_utils, 'transcode_recording_to_mp4', convert)
    monkeypatch.setattr(media_utils, 'mp4_is_browser_playable', lambda _path: False)
    media_utils.recording_stream_path(clip)
    assert not copy.exists()


def test_sweep_removes_copies_only_when_their_clip_is_gone(tmp_path):
    kept_clip = _old_file(tmp_path / CLIP)
    kept = _old_file(tmp_path / CLIP.replace('.mp4', '.h264-audio.mp4'))
    # A clip that cannot be seen right now, but that the database knows.
    known = _old_file(tmp_path / 'event_2_20260101_000000_000000.h264-audio.mp4')
    orphans = [
        _old_file(tmp_path / 'event_3_20260101_000000_000000.h264-audio.mp4'),
        _old_file(tmp_path / 'event_3_20260101_000000_000000.track.json'),
        _old_file(tmp_path / 'continuous-front' / 'continuous_front_20260101T010000.h264-audio.mp4'),
    ]
    unrelated = _old_file(tmp_path / 'holiday.browser.mp4')

    report = sweep_orphaned_recording_artifacts(
        tmp_path, referenced_paths={str(kept_clip), str(tmp_path / 'event_2_20260101_000000_000000.mp4')},
    )

    assert all(path.exists() for path in (kept_clip, kept, known, unrelated))
    assert not any(path.exists() for path in orphans)
    assert report['orphaned_copies'] == 3


def test_full_backup_is_refused_before_it_fills_the_drive(library, tmp_path, monkeypatch):
    from app import backup, storage_metrics

    library.use(tmp_path / 'recordings')
    _old_file(tmp_path / 'recordings' / CLIP)
    monkeypatch.setattr(
        storage_metrics, 'volume_usage', lambda _path: {'total_bytes': 1000, 'used_bytes': 990, 'free_bytes': 10},
    )
    with pytest.raises(HTTPException) as refused:
        backup.create_full_backup()
    assert refused.value.status_code == 507
    assert not list((tmp_path / 'backups').glob('*.zip'))


def test_saved_recordings_over_the_limit_are_reported_once(library, tmp_path, caplog):
    library.use(tmp_path / 'recordings')
    library.database.set_recording_saved(_add(library.database, _old_file(tmp_path / 'recordings' / CLIP)), True)
    with caplog.at_level(logging.WARNING):
        library.database.purge_recordings(max_storage_bytes=1)
        library.database.purge_recordings(max_storage_bytes=1)
    assert sum('Saved recordings alone' in record.message for record in caplog.records) == 1
