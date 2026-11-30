"""Routing rules of the thread-scoped Popen fake in tests/popen_patch.py."""
from __future__ import annotations

import subprocess
import threading

from tests.popen_patch import patch_popen


def _fake(*_args, **_kwargs):
    return 'fake'


def _call_popen_in_thread(result: list, started: threading.Event | None = None,
                          go: threading.Event | None = None) -> threading.Thread:
    def target():
        if started is not None:
            started.set()
        if go is not None:
            go.wait(5)
        result.append(subprocess.Popen(['true']))

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread


def test_installing_thread_gets_the_fake(monkeypatch):
    patch_popen(monkeypatch, _fake)
    assert subprocess.Popen(['true']) == 'fake'


def test_thread_started_after_the_patch_gets_the_fake(monkeypatch):
    patch_popen(monkeypatch, _fake)
    result: list = []
    _call_popen_in_thread(result).join(5)
    assert result == ['fake']


def test_thread_already_running_keeps_the_real_popen(monkeypatch):
    real_popen = subprocess.Popen
    started, go, result = threading.Event(), threading.Event(), []
    foreign = _call_popen_in_thread(result, started, go)
    assert started.wait(5)
    patch_popen(monkeypatch, _fake)
    go.set()
    foreign.join(5)
    (proc,) = result
    assert isinstance(proc, real_popen)
    assert proc.wait(5) == 0


def test_reused_thread_ident_is_not_mistaken_for_a_foreign_thread(monkeypatch):
    # The OS hands a finished thread's ident to the next thread, so a worker
    # the test starts must not be routed to the real Popen just because it
    # inherited the ident of a thread that was alive at patch time.
    started, go = threading.Event(), threading.Event()
    foreign = _call_popen_in_thread([], started, go)
    assert started.wait(5)
    foreign_ident = foreign.ident
    patch_popen(monkeypatch, lambda *_a, **_k: 'fake')
    go.set()
    foreign.join(5)
    assert not foreign.is_alive()

    for _ in range(50):
        result: list = []
        worker = _call_popen_in_thread(result)
        worker.join(5)
        assert result == ['fake']
        if worker.ident == foreign_ident:
            break


def test_patch_is_undone_after_the_test(monkeypatch):
    original = subprocess.Popen
    with monkeypatch.context() as scoped:
        patch_popen(scoped, _fake)
        assert subprocess.Popen is not original
    assert subprocess.Popen is original
