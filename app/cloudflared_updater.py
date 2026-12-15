"""Update the cloudflared connector from the web UI.

Daygle pins a cloudflared release in ``scripts/install_cloudflared.sh`` and
provisions it during an application update. This module adds the narrower
operation an administrator needs from Settings: move just the connector to the
newest published cloudflared release, without pulling new application code.

Design notes:

- The version *and* the SHA-256 digest come from this server's own request to
  GitHub's releases API, never from the HTTP request. The digest is the one
  GitHub publishes for the asset, which is what the installer verifies.
- The installer script does the download and the verification; this module only
  picks the target path and passes the values through the environment
  (``DAYGLE_CLOUDFLARED_VERSION`` / ``DAYGLE_CLOUDFLARED_SHA256``), a path the
  script already supports and refuses to take without an explicit digest.
- The installer ships ``cloudflared-linux-*`` builds only, so a non-Linux host
  is refused rather than handed a Linux binary.
- Installing into ``/usr/local/bin`` needs root or passwordless sudo. Without
  either, the update is refused instead of being written somewhere the running
  connector will never use: binary resolution prefers ``cloudflared`` on
  ``PATH`` over the virtual-environment copy.
- The connector keeps the executable it was started with, so a successful
  update restarts it when it was running.
- One update at a time. The download runs on a background thread and the page
  polls ``status()``.

No FastAPI imports, so the module stays unit-testable.
"""
from __future__ import annotations

import collections
import json
import logging
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from app.cloudflare_tunnel import DEFAULT_CLOUDFLARED_BINARY, resolve_cloudflare_tunnel_settings

logger = logging.getLogger('daygle.ai.tunnel.update')

BASE_DIR = Path(__file__).resolve().parent.parent
INSTALL_SCRIPT = BASE_DIR / 'scripts' / 'install_cloudflared.sh'

# Same source the installer downloads from. ``/latest`` excludes drafts and
# prereleases, so this is always a stable release.
RELEASES_URL = 'https://api.github.com/repos/cloudflare/cloudflared/releases/latest'
USER_AGENT = 'daygle-ai-camera-cloudflared/1.0'

# Release asset per architecture this module can install. Anything else has no
# build upstream and is refused rather than guessed at.
ASSET_BY_ARCH = {
    'amd64': 'cloudflared-linux-amd64',
    'arm64': 'cloudflared-linux-arm64',
}
_MACHINE_ALIASES = {
    'x86_64': 'amd64',
    'amd64': 'amd64',
    'aarch64': 'arm64',
    'arm64': 'arm64',
}

SYSTEM_BINARY = Path('/usr/local/bin/cloudflared')

CHECK_TIMEOUT_SECONDS = 15.0
# The download is ~38 MB; allow for a slow link.
UPDATE_TIMEOUT_SECONDS = 600
LOG_TAIL_LINES = 80

# cloudflared tags are date-based, e.g. 2026.12.0.
_TAG_PATTERN = re.compile(r'^\d{4}\.\d{1,2}\.\d{1,2}$')
_SHA256_PATTERN = re.compile(r'^[0-9a-f]{64}$')
_VERSION_PATTERN = re.compile(r'(\d{4}\.\d+\.\d+)')


def parse_version(text: str | None) -> str | None:
    """Return the ``cloudflared --version`` release string, or ``None``."""
    match = _VERSION_PATTERN.search(text or '')
    return match.group(1) if match else None


def version_tuple(version: str | None) -> tuple[int, ...]:
    """Order date-based release strings; an unparsable version sorts lowest."""
    if not version:
        return ()
    return tuple(int(part) for part in version.split('.'))


def supported_arch(machine: str | None) -> str | None:
    return _MACHINE_ALIASES.get(str(machine or '').strip().lower())


def parse_release(payload: Mapping[str, Any], arch: str) -> dict[str, Any]:
    """Extract the version and asset digest for ``arch`` from a release.

    Raises ``ValueError`` for anything this module cannot verify, so an odd or
    unexpected payload can never become an unverified install.
    """
    asset_name = ASSET_BY_ARCH.get(arch)
    if not asset_name:
        raise ValueError(f'no cloudflared asset is known for {arch}.')
    tag = str(payload.get('tag_name') or '').strip()
    version = tag[1:] if tag[:1] in ('v', 'V') else tag
    if not _TAG_PATTERN.match(version):
        raise ValueError(f'unexpected cloudflared release tag {tag!r}.')
    digest = ''
    for asset in payload.get('assets') or ():
        if isinstance(asset, Mapping) and str(asset.get('name') or '') == asset_name:
            digest = str(asset.get('digest') or '')
            break
    if not digest.startswith('sha256:'):
        raise ValueError(f'cloudflared {version} publishes no SHA-256 for {asset_name}.')
    sha256 = digest.split(':', 1)[1].strip().lower()
    if not _SHA256_PATTERN.match(sha256):
        raise ValueError(f'cloudflared {version} published a malformed digest for {asset_name}.')
    return {'latest_version': version, 'sha256': sha256}


def in_container() -> bool:
    if os.environ.get('DAYGLE_IN_CONTAINER') == '1':
        return True
    return Path('/.dockerenv').exists() or Path('/run/.containerenv').exists()


def _fetch_json(url: str, timeout: float = CHECK_TIMEOUT_SECONDS) -> Any:
    request = urllib.request.Request(
        url,
        headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github.v3+json'},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https URL
        return json.loads(response.read())


class CloudflaredUpdater:
    """Check for and install a newer cloudflared connector binary."""

    def __init__(
        self,
        config_provider: Callable[[], Mapping[str, Any]] | None = None,
        tunnel_provider: Callable[[], Any] | None = None,
        *,
        which: Callable[[str], str | None] = shutil.which,
        run: Callable[..., Any] = subprocess.run,
        popen: Callable[..., Any] = subprocess.Popen,
        fetch: Callable[[str], Any] = _fetch_json,
        is_root: Callable[[], bool] | None = None,
        container: Callable[[], bool] = in_container,
        machine: Callable[[], str] = platform.machine,
        system: Callable[[], str] = platform.system,
    ) -> None:
        self._config_provider = config_provider or (lambda: {})
        self._tunnel_provider = tunnel_provider or (lambda: None)
        self._which = which
        self._run = run
        self._popen = popen
        self._fetch = fetch
        self._is_root = is_root or (lambda: hasattr(os, 'geteuid') and os.geteuid() == 0)
        self._container = container
        self._machine = machine
        self._system = system
        self._lock = threading.Lock()
        # Serialises start_update() from the moment it claims the slot, so two
        # clicks cannot both pass the "already running" check.
        self._start_lock = threading.Lock()
        # Latest release this server has seen. Kept between requests so the
        # card renders the last check without asking GitHub again.
        self._release: dict[str, Any] = {'latest_version': None, 'sha256': None, 'error': None}
        self._update: dict[str, Any] = {
            'running': False, 'started_at': None, 'finished_at': None, 'ok': None,
            'error': None, 'warning': None, 'version': None, 'restarted_tunnel': None,
        }
        self._log: collections.deque[str] = collections.deque(maxlen=LOG_TAIL_LINES)

    # -- environment -------------------------------------------------------

    def binary(self) -> str:
        """The binary the connector will actually run.

        Resolved the same way the tunnel manager resolves it, so the version
        shown here is the version in use.
        """
        try:
            return resolve_cloudflare_tunnel_settings(self._config_provider()).binary
        except Exception:  # noqa: BLE001 - a bad config must not break the settings card
            return DEFAULT_CLOUDFLARED_BINARY

    def linux(self) -> bool:
        """The installer ships ``cloudflared-linux-*`` builds and nothing else."""
        return self._system().strip().lower() == 'linux'

    def arch(self) -> str | None:
        return supported_arch(self._machine())

    def installed_version(self) -> str | None:
        try:
            result = self._run(
                [self.binary(), '--version'], capture_output=True, text=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return parse_version(f'{result.stdout or ""}\n{result.stderr or ""}')

    def _system_binary_problem(self) -> str | None:
        """Why the binary on ``PATH`` cannot be replaced, or ``None`` when it can.

        Returns the message instead of raising it: the text is written here
        rather than taken from an exception, so it is safe to put in the status
        payload the browser receives.
        """
        if self._is_root() or self._which('sudo'):
            return None
        system = self._which(DEFAULT_CLOUDFLARED_BINARY)
        if not system:
            return None
        return f'{system} is not writable by Daygle. Run the service as root or grant it passwordless sudo.'

    def _install_target(self) -> tuple[Path, bool]:
        """Return (install path, needs sudo) for a path this server can write.

        Raises ``PermissionError`` rather than quietly installing somewhere the
        connector will not use.
        """
        if self._is_root():
            return SYSTEM_BINARY, False
        if self._which('sudo'):
            return SYSTEM_BINARY, True
        problem = self._system_binary_problem()
        if problem:
            raise PermissionError(problem)
        return Path(sys.prefix) / 'bin' / DEFAULT_CLOUDFLARED_BINARY, False

    def unavailable_reason(self) -> str | None:
        """Why an update cannot be started here, or ``None`` when it can."""
        if not self.linux():
            host = self._system().strip() or 'this host'
            return f'Connector updates from the web UI are Linux-only; there is no cloudflared installer build for {host}.'
        if self._container():
            return 'Daygle is running in a container; update cloudflared in the container image instead.'
        if self.arch() is None:
            return f'No cloudflared release is published for {self._machine()}.'
        if not INSTALL_SCRIPT.is_file():
            return 'The installer (scripts/install_cloudflared.sh) is missing.'
        with self._lock:
            latest = self._release['latest_version']
            sha256 = self._release['sha256']
            error = self._release['error']
        if not latest or not sha256:
            return error or 'Check for updates first.'
        # Computed, not caught: an exception's message must never be echoed to
        # the browser (this string is served in the status payload).
        return self._system_binary_problem()

    # -- status ------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        binary = self.binary()
        installed = self.installed_version()
        with self._lock:
            release = dict(self._release)
            update = dict(self._update)
            update['log'] = list(self._log)
        latest = release['latest_version']
        available = None
        if installed and latest:
            available = version_tuple(latest) > version_tuple(installed)
        target: str | None = None
        if self.linux():
            try:
                target = str(self._install_target()[0])
            except PermissionError:
                pass
        reason = self.unavailable_reason()
        return {
            'binary': binary,
            'installed_version': installed,
            'latest_version': latest,
            'update_available': available,
            'error': release['error'],
            'install_path': target,
            'can_update': reason is None,
            'unavailable_reason': reason,
            'update': update,
        }

    # -- release check -----------------------------------------------------

    def check(self) -> dict[str, Any]:
        """Look up the newest release. Called only from the card's button."""
        self._refresh_release()
        return self.status()

    def _refresh_release(self) -> None:
        arch = self.arch()
        if arch is None:
            with self._lock:
                self._release = {
                    'latest_version': None,
                    'sha256': None,
                    'error': f'No cloudflared release is published for {self._machine()}.',
                }
            return
        try:
            payload = self._fetch(RELEASES_URL)
            if not isinstance(payload, Mapping):
                raise ValueError('release payload was not an object.')
            release = parse_release(payload, arch)
        except Exception as exc:  # noqa: BLE001 - network, TLS, rate limit and odd payloads all mean "unknown"
            logger.warning('cloudflared release check failed (%s).', type(exc).__name__)
            # Replace rather than update: a version and digest from an earlier
            # successful check are no longer verified, so keeping them would
            # leave the card advertising an update (and offer to install it)
            # from a release this server can no longer confirm still exists.
            with self._lock:
                self._release = {
                    'latest_version': None,
                    'sha256': None,
                    'error': 'Could not check GitHub for a newer cloudflared.',
                }
            return
        with self._lock:
            self._release = {**release, 'error': None}

    # -- update ------------------------------------------------------------

    def start_update(self) -> dict[str, Any]:
        """Install the newest release on a background thread."""
        with self._start_lock:
            reason = self.unavailable_reason()
            if reason:
                raise PermissionError(reason)
            with self._lock:
                if self._update['running']:
                    raise RuntimeError('A connector update is already running.')
                latest = self._release['latest_version']
                sha256 = self._release['sha256']
            current = self.installed_version()
            if current and version_tuple(latest) <= version_tuple(current):
                raise ValueError(f'cloudflared {current} is already the newest release.')
            target, privileged = self._install_target()
            tunnel = self._tunnel_provider()
            try:
                was_running = bool(tunnel.status().get('running')) if tunnel is not None else False
            except Exception:  # noqa: BLE001 - a failed status read only means "do not restart"
                was_running = False
            with self._lock:
                self._update = {
                    'running': True, 'started_at': time.time(), 'finished_at': None, 'ok': None,
                    'error': None, 'warning': None, 'version': latest, 'restarted_tunnel': None,
                }
                self._log.clear()
            threading.Thread(
                target=self._run_update,
                args=(target, privileged, latest, sha256, was_running),
                name='cloudflared-update',
                daemon=True,
            ).start()
        return self.status()

    def _command(self, target: Path, privileged: bool, version: str, sha256: str) -> list[str]:
        updates = [
            'env',
            f'DAYGLE_CLOUDFLARED_PATH={target}',
            f'DAYGLE_CLOUDFLARED_VERSION={version}',
            f'DAYGLE_CLOUDFLARED_SHA256={sha256}',
        ]
        command = [*updates, 'bash', str(INSTALL_SCRIPT)]
        return ['sudo', '-n', *command] if privileged else command

    def _run_update(self, target: Path, privileged: bool, version: str, sha256: str, was_running: bool) -> None:
        ok = False
        error = None
        command = self._command(target, privileged, version, sha256)
        logger.info('Updating cloudflared to %s at %s', version, target)
        try:
            process = self._popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                bufsize=1,
                cwd=str(BASE_DIR),
            )
            deadline = time.monotonic() + UPDATE_TIMEOUT_SECONDS
            timed_out = threading.Event()

            def _kill_on_timeout() -> None:
                timed_out.set()
                try:
                    process.kill()
                except Exception:  # noqa: BLE001 - best-effort kill from a timer thread
                    pass

            timer = threading.Timer(UPDATE_TIMEOUT_SECONDS, _kill_on_timeout)
            timer.daemon = True
            timer.start()
            try:
                for line in process.stdout or ():
                    line = line.rstrip()
                    if line:
                        with self._lock:
                            self._log.append(line)
                        logger.info('cloudflared update: %s', line)
                    if timed_out.is_set() or time.monotonic() > deadline:
                        timed_out.set()
                        try:
                            process.kill()
                        except Exception:  # noqa: BLE001 - the process may have exited already
                            pass
                        error = f'The update timed out after {UPDATE_TIMEOUT_SECONDS // 60} minutes.'
                        break
                if timed_out.is_set() and error is None:
                    error = f'The update timed out after {UPDATE_TIMEOUT_SECONDS // 60} minutes.'
                try:
                    returncode = process.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    try:
                        process.kill()
                    except Exception:  # noqa: BLE001 - best-effort kill after wait timeout
                        pass
                    process.wait()
                    returncode = None
                    if error is None:
                        error = f'The update timed out after {UPDATE_TIMEOUT_SECONDS // 60} minutes.'
                if error is None and returncode is not None:
                    ok = returncode == 0
                    if not ok:
                        error = f'The installer exited with status {returncode}; see the output below.'
            finally:
                timer.cancel()
        except Exception as exc:  # noqa: BLE001 - reported to the page, never raised on the worker thread
            logger.warning('cloudflared update could not run: %s', exc)
            # Nothing from the exception reaches the page; the log has the detail.
            error = 'The update could not run. See the application log.'
        warning = None
        restarted = None
        if ok:
            warning = self._shadow_warning(target)
            if was_running:
                tunnel = self._tunnel_provider()
                try:
                    tunnel.restart()
                    restarted = True
                except Exception as exc:  # noqa: BLE001 - the binary is installed; report the restart failure
                    logger.warning('Tunnel restart after the cloudflared update failed: %s', exc)
                    restarted = False
                    warning = warning or 'cloudflared was updated, but restarting the tunnel failed. Restart it from the card.'
        with self._lock:
            self._update.update({
                'running': False,
                'finished_at': time.time(),
                'ok': ok,
                'error': error,
                'warning': warning,
                'restarted_tunnel': restarted,
            })
        if ok:
            logger.info('cloudflared %s installed at %s.', version, target)
        else:
            logger.warning('cloudflared update failed: %s', error)

    def _shadow_warning(self, target: Path) -> str | None:
        """Warn when PATH resolves a different binary than the one just installed."""
        effective = Path(self._which(self.binary()) or self.binary())
        try:
            if effective.exists() and target.exists() and effective.resolve() != target.resolve():
                return f'The connector still starts {effective}; configure cloudflare_tunnel.binary to {target} to use the update.'
        except OSError:
            return None
        return None


_updater: CloudflaredUpdater | None = None
_updater_lock = threading.Lock()


def get_cloudflared_updater(
    config_provider: Callable[[], Mapping[str, Any]],
    tunnel_provider: Callable[[], Any],
) -> CloudflaredUpdater:
    """Process-wide updater, so an in-flight update survives page reloads."""
    global _updater
    with _updater_lock:
        if _updater is None:
            _updater = CloudflaredUpdater(config_provider, tunnel_provider)
        return _updater
