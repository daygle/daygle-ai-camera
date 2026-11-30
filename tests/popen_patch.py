"""Thread-scoped ``subprocess.Popen`` fakes for tests.

``monkeypatch.setattr(some_module.subprocess, 'Popen', fake)`` does not patch
``some_module``: ``some_module.subprocess`` *is* the global ``subprocess``
module, so the fake replaces ``Popen`` for the whole process. A background
thread left running by an earlier test (the GPU metrics refresher, the
playback pre-converter, a recording worker that has not wound down yet) that
calls ``subprocess.Popen`` -- or ``subprocess.run``, which calls ``Popen`` --
mid-test then reaches the fake. The test records that stranger's command as its
own, or the fake's side effects (setting a stop event, counting launches) fire
for it. That is how ``test_continuous_chunk_recording_maps_optional_audio_to_aac``
flaked on CI with ``'-map' is not in list``.

:func:`patch_popen` installs the fake only for threads the test itself owns:
the thread installing the patch and any thread started after it (e.g. a worker
thread the test launches). Threads that were already running when the patch was
installed keep the real ``Popen``.

Not collected by pytest (no ``test_`` prefix).
"""
from __future__ import annotations

import subprocess
import threading
from typing import Any, Callable


def patch_popen(monkeypatch, fake: Callable[..., Any], target: Any = subprocess) -> None:
    """Replace ``target.Popen`` with ``fake`` for this test's threads only.

    ``target`` defaults to the ``subprocess`` module; passing
    ``some_module.subprocess`` is equivalent and keeps call sites readable.

    Pre-existing threads are tracked by ``Thread`` object, not by
    ``threading.get_ident()``: the OS reuses thread idents, so a worker the
    test starts could inherit a finished foreign thread's ident and be
    misrouted to the real ``Popen``. The objects are held for the life of
    the patch, so a new thread can never compare equal to one of them.
    """
    original = target.Popen
    current = threading.current_thread()
    foreign = frozenset(t for t in threading.enumerate() if t is not current)

    def scoped_popen(*args: Any, **kwargs: Any) -> Any:
        if threading.current_thread() in foreign:
            return original(*args, **kwargs)
        return fake(*args, **kwargs)

    monkeypatch.setattr(target, 'Popen', scoped_popen)
