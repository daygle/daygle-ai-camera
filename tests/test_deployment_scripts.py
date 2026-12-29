"""Installer, updater and container files, run against stand-in system commands."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_DIR / 'scripts'
INSTALLER = (SCRIPTS / 'install_debian.sh').read_text(encoding='utf-8')
UPDATER = (SCRIPTS / 'update.sh').read_text(encoding='utf-8')

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='Linux deployment scripts')


def _section(script: str, start: str, end: str) -> str:
    """The part of a script from the line starting ``start`` through ``end``."""
    begin = script.index(f'\n{start}') + 1
    return script[begin:script.index(end, begin) + len(end)]


def _command(directory: Path, name: str, body: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(f'#!/usr/bin/env bash\n{body}\n', encoding='utf-8')
    path.chmod(0o755)


def _bash(script: str, *, path: Path | None = None, **env: str) -> subprocess.CompletedProcess[str]:
    environ = {k: v for k, v in os.environ.items() if not k.startswith('DAYGLE_')}
    if path is not None:
        environ['PATH'] = f"{path}{os.pathsep}{environ.get('PATH', '')}"
    return subprocess.run(
        ['bash', '-c', f'set -euo pipefail\n{script}'], env={**environ, **env},
        capture_output=True, text=True, timeout=60, check=False,
    )


# --- docker-compose.yml ------------------------------------------------------


def test_compose_sections_are_not_empty():
    """Compose rejects a section whose entries are all commented out."""
    compose = yaml.safe_load((REPO_DIR / 'docker-compose.yml').read_text(encoding='utf-8'))
    for name, service in compose['services'].items():
        for key, value in service.items():
            assert value is not None, f'{name}.{key} is empty'
    assert isinstance(compose['services']['daygle-ai-camera']['environment'], dict)


# --- install_debian.sh -------------------------------------------------------


@pytest.mark.skipif(shutil.which('rsync') is None, reason='rsync not available')
def test_reinstalling_keeps_everything_the_app_created(tmp_path):
    repo, app = tmp_path / 'repo', tmp_path / 'app'
    for path in ('app/main.py', 'models/coco.names'):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text('new version', encoding='utf-8')
    runtime = [
        'models/yolo11n.onnx', 'models/yamnet.tflite', 'models/yamnet_class_map.csv',
        'models/yamnet-metadata.json', 'models/custom/x.onnx', 'config.yaml', '.env',
        'data/app.sqlite3', 'state/media/app.sqlite3',
    ]
    for path in [*runtime, 'app/removed.py', 'models/coco.names']:
        (app / path).parent.mkdir(parents=True, exist_ok=True)
        (app / path).write_text('old', encoding='utf-8')

    result = _bash(
        _section(INSTALLER, 'RSYNC_PROTECT=', '"${REPO_DIR}/" "${APP_DIR}/"'),
        REPO_DIR=str(repo), APP_DIR=str(app), CONFIG_DIR=str(tmp_path / 'etc'),
        DATA_DIR=f'{app}/state/media/',
    )

    assert result.returncode == 0, result.stderr
    assert [path for path in runtime if not (app / path).is_file()] == []
    # Still an update: shipped files are replaced and dropped ones removed.
    assert (app / 'models/coco.names').read_text(encoding='utf-8') == 'new version'
    assert (app / 'app/main.py').is_file()
    assert not (app / 'app/removed.py').exists()


def test_reinstalling_restarts_a_running_service():
    commands = re.findall(r'^systemctl .*$', INSTALLER, re.MULTILINE)
    assert commands[-1] == 'systemctl restart "${APP_NAME}.service"'


def test_other_local_users_cannot_read_the_data_directory(tmp_path):
    data, models = tmp_path / 'data', tmp_path / 'models'
    data.mkdir()
    models.mkdir()
    commands = '\n'.join(re.findall(r'^chmod .*_DIR}"$', INSTALLER, re.MULTILINE))
    result = _bash(
        commands, APP_DIR=str(tmp_path), CONFIG_DIR=str(tmp_path), DATA_DIR=str(data), MODEL_DIR=str(models),
    )
    assert result.returncode == 0, result.stderr
    assert data.stat().st_mode & 0o7777 == 0o2770


# --- update.sh ---------------------------------------------------------------

def test_update_checks_that_the_new_version_loads_before_it_finishes():
    installed = UPDATER.index('install_python_deps.sh" "${APP_DIR}/.venv/bin/python"')
    checked = UPDATER.index("-c 'import app.server, app.main'")
    assert installed < checked < UPDATER.index('=== Update complete.')



def _launcher_dropin(tmp_path: Path, unit: str, updates: int) -> list[str]:
    """The drop-in's contents after each of ``updates`` consecutive updates."""
    units = tmp_path / 'units'
    units.mkdir()
    (units / 'daygle-ai-camera.service').write_text(unit, encoding='utf-8')
    dropin = units / 'daygle-ai-camera.service.d' / '20-daygle-launcher.conf'
    # Like the real command: every file under a "# <path>" heading.
    _command(tmp_path / 'bin', 'systemctl', f'''
[[ "$1" == cat ]] || exit 0
for file in "{units}/daygle-ai-camera.service" "{units}"/daygle-ai-camera.service.d/*.conf; do
  if [[ -f "$file" ]]; then echo "# $file"; cat "$file"; echo; fi
done''')
    script = 'run_privileged() { "$@"; }\n' + _section(UPDATER, 'SYSTEMD_DIR=', '\nfi\n').replace(
        '/etc/systemd/system', str(units),
    )
    contents = []
    for _ in range(updates):
        result = _bash(script, path=tmp_path / 'bin', APP_DIR='/opt/daygle-ai-camera')
        assert result.returncode == 0, result.stderr
        contents.append(dropin.read_text(encoding='utf-8'))
    return contents


def test_every_update_keeps_the_gpu_start_step(tmp_path):
    unit = '[Service]\n# prepare_gpu.sh came later\nExecStart=/x/python -m uvicorn app.main:app\n'
    contents = _launcher_dropin(tmp_path, unit, updates=3)
    assert [text.count('ExecStartPre=') for text in contents] == [1, 1, 1]


def test_the_gpu_start_step_is_not_added_twice(tmp_path):
    unit = (REPO_DIR / 'systemd' / 'daygle-ai-camera.service').read_text(encoding='utf-8')
    assert 'ExecStartPre' not in _launcher_dropin(tmp_path, unit, updates=1)[0]


@pytest.mark.parametrize(('script', 'start', 'end'), [
    (INSTALLER, 'bash "${REPO_DIR}/scripts/install_cloudflared.sh"', '>&2\n'),
    (UPDATER, 'if run_privileged env DAYGLE_CLOUDFLARED_PATH', '\nfi\n'),
])
def test_a_failed_cloudflared_download_does_not_stop_the_script(tmp_path, script, start, end):
    _command(tmp_path / 'scripts', 'install_cloudflared.sh', 'exit 1')
    result = _bash(
        'run_privileged() { "$@"; }\n' + _section(script, start, end) + 'echo CONTINUED\n',
        REPO_DIR=str(tmp_path), APP_DIR=str(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert 'CONTINUED' in result.stdout
    assert 'WARNING: cloudflared was not' in result.stderr


# --- install_ollama.sh -------------------------------------------------------


@pytest.mark.parametrize('tool', ['curl', 'wget'])
def test_the_ollama_check_works_with_either_download_tool(tmp_path, tool):
    script = (SCRIPTS / 'install_ollama.sh').read_text(encoding='utf-8')
    _command(tmp_path / 'bin', tool, 'echo "$@" > "$CALLED"')
    # The stand-in must be the only download tool on PATH; it needs bash too.
    (tmp_path / 'bin' / 'bash').symlink_to(shutil.which('bash'))
    called = tmp_path / 'called'
    result = _bash(
        _section(script, 'api_answers() {', '\n}\n') + f'PATH="{tmp_path}/bin"\napi_answers\n',
        LISTEN_ADDRESS='127.0.0.1:11434', CALLED=str(called),
    )
    assert result.returncode == 0, result.stderr
    assert 'http://127.0.0.1:11434/api/version' in called.read_text(encoding='utf-8')


# --- install_python_deps.sh: which ONNX Runtime ------------------------------


class _Venv:
    """A virtual environment whose pip only records what it is asked to do."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path / 'venv'
        self.tools = tmp_path / 'tools'
        self.log = tmp_path / 'pip.log'
        _command(self.root / 'bin', 'python', '''
[[ "$1" == -c ]] && exit 0
case "$*" in
  *" show onnxruntime-gpu") [[ "$GPU_INSTALLED" == 1 ]]; exit ;;
  *" show "*) exit 1 ;;
esac
echo "$*" >> "$PIP_LOG"''')
        (self.root / 'pyvenv.cfg').write_text('', encoding='utf-8')

    def install(self, *, gpu: str, gpu_installed: bool = False, **env: str) -> str:
        """Run the script; ``gpu`` is what nvidia-smi finds: ok, broken or none."""
        shutil.rmtree(self.tools, ignore_errors=True)
        self.tools.mkdir()
        if gpu != 'none':
            _command(self.tools, 'nvidia-smi', f'exit {0 if gpu == "ok" else 18}')
        result = _bash(
            f'"{SCRIPTS}/install_python_deps.sh" "{self.root}/bin/python" "{REPO_DIR}/requirements.txt"',
            path=self.tools, PIP_LOG=str(self.log), GPU_INSTALLED=str(int(gpu_installed)), **env,
        )
        assert result.returncode == 0, result.stderr
        return re.search(r'variant: (\w+)', result.stdout).group(1)


def test_an_explicit_runtime_choice_survives_updates(tmp_path):
    venv = _Venv(tmp_path)
    assert venv.install(gpu='ok', DAYGLE_ONNXRUNTIME_VARIANT='cpu') == 'cpu'
    assert venv.install(gpu='ok') == 'cpu'
    assert venv.install(gpu='ok', DAYGLE_ONNXRUNTIME_VARIANT='auto') == 'gpu'
    assert venv.install(gpu='none') == 'cpu'


@pytest.mark.parametrize(('gpu_installed', 'expected'), [(True, 'gpu'), (False, 'cpu')])
def test_a_driver_waiting_for_a_reboot_keeps_the_gpu_runtime(tmp_path, gpu_installed, expected):
    assert _Venv(tmp_path).install(gpu='broken', gpu_installed=gpu_installed) == expected
