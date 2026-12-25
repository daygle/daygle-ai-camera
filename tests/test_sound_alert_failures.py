"""A sound alert must survive an error in the code that handles it."""
from __future__ import annotations

import numpy as np
import pytest

import app.sound_detector as sound_detector
from tests.support import _load_app, _m

AUDIO = np.zeros(16000, dtype=np.float32)


class _Heard:
    """Drives a detector with a fake clock and scores; the callback fails on demand."""

    def __init__(self, monkeypatch, failures: int, cooldown: float = 30.0):
        self.failures = failures
        self.calls: list[tuple[float, str, float]] = []
        self.now = 1000.0
        self.score = 0.0
        heard = self

        class _Clock:
            time = staticmethod(lambda: heard.now)

        class _Yamnet:
            backend_name = 'test'

            @staticmethod
            def score_all(_audio):
                return {'doorbell': heard.score}

        monkeypatch.setattr(sound_detector, 'time', _Clock)
        monkeypatch.setattr(sound_detector, '_yamnet', _Yamnet)
        monkeypatch.setattr(
            sound_detector, 'SOUND_CLASSES', {'doorbell': {'label': 'Doorbell'}},
        )
        self.detector = sound_detector.SoundDetector(
            self._on_detect,
            [{'class': 'doorbell', 'name': 'Front door', 'enabled': True,
              'confidence_threshold': 0.5, 'cooldown_seconds': cooldown}],
        )

    def _on_detect(self, _class_id, name, confidence, _meta):
        self.calls.append((self.now, name, confidence))
        if self.failures:
            self.failures -= 1
            raise RuntimeError('database is locked')

    def at(self, now: float, score: float = 0.0) -> None:
        self.now, self.score = now, score
        self.detector._handle_chunk(AUDIO)


def test_a_failed_sound_alert_is_retried_after_the_sound_has_ended(monkeypatch):
    heard = _Heard(monkeypatch, failures=1)
    heard.at(1000.0, score=0.9)
    heard.at(1000.5)
    heard.at(1000.0 + sound_detector.CALLBACK_RETRY_SECONDS)
    assert heard.calls == [(1000.0, 'Front door', 0.9), (1005.0, 'Front door', 0.9)]
    # Delivered: nothing is retried again, and the cooldown runs from the alert.
    heard.at(1034.0, score=0.9)
    assert len(heard.calls) == 2
    heard.at(1036.0, score=0.9)
    assert len(heard.calls) == 3


def test_a_retry_and_a_fresh_detection_do_not_both_alert(monkeypatch):
    """The cooldown can end just as the retry is due, with the sound still going."""
    heard = _Heard(monkeypatch, failures=1, cooldown=sound_detector.CALLBACK_RETRY_SECONDS)
    for step in range(12):
        heard.at(1000.0 + step * 0.5, score=0.9)
    assert [now for now, *_ in heard.calls] == [1000.0, 1005.0]


def test_a_continuing_sound_does_not_hammer_a_failing_callback(monkeypatch):
    heard = _Heard(monkeypatch, failures=100)
    for step in range(20):  # ten seconds of sound, classified twice a second
        heard.at(1000.0 + step * 0.5, score=0.9)
    assert [now for now, *_ in heard.calls] == [1000.0, 1005.0]


def test_the_cooldown_is_lifted_when_every_attempt_failed(monkeypatch):
    heard = _Heard(monkeypatch, failures=sound_detector.CALLBACK_MAX_ATTEMPTS)
    for now in (1000.0, 1005.0, 1010.0):
        heard.at(now, score=0.9 if now == 1000.0 else 0.0)
    assert len(heard.calls) == sound_detector.CALLBACK_MAX_ATTEMPTS
    heard.at(1020.0)
    assert len(heard.calls) == sound_detector.CALLBACK_MAX_ATTEMPTS  # given up
    heard.at(1021.0, score=0.8)  # well inside the 30 s cooldown
    assert heard.calls[-1] == (1021.0, 'Front door', 0.8)


def test_hearing_the_sound_again_replaces_a_pending_retry(monkeypatch):
    heard = _Heard(monkeypatch, failures=1, cooldown=2.0)
    heard.at(1000.0, score=0.9)
    heard.at(1003.0, score=0.7)
    heard.at(1010.0)
    assert [now for now, *_ in heard.calls] == [1000.0, 1003.0]


@pytest.mark.parametrize('failing_step', ['prime', 'attach'])
def test_a_recording_failure_does_not_lose_the_sound_notification(tmp_path, monkeypatch, failing_step):
    _load_app(tmp_path, monkeypatch)
    import app.recording_extension as recording_extension
    import app.sound_monitor as sound_monitor

    def fail(*_args, **_kwargs):
        raise OSError('disk full')

    state = _m().state
    monkeypatch.setattr(state, 'cameras_config', [{
        'id': 'sound-cam', 'name': 'Sound Camera', 'stream_url': 'rtsp://camera.test/stream',
        'detection': {'sound': {'enabled': True, 'rules': [{
            'class': 'cat_meow', 'name': 'Cat', 'enabled': True, 'record_on_detect': True,
            'push_enabled': True,
        }]}},
    }])
    monkeypatch.setattr(
        state.recording_service, 'prime_rtsp_prebuffer',
        fail if failing_step == 'prime' else lambda **_kwargs: None,
    )
    monkeypatch.setattr(recording_extension, 'attach_event_recording', fail)
    queued = []
    monkeypatch.setattr(
        sound_monitor, 'submit_sound_alert_notification',
        lambda _delivery, _alerts, event_id, _rule: queued.append(event_id),
    )

    sound_monitor._on_sound_detected('sound-cam', 'cat_meow', 'Cat', 0.9, {'backend': 'test'})

    assert len(queued) == 1
    assert state.database.get_event(queued[0]) is not None
