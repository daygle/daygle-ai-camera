"""Tests for the four round-4 fixes.

H1: scripts/update.sh + scripts/install_debian.sh refuse non-daygle/daygle-ai-camera origin remotes.
H2: AuthService enforces an absolute session-expiry cap.
H3: clear_runtime_media_directory refuses to follow symbolic links at any depth.
M1: middleware._is_same_origin identifies cross-origin / null / missing-origin requests.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, mock
from unittest import main as unittest_main  # for direct ``python tests/...`` runs

from app.api.web_router import _safe_return_to
from app.auth import AuthService
from app.middleware import _is_same_origin
from app.recording_extension import clear_runtime_media_directory


REPO_DIR = str(Path(__file__).resolve().parents[1])

# On Windows, ``subprocess.run(["bash", ...])`` resolves "bash" to the WSL
# launcher (the System32 bash.exe) because CreateProcess searches the system
# directory before PATH; that WSL bash cannot see the repo scripts and has no
# git. Resolve the real bash explicitly: Git Bash on Windows (which understands
# Windows paths, tolerates CRLF, and ships git), /usr/bin/bash elsewhere.
BASH = shutil.which("bash") or "bash"


def _hermetic_git_env():
    """Run git/update.sh isolated from the developer's ambient git config.

    A dev/CI machine may carry global ``url.<x>.insteadOf`` rewrite rules
    (e.g. an agent proxy that rewrites ``https://github.com/`` to a local
    mirror). ``git remote get-url`` applies those rewrites, which would make
    update.sh see a rewritten origin and spuriously fail its allowlist check.
    Neutralising the global/system config keeps this test deterministic and
    exercises update.sh against the true stored remote URL.
    """
    env = dict(os.environ)
    env['GIT_CONFIG_GLOBAL'] = os.devnull
    env['GIT_CONFIG_SYSTEM'] = os.devnull
    return env


# H1 ---------------------------------------------------------------------


class UpdateScriptOriginGuardTests(TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='daygle_test_origin_')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_git_repo(self, origin_url):
        repo = Path(self.tmpdir) / 'repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=str(repo), check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 't@t'], check=True)
        subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 't'], check=True)
        (repo / 'README').write_text('test')
        subprocess.run(['git', '-C', str(repo), 'add', 'README'], check=True)
        subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-m', 'init'], check=True)
        subprocess.run(
            ['git', '-C', str(repo), 'remote', 'add', 'origin', origin_url],
            check=True,
        )
        return str(repo)

    def test_update_sh_rejects_non_allowlisted_origin(self):
        bad_repo = self._make_git_repo('git@github.com:evil/malicious-fork.git')
        result = subprocess.run(
            [BASH, REPO_DIR + '/scripts/update.sh'],
            cwd=bad_repo, capture_output=True, text=True, check=False,
            env=_hermetic_git_env(),
        )
        self.assertNotEqual(result.returncode, 0)
        combined = ((result.stdout or '') + (result.stderr or '')).lower()
        self.assertIn('non-allowlisted origin remote', combined)

    def test_update_sh_rejects_lookalike_origins(self):
        """The allowlist is anchored: a host that merely CONTAINS the canonical
        path (or a lookalike github domain) must be refused."""
        for index, url in enumerate((
            'https://evil.example/github.com/daygle/daygle-ai-camera.git',
            'https://github.com.evil.io/daygle/daygle-ai-camera',
            'http://github.com/daygle/daygle-ai-camera',
        )):
            repo = self._make_git_repo(url) if index == 0 else None
            if repo is None:
                subprocess.run(
                    ['git', '-C', str(Path(self.tmpdir) / 'repo'), 'remote', 'set-url', 'origin', url],
                    check=True,
                )
                repo = str(Path(self.tmpdir) / 'repo')
            result = subprocess.run(
                [BASH, REPO_DIR + '/scripts/update.sh'],
                cwd=repo, capture_output=True, text=True, check=False,
                env=_hermetic_git_env(),
            )
            self.assertNotEqual(result.returncode, 0, url)
            combined = ((result.stdout or '') + (result.stderr or '')).lower()
            self.assertIn('non-allowlisted origin remote', combined, url)

    def test_update_sh_accepts_canonical_origin(self):
        good_repo = self._make_git_repo('https://github.com/daygle/daygle-ai-camera.git')
        # Run a *copy* of update.sh from inside the controlled repo so its
        # APP_DIR (derived from the script's own location) resolves to
        # good_repo -- which sits on a real ``main`` branch -- rather than the
        # surrounding checkout. On pull_request builds actions/checkout leaves
        # the real repo in a detached HEAD, which would trip update.sh's
        # detached-HEAD guard and abort before it ever reaches the origin
        # allowlist this test is asserting. GIT_ALLOW_PROTOCOL=file makes the
        # post-verification ``git fetch origin`` fail instantly offline; every
        # assertion below is already satisfied by the "Origin remote verified"
        # line printed beforehand, so no network is required.
        scripts_dir = Path(good_repo) / 'scripts'
        scripts_dir.mkdir()
        shutil.copy2(
            Path(REPO_DIR) / 'scripts' / 'update.sh',
            scripts_dir / 'update.sh',
        )
        env = _hermetic_git_env()
        env['GIT_ALLOW_PROTOCOL'] = 'file'
        result = subprocess.run(
            [BASH, str(scripts_dir / 'update.sh')],
            cwd=good_repo, capture_output=True, text=True, check=False,
            env=env,
        )
        combined = ((result.stdout or '') + (result.stderr or '')).lower()
        self.assertNotIn('non-allowlisted origin remote', combined)
        self.assertNotIn('refusing to update', combined)
        self.assertIn('origin remote verified', combined)

    def test_install_debian_sh_has_origin_guard_line(self):
        script = Path(REPO_DIR) / 'scripts' / 'install_debian.sh'
        text = script.read_text()
        self.assertIn(
            "EXPECTED_REMOTE_REGEX='^(https://([^/@]+@)?github\\.com/|ssh://git@github\\.com/|git@github\\.com:)daygle/daygle-ai-camera(\\.git)?/?$'",
            text,
        )
        self.assertIn('refusing to install from non-allowlisted source repo', text)

    def test_update_script_provisions_cloudflared_and_managed_launcher(self):
        script = Path(REPO_DIR) / 'scripts' / 'update.sh'
        text = script.read_text()
        self.assertIn('install_cloudflared.sh', text)
        self.assertIn('20-daygle-launcher.conf', text)
        self.assertIn('ExecStart=${APP_DIR}/.venv/bin/python -m app.server', text)
        self.assertIn('systemctl daemon-reload', text)
        self.assertIn('DAYGLE_CLOUDFLARED_PATH="${APP_DIR}/.venv/bin/cloudflared"', text)
        self.assertIn('run_privileged', text)
        self.assertIn('systemd launcher migration requires root or passwordless sudo', text)

    def test_cloudflared_helper_is_shared_by_installer(self):
        script = Path(REPO_DIR) / 'scripts' / 'install_debian.sh'
        text = script.read_text()
        self.assertIn('scripts/install_cloudflared.sh', text)

    def test_cloudflared_helper_is_invoked_through_bash(self):
        """The helper must work even when an update loses its executable bit."""
        installer_text = (Path(REPO_DIR) / 'scripts' / 'install_debian.sh').read_text()
        updater_text = (Path(REPO_DIR) / 'scripts' / 'update.sh').read_text()
        self.assertIn('bash "${REPO_DIR}/scripts/install_cloudflared.sh"', installer_text)
        self.assertIn('bash "${APP_DIR}/scripts/install_cloudflared.sh"', updater_text)


# cloudflared pin ---------------------------------------------------------

# The pinned cloudflared release is spread over four lines of the installer:
# the default version, one SHA-256 per architecture, and the guard that decides
# whether the built-in digests may be trusted for the version being installed.
# A bump that misses one of them either installs an unverified binary (guard
# still naming the old tag, so its digests are used for the new one) or fails
# every install with a checksum mismatch (digest updated, guard not), so each
# line is pinned here as well.
_VERSION_DEFAULT_RE = re.compile(
    r'^VERSION="\$\{DAYGLE_CLOUDFLARED_VERSION:-(?P<version>[^}"]+)\}"[ \t]*$',
    re.MULTILINE,
)
_ARCH_BLOCK_RE = re.compile(
    r'^[ \t]*(?P<arms>[A-Za-z0-9_|]+)\)[ \t]*\n'
    r'[ \t]*ASSET="(?P<asset>[^"]+)"[ \t]*\n'
    r'[ \t]*DEFAULT_SHA256="(?P<sha256>[0-9a-f]{64})"',
    re.MULTILINE,
)
_VERSION_GUARD_RE = re.compile(
    r'^if \[\[ "\$\{VERSION\}" == "(?P<version>[^"]+)" \]\]; then[ \t]*$',
    re.MULTILINE,
)


class InstallCloudflaredPinTests(TestCase):
    """scripts/install_cloudflared.sh pins one release in four places."""

    # The release an install or update is allowed to provision. Changing this
    # requires changing all four lines in the script in the same commit; that
    # is the point of the test.
    APPROVED_VERSION = '2026.12.0'
    APPROVED_ASSETS = {
        'amd64': ('cloudflared-linux-amd64', '55a73f40dfac9bee4a3bde83d8e8ff9364ba35816c4921adca949dc4fb9ba3ef'),
        'arm64': ('cloudflared-linux-arm64', '113022beb797eb4bb1fa4a32f451aac7ea013dbfad1a55ee22b59c424bf2d373'),
    }

    def _script_text(self) -> str:
        script = Path(REPO_DIR) / 'scripts' / 'install_cloudflared.sh'
        # Normalise CRLF so a Windows checkout parses exactly like CI's.
        return script.read_text(encoding='utf-8').replace('\r\n', '\n')

    def test_default_version_is_the_approved_release(self):
        versions = [
            match.group('version')
            for match in _VERSION_DEFAULT_RE.finditer(self._script_text())
        ]
        self.assertEqual(len(versions), 1, 'expected exactly one VERSION default in install_cloudflared.sh')
        self.assertEqual(versions[0], self.APPROVED_VERSION)

    def test_both_architectures_pin_the_approved_digests(self):
        found: dict[str, tuple[str, str]] = {}
        for match in _ARCH_BLOCK_RE.finditer(self._script_text()):
            arms = match.group('arms').split('|')
            keys = [arch for arch in self.APPROVED_ASSETS if arch in arms]
            self.assertEqual(len(keys), 1, f'unrecognised architecture case arm: {match.group("arms")}')
            arch = keys[0]
            self.assertNotIn(arch, found, f'{arch} is pinned more than once in install_cloudflared.sh')
            found[arch] = (match.group('asset'), match.group('sha256'))
        self.assertEqual(
            sorted(found), sorted(self.APPROVED_ASSETS),
            'install_cloudflared.sh must pin exactly the supported architectures',
        )
        for arch, expected in self.APPROVED_ASSETS.items():
            self.assertEqual(found[arch], expected, f'{arch} asset or SHA-256 does not match the approved release')
        # Two different binaries, so a copy-paste of one digest into both arms
        # must not pass: it would fail verification on one architecture.
        self.assertNotEqual(found['amd64'][1], found['arm64'][1])

    def test_version_equality_guard_matches_the_default_version(self):
        """The guard decides whether the built-in digests apply to VERSION.

        It must name the same release as the default, or a bumped VERSION with
        a stale guard falls through to "DAYGLE_CLOUDFLARED_SHA256 is required"
        and every install fails.
        """
        text = self._script_text()
        default = _VERSION_DEFAULT_RE.search(text)
        self.assertIsNotNone(default, 'could not find the VERSION default in install_cloudflared.sh')
        guards = [match.group('version') for match in _VERSION_GUARD_RE.finditer(text)]
        self.assertEqual(len(guards), 1, 'expected exactly one version-equality guard in install_cloudflared.sh')
        self.assertEqual(
            guards[0], default.group('version'),
            'the guard that decides whether the built-in digests apply must compare against the default VERSION',
        )


class InstallCloudflaredNoDowngradeTests(TestCase):
    """An install ahead of the pin survives the next application update.

    Settings -> Cloudflare Tunnel -> Connector Version installs the newest
    published release, which can be newer than the version pinned in the
    script. An application update then runs this script with the pinned
    version; replacing the binary would silently undo the admin's update.
    """

    def _fake_install(self, directory: Path, version: str) -> Path:
        install = directory / 'cloudflared'
        install.write_text(
            f'#!/bin/sh\necho "cloudflared version {version} (built 2099-01-01-00:00 UTC)"\n',
            encoding='utf-8',
        )
        install.chmod(0o755)
        return install

    def _run_installer(self, install: Path, *, stub_download: bool = False):
        env = {
            key: value for key, value in os.environ.items()
            if key not in (
                'DAYGLE_CLOUDFLARED_VERSION',
                'DAYGLE_CLOUDFLARED_SHA256',
                'DAYGLE_CLOUDFLARED_FORCE_UPDATE',
            )
        }
        env['DAYGLE_CLOUDFLARED_PATH'] = str(install)
        if stub_download:
            # Fail the download decisively instead of reaching GitHub, so the
            # upgrade path is exercised offline.
            stub_dir = install.parent / 'stub-bin'
            stub_dir.mkdir(exist_ok=True)
            for name in ('wget', 'curl'):
                stub = stub_dir / name
                stub.write_text('#!/bin/sh\nexit 1\n', encoding='utf-8')
                stub.chmod(0o755)
            env['PATH'] = f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        return subprocess.run(
            [BASH, Path(REPO_DIR) / 'scripts' / 'install_cloudflared.sh'],
            capture_output=True, text=True, check=False, env=env,
        )

    def test_a_newer_installed_release_is_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = self._fake_install(Path(tmp), '2099.1.0')
            before = install.read_bytes()
            result = self._run_installer(install)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('newer than the pinned', result.stdout)
            # Untouched: no download, no replacement.
            self.assertEqual(install.read_bytes(), before)

    def test_the_pinned_release_is_still_a_no_op(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = self._fake_install(Path(tmp), InstallCloudflaredPinTests.APPROVED_VERSION)
            before = install.read_bytes()
            result = self._run_installer(install)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('already installed', result.stdout)
            self.assertEqual(install.read_bytes(), before)

    def test_an_older_release_still_gets_the_download_path(self):
        """The guard must not swallow the normal upgrade case.

        The fake ``curl``/``wget`` fail, so a zero exit here would mean the
        script wrongly treated an older binary as current.
        """
        with tempfile.TemporaryDirectory() as tmp:
            install = self._fake_install(Path(tmp), '2026.10.3')
            before = install.read_bytes()
            result = self._run_installer(install, stub_download=True)
            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertNotIn('newer than the pinned', result.stdout)
            self.assertIn('Installing cloudflared', result.stdout)
            self.assertEqual(install.read_bytes(), before)


# H2 ---------------------------------------------------------------------


class AuthServiceAbsoluteExpiryTests(TestCase):

    PASSWORD = 'Hunter2hunter2!'

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='daygle_test_auth_')
        self.db_path = str(Path(self.tmpdir) / 'auth.sqlite3')
        self.auth = AuthService(
            database_path=self.db_path,
            config={
                'session_timeout_hours': 12,
                'max_login_attempts': 5,
                'lockout_minutes': 15,
                'absolute_session_lifetime_seconds': 14 * 86400,
            },
        )

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _table_info(self, table):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute('PRAGMA table_info(' + table + ')').fetchall()
        finally:
            conn.close()

    def test_schema_includes_absolute_expires_at(self):
        cols = [row[1] for row in self._table_info('user_sessions')]
        self.assertIn('absolute_expires_at', cols)

    def test_init_creates_index_for_absolute_expires_at(self):
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("PRAGMA index_list('user_sessions')").fetchall()
            index_names = {row[1] for row in rows}
        finally:
            conn.close()
        self.assertTrue(any('absolute_expires' in n.lower() for n in index_names))

    def test_authenticate_binds_absolute_expires_at(self):
        self.auth.create_user('alice', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            public_user, token, csrf, expires_at = self.auth.authenticate(
                'alice', self.PASSWORD, ip_address='127.0.0.1',
            )
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                'SELECT created_at, absolute_expires_at FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(row)
        created_at_iso, absolute_expires_at_iso = row
        self.assertIsNotNone(absolute_expires_at_iso)
        dt = datetime.fromisoformat(created_at_iso)
        aet = datetime.fromisoformat(absolute_expires_at_iso)
        delta = aet - dt
        self.assertGreaterEqual(delta.total_seconds(), 14 * 86400 - 5)
        self.assertLessEqual(delta.total_seconds(), 14 * 86400 + 5)

    def test_get_session_rejects_when_absolute_expires_at_has_elapsed(self):
        self.auth.create_user('bob', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            public_user, token, csrf, expires_at = self.auth.authenticate(
                'bob', self.PASSWORD, ip_address='127.0.0.1',
            )
        conn = sqlite3.connect(self.db_path)
        try:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            future = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
            conn.execute(
                'UPDATE user_sessions SET expires_at = ?, absolute_expires_at = ? WHERE session_token = ?',
                (future, past, token),
            )
            conn.commit()
        finally:
            conn.close()
        result = self.auth.get_session(token)
        self.assertIsNone(result)

    def test_idle_session_renews_sliding_deadline_without_moving_absolute_cap(self):
        self.auth.create_user('carol', self.PASSWORD, role='admin')
        self.auth.apply_config({'session_timeout_hours': 1})
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _public_user, token, _csrf, _expires_at = self.auth.authenticate(
                'carol', self.PASSWORD, ip_address='127.0.0.1',
            )
        now = datetime.now(timezone.utc)
        old_expires_at = (now + timedelta(minutes=4)).isoformat()
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET expires_at = ? WHERE session_token = ?',
                (old_expires_at, token),
            )
            conn.commit()
        finally:
            conn.close()

        session = self.auth.get_session(token)

        self.assertIsNotNone(session)
        self.assertGreater(
            datetime.fromisoformat(session['expires_at']),
            datetime.fromisoformat(old_expires_at),
        )
        conn = sqlite3.connect(self.db_path)
        try:
            absolute_expires_at = conn.execute(
                'SELECT absolute_expires_at FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertLess(
            datetime.fromisoformat(session['expires_at']),
            datetime.fromisoformat(absolute_expires_at),
        )

    def test_renew_session_does_not_extend_absolute_expires_at(self):
        self.auth.create_user('carol', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            public_user, token, csrf, expires_at = self.auth.authenticate(
                'carol', self.PASSWORD, ip_address='127.0.0.1',
            )
        conn = sqlite3.connect(self.db_path)
        try:
            before_row = conn.execute(
                'SELECT expires_at, absolute_expires_at FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()
        finally:
            conn.close()
        with self.auth.connect() as db:
            self.auth._renew_session_if_stale(
                db, token,
                before_row[0],
                datetime.now(timezone.utc),
            )
        conn = sqlite3.connect(self.db_path)
        try:
            after_row = conn.execute(
                'SELECT expires_at, absolute_expires_at FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(before_row[1], after_row[1])

    def test_session_renewal_issues_a_single_session_write(self):
        """A renewing read stamps ``last_seen_at`` inside the renewal UPDATE;
        ``get_session`` must not follow it with a second, redundant UPDATE
        (it compared against the pre-renewal ``last_seen_at`` it had read)."""
        self.auth.create_user('erin', self.PASSWORD, role='admin')
        self.auth.apply_config({'session_timeout_hours': 1})
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _public_user, token, _csrf, _expires_at = self.auth.authenticate(
                'erin', self.PASSWORD, ip_address='127.0.0.1',
            )
        now = datetime.now(timezone.utc)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET expires_at = ?, last_seen_at = ? WHERE session_token = ?',
                ((now + timedelta(minutes=4)).isoformat(), (now - timedelta(minutes=56)).isoformat(), token),
            )
            conn.commit()
        finally:
            conn.close()
        statements: list[str] = []
        real_connect = self.auth.connect

        @contextlib.contextmanager
        def tracing_connect():
            with real_connect() as db:
                db.set_trace_callback(statements.append)
                yield db

        with mock.patch.object(self.auth, 'connect', tracing_connect):
            session = self.auth.get_session(token)
        self.assertIsNotNone(session)
        session_writes = [sql for sql in statements if sql.lstrip().upper().startswith('UPDATE USER_SESSIONS')]
        self.assertEqual(len(session_writes), 1, session_writes)

    def test_cleanup_expired_sessions_drops_expired_absolute(self):
        self.auth.create_user('dave', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            public_user, token, csrf, expires_at = self.auth.authenticate(
                'dave', self.PASSWORD, ip_address='127.0.0.1',
            )
        conn = sqlite3.connect(self.db_path)
        try:
            past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
            future = (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()
            conn.execute(
                'UPDATE user_sessions SET expires_at = ?, absolute_expires_at = ? WHERE session_token = ?',
                (future, past, token),
            )
            conn.commit()
        finally:
            conn.close()
        self.auth.cleanup_expired_sessions()
        conn = sqlite3.connect(self.db_path)
        try:
            count = conn.execute(
                'SELECT COUNT(*) FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(count, 0)

    def test_get_session_tolerates_tz_naive_absolute_expires_at(self):
        # Regression: the H2 backfill historically wrote a tz-NAIVE
        # ``absolute_expires_at`` (SQLite ``datetime(created_at,'+14 days')``
        # -> ``'2026-08-27 02:18:14'``). ``get_session`` compared that naive
        # value against a tz-aware ``now`` with a bare ``datetime.fromisoformat``,
        # raising ``TypeError`` -> the ``except`` deleted the row and returned
        # ``None``, force-logging-out an otherwise-valid, actively-signed-in
        # user. A naive-but-FUTURE cap must now keep the session VALID.
        self.auth.create_user('erin', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _u, token, _c, _e = self.auth.authenticate(
                'erin', self.PASSWORD, ip_address='127.0.0.1',
            )
        now = datetime.now(timezone.utc)
        naive_future_abs = (now + timedelta(days=10)).replace(tzinfo=None).isoformat(sep=' ')
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET absolute_expires_at = ? WHERE session_token = ?',
                (naive_future_abs, token),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertIsNotNone(self.auth.get_session(token))

    def test_get_session_rejects_tz_naive_but_elapsed_absolute(self):
        # The naive-tolerance above must not weaken the H2 guard: a naive cap
        # that has ELAPSED still refuses the session.
        self.auth.create_user('frank', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _u, token, _c, _e = self.auth.authenticate(
                'frank', self.PASSWORD, ip_address='127.0.0.1',
            )
        now = datetime.now(timezone.utc)
        naive_past_abs = (now - timedelta(seconds=1)).replace(tzinfo=None).isoformat(sep=' ')
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET absolute_expires_at = ? WHERE session_token = ?',
                (naive_past_abs, token),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(self.auth.get_session(token))

    def test_get_session_tolerates_tz_naive_expires_at(self):
        # Same naive-tolerance for the sliding ``expires_at`` column: a
        # naive-but-future value must not throw and force a logout.
        self.auth.create_user('grace', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _u, token, _c, _e = self.auth.authenticate(
                'grace', self.PASSWORD, ip_address='127.0.0.1',
            )
        now = datetime.now(timezone.utc)
        naive_future = (now + timedelta(minutes=30)).replace(tzinfo=None).isoformat(sep=' ')
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET expires_at = ? WHERE session_token = ?',
                (naive_future, token),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertIsNotNone(self.auth.get_session(token))

    def test_backfill_writes_tz_aware_absolute_expires_at(self):
        # The migration backfill must write a tz-AWARE ISO value (``+00:00``)
        # so a legacy NULL row never re-introduces the naive-comparison
        # TypeError on the next ``get_session``.
        self.auth.create_user('heidi', self.PASSWORD, role='admin')
        with mock.patch.object(self.auth, 'verify_password', return_value=True):
            _u, token, _c, _e = self.auth.authenticate(
                'heidi', self.PASSWORD, ip_address='127.0.0.1',
            )
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                'UPDATE user_sessions SET absolute_expires_at = NULL WHERE session_token = ?',
                (token,),
            )
            conn.commit()
        finally:
            conn.close()
        # Re-run init() to trigger the idempotent backfill UPDATE.
        self.auth.init()
        conn = sqlite3.connect(self.db_path)
        try:
            value = conn.execute(
                'SELECT absolute_expires_at FROM user_sessions WHERE session_token = ?',
                (token,),
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertIsNotNone(value)
        parsed = datetime.fromisoformat(value)
        self.assertIsNotNone(parsed.tzinfo, 'backfilled value must be tz-aware')


# H3 ---------------------------------------------------------------------


class ClearRuntimeMediaDirectorySymlinkTests(TestCase):

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix='daygle_test_clear_')
        self.storage = Path(self.tmpdir) / 'storage'
        self.storage.mkdir()
        self.target_dir = Path(self.tmpdir) / 'sentinel_target'
        self.target_dir.mkdir()
        (self.target_dir / 'must-survive.txt').write_text('precious-1')
        self.target_dir_subdir = self.target_dir / 'sub'
        self.target_dir_subdir.mkdir()
        (self.target_dir_subdir / 'must-survive-2.txt').write_text('precious-2')

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _skip_if_symlinks_unavailable(self):
        """Skip symlink tests when the host can't create symlinks.

        On Windows, ``Path.symlink_to`` / ``os.symlink`` require Developer
        Mode or elevated privileges; without them the call raises OSError
        and the security behaviour under test (unlink the link, never follow
        it) can't be exercised. Probing in the test's own tmp dir keeps the
        check hermetic and lets the suite pass on unprivileged Windows
        runners instead of failing on test setup.
        """
        probe = Path(self.tmpdir) / '__symlink_probe__'
        probe_target = Path(self.tmpdir) / '__symlink_probe_target__'
        probe_target.write_text('probe')
        try:
            probe.symlink_to(probe_target)
        except (OSError, NotImplementedError):
            # OSError covers unprivileged Windows (winerror 1314);
            # NotImplementedError covers hosts where symlink isn't
            # implemented at all.
            self.skipTest('symlink creation not permitted on this host '
                          '(Windows Developer Mode / elevation required)')
        finally:
            probe.unlink(missing_ok=True)
            probe_target.unlink(missing_ok=True)

    def test_top_level_symlink_storage_root_unlinked_not_followed(self):
        self._skip_if_symlinks_unavailable()
        link_path = Path(self.tmpdir) / 'storage_link'
        link_path.symlink_to(self.target_dir)
        n = clear_runtime_media_directory(str(link_path))
        self.assertGreaterEqual(n, 1)
        self.assertFalse(link_path.exists())
        self.assertTrue((self.target_dir / 'must-survive.txt').exists())
        self.assertTrue((self.target_dir_subdir / 'must-survive-2.txt').exists())

    def test_inner_symlink_to_dir_unlinked_not_followed(self):
        self._skip_if_symlinks_unavailable()
        sub_link = self.storage / 'sneaky'
        sub_link.symlink_to(self.target_dir)
        n = clear_runtime_media_directory(str(self.storage))
        self.assertGreaterEqual(n, 1)
        self.assertFalse(sub_link.exists())
        self.assertTrue((self.target_dir / 'must-survive.txt').exists())

    def test_inner_symlink_file_unlinked_not_followed(self):
        self._skip_if_symlinks_unavailable()
        target_file = Path(self.tmpdir) / 'real_target.txt'
        target_file.write_text('precious-file')
        sym_file = self.storage / 'fake.txt'
        sym_file.symlink_to(target_file)
        n = clear_runtime_media_directory(str(self.storage))
        self.assertGreaterEqual(n, 1)
        self.assertFalse(sym_file.exists())
        self.assertTrue(target_file.exists())
        self.assertEqual(target_file.read_text(), 'precious-file')

    def test_real_directory_with_real_files_still_wiped(self):
        (self.storage / 'a.txt').write_text('a')
        (self.storage / 'b').mkdir()
        (self.storage / 'b' / 'c.txt').write_text('c')
        n = clear_runtime_media_directory(str(self.storage))
        self.assertGreaterEqual(n, 4)
        self.assertFalse((self.storage / 'a.txt').exists())
        self.assertFalse((self.storage / 'b').exists())


# M1 ---------------------------------------------------------------------


def _request_for(url, headers=None):
    from urllib.parse import urlsplit
    split = urlsplit(url)
    url_obj = SimpleNamespace(
        scheme=split.scheme,
        hostname=split.hostname,
        host=split.hostname or '',
        port=split.port,
        path=split.path,
    )
    hdr = dict(headers or {})
    return SimpleNamespace(headers=hdr, url=url_obj)


class IsSameOriginTests(TestCase):

    def test_match_origin_only(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Origin': 'https://app.example.com'})
        ok, reason = _is_same_origin(request=req)
        self.assertTrue(ok, reason)
        self.assertEqual(reason, '')

    def test_match_referer_only(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Referer': 'https://app.example.com/dashboard'})
        ok, reason = _is_same_origin(request=req)
        self.assertTrue(ok, reason)

    def test_origin_preferred_over_referer(self):
        req = _request_for(
            'https://app.example.com/api/foo',
            headers={
                'Origin': 'https://app.example.com',
                'Referer': 'https://evil.example.com/steal',
            },
        )
        ok, _ = _is_same_origin(request=req)
        self.assertTrue(ok)

    def test_missing_both_headers_rejected(self):
        req = _request_for('https://app.example.com/api/foo')
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)
        self.assertIn('Missing Origin and Referer', reason)

    def test_different_scheme_rejected(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Origin': 'http://app.example.com'})
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)
        self.assertIn('does not match', reason)

    def test_different_host_rejected(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Origin': 'https://evil.example.com'})
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)

    def test_different_port_rejected(self):
        req = _request_for('https://app.example.com:8443/api/foo', headers={'Origin': 'https://app.example.com:8080'})
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)

    def test_origin_null_rejected(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Origin': 'null'})
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)

    def test_origin_empty_rejected(self):
        req = _request_for('https://app.example.com/api/foo', headers={'Origin': ''})
        ok, reason = _is_same_origin(request=req)
        self.assertFalse(ok)


class SafeReturnToTests(TestCase):
    """Return-to targets must remain same-origin and origin-relative."""

    def test_valid_path_is_rebuilt_with_a_constant_leading_slash(self):
        self.assertEqual(_safe_return_to('/live?camera=front'), '/live?camera=front')

    def test_external_and_protocol_relative_targets_fall_back(self):
        for value in ('https://evil.example', '//evil.example', 'live'):
            self.assertEqual(_safe_return_to(value), '/')

    def test_backslash_target_falls_back(self):
        # Browsers may normalize backslashes as URL separators.
        self.assertEqual(_safe_return_to('/\\\\evil.example'), '/')

    def test_auth_and_asset_routes_are_not_redirect_targets(self):
        for value in ('/login', '/logout', '/setup', '/api/status', '/static/app.js'):
            self.assertEqual(_safe_return_to(value), '/')


if __name__ == '__main__':
    unittest_main()
