"""The web updater gives update.sh long enough to finish GPU dependency work.

Regression: a 5-minute cap cut update.sh off inside the Pascal CUDA repair,
after nvidia-cudnn-cu13 had been removed (taking the shared libcudnn*.so.9
with it) and before the pinned cu12 wheel was reinstalled. The next restart
then ran detection on the CPU.
"""
from __future__ import annotations

import importlib
import os
import shlex
import subprocess
import time

import pytest
from fastapi import HTTPException


@pytest.fixture(autouse=True)
def _no_backup_or_git(monkeypatch):
    """These tests are about the script run, not the backup or going back."""
    router = importlib.import_module('app.api.update_router')
    monkeypatch.setattr(router, '_back_up_database_before_update', lambda: '')
    monkeypatch.setattr(router, '_current_commit', lambda: None)


def test_update_script_gets_a_long_timeout(monkeypatch):
    router = importlib.import_module('app.api.update_router')
    state = importlib.import_module('app.state')
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(kwargs)
        raise subprocess.TimeoutExpired(cmd, kwargs['timeout'])

    monkeypatch.setattr(router, 'require_admin', lambda _request: None)
    monkeypatch.setattr(router, '_run_update_script', fake_run)
    monkeypatch.setattr(state, '_update_in_progress', False)
    with pytest.raises(HTTPException) as exc:
        router.apply_update(object(), logger=router.logger)
    assert calls[0]['timeout'] == router.UPDATE_TIMEOUT_SECONDS >= 1800
    assert exc.value.status_code == 504 and '30 minutes' in exc.value.detail
    assert state._update_in_progress is False
    assert not router.DATABASE_RESTORE_LOCK.locked()


def _pid_is_running(pid: int) -> bool:
    """Return False for missing or zombie processes."""
    try:
        fields = open(f'/proc/{pid}/stat', encoding='utf-8').read().split()
    except FileNotFoundError:
        return False
    return len(fields) > 2 and fields[2] != 'Z'


def test_update_timeout_kills_full_child_process_tree(monkeypatch, tmp_path):
    """A timeout must stop update.sh and the child processes it started."""
    if os.name != 'posix' or not os.path.isdir('/proc'):
        pytest.skip('process-group timeout test requires POSIX /proc')
    router = importlib.import_module('app.api.update_router')
    state = importlib.import_module('app.state')
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    parent_pid_file = tmp_path / 'parent.pid'
    child_pid_file = tmp_path / 'child.pid'
    (scripts / 'update.sh').write_text(
        '#!/usr/bin/env bash\n'
        f'echo "$$" > {shlex.quote(str(parent_pid_file))}\n'
        'sleep 60 &\n'
        f'echo "$!" > {shlex.quote(str(child_pid_file))}\n'
        'wait\n',
        encoding='utf-8',
    )

    monkeypatch.setattr(router, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(router, 'UPDATE_TIMEOUT_SECONDS', 1)
    monkeypatch.setattr(router, 'require_admin', lambda _request: None)
    monkeypatch.setattr(state, '_update_in_progress', False)

    with pytest.raises(HTTPException) as exc:
        router.apply_update(object(), logger=router.logger)

    assert exc.value.status_code == 504
    assert state._update_in_progress is False
    assert not router.DATABASE_RESTORE_LOCK.locked()
    parent_pid = int(parent_pid_file.read_text(encoding='utf-8').strip())
    child_pid = int(child_pid_file.read_text(encoding='utf-8').strip())
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (
        _pid_is_running(parent_pid) or _pid_is_running(child_pid)
    ):
        time.sleep(0.05)
    assert not _pid_is_running(parent_pid)
    assert not _pid_is_running(child_pid)


def test_systemctl_probe_os_error_does_not_leave_update_locked(monkeypatch, tmp_path):
    """A successful update whose ``systemctl is-active`` probe raises an OSError
    other than FileNotFoundError (e.g. PermissionError under a hardened unit)
    must still return normally and clear the in-progress flag; otherwise every
    later update attempt is refused with 409 until the process restarts."""
    router = importlib.import_module('app.api.update_router')
    state = importlib.import_module('app.state')
    (tmp_path / 'scripts').mkdir()
    (tmp_path / 'scripts' / 'update.sh').write_text('true\n')

    def fake_run(cmd, **kwargs):
        if cmd[0] == 'systemctl':
            raise PermissionError('denied')
        return subprocess.CompletedProcess(cmd, 0, stdout='updated', stderr='')

    monkeypatch.setattr(router, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(router, 'require_admin', lambda _request: None)
    monkeypatch.setattr(router, '_current_version', lambda: '9.9.9')
    monkeypatch.setattr(router.subprocess, 'run', fake_run)
    monkeypatch.setattr(state, '_update_in_progress', False)
    result = router.apply_update(object(), logger=router.logger)
    assert result['ok'] is True
    assert result['service_restart_scheduled'] is False
    assert state._update_in_progress is False
    assert not router.DATABASE_RESTORE_LOCK.locked()


def test_update_timeout_returns_504_if_reaping_also_times_out(monkeypatch, tmp_path):
    router = importlib.import_module('app.api.update_router')
    state = importlib.import_module('app.state')
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    (scripts / 'update.sh').touch()
    waits = []

    class PendingUpdate:
        def wait(self, *, timeout):
            waits.append(timeout)
            raise subprocess.TimeoutExpired(['update.sh'], timeout)

    process = PendingUpdate()
    monkeypatch.setattr(router.subprocess, 'Popen', lambda *_args, **_kwargs: process)
    monkeypatch.setattr(router, '_terminate_process_group', lambda _process: None)
    monkeypatch.setattr(router, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(router, 'require_admin', lambda _request: None)
    monkeypatch.setattr(state, '_update_in_progress', False)

    with pytest.raises(HTTPException) as exc:
        router.apply_update(object(), logger=router.logger)

    assert exc.value.status_code == 504
    assert waits == [router.UPDATE_TIMEOUT_SECONDS, 5]
    assert state._update_in_progress is False
    assert not router.DATABASE_RESTORE_LOCK.locked()
