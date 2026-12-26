from __future__ import annotations

import json
from typing import Any

from app.utils import parse_json_object


AUDIT_USERNAME_MAX_LENGTH = 256


class AuditLogMixin:
    """Append-only audit log.

    Every row carries an ``immutable`` flag (set to 1 on insert). A SQLite
    trigger at the database level prevents any DELETE or UPDATE of rows where
    ``immutable = 1``, making the audit trail tamper-proof even against
    compromised sessions with direct database access.

    This mixin provides only INSERT + SELECT. Delete and update methods are
    INTENTIONALLY ABSENT - adding one would be blocked by the trigger.
    """

    def add_audit_log(
        self,
        *,
        created_at: str,
        user_id: int | None,
        username: str,
        action: str,
        resource: str,
        resource_id: str | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
        status: str = 'success',
    ) -> None:
        # Rows can never be deleted, and a sign-in attempt stores whatever name
        # was typed, so an unauthenticated client must not choose their size.
        username = str(username)[:AUDIT_USERNAME_MAX_LENGTH]
        with self.write_slot(), self.connect() as db:
            db.execute(
                """
                INSERT INTO audit_log (created_at, user_id, username, action, resource, resource_id, details, ip_address, status, immutable)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (created_at, user_id, username, action, resource, resource_id, json.dumps(details or {}), ip_address, status),
            )

    @staticmethod
    def _audit_log_filter(
        action: str | None,
        username: str | None,
        resource: str | None,
    ) -> tuple[str, list[Any]]:
        conditions: list[str] = []
        params: list[Any] = []
        if action:
            conditions.append("action = ?")
            params.append(action)
        if username:
            conditions.append("username = ?")
            params.append(username)
        if resource:
            # Prefix match with LIKE's own wildcards escaped, so a literal
            # ``_`` or ``%`` in the filter matches only itself.
            escaped = resource.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
            conditions.append("resource LIKE ? ESCAPE '\\'")
            params.append(f"{escaped}%")
        where = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        return where, params

    def list_audit_logs(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        username: str | None = None,
        resource: str | None = None,
    ) -> list[dict[str, Any]]:
        where, params = self._audit_log_filter(action, username, resource)
        with self.connect() as db:
            rows = db.execute(
                f"SELECT * FROM audit_log {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params + [limit, offset],
            ).fetchall()
        result = []
        for row in rows:
            entry = dict(row)
            entry['details'] = parse_json_object(entry.get('details'))
            result.append(entry)
        return result

    def count_audit_logs(
        self,
        *,
        action: str | None = None,
        username: str | None = None,
        resource: str | None = None,
    ) -> int:
        where, params = self._audit_log_filter(action, username, resource)
        with self.connect() as db:
            row = db.execute(f"SELECT COUNT(*) AS count FROM audit_log {where}", params).fetchone()
            return int(row['count'])
