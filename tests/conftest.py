"""Suite-wide test fixtures."""

import functools
import shutil
import subprocess
import threading

import pytest

try:
    import bcrypt
except ImportError:  # pragma: no cover - bcrypt is in requirements.txt
    bcrypt = None

# bcrypt's default cost (12 rounds) is deliberately slow: about 0.25s per hash
# or check. API tests set up an admin, log in and often add and log in a second
# user, so that cost alone was most of each test's runtime. Tests only need a
# valid bcrypt hash, not an expensive one, so they hash at bcrypt's minimum
# cost. app/auth.py still calls bcrypt.gensalt() with the library default in
# production; nothing here changes it.
_FAST_BCRYPT_ROUNDS = 4


@pytest.fixture(autouse=True)
def _fast_bcrypt(monkeypatch):
    if bcrypt is not None:
        monkeypatch.setattr(bcrypt, "gensalt", functools.partial(bcrypt.gensalt, _FAST_BCRYPT_ROUNDS))
    yield


@pytest.fixture(autouse=True)
def _alert_channels_up():
    """A mail or ntfy server that did not answer in one test is not remembered
    in the next, where alerts would go to the queue instead of being sent."""
    from app import alert_outbox

    alert_outbox._channel_down_until.clear()
    yield


# Every event recorded without a camera stream gets a placeholder clip that
# ffmpeg encodes from a synthetic lavfi source (RecordingService.
# _write_ffmpeg_placeholder_clip). The command, and so the clip, is the same
# every time, yet each encode costs about a second of CPU, and the live-flow
# tests trigger dozens of them. Tests therefore run each distinct synthetic
# encode once per worker and copy its output afterwards. Only an
# ffmpeg run that reads a lavfi source and writes one file (its last argument)
# is reused, and only after the real run succeeded. A test that patches
# subprocess.run itself replaces this wrapper for its own duration, so failure
# and timeout paths are still exercised as written.
_synthetic_clip_lock = threading.Lock()
_synthetic_clips: dict[tuple, str] = {}


def _synthetic_ffmpeg_key(command):
    if not isinstance(command, (list, tuple)) or len(command) < 4:
        return None
    if not all(isinstance(part, str) for part in command):
        return None
    if "ffmpeg" not in command[0].rsplit("/", 1)[-1] or "lavfi" not in command:
        return None
    if command[-1] in ("-", "pipe:", "pipe:1") or command[-1].startswith("-"):
        return None
    return tuple(command[:-1])


@pytest.fixture(scope="session")
def _synthetic_clip_dir(tmp_path_factory):
    return tmp_path_factory.mktemp("synthetic-clips")


@pytest.fixture(autouse=True)
def _reuse_synthetic_ffmpeg_clips(monkeypatch, _synthetic_clip_dir):
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        key = _synthetic_ffmpeg_key(command)
        if key is None or args:
            return real_run(command, *args, **kwargs)
        with _synthetic_clip_lock:
            cached = _synthetic_clips.get(key)
        if cached is not None:
            shutil.copyfile(cached, command[-1])
            text = kwargs.get("text") or kwargs.get("universal_newlines")
            empty = "" if text else b""
            captured = kwargs.get("capture_output")
            return subprocess.CompletedProcess(
                list(command), 0, empty if captured else None, empty if captured else None)
        result = real_run(command, *args, **kwargs)
        if result.returncode == 0:
            stored = _synthetic_clip_dir / f"clip-{len(_synthetic_clips)}-{threading.get_ident()}"
            try:
                shutil.copyfile(command[-1], stored)
            except OSError:
                return result
            with _synthetic_clip_lock:
                _synthetic_clips.setdefault(key, str(stored))
        return result

    monkeypatch.setattr(subprocess, "run", run)
    yield
