from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.util
import logging
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, UTC
from pathlib import Path
from typing import Any
from collections.abc import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.utils import _normalize_iso_to_utc, _parse_iso_datetime, utc_now

_bcrypt_spec = importlib.util.find_spec("bcrypt")
bcrypt = importlib.import_module("bcrypt") if _bcrypt_spec else None

SESSION_COOKIE = "daygle_session"
CSRF_COOKIE = "daygle_csrf"
CSRF_HEADER = "X-CSRF-Token"
VALID_ROLES = {"admin", "viewer"}


# ── Username-enumeration timing-equaliser ──────────────────────────────────
# Lazily pre-computed hashes of a sentinel password used solely as a
# timing equaliser. ``AuthService.authenticate`` runs an equivalent-cost
# password verification against one of these dummy hashes when ``row is
# None`` (unknown username) so the wall-clock cost of "no such user"
# matches the cost of "known user / wrong password" (the latter already
# pays a real ``bcrypt.checkpw`` / PBKDF2 round inside ``verify_password``).
# Without this equalisation an attacker can enumerate valid usernames by
# timing login responses -- fast = "no such user", slow = "user exists".
# The sentinel password is never used elsewhere and ``checkpw`` always
# returns False against it, so the call is functionally a no-op while
# still paying the full CPU cost.

_DUMMY_BCRYPT_HASH: str | None = None
_DUMMY_PBKDF2_HASH: str | None = None


def _ensure_dummy_bcrypt_hash() -> str | None:
    """Return a pre-computed bcrypt hash of a sentinel string, lazily built once."""
    global _DUMMY_BCRYPT_HASH
    if _DUMMY_BCRYPT_HASH is not None:
        return _DUMMY_BCRYPT_HASH
    if bcrypt is None:
        return None
    _DUMMY_BCRYPT_HASH = bcrypt.hashpw(
        b"daygle-timing-equaliser-do-not-use-please",
        bcrypt.gensalt(),
    ).decode("utf-8")
    return _DUMMY_BCRYPT_HASH


def _ensure_dummy_pbkdf2_hash() -> str | None:
    """Return a pre-computed PBKDF2-hash-formatted string for the test-environment fallback."""
    global _DUMMY_PBKDF2_HASH
    if _DUMMY_PBKDF2_HASH is not None:
        return _DUMMY_PBKDF2_HASH
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        b"daygle-timing-equaliser-do-not-use-please",
        salt.encode("utf-8"),
        390000,
    ).hex()
    _DUMMY_PBKDF2_HASH = f"pbkdf2_sha256${salt}${digest}"
    return _DUMMY_PBKDF2_HASH


def _equalize_password_timing(password: str) -> None:
    """Perform a no-op password verification whose CPU cost matches the real path.

    Called from ``AuthService.authenticate`` whenever the user row is missing
    or disabled, so the unknown-username wall-clock latency matches the
    known-username / wrong-password latency. Defends against username
    enumeration via response-time analysis. Never raises -- if either backend
    raises (corrupt dummy hash, bcrypt disabled mid-call) we swallow the
    exception so the auth flow continues to its expected error.
    """
    try:
        if bcrypt is not None:
            dummy = _ensure_dummy_bcrypt_hash()
            if dummy:
                bcrypt.checkpw(password.encode("utf-8"), dummy.encode("utf-8"))
                return
        # PBKDF2 fallback path (tests without bcrypt): pay the same shape of work.
        dummy = _ensure_dummy_pbkdf2_hash()
        if dummy:
            _algorithm, salt, digest = dummy.split("$", 2)
            candidate = hashlib.pbkdf2_hmac(
                "sha256",
                password.encode("utf-8"),
                salt.encode("utf-8"),
                390000,
            ).hex()
            hmac.compare_digest(candidate, digest)
    except Exception as exc:  # noqa: BLE001 - timing equalisation must never change the login outcome
        # Defensive: dummy equalisation must never propagate; the auth
        # path's real branch decides the user-visible outcome.
        logging.getLogger('daygle.ai').debug('Login timing equalisation failed: %s', exc)


def _is_locked_until_future(raw: Any, now_dt: datetime) -> bool:
    """True iff ``raw`` is a parseable ISO datetime strictly in the future of ``now_dt``.

    Defence-in-depth against legacy ``locked_until`` rows being naive
    ``datetime`` strings (no tzinfo). Comparing a naive datetime against the
    tz-aware ``now_dt`` used to raise ``TypeError`` and bubble out of
    ``change_password`` / ``authenticate`` as an HTTP 500. Naive timestamps
    are interpreted as UTC (matching the storage contract for any ISO
    timestamp the auth layer writes, which is canonical ``+00:00``).
    Unparseable values are treated as "not locked" so a corrupt row cannot
    permanently brick an account.
    """
    if not raw:
        return False
    parsed = _parse_iso_datetime(raw)
    if parsed is None:
        return False
    return parsed > now_dt


# Compare instants, not text: an old row without a timezone, stored as
# ``YYYY-MM-DD HH:MM:SS``, sorts before every ``YYYY-MM-DDT...`` of the same day,
# so a text comparison deletes a session that is still valid. SQLite reads a
# missing timezone as UTC. An unreadable time counts as expired, as in
# ``get_session``.
_EXPIRED_SQL = "COALESCE(julianday({column}) <= julianday(?), 1)"


class AuthError(Exception):
    pass


def normalize_ntfy_topic(value: Any) -> str:
    """A user's own ntfy topic: blank, or what ntfy accepts
    (``[-_A-Za-z0-9]{1,64}``, as for the shared topic in Settings)."""
    topic = str(value or '').strip()
    if topic and not re.fullmatch(r'[-_A-Za-z0-9]{1,64}', topic):
        raise AuthError('Push topic may only use letters, numbers, - and _ (up to 64 characters).')
    return topic


class AuthService:
    def __init__(self, database_path: str, config: dict[str, Any]) -> None:
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.session_timeout = timedelta(hours=float(config.get("session_timeout_hours", 12)))
        self.max_login_attempts = int(config.get("max_login_attempts", 5))
        self.lockout = timedelta(minutes=float(config.get("lockout_minutes", 15)))
        # H2 absolute session-expiry cap. Independent of the sliding
        # ``expires_at``: a stolen cookie + active user still loses after
        # ``absolute_session_lifetime`` from sign-in. Configurable via
        # ``auth.absolute_session_lifetime_seconds`` (default 14 days).
        self.absolute_session_lifetime = timedelta(
            seconds=int(config.get('absolute_session_lifetime_seconds', 14 * 86400))
        )
        self.init()
        self.apply_config(self.config)

    def apply_config(self, config: dict[str, Any]) -> None:
        self.config.update(config)
        self.session_timeout = timedelta(hours=float(self.config.get("session_timeout_hours", 12)))
        self.max_login_attempts = int(self.config.get("max_login_attempts", 5))
        self.lockout = timedelta(minutes=float(self.config.get("lockout_minutes", 15)))
        # H2 absolute session-expiry cap (paired with __init__).
        self.absolute_session_lifetime = timedelta(
            seconds=int(self.config.get("absolute_session_lifetime_seconds", 14 * 86400))
        )
        from app.rate_limiter import login_limiter
        login_limiter.apply_config(self.config)

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        from app.database import SQLITE_BUSY_TIMEOUT_SECONDS

        connection = sqlite3.connect(
            self.database_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS
        )
        connection.row_factory = sqlite3.Row
        # Per-connection busy timeout (see app.database.connect): keep contended
        # writers waiting for the lock instead of failing with "database is
        # locked" under concurrent access.
        connection.execute(
            'PRAGMA busy_timeout=%d;' % int(SQLITE_BUSY_TIMEOUT_SECONDS * 1000)
        )
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def init(self) -> None:
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL;')
            db.commit()  # flush PRAGMA before executescript issues its own implicit COMMIT
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'viewer')),
                    is_active INTEGER NOT NULL DEFAULT 1,
                    first_name TEXT NOT NULL DEFAULT '',
                    last_name TEXT NOT NULL DEFAULT '',
                    email TEXT NOT NULL DEFAULT '',
                    timezone TEXT NOT NULL DEFAULT 'Australia/Sydney',
                    date_format TEXT NOT NULL DEFAULT 'locale',
                    time_format TEXT NOT NULL DEFAULT '24h',
                    theme TEXT NOT NULL DEFAULT 'light',
                    temp_unit TEXT NOT NULL DEFAULT 'c',
                    ntfy_topic TEXT NOT NULL DEFAULT '',
                    failed_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_login_at TEXT
                );

                CREATE TABLE IF NOT EXISTS user_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_token TEXT NOT NULL UNIQUE,
                    user_id INTEGER NOT NULL,
                    csrf_token TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    absolute_expires_at TEXT,
                    FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS login_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL,
                    ip_address TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                -- Created by earlier versions; the UNIQUE columns already have
                -- an index of their own.
                DROP INDEX IF EXISTS idx_users_username;
                DROP INDEX IF EXISTS idx_user_sessions_token;
                CREATE INDEX IF NOT EXISTS idx_user_sessions_expires ON user_sessions(expires_at);
                CREATE INDEX IF NOT EXISTS idx_login_attempts_username_created ON login_attempts(username, created_at);
                """
            )
            # Migration: add ``absolute_expires_at`` column to ``user_sessions``
            # on databases created before the H2 fix. The ALTER alone is
            # idempotent: re-running init() on an already-migrated DB
            # produces a "duplicate column name" OperationalError which we
            # swallow. Any other OperationalError is real schema corruption
            # and SHOULD propagate up at startup rather than silently passing.
            #
            # The CREATE INDEX and backfill UPDATE must run on EVERY
            # startup, not just the first -- previously they lived inside
            # the same try/except as the ALTER, so the duplicate-column
            # short-circuit on the ALTER would skip both. Fresh
            # installations would have an index; warm restarts would not.
            # The index is required for the H2 absolute-expiry guard's
            # SELECT performance on production-sized ``user_sessions``
            # tables, and the backfill guarantees legacy sessions get a
            # ``created_at + 14 days`` cap. Both are idempotent and safe
            # to re-run.
            try:
                db.execute("ALTER TABLE user_sessions ADD COLUMN absolute_expires_at TEXT")
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    raise
            # Migration: add the theme column to existing databases.
            # The CREATE TABLE above already includes it for fresh installs.
            try:
                db.execute("ALTER TABLE users ADD COLUMN theme TEXT NOT NULL DEFAULT 'light'")
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    raise
            # Migration: per-account temperature display unit ('c' or 'f')
            # for temperature readouts such as the GPU card on Admin > System.
            # Like theme, it follows the user across devices.
            try:
                db.execute("ALTER TABLE users ADD COLUMN temp_unit TEXT NOT NULL DEFAULT 'c'")
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    raise
            # Migration: the user's own ntfy topic for push alerts sent to
            # them (see app.alert_recipients.resolve_push_topics).
            try:
                db.execute("ALTER TABLE users ADD COLUMN ntfy_topic TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if 'duplicate column name' not in str(exc).lower():
                    raise
            db.execute(
                "CREATE INDEX IF NOT EXISTS idx_user_sessions_absolute_expires "
                "ON user_sessions(absolute_expires_at)"
            )
            # Backfill legacy rows with a STRICT retroactive cap at
            # ``created_at + 14 days`` (matching the default lifetime).
            # Per the design-review verdict, grandfathering with NOW+14
            # is REJECTED -- enforcing the cap strictly on existing
            # long-lived sessions is the security-correct choice
            # (otherwise stolen cookies for sessions older than 14d
            # would quietly extend without bound).
            # ``strftime('...+00:00', ...)`` -- NOT bare ``datetime(...)`` --
            # so the backfilled value is a canonical tz-AWARE ISO string
            # (``2026-08-27T02:18:14+00:00``). ``datetime(created_at,'+14
            # days')`` returns a tz-NAIVE ``'2026-08-27 02:18:14'`` which
            # then raised ``TypeError`` when ``get_session`` compared it
            # against a tz-aware ``now`` -- force-logging-out legacy
            # sessions on their next request. (``get_session`` now also
            # tolerates naive values defensively, but keeping the stored
            # form canonical avoids the round-trip entirely.)
            cap_modifier = f'+{int(self.absolute_session_lifetime.total_seconds())} seconds'
            db.execute(
                "UPDATE user_sessions "
                "SET absolute_expires_at = strftime('%Y-%m-%dT%H:%M:%S+00:00', created_at, ?) "
                "WHERE absolute_expires_at IS NULL",
                (cap_modifier,),
            )
            db.execute(f"DELETE FROM user_sessions WHERE {_EXPIRED_SQL.format(column='expires_at')}", (utc_now(),))

    def users_exist(self) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*) AS count FROM users").fetchone()
            return bool(row["count"])

    def validate_password_complexity(self, password: str) -> list[str]:
        if not isinstance(password, str):
            return ["Password must be text."]
        errors: list[str] = []
        if len(password) < 8:
            errors.append("Password must be at least 8 characters long.")
        if len(password.encode("utf-8")) > 72:
            # bcrypt 5.0+ raises ValueError for passwords > 72 bytes. The limit
            # is in bytes, not characters: a shorter non-ASCII password can
            # still exceed it, so say "bytes" or the message is misleading.
            errors.append("Password must be at most 72 bytes long.")
        if not any(c.isupper() for c in password):
            errors.append("Password must include an uppercase letter.")
        if not any(c.islower() for c in password):
            errors.append("Password must include a lowercase letter.")
        if not any(c.isdigit() for c in password):
            errors.append("Password must include a number.")
        if not any(not c.isalnum() for c in password):
            errors.append("Password must include a symbol.")
        return errors

    def hash_password(self, password: str) -> str:
        if bcrypt is not None:
            return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
        # Test-environment fallback only. Runtime deployments install bcrypt from requirements.txt.
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 390000).hex()
        return f"pbkdf2_sha256${salt}${digest}"

    def verify_password(self, password: str, password_hash: str) -> bool:
        if password_hash.startswith("pbkdf2_sha256$"):
            try:
                _algorithm, salt, digest = password_hash.split("$", 2)
            except ValueError:
                return False
            candidate = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 390000).hex()
            return hmac.compare_digest(candidate, digest)
        if bcrypt is None:
            return False
        try:
            return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
        except ValueError:
            # bcrypt 5 rejects >72-byte inputs and malformed stored hashes.
            # Neither is evidence of a valid password or an HTTP 500-worthy
            # application failure; apply the normal failed-login policy.
            return False

    def create_user(self, username: str, password: str, role: str = "viewer", *, first_name: str = "", last_name: str = "", email: str = "") -> dict[str, Any]:
        # JSON null for the optional profile fields means "empty", not a type
        # error: the API accepts null and stores blank strings.
        first_name = "" if first_name is None else first_name
        last_name = "" if last_name is None else last_name
        email = "" if email is None else email
        for field_name, field_value in (
            ("username", username),
            ("password", password),
            ("role", role),
            ("first name", first_name),
            ("last name", last_name),
            ("email", email),
        ):
            if not isinstance(field_value, str):
                raise AuthError(f"{field_name.capitalize()} must be text.")
        username = username.strip()
        if not username:
            raise AuthError("Username is required.")
        if role not in VALID_ROLES:
            raise AuthError("Role must be admin or viewer.")
        errors = self.validate_password_complexity(password)
        if errors:
            raise AuthError(" ".join(errors))
        now = utc_now()
        try:
            with self.connect() as db:
                cursor = db.execute(
                    """
                    INSERT INTO users (username, password_hash, role, is_active, first_name, last_name, email, created_at, updated_at)
                    VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?)
                    """,
                    (username, self.hash_password(password), role, (first_name or '').strip(), (last_name or '').strip(), (email or '').strip(), now, now),
                )
                user_id = cursor.lastrowid
        except sqlite3.IntegrityError as exc:
            raise AuthError("Username already exists.") from exc
        return self.get_user(user_id)  # type: ignore[return-value]

    def create_initial_admin(
        self,
        username: str,
        password: str,
        *,
        first_name: str = "",
        last_name: str = "",
        email: str = "",
    ) -> dict[str, Any]:
        """Create the first administrator exactly once across concurrent requests."""
        first_name = "" if first_name is None else first_name
        last_name = "" if last_name is None else last_name
        email = "" if email is None else email
        for field_name, field_value in (
            ("username", username),
            ("password", password),
            ("first name", first_name),
            ("last name", last_name),
            ("email", email),
        ):
            if not isinstance(field_value, str):
                raise AuthError(f"{field_name.capitalize()} must be text.")
        username = username.strip()
        if not username:
            raise AuthError("Username is required.")
        errors = self.validate_password_complexity(password)
        if errors:
            raise AuthError(" ".join(errors))
        password_hash = self.hash_password(password)
        now = utc_now()
        try:
            with self.connect() as db:
                # Serialize the empty-database check and insert across every
                # AuthService instance/process sharing this SQLite database.
                db.execute("BEGIN IMMEDIATE")
                if db.execute("SELECT 1 FROM users LIMIT 1").fetchone():
                    raise AuthError("Initial administrator setup is already complete.")
                cursor = db.execute(
                    """
                    INSERT INTO users (username, password_hash, role, is_active, first_name, last_name, email, created_at, updated_at)
                    VALUES (?, ?, 'admin', 1, ?, ?, ?, ?, ?)
                    """,
                    (username, password_hash, (first_name or '').strip(), (last_name or '').strip(), (email or '').strip(), now, now),
                )
                user_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise AuthError("Username already exists.") from exc
        return self.get_user(user_id)  # type: ignore[return-value]

    def list_users(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, username, first_name, last_name, email, ntfy_topic, role, is_active, timezone, date_format, time_format, failed_attempts, locked_until, created_at, updated_at, last_login_at FROM users ORDER BY username"
            ).fetchall()
            return [dict(row) for row in rows]

    def get_user(self, user_id: int) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, username, first_name, last_name, email, ntfy_topic, role, is_active, timezone, date_format, time_format, temp_unit, failed_attempts, locked_until, created_at, updated_at, last_login_at FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            return dict(row) if row else None

    def update_user(
        self,
        user_id: int,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        role: str | None = None,
        is_active: bool | None = None,
        password: str | None = None,
        ntfy_topic: str | None = None,
    ) -> dict[str, Any]:
        # Fetch the existing row FIRST so we can (a) fail early on a bad user_id,
        # (b) diff incoming role against the stored role to detect a REAL change,
        # and (c) avoid unexpectedly invalidating sessions when a no-op role=SAME
        # submission is replayed by the frontend or a scripted test.
        existing = self.get_user(user_id)
        if not existing:
            raise AuthError("User not found.")
        for field_name, field_value in (
            ("username", username),
            ("first name", first_name),
            ("last name", last_name),
            ("email", email),
            ("role", role),
            ("password", password),
            ("ntfy topic", ntfy_topic),
        ):
            if field_value is not None and not isinstance(field_value, str):
                raise AuthError(f"{field_name.capitalize()} must be text.")
        if is_active is not None and not isinstance(is_active, bool):
            raise AuthError("Account status must be true or false.")
        if username is not None:
            username = username.strip()
            if not username:
                raise AuthError("Username is required.")
        updates: list[str] = []
        params: list[Any] = []
        if username is not None:
            updates.append("username = ?")
            params.append(username)
        if first_name is not None:
            updates.append("first_name = ?")
            params.append(str(first_name).strip())
        if last_name is not None:
            updates.append("last_name = ?")
            params.append(str(last_name).strip())
        if email is not None:
            updates.append("email = ?")
            params.append(str(email).strip())
        if ntfy_topic is not None:
            updates.append("ntfy_topic = ?")
            params.append(normalize_ntfy_topic(ntfy_topic))
        if role is not None:
            if role not in VALID_ROLES:
                raise AuthError("Role must be admin or viewer.")
            updates.append("role = ?")
            params.append(role)
        if is_active is not None:
            updates.append("is_active = ?")
            params.append(int(is_active))
        if password:
            errors = self.validate_password_complexity(password)
            if errors:
                raise AuthError(" ".join(errors))
            updates.append("password_hash = ?")
            params.append(self.hash_password(password))
            updates.append("failed_attempts = 0")
            updates.append("locked_until = NULL")
        if not updates:
            return existing
        updates.append("updated_at = ?")
        params.append(utc_now())
        params.append(user_id)
        username_changed = False
        try:
            with self.connect() as db:
                # The last-admin check and its update must share a write lock.
                # Otherwise concurrent demotions can both observe two active
                # admins and leave the deployment with none.
                db.execute("BEGIN IMMEDIATE")
                current = db.execute(
                    "SELECT role, is_active, username FROM users WHERE id = ?",
                    (user_id,),
                ).fetchone()
                if current is None:
                    raise AuthError("User not found.")
                role_will_change = role is not None and role != current["role"]
                username_changed = (
                    username is not None and username != str(current["username"] or "")
                )
                new_role = role if role is not None else str(current["role"] or "")
                new_active = bool(is_active) if is_active is not None else bool(current["is_active"])
                was_active_admin = str(current["role"] or "") == "admin" and bool(current["is_active"])
                will_be_active_admin = new_role == "admin" and new_active
                if was_active_admin and not will_be_active_admin:
                    active_admins = db.execute(
                        "SELECT COUNT(*) FROM users WHERE role = 'admin' AND is_active = 1"
                    ).fetchone()[0]
                    if int(active_admins) <= 1:
                        raise AuthError(
                            "Cannot remove the last active administrator. Promote another user to admin first."
                        )
                cursor = db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
                if cursor.rowcount == 0:
                    raise AuthError("User not found.")
                # Invalidate existing sessions on any security-sensitive change:
                # role change, account deactivation, username change, or password
                # change. This prevents stale sessions retaining old privileges.
                if is_active is False or role_will_change or username_changed or password:
                    db.execute("DELETE FROM user_sessions WHERE user_id = ?", (user_id,))
        except sqlite3.IntegrityError as exc:
            raise AuthError("Username already exists.") from exc
        # Read AFTER the ``with`` block so the write transaction has committed;
        # ``get_user`` opens its own connection and (under WAL) would otherwise
        # read the pre-update snapshot and return stale role/is_active values to
        # the API response.
        return self.get_user(user_id)  # type: ignore[return-value]

    def update_profile(
        self,
        user_id: int,
        *,
        username: str | None = None,
        first_name: str | None = None,
        last_name: str | None = None,
        email: str | None = None,
        timezone_name: str | None = None,
        date_format: str | None = None,
        time_format: str | None = None,
        theme: str | None = None,
        temp_unit: str | None = None,
        current_password: str | None = None,
        ntfy_topic: str | None = None,
        keep_session_token: str | None = None,
    ) -> dict[str, Any]:
        # H4 fix: require ``current_password`` when the request would
        # change the user's email or username. Non-sensitive fields
        # (first/last name, timezone, formats) still update without
        # proof of possession. The "sensitive" check compares the
        # incoming value against the currently stored row so a
        # round-trip that re-sends the same email does NOT re-prompt
        # for a password (preserves frontend back-compat for
        # "save my profile without changing anything" flows).
        existing = self.get_user(user_id)
        if not existing:
            raise AuthError('User not found.')
        for field_name, field_value in (
            ('username', username),
            ('first name', first_name),
            ('last name', last_name),
            ('email', email),
            ('timezone', timezone_name),
            ('date format', date_format),
            ('time format', time_format),
            ('theme', theme),
            ('temperature unit', temp_unit),
            ('current password', current_password),
            ('ntfy topic', ntfy_topic),
        ):
            if field_value is not None and not isinstance(field_value, str):
                raise AuthError(f'{field_name.capitalize()} must be text.')
        username_changed = (
            username is not None and username.strip() != str(existing.get('username') or '')
        )
        email_changed = (
            email is not None and email.strip() != str(existing.get('email') or '')
        )
        verified_password_hash = None
        if username_changed or email_changed:
            if not current_password:
                raise AuthError(
                    'Current password is required to change username or email.'
                )
            now_dt = datetime.now(UTC)
            with self.connect() as db:
                row = db.execute(
                    'SELECT * FROM users WHERE id = ?', (user_id,)
                ).fetchone()
                if row is None or not row['is_active']:
                    raise AuthError('Current password is incorrect.')
                if _is_locked_until_future(row['locked_until'], now_dt):
                    raise AuthError(
                        'Account is temporarily locked. Try again later.'
                    )
                if not self.verify_password(current_password, row['password_hash']):
                    self._record_failed_password(db, row, now_dt)
                    raise AuthError('Current password is incorrect.')
                verified_password_hash = row['password_hash']
        updates: list[str] = []
        params: list[Any] = []
        if username is not None:
            username = username.strip()
            if not username:
                raise AuthError("Username is required.")
            updates.append("username = ?")
            params.append(username)
        if first_name is not None:
            updates.append("first_name = ?")
            params.append(first_name.strip())
        if last_name is not None:
            updates.append("last_name = ?")
            params.append(last_name.strip())
        if email is not None:
            updates.append("email = ?")
            params.append(email.strip())
        if ntfy_topic is not None:
            updates.append("ntfy_topic = ?")
            params.append(normalize_ntfy_topic(ntfy_topic))
        if timezone_name is not None:
            timezone_name = timezone_name.strip()
            if not timezone_name:
                raise AuthError("Timezone is required.")
            try:
                ZoneInfo(timezone_name)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise AuthError("Timezone is not valid.") from exc
            updates.append("timezone = ?")
            params.append(timezone_name)
        if date_format is not None:
            if date_format not in {"locale", "iso", "us", "au"}:
                raise AuthError("Date format must be locale, iso, us, or au.")
            updates.append("date_format = ?")
            params.append(date_format)
        if time_format is not None:
            if time_format not in {"12h", "24h"}:
                raise AuthError("Time format must be 12h or 24h.")
            updates.append("time_format = ?")
            params.append(time_format)
        if theme is not None:
            if theme not in {"system", "light", "dark"}:
                raise AuthError("Theme must be system, light, or dark.")
            updates.append("theme = ?")
            params.append(theme)
        if temp_unit is not None:
            if temp_unit not in {"c", "f"}:
                raise AuthError("Temperature unit must be c or f.")
            updates.append("temp_unit = ?")
            params.append(temp_unit)
        if not updates:
            # ``existing`` was already loaded at the top of the method
            # for the H4 current-password gate; reuse it here so we
            # don't open a second connection.
            return existing
        updates.append("updated_at = ?")
        params.extend([utc_now(), user_id])
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
                if current is None or not current['is_active']:
                    raise AuthError('User not found or inactive.')
                username_changed = username is not None and username != str(current['username'] or '')
                email_changed = email is not None and email.strip() != str(current['email'] or '')
                if username_changed or email_changed:
                    if verified_password_hash is None or current['password_hash'] != verified_password_hash:
                        raise AuthError('Current password is required to change username or email.')
                    if _is_locked_until_future(current['locked_until'], datetime.now(UTC)):
                        raise AuthError('Account is temporarily locked. Try again later.')
                cursor = db.execute(f"UPDATE users SET {', '.join(updates)} WHERE id = ?", params)
                if cursor.rowcount == 0:
                    raise AuthError("User not found.")
                # Invalidate existing sessions when the username changes.
                # Without this, a stolen session cookie for the old username
                # remains valid after the rename.  Only the username change
                # triggers invalidation - email changes are less security-
                # sensitive since the username is the primary identifier.
                # The caller's own session survives, as in ``change_password``:
                # they just proved who they are with the current password.
                if username_changed:
                    db.execute(
                        "DELETE FROM user_sessions WHERE user_id = ? AND session_token IS NOT ?",
                        (user_id, keep_session_token),
                    )
        except sqlite3.IntegrityError as exc:
            raise AuthError("Username already exists.") from exc
        return self.get_user(user_id)  # type: ignore[return-value]

    def change_password(
        self,
        user_id: int,
        current_password: str,
        new_password: str,
        *,
        keep_session_token: str | None = None,
    ) -> None:
        """Change a user's own password after verifying the current one.

        Every OTHER session for the user is revoked, so a stolen cookie stops
        working as soon as the owner changes their password (matching the
        admin ``update_user`` path, which revokes all sessions). The caller's
        own session (``keep_session_token``) survives so the user is not
        signed out of the tab they changed the password from.
        """
        errors = self.validate_password_complexity(new_password)
        if errors:
            raise AuthError(" ".join(errors))
        now_dt = datetime.now(UTC)
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            if row is None or not row["is_active"]:
                raise AuthError("Current password is incorrect.")
            if _is_locked_until_future(row["locked_until"], now_dt):
                raise AuthError("Account is temporarily locked. Try again later.")
            if not self.verify_password(current_password, row["password_hash"]):
                self._record_failed_password(db, row, now_dt)
                raise AuthError("Current password is incorrect.")
            new_hash = self.hash_password(new_password)
            db.execute('BEGIN IMMEDIATE')
            current = db.execute('SELECT password_hash, is_active, locked_until FROM users WHERE id = ?', (user_id,)).fetchone()
            if current is None or not current['is_active'] or current['password_hash'] != row['password_hash']:
                raise AuthError('Current password is incorrect.')
            if _is_locked_until_future(current['locked_until'], datetime.now(UTC)):
                raise AuthError('Account is temporarily locked. Try again later.')
            db.execute(
                "UPDATE users SET password_hash = ?, failed_attempts = 0, locked_until = NULL, updated_at = ? WHERE id = ?",
                (new_hash, utc_now(), user_id),
            )
            db.execute(
                "DELETE FROM user_sessions WHERE user_id = ? AND session_token IS NOT ?",
                (user_id, keep_session_token),
            )

    def _record_failed_password(self, db: sqlite3.Connection, row: sqlite3.Row, now_dt: datetime) -> None:
        """Count a wrong password against the account and lock it at the threshold.

        Shared by sign-in and by the signed-in re-verification paths
        (``change_password`` / ``update_profile``), so a stolen session cookie
        cannot be used to brute-force the account password without tripping
        the same lockout as the login form. The caller raises ``AuthError``
        afterwards, which makes ``connect()`` roll back -- so the counter is
        committed here first, or the failure would never be recorded.
        """
        # Calculate from the current database value, not the row read before
        # password verification: concurrent guesses may have updated it since.
        db.execute(
            "UPDATE users SET failed_attempts = COALESCE(failed_attempts, 0) + 1, "
            "locked_until = CASE WHEN COALESCE(failed_attempts, 0) + 1 >= ? "
            "THEN ? ELSE locked_until END, updated_at = ? WHERE id = ?",
            (
                self.max_login_attempts,
                (now_dt + self.lockout).astimezone(UTC).isoformat(),
                now_dt.astimezone(UTC).isoformat(),
                row["id"],
            ),
        )
        db.commit()

    def _address_has_signed_in(self, db: sqlite3.Connection, username: str, ip_address: str) -> bool:
        """Whether *username* has signed in from this address before.

        Anyone who can reach the sign-in page can type a known username wrongly
        until the account locks, and repeat it for ever. The account-wide limits
        therefore do not apply to an address the account has already signed in
        from (kept 90 days, see ``cleanup_expired_sessions``), so a stranger
        cannot shut the owner out. That address still has its own limit of
        ``max_login_attempts`` failures, so it gains no extra guesses.
        """
        if not ip_address or ip_address == 'unknown':
            return False
        return db.execute(
            "SELECT 1 FROM login_attempts WHERE username = ? AND ip_address = ? AND success = 1 LIMIT 1",
            (username, ip_address),
        ).fetchone() is not None

    def too_many_recent_failures(
        self, db: sqlite3.Connection, username: str, ip_address: str, now: datetime,
        *, address_only: bool = False,
    ) -> bool:
        """Whether the username or the address used up its failed attempts.

        ``address_only`` leaves the username's own count out (see
        ``_address_has_signed_in``).
        """
        _window_start_raw = (now - self.lockout).isoformat()
        # Defence-in-depth -- cosmetically identical coverage to the
        # recordings / events / camera_diagnostics lifecycle. ``(now -
        # self.lockout).isoformat()`` against a tz-aware UTC ``now`` is
        # already canonical ``+00:00`` so the helper is a no-op on the
        # present call site. The wrap keeps the bound value on the
        # same lexical form as the row's ``created_at`` even if a
        # future caller hands ``too_many_recent_failures`` a tz-aware
        # non-UTC datetime. Idempotent on already-canonical input.
        window_start = _normalize_iso_to_utc(_window_start_raw) or _window_start_raw
        row = db.execute(
            """
            SELECT COUNT(*) AS count
            FROM login_attempts
            WHERE success = 0
              AND created_at >= ?
              AND ((username = ? AND ?) OR ip_address = ?)
            """,
            (window_start, username, int(not address_only), ip_address),
        ).fetchone()
        return int(row["count"]) >= self.max_login_attempts

    def authenticate(self, username: str, password: str, ip_address: str) -> tuple[dict[str, Any], str, str, str]:
        username = username.strip()
        with self.connect() as db:
            row = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
            now_dt = datetime.now(UTC)
            _now_raw = now_dt.isoformat()
            # Defence-in-depth -- cosmetically identical coverage to the
            # recordings / events / camera_diagnostics lifecycle.
            # ``datetime.now(timezone.utc).isoformat()`` is canonical
            # ``+00:00`` by construction so the helper is a no-op on the
            # present source. The wrap ensures the ``login_attempts``
            # ``INSERT`` below binds a canonical value even if any
            # future patch sources ``now`` from a different shape
            # (tz-aware non-UTC datetime, naive datetime assembled via
            # ``.isoformat()``, etc.). Idempotent on already-canonical
            # input.
            now = _normalize_iso_to_utc(_now_raw) or _now_raw
            success = False
            # An attempt refused by a limit is not a wrong password. Counting it
            # kept the limit going for as long as the owner kept trying, even
            # with the right password.
            refused = False
            try:
                if row is None or not row["is_active"]:
                    # Defend against username enumeration: run an equivalent-
                    # cost password verification so the unknown-user latency
                    # matches the known-user / wrong-password latency. See
                    # ``_equalize_password_timing`` for the equaliser details.
                    _equalize_password_timing(password)
                    if self.too_many_recent_failures(db, username, ip_address, now_dt):
                        refused = True
                        raise AuthError("Too many failed login attempts. Try again later.")
                    raise AuthError("Invalid username or password.")
                known_address = self._address_has_signed_in(db, username, ip_address)
                if not known_address and _is_locked_until_future(row["locked_until"], now_dt):
                    refused = True
                    # Pay the same hashing cost as a wrong password so a locked
                    # account cannot be told apart by response time either.
                    _equalize_password_timing(password)
                    raise AuthError("Account is temporarily locked. Try again later.")
                if self.too_many_recent_failures(
                    db, username, ip_address, now_dt, address_only=known_address,
                ):
                    refused = True
                    _equalize_password_timing(password)
                    raise AuthError("Too many failed login attempts. Try again later.")
                if not self.verify_password(password, row["password_hash"]):
                    self._record_failed_password(db, row, now_dt)
                    raise AuthError("Invalid username or password.")
                # Revalidate after hashing under the write lock so a concurrent
                # password reset, rename, deactivation or lockout cannot issue a
                # session based on credentials that are no longer valid.
                db.execute('BEGIN IMMEDIATE')
                current = db.execute('SELECT * FROM users WHERE id = ?', (row['id'],)).fetchone()
                if (current is None or not current['is_active']
                        or current['username'] != username
                        or current['password_hash'] != row['password_hash']):
                    raise AuthError('Invalid username or password.')
                if not known_address and _is_locked_until_future(current['locked_until'], datetime.now(UTC)):
                    refused = True
                    raise AuthError('Account is temporarily locked. Try again later.')
                row = current
                token = secrets.token_urlsafe(48)
                csrf_token = secrets.token_urlsafe(32)
                absolute_expires_at = now_dt + self.absolute_session_lifetime
                expires_at = min(now_dt + self.session_timeout, absolute_expires_at).isoformat()
                db.execute("UPDATE users SET failed_attempts = 0, locked_until = NULL, updated_at = ?, last_login_at = ? WHERE id = ?", (now, now, row["id"]))
                db.execute(
                    "INSERT INTO user_sessions (session_token, user_id, csrf_token, created_at, expires_at, last_seen_at, absolute_expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (token, row["id"], csrf_token, now, expires_at, now, absolute_expires_at.isoformat()),
                )
                success = True
                return self.public_user(row), token, csrf_token, expires_at
            finally:
                try:
                    if not refused:
                        db.execute(
                            "INSERT INTO login_attempts (username, ip_address, success, created_at) VALUES (?, ?, ?, ?)",
                            # The typed name, cut short: see AUDIT_USERNAME_MAX_LENGTH.
                            (str(username)[:256], ip_address, int(success), now),
                        )
                    db.commit()
                except Exception as audit_write_exc:  # noqa: BLE001 - a login-attempt row is best-effort
                    # Best-effort audit-write. A missing row here is a
                    # compliance-traceability gap, not an auth failure --
                    # the surrounding flow still committed the user's
                    # outcome -- but the operator deserves a breadcrumb if
                    # the audit log ever falls over (disk full, SQLite
                    # locked, permission denied). We intentionally do NOT
                    # raised-and-propagate: that would convert a 5-minute
                    # disk hiccup into a full login outage.
                    logging.getLogger('daygle.ai.auth').warning(
                        'login_attempts audit-write failed for %s/%s: %s',
                        username, ip_address, audit_write_exc,
                    )

    # Lazy-renewal window: any session that hasn't been touched in this much
    # wall clock gets its ``expires_at`` extended by ``session_timeout`` on the
    # next authenticated read. 5 minutes balances write amplification (cheap
    # SELECT-then-UPDATE per call) against staleness (a refresh metadata in
    # the browser typically fires every few minutes when the tab is active;
    # 5 minutes leaves a wide margin to the default 12 h timeout). Tighter /
    # wider values are both safe; this default matches common CRUD app
    # practice for sliding windows.
    _SESSION_RENEWAL_INTERVAL = timedelta(minutes=5)

    def _renew_session_if_stale(self, db: sqlite3.Connection, session_token: str, current_expires_at: str, now_dt: datetime, absolute_expires_at: str | None = None) -> str:
        """Extend ``expires_at`` by ``session_timeout`` if the session hasn't
        been touched in the last ``_SESSION_RENEWAL_INTERVAL`` minutes.
        Returns the (possibly renewed) ``expires_at`` ISO string so the
        caller can pass it back to the client. This is the server-side side
        of the timeout UX fix in ``web/utils.js`` - every authenticated read
        silently keeps the session alive while the user is actively using
        the app, so an idle tab returning to the foreground is no longer
        greeted by "Session expired" because the very GET that woke it
        already extended the row.
        """
        current_exp_dt = _parse_iso_datetime(current_expires_at)
        if current_exp_dt is None:
            return current_expires_at
        # If the row was last renewed < ``_SESSION_RENEWAL_INTERVAL`` ago we
        # leave it alone. ``-now_dt`` is the inverse delta - last renew time
        # isn't on the row, so use expires_at as the proxy: a session that
        # still has plenty of runway was almost certainly just refreshed.
        remaining = current_exp_dt - now_dt
        absolute_dt = _parse_iso_datetime(absolute_expires_at)
        effective_dt = min(current_exp_dt, absolute_dt) if absolute_dt else current_exp_dt
        # Headroom is how much of the window must elapse before the next
        # renewal is due. Capped at half the configured timeout: the settings
        # validator floors ``session_timeout_hours`` at 0.25 h, but a
        # hand-edited YAML can configure a shorter window than the fixed
        # 5-minute interval, which made the comparison below unsatisfiable --
        # the session then expired exactly on schedule however actively it was
        # used, because it could never be renewed.
        headroom = min(self._SESSION_RENEWAL_INTERVAL, self.session_timeout / 2)
        if remaining >= self.session_timeout - headroom:
            return effective_dt.isoformat()
        new_exp_dt = now_dt + self.session_timeout
        if absolute_dt is not None:
            new_exp_dt = min(new_exp_dt, absolute_dt)
            if new_exp_dt <= current_exp_dt:
                # Already at the absolute cap: nothing to extend, so do not
                # write on every request until the session ends.
                return effective_dt.isoformat()
        new_expires_at = new_exp_dt.isoformat()
        db.execute(
            "UPDATE user_sessions SET expires_at = ?, last_seen_at = ? WHERE session_token = ?",
            (new_expires_at, now_dt.isoformat(), session_token),
        )
        return new_expires_at

    def get_session(self, session_token: str | None) -> dict[str, Any] | None:
        if not session_token:
            return None
        now_dt = datetime.now(UTC)
        now = now_dt.isoformat()
        with self.connect() as db:
            row = db.execute(
                """
                SELECT s.session_token, s.csrf_token, s.expires_at, s.absolute_expires_at, s.last_seen_at, s.created_at AS session_created_at, u.id, u.username, u.role, u.is_active,
                       u.first_name, u.last_name, u.email, u.ntfy_topic, u.timezone, u.date_format, u.time_format, u.theme, u.temp_unit
                FROM user_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.session_token = ?
                """,
                (session_token,),
            ).fetchone()
            if row is None:
                return None
            # Normalise ``expires_at`` through ``_parse_iso_datetime`` rather
            # than a bare ``datetime.fromisoformat``. A tz-NAIVE stored value
            # (e.g. one written by SQLite's ``datetime()`` in a migration, or
            # by external tooling) would otherwise raise ``TypeError`` on the
            # ``<= now_dt`` comparison against the tz-aware ``now_dt`` -- the
            # exact failure that force-deleted an otherwise-valid session and
            # bounced an actively-signed-in user to the login screen. Naive
            # values are interpreted as UTC (the storage contract); a truly
            # unparseable value is treated as expired.
            expires_dt = _parse_iso_datetime(row["expires_at"])
            if not row["is_active"] or expires_dt is None or expires_dt <= now_dt:
                db.execute("DELETE FROM user_sessions WHERE session_token = ?", (session_token,))
                return None
            # H2 absolute-expiry guard: refuse any session whose hard cap has
            # elapsed, EVEN if the sliding ``expires_at`` was kept fresh by
            # ``_renew_session_if_stale``. The cap is set at session creation
            # and never extended, so a stolen cookie + active user still
            # loses after ``absolute_session_lifetime`` from sign-in.
            absolute_expires_at_raw = row["absolute_expires_at"] if "absolute_expires_at" in row.keys() else None
            if not absolute_expires_at_raw:
                # A legacy/restored null cap must not create an immortal
                # sliding session. Derive the same hard limit from sign-in.
                created = _parse_iso_datetime(row['session_created_at'])
                if created is None:
                    db.execute('DELETE FROM user_sessions WHERE session_token = ?', (session_token,))
                    return None
                absolute_expires_at_raw = (created + self.absolute_session_lifetime).isoformat()
            if absolute_expires_at_raw:
                # Same tz-naive defence as ``expires_at`` above: the H2
                # backfill historically wrote ``datetime(created_at,'+14
                # days')`` which is tz-NAIVE, so a bare comparison raised
                # ``TypeError`` here and force-logged-out every legacy
                # session on its next request. ``_parse_iso_datetime``
                # coerces naive->UTC; only a genuinely unparseable value
                # (``None``) is refused.
                absolute_dt = _parse_iso_datetime(absolute_expires_at_raw)
                if absolute_dt is None or absolute_dt <= now_dt:
                    db.execute("DELETE FROM user_sessions WHERE session_token = ?", (session_token,))
                    return None
            changes_before = db.total_changes
            expires_at = self._renew_session_if_stale(db, row["session_token"], row["expires_at"], now_dt, absolute_expires_at_raw)
            renewed = db.total_changes != changes_before  # renewal also stamped last_seen_at
            # Bound activity writes to the same five-minute cadence. Camera
            # polling must not turn every read into a contended SQLite write.
            last_seen = _parse_iso_datetime(row['last_seen_at'])
            if not renewed and (last_seen is None or now_dt - last_seen >= self._SESSION_RENEWAL_INTERVAL):
                db.execute("UPDATE user_sessions SET last_seen_at = ? WHERE session_token = ?", (now, session_token))
            return {"session_token": row["session_token"], "csrf_token": row["csrf_token"], "expires_at": expires_at, "user": self.public_user(row)}

    def delete_session(self, session_token: str | None) -> None:
        if not session_token:
            return
        with self.connect() as db:
            db.execute("DELETE FROM user_sessions WHERE session_token = ?", (session_token,))

    def cleanup_expired_sessions(self) -> None:
        # Best-effort: the session sweep + login_attempts purge run in a
        # SINGLE connection/transaction so they are atomic. If either
        # operation fails, both are rolled back, preventing a split state
        # where expired sessions are cleaned but old login_attempts
        # accumulate (or vice versa).  The camera_diagnostics purger
        # lives in a separate module (``app.backup``) with its own
        # database connection, so it stays outside the transaction.
        try:
            with self.connect() as db:
                now_str = utc_now()
                # H2: also drop any session whose absolute_expires_at has elapsed,
                # since the sliding ``expires_at`` may still be in the future.
                db.execute(
                    "DELETE FROM user_sessions "
                    f"WHERE {_EXPIRED_SQL.format(column='expires_at')} "
                    f"OR (absolute_expires_at IS NOT NULL AND {_EXPIRED_SQL.format(column='absolute_expires_at')})",
                    (now_str, now_str),
                )
                # Purge login_attempts rows older than 90 days. Combined into
                # the same transaction as the session sweep for atomicity.
                cutoff_iso = (datetime.now(UTC) - timedelta(days=90)).isoformat()
                db.execute(
                    'DELETE FROM login_attempts WHERE created_at < ?',
                    (cutoff_iso,),
                )
        except Exception as exc:  # noqa: BLE001 - cleanup must never break the maintenance tick
            # Best-effort: a transient backend hiccup (disk full, SQLite
            # locked, schema mismatch) must never break the caller's
            # maintenance tick. Logged at warning level so retention
            # bugs are diagnosable rather than silent.
            logging.getLogger('daygle.ai.auth').warning(
                'cleanup_expired_sessions: session/login_attempts purge failed: %s', exc
            )
        # Camera_diagnostics purger: separate module, separate connection.
        # Intentionally outside the transaction so a diagnostics-schema
        # issue cannot roll back the session/login_attempts cleanup.
        try:
            from app.backup import purge_camera_diagnostics_by_policy
            purge_camera_diagnostics_by_policy()
        except Exception as diag_purge_exc:  # noqa: BLE001 - one purge failing must not skip the others
            logging.getLogger('daygle.ai.auth').warning(
                'cleanup_expired_sessions: camera_diagnostics purge failed: %s',
                diag_purge_exc,
            )
        try:
            from app.backup import purge_ai_diagnostics_by_policy
            purge_ai_diagnostics_by_policy()
        except Exception as diag_purge_exc:  # noqa: BLE001 - one purge failing must not skip the others
            logging.getLogger('daygle.ai.auth').warning(
                'cleanup_expired_sessions: ai_diagnostics purge failed: %s',
                diag_purge_exc,
            )
        # Face-identity retention: strip recognised-identity data from events
        # older than the recognition retention window. Separate best-effort try
        # so a recognition-schema issue cannot roll back the cleanups above.
        try:
            from app.backup import purge_face_identities_by_policy
            purge_face_identities_by_policy()
        except Exception as face_purge_exc:  # noqa: BLE001 - one purge failing must not skip the others
            logging.getLogger('daygle.ai.auth').warning(
                'cleanup_expired_sessions: face_identities purge failed: %s',
                face_purge_exc,
            )
        # Unknown-face capture retention: age out reviewed (assigned/dismissed)
        # captures and their biometric blobs per the same recognition window.
        # Separate best-effort try so its schema is isolated from the cleanups
        # above.
        try:
            from app.backup import purge_unknown_faces_by_policy
            purge_unknown_faces_by_policy()
        except Exception as unknown_purge_exc:  # noqa: BLE001 - one purge failing must not skip the others
            logging.getLogger('daygle.ai.auth').warning(
                'cleanup_expired_sessions: unknown_faces purge failed: %s',
                unknown_purge_exc,
            )

    def public_user(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "username": row["username"],
            "first_name": row["first_name"],
            "last_name": row["last_name"],
            "email": row["email"],
            "ntfy_topic": row["ntfy_topic"] if "ntfy_topic" in row.keys() else "",
            "role": row["role"],
            "is_active": bool(row["is_active"]),
            "timezone": row["timezone"],
            "date_format": row["date_format"],
            "time_format": row["time_format"],
            "theme": row["theme"],
            "temp_unit": row["temp_unit"] if "temp_unit" in row.keys() else "c",
        }
