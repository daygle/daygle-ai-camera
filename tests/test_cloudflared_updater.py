"""Tests for app/cloudflared_updater.py.

The updater is the only path that lets an admin move the connector binary from
the browser, so the checks worth making are the safety ones: the version and
digest must come from the server's own release lookup, an unverifiable release
must never start an install, an unwritable target must be refused instead of
silently installing somewhere unused, and a successful update must restart a
running connector (a live process keeps the binary it started with).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, main as unittest_main

import pytest

from app.cloudflared_updater import (
    ASSET_BY_ARCH,
    INSTALL_SCRIPT,
    CloudflaredUpdater,
    parse_release,
    parse_version,
    supported_arch,
    version_tuple,
)

RELEASE_PAYLOAD = {
    'tag_name': '2026.12.0',
    'assets': [
        {'name': 'cloudflared-darwin-amd64.tgz', 'digest': 'sha256:' + 'a' * 64},
        {
            'name': ASSET_BY_ARCH['amd64'],
            'digest': 'sha256:55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef',
        },
        {
            'name': ASSET_BY_ARCH['arm64'],
            'digest': 'sha256:113022beb797eb4bb1fa4a32f451aac7ea013dbfad1a55ee22b59c424bf2d373',
        },
    ],
}

INSTALLED_AMD64 = 'cloudflared version 2026.11.1 (built 2026-11-17-15:10 UTC)'


class FakeProcess:
    def __init__(self, output, lines, returncode: int = 0) -> None:
        output.write(('\n'.join(lines) + '\n').encode())
        self._returncode = returncode

    def poll(self):
        return self._returncode


class FakeTunnel:
    def __init__(self, running: bool = False, restart_error: Exception | None = None) -> None:
        self.running = running
        self.restarts = 0
        self._restart_error = restart_error

    def status(self):
        return {'running': self.running}

    def restart(self):
        if self._restart_error is not None:
            raise self._restart_error
        self.restarts += 1
        return self.status()


def make_updater(**overrides):
    """An updater wired to fakes: unprivileged, amd64, no cloudflared on PATH."""
    commands: list[list[str]] = []
    options = {
        'which': lambda name: None,
        'run': lambda *a, **k: SimpleNamespace(stdout=INSTALLED_AMD64, stderr=''),
        'popen': lambda _command, *, stdout, **_kwargs: FakeProcess(stdout, ['Downloading cloudflared...', 'cloudflared installed.']),
        'fetch': lambda url: RELEASE_PAYLOAD,
        'is_root': lambda: False,
        'container': lambda: False,
        'machine': lambda: 'x86_64',
        'system': lambda: 'Linux',
    }
    options.update(overrides)
    inner_popen = options['popen']

    def recording_popen(command, **kwargs):
        commands.append(list(command))
        return inner_popen(command, **kwargs)

    options['popen'] = recording_popen
    updater = CloudflaredUpdater(config_provider=lambda: {}, tunnel_provider=lambda: None, **options)
    return updater, commands


def wait_for_update(updater: CloudflaredUpdater, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    status = updater.status()
    while status['update']['running'] and time.time() < deadline:
        time.sleep(0.01)
        status = updater.status()
    return status


class ParseHelpersTests(TestCase):
    def test_parse_version_matches_cloudflared_output(self):
        self.assertEqual(parse_version(INSTALLED_AMD64), '2026.11.1')
        self.assertEqual(parse_version('cloudflared version 2026.12.0'), '2026.12.0')
        self.assertIsNone(parse_version('command not found'))
        self.assertIsNone(parse_version(None))

    def test_version_tuple_orders_date_based_releases(self):
        self.assertGreater(version_tuple('2026.12.0'), version_tuple('2026.11.2'))
        self.assertGreater(version_tuple('2027.1.0'), version_tuple('2026.12.9'))
        self.assertEqual(version_tuple(None), ())

    def test_supported_arch_maps_only_published_builds(self):
        self.assertEqual(supported_arch('x86_64'), 'amd64')
        self.assertEqual(supported_arch('aarch64'), 'arm64')
        self.assertIsNone(supported_arch('ppc64le'))
        self.assertIsNone(supported_arch(''))


class ParseReleaseTests(TestCase):
    def test_reads_version_and_digest_for_this_arch(self):
        release = parse_release(RELEASE_PAYLOAD, 'amd64')
        self.assertEqual(release['latest_version'], '2026.12.0')
        self.assertEqual(release['sha256'], '55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef')
        self.assertEqual(parse_release(RELEASE_PAYLOAD, 'arm64')['sha256'][:8], '113022be')

    def test_strips_a_leading_v_from_the_tag(self):
        self.assertEqual(parse_release({**RELEASE_PAYLOAD, 'tag_name': 'v2026.12.0'}, 'amd64')['latest_version'], '2026.12.0')

    def test_rejects_a_release_without_a_digest(self):
        """An asset GitHub publishes no digest for must never be installed."""
        payload = {
            'tag_name': '2026.12.0',
            'assets': [{'name': 'cloudflared-linux-amd64', 'digest': None}],
        }
        with self.assertRaises(ValueError):
            parse_release(payload, 'amd64')

    def test_rejects_a_missing_asset(self):
        payload = {'tag_name': '2026.12.0', 'assets': [{'name': 'cloudflared-darwin-amd64.tgz', 'digest': 'sha256:' + 'b' * 64}]}
        with self.assertRaises(ValueError):
            parse_release(payload, 'amd64')

    def test_rejects_a_malformed_or_unexpected_tag(self):
        for tag in ('latest', '2026.12', 'nightly-2026-12-01', ''):
            with self.assertRaises(ValueError, msg=tag):
                parse_release({**RELEASE_PAYLOAD, 'tag_name': tag}, 'amd64')

    def test_rejects_a_malformed_digest(self):
        payload = {
            'tag_name': '2026.12.0',
            'assets': [{'name': 'cloudflared-linux-amd64', 'digest': 'sha256:not-a-digest'}],
        }
        with self.assertRaises(ValueError):
            parse_release(payload, 'amd64')


class StatusTests(TestCase):
    def test_before_a_check_the_card_cannot_update(self):
        updater, _ = make_updater()
        status = updater.status()
        self.assertEqual(status['installed_version'], '2026.11.1')
        self.assertIsNone(status['latest_version'])
        self.assertIsNone(status['update_available'])
        self.assertFalse(status['can_update'])
        self.assertEqual(status['unavailable_reason'], 'Check for updates first.')

    def test_check_reports_the_newer_release(self):
        updater, _ = make_updater()
        status = updater.check()
        self.assertEqual(status['latest_version'], '2026.12.0')
        self.assertTrue(status['update_available'])
        self.assertTrue(status['can_update'])
        self.assertIsNone(status['unavailable_reason'])
        # Unprivileged with nothing on PATH: the virtual environment is used.
        self.assertTrue(status['install_path'].endswith('cloudflared'))

    def test_the_cached_release_survives_between_requests(self):
        calls = []

        def fetch(url):
            calls.append(url)
            return RELEASE_PAYLOAD

        updater, _ = make_updater(fetch=fetch)
        updater.check()
        # The card re-reads status() on every page load; that must not hit
        # GitHub again, so the last result is kept.
        status = updater.status()
        self.assertEqual(len(calls), 1)
        self.assertEqual(status['latest_version'], '2026.12.0')
        self.assertTrue(status['update_available'])

    def test_a_check_is_due_until_one_ran_and_again_once_it_is_old(self):
        now = [1000.0]
        online = [True]

        def fetch(url):
            if not online[0]:
                raise OSError('offline')
            return RELEASE_PAYLOAD

        updater, _ = make_updater(fetch=fetch, clock=lambda: now[0])
        self.assertTrue(updater.status()['check_due'])
        self.assertFalse(updater.check()['check_due'])
        now[0] += 6 * 3600 - 1
        self.assertFalse(updater.status()['check_due'])
        now[0] += 1
        self.assertTrue(updater.status()['check_due'])
        # A failed check is retried sooner, but not on every page load.
        online[0] = False
        self.assertFalse(updater.check()['check_due'])
        now[0] += 600
        self.assertTrue(updater.status()['check_due'])

    def test_no_check_is_due_without_a_connector_to_compare(self):
        def missing(*_args, **_kwargs):
            raise FileNotFoundError('cloudflared')

        self.assertFalse(make_updater(run=missing)[0].status()['check_due'])
        self.assertFalse(make_updater(machine=lambda: 'riscv64')[0].status()['check_due'])

    def test_a_failed_check_reports_an_error_and_blocks_updating(self):
        def fetch(url):
            raise OSError('network down')

        updater, _ = make_updater(fetch=fetch)
        status = updater.check()
        self.assertIsNone(status['latest_version'])
        self.assertIn('Could not check GitHub', status['error'])
        self.assertFalse(status['can_update'])
        with self.assertRaises(PermissionError):
            updater.start_update()

    def test_a_failed_recheck_clears_the_release_it_could_not_verify(self):
        """A version we can no longer confirm must not stay on the card.

        Keeping the earlier success would leave the card advertising an update
        and leave the update button able to install it from a stale digest.
        """
        failing = {'now': False}

        def fetch(url):
            if failing['now']:
                raise OSError('network down')
            return RELEASE_PAYLOAD

        updater, _ = make_updater(fetch=fetch)
        first = updater.check()
        self.assertEqual(first['latest_version'], '2026.12.0')
        self.assertTrue(first['update_available'])

        failing['now'] = True
        second = updater.check()
        self.assertIsNone(second['latest_version'])
        self.assertIsNone(second['update_available'])
        self.assertIn('Could not check GitHub', second['error'])
        self.assertFalse(second['can_update'])
        # No version to install and no digest left to verify one against.
        with self.assertRaises(PermissionError):
            updater.start_update()

    def test_container_install_is_refused(self):
        updater, _ = make_updater(container=lambda: True)
        status = updater.check()
        self.assertFalse(status['can_update'])
        self.assertIn('container', status['unavailable_reason'])
        with self.assertRaises(PermissionError):
            updater.start_update()

    def test_unsupported_arch_is_refused(self):
        updater, _ = make_updater(machine=lambda: 'ppc64le')
        status = updater.check()
        self.assertFalse(status['can_update'])
        self.assertIn('ppc64le', status['unavailable_reason'])
        self.assertIsNone(status['latest_version'])

    def test_non_linux_host_is_refused(self):
        """The installer ships cloudflared-linux-* builds and nothing else."""
        updater, _ = make_updater(machine=lambda: 'arm64', system=lambda: 'Darwin')
        status = updater.check()
        self.assertFalse(status['can_update'])
        self.assertIn('Linux-only', status['unavailable_reason'])
        self.assertIn('Darwin', status['unavailable_reason'])
        self.assertIsNone(status['install_path'])
        with self.assertRaises(PermissionError):
            updater.start_update()

    def test_unwritable_system_binary_is_refused(self):
        """Never install into the venv when PATH would keep starting the old copy."""
        updater, _ = make_updater(which=lambda name: '/usr/local/bin/cloudflared' if name == 'cloudflared' else None)
        status = updater.check()
        self.assertFalse(status['can_update'])
        self.assertIn('not writable', status['unavailable_reason'])
        # The reason is written for the card, never taken from an exception:
        # nothing exception-shaped may appear in the payload the page receives.
        serialized = json.dumps(status)
        self.assertNotIn('PermissionError', serialized)
        self.assertNotIn('Traceback', serialized)
        self.assertNotIn('raise ', serialized)
        with self.assertRaises(PermissionError) as caught:
            updater.start_update()
        # One authored message, whether read from the card or raised to the route.
        self.assertEqual(str(caught.exception), status['unavailable_reason'])


class UpdateTests(TestCase):
    def _checked(self, **overrides):
        updater, commands = make_updater(**overrides)
        updater.check()
        return updater, commands

    def test_successful_update_passes_the_checked_version_and_digest_to_the_installer(self):
        updater, commands = self._checked()
        updater.start_update()
        status = wait_for_update(updater)
        self.assertTrue(status['update']['ok'], status['update'])
        self.assertFalse(status['update']['running'])
        command = commands[0]
        self.assertEqual(command[0], 'env')
        self.assertIn('DAYGLE_CLOUDFLARED_VERSION=2026.12.0', command)
        self.assertIn('DAYGLE_CLOUDFLARED_SHA256=' + RELEASE_PAYLOAD['assets'][1]['digest'].split(':', 1)[1], command)
        # No force flag: this only ever installs a release newer than the one
        # running, and the installer itself protects the reverse case.
        self.assertFalse([part for part in command if part.startswith('DAYGLE_CLOUDFLARED_FORCE_UPDATE')])
        self.assertIn('timeout', command)
        self.assertIn('--kill-after=5s', command)
        self.assertIn('bash', command)
        self.assertEqual(command[-1], str(INSTALL_SCRIPT))
        self.assertTrue(any('DAYGLE_CLOUDFLARED_PATH=' in part for part in command))

    def test_running_connector_is_restarted_so_it_picks_up_the_new_binary(self):
        tunnel = FakeTunnel(running=True)
        updater, _ = self._checked()
        updater._tunnel_provider = lambda: tunnel
        updater.start_update()
        status = wait_for_update(updater)
        self.assertTrue(status['update']['ok'])
        self.assertTrue(status['update']['restarted_tunnel'])
        self.assertEqual(tunnel.restarts, 1)

    def test_stopped_connector_is_not_started(self):
        tunnel = FakeTunnel(running=False)
        updater, _ = self._checked()
        updater._tunnel_provider = lambda: tunnel
        updater.start_update()
        status = wait_for_update(updater)
        self.assertTrue(status['update']['ok'])
        self.assertFalse(status['update']['restarted_tunnel'])
        self.assertEqual(tunnel.restarts, 0)

    def test_failed_installer_is_reported_and_leaves_the_tunnel_alone(self):
        tunnel = FakeTunnel(running=True)
        updater, _ = self._checked(
            popen=lambda _command, *, stdout, **_kwargs: FakeProcess(stdout, ['sha256sum: FAILED'], returncode=1),
        )
        updater._tunnel_provider = lambda: tunnel
        updater.start_update()
        status = wait_for_update(updater)
        self.assertFalse(status['update']['ok'])
        self.assertIn('installer', status['update']['error'].lower())
        self.assertEqual(tunnel.restarts, 0)

    def test_refuses_when_already_newest(self):
        updater, _ = self._checked(
            run=lambda *a, **k: SimpleNamespace(stdout='cloudflared version 2026.12.0 (built today)', stderr=''),
        )
        with self.assertRaises(ValueError):
            updater.start_update()

    def test_refuses_a_second_concurrent_update(self):
        updater, _ = self._checked()
        with updater._lock:
            updater._update['running'] = True
        with self.assertRaises(RuntimeError):
            updater.start_update()

    def test_root_installs_system_wide_without_sudo(self):
        updater, commands = self._checked(is_root=lambda: True, which=lambda name: None)
        updater.start_update()
        wait_for_update(updater)
        command = commands[0]
        self.assertEqual(command[0], 'env')
        self.assertIn(f'DAYGLE_CLOUDFLARED_PATH={Path("/usr/local/bin/cloudflared")}', command)

    def test_passwordless_sudo_is_used_when_not_root(self):
        updater, commands = self._checked(which=lambda name: '/usr/bin/sudo' if name == 'sudo' else None)
        updater.start_update()
        wait_for_update(updater)
        self.assertEqual(commands[0][:3], ['sudo', '-n', 'env'])

    def test_shadow_warning_names_the_binary_that_will_still_start(self):
        # Two real files so the comparison is a genuine path check, not a string one.
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'installed-cloudflared'
            shadow = Path(tmp) / 'path-cloudflared'
            target.write_text('new', encoding='utf-8')
            shadow.write_text('old', encoding='utf-8')
            updater, _ = make_updater(which=lambda name: str(shadow))
            warning = updater._shadow_warning(target)
        self.assertIsNotNone(warning)
        self.assertIn('still starts', warning)

    def test_a_restart_failure_is_reported_without_failing_the_update(self):
        tunnel = FakeTunnel(running=True, restart_error=OSError('boom'))
        updater, _ = self._checked()
        updater._tunnel_provider = lambda: tunnel
        updater.start_update()
        status = wait_for_update(updater)
        self.assertTrue(status['update']['ok'])
        self.assertFalse(status['update']['restarted_tunnel'])
        self.assertIn('restart', status['update']['warning'])



@pytest.mark.skipif(not shutil.which('timeout'), reason='requires GNU timeout')
def test_update_times_out_with_silent_installer_child(monkeypatch, tmp_path):
    script = tmp_path / 'install.sh'
    script.write_text('sleep 60 & wait\n', encoding='utf-8')
    # The shared harness reloads app modules. Patch the globals of the
    # imported class that this test actually instantiates.
    command_globals = CloudflaredUpdater._command.__globals__
    monkeypatch.setitem(command_globals, 'INSTALL_SCRIPT', script)
    monkeypatch.setitem(command_globals, 'UPDATE_TIMEOUT_SECONDS', 0.25)

    def run_test_script(command, **kwargs):
        assert command[-1] == str(script)
        return subprocess.Popen(command, **kwargs)

    updater, _ = make_updater(popen=run_test_script)
    updater.check()
    updater.start_update()

    update = wait_for_update(updater)['update']
    assert update['running'] is False
    assert update['ok'] is False
    assert 'timed out' in update['error']

if __name__ == '__main__':
    unittest_main()
