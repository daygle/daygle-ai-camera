"""AI tags and descriptions for sound events.

A sound has no snapshot, so the model is shown a frame of the clip the sound
is in, once that clip is saved.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from datetime import datetime, timedelta, UTC
from pathlib import Path

import cv2
import numpy as np
import pytest

from tests.support import _load_app, _m, add_event

START = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=10)


@pytest.fixture()
def sounds(tmp_path, monkeypatch):
    """A database with helpers for clips, and a model that returns what it is shown."""
    from app import ai_verification as av, media_utils
    from app.database import EventDatabase

    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg is not installed')
    clip = tmp_path / 'red-then-blue.mp4'
    subprocess.run(
        ['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=red:s=64x48:r=5:d=5', '-f', 'lavfi', '-i',
         'color=blue:s=64x48:r=5:d=5', '-filter_complex', '[0][1]concat', '-pix_fmt', 'yuv420p', str(clip)], check=True)
    db = EventDatabase(str(tmp_path / 'sounds.sqlite3'))
    settings = {**av.DEFAULT_AI_VERIFICATION_SETTINGS, 'describe_sounds': 'both'}
    shown: list[str] = []

    def describe(_self, image, _camera='', **_kw):
        blue, _green, red = cv2.imdecode(np.frombuffer(image, np.uint8), cv2.IMREAD_COLOR).mean(axis=(0, 1))
        shown.append('red' if red > blue else 'blue')
        return 'A cat on the lawn.', ['cat', 'garden']

    monkeypatch.setattr(av._state, 'database', db)
    monkeypatch.setattr(av, 'effective_ai_verification_settings', lambda: dict(settings))
    monkeypatch.setattr(av.VisionVerifier, 'describe', describe)
    monkeypatch.setattr(media_utils, '_storage_roots', lambda _roots: [tmp_path])
    monkeypatch.setattr(av, '_catch_up_attempted', set())

    class Pool:
        """Runs each job at once."""

        def submit(self, fn, *args, **_kw):
            fn(*args)
            return True

    monkeypatch.setattr('app.postprocess_pool.verification_pool', lambda: Pool())

    def sound(seconds, **metadata):
        return add_event(
            db, created_at=(START + timedelta(seconds=seconds)).isoformat(), source='sound', snapshot_path=None,
            detections=[], metadata={'source': 'sound-detection', 'camera_id': 'front', 'camera_name': 'Front',
                                     'label': 'dog_bark', 'class_label': 'Dog Bark', **metadata})

    def record(*event_ids, path=clip):
        recording_id = db.add_recording(
            event_id=event_ids[0], camera_id='front', started_at=START.isoformat(),
            ended_at=(START + timedelta(seconds=10)).isoformat(), duration_seconds=10, file_path=str(path),
            thumbnail_path=None, source='rtsp', created_at=START.isoformat(), labels=['dog_bark'])
        for event_id in event_ids:
            db.set_event_recording(event_id, recording_id)
        return recording_id

    return type('Sounds', (), {
        'av': av, 'db': db, 'settings': settings, 'shown': shown, 'sound': staticmethod(sound),
        'record': staticmethod(record), 'tmp_path': tmp_path})


def _written(db, event_id):
    return (db.get_event(event_id)['metadata'] or {}).get('ai_description')


def test_each_sound_is_described_from_its_own_moment_of_the_clip(sounds):
    early, late, past_the_end = sounds.sound(1), sounds.sound(7), sounds.sound(30)
    recording_id = sounds.record(early, late, past_the_end)
    assert sounds.av.submit_sound_descriptions(recording_id) == 3
    assert sounds.shown == ['red', 'blue', 'blue']
    assert _written(sounds.db, early)['text'] == 'A cat on the lawn.'
    assert _written(sounds.db, late)['tags'] == ['cat', 'garden']
    clip = sounds.db.list_recordings_page(limit=5)[0][0]
    assert clip['ai_labels'] == ['cat', 'garden'], 'a cat the detector missed is now on the recording'
    assert clip['labels'] == ['dog_bark'], 'an AI tag is not a detection'


def test_sounds_are_left_alone_unless_asked_for(sounds):
    recording_id = sounds.record(sounds.sound(1))
    sounds.settings.update(describe_sounds='off', describe_alerts='both', describe_other_events='both')
    assert sounds.av.submit_sound_descriptions(recording_id) == 0
    assert sounds.av.catch_up_once() is False, 'Other Events does not cover sounds'
    sounds.settings.update(describe_sounds='tags', camera_ids=['back'])
    assert sounds.av.submit_sound_descriptions(recording_id) == 0
    assert sounds.shown == []


def test_a_sound_waits_for_real_footage(sounds):
    """Not recorded, still recording, and a placeholder clip give no picture;
    the catch-up must not use up its one try on them."""
    sounds.sound(1)
    waiting = sounds.sound(2)
    sounds.record(waiting, path=sounds.tmp_path / 'later.mp4')
    sounds.record(sounds.sound(3, clip_placeholder=True))
    assert sounds.av.catch_up_once() is False
    shutil.copy(sounds.tmp_path / 'red-then-blue.mp4', sounds.tmp_path / 'later.mp4')
    assert sounds.av.catch_up_once() is True
    assert _written(sounds.db, waiting) and sounds.shown == ['red']
    assert sounds.av.catch_up_once() is False


def test_past_sounds_are_described_and_searchable_with_only_sounds_on(sounds):
    from app.ai_search import model_available

    event_id = sounds.sound(1)
    sounds.record(event_id)
    assert model_available(sounds.settings) is True
    assert [event['id'] for event in sounds.av._undescribed_events(START.isoformat())] == [event_id]
    sounds.av._run_backfill([sounds.db.get_event(event_id)])
    assert _written(sounds.db, event_id)


def test_a_sound_never_fires_an_ai_tag_alert(sounds, monkeypatch):
    fired = []
    monkeypatch.setattr('app.ai_tag_alerts.evaluate_event', lambda *args: fired.append(args))
    monkeypatch.setattr('app.ai_tag_alerts.camera_has_rules', lambda _camera: True)
    monkeypatch.setattr('app.ai_tag_alerts.camera_rule_match_modes', lambda *_args: {'tags'})
    recording_id = sounds.record(sounds.sound(1))
    sounds.settings['describe_sounds'] = 'off'
    assert sounds.av.submit_sound_descriptions(recording_id) == 0
    sounds.settings['describe_sounds'] = 'tags'
    assert sounds.av.submit_sound_descriptions(recording_id) == 1
    assert sounds.shown == ['red'] and fired == []


def test_the_setting_is_checked():
    from fastapi import HTTPException

    from app.ai_verification import validate_ai_verification_settings

    assert validate_ai_verification_settings({})['describe_sounds'] == 'off'
    assert validate_ai_verification_settings({'describe_sounds': ' Both '})['describe_sounds'] == 'both'
    with pytest.raises(HTTPException):
        validate_ai_verification_settings({'describe_sounds': 'loud'})


@pytest.mark.parametrize('camera_answers', [True, False])
def test_a_finished_clip_queues_its_sounds(tmp_path, monkeypatch, camera_answers):
    """The real recording step queues them once the footage is saved; the
    placeholder written when the camera fails is marked instead."""
    _load_app(tmp_path, monkeypatch)
    state = _m().state
    queued: list[int] = []
    monkeypatch.setattr('app.ai_verification.submit_sound_descriptions', queued.append)

    class Service:
        def write_rtsp_clip(self, _url, path, *_args, **_kw):
            if not camera_answers:
                raise RuntimeError('Stream unavailable')
            self.write_event_clip(path)

        def write_event_clip(self, path, *_args):
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_bytes(b'clip')

    monkeypatch.setattr(state, 'recording_service', Service())
    state.active_rtsp_recordings.clear()
    db, now = state.database, datetime.now(UTC).isoformat()
    path = tmp_path / 'recordings' / 'bark.mp4'
    event_id = add_event(db, created_at=now, source='sound', snapshot_path=None, detections=[],
                         metadata={'source': 'sound-detection', 'label': 'dog_bark'})
    recording_id = db.add_recording(
        event_id=event_id, camera_id=None, started_at=now, ended_at=now, duration_seconds=1, file_path=str(path),
        thumbnail_path=None, source='rtsp', created_at=now, labels=['dog_bark'])
    db.set_event_recording(event_id, recording_id)
    _m().recording_extension.start_rtsp_recording_capture(
        'rtsp://192.168.40.101/live', {'file_path': str(path), 'duration_seconds': 1, 'trigger_type': 'alert'},
        event_id, [{'label': 'dog_bark'}], recording_id=recording_id)

    def marked():
        return bool(db.get_event(event_id)['metadata'].get('clip_placeholder'))

    deadline = time.time() + 15
    while not queued and not marked() and time.time() < deadline:
        time.sleep(0.05)
    assert (queued, marked()) == (([recording_id], False) if camera_answers else ([], True))
    state.active_rtsp_recordings.clear()
