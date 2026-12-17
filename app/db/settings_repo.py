from __future__ import annotations

import json
import logging
from typing import Any

from app.utils import _normalize_iso_to_utc

logger = logging.getLogger('daygle.ai.storage')

_MISS = object()  # sentinel: distinguishes "not cached" from a cached ``None``


class SettingsRepoMixin:
    """CRUD helpers for the ``app_settings`` key/value table.

    ``get_setting`` is on the detection hot path -- ``effective_live_config`` /
    ``effective_object_settings`` / ``effective_ai_config`` each read a key
    every camera cycle, and every read otherwise opens a fresh SQLite
    connection. A per-instance cache of the raw JSON string removes that
    connection churn for config that changes only on operator action. The cache
    stores the STRING (not the parsed object) so every read still ``json.loads``
    a fresh, independently-mutable object -- identical semantics to the
    uncached path. The write helpers invalidate after commit, and a generation
    counter closes the read-then-populate race so a
    concurrent write can never leave a stale value cached. The cache lives on
    the database instance; ``init()`` invalidates it, so a DB restore (which
    re-runs ``init()`` on the live instance) starts empty. A direct writer that
    bypasses ``set_setting`` must call ``invalidate_setting_cache``.
    """

    def invalidate_setting_cache(self, key: str | None = None) -> None:
        """Drop cached setting(s) after a write that bypassed ``set_setting``.

        ``key=None`` clears everything (e.g. after a database restore or bulk
        import); a specific key clears just that entry. Always bumps the
        generation so any in-flight ``get_setting`` refuses to repopulate stale.
        """
        with self._settings_cache_lock:
            self._settings_cache_gen += 1
            if key is None:
                self._settings_json_cache.clear()
                self._settings_corrupt_keys.clear()
            else:
                self._settings_json_cache.pop(key, None)
                self._settings_corrupt_keys.discard(key)

    def get_setting(self, key: str) -> Any | None:
        with self._settings_cache_lock:
            raw = self._settings_json_cache.get(key, _MISS)
            gen_before = self._settings_cache_gen
        if raw is _MISS:
            with self.connect() as db:
                row = db.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
            raw = row["value"] if row else None
            with self._settings_cache_lock:
                if gen_before == self._settings_cache_gen:
                    self._settings_json_cache[key] = raw
        if raw is None:
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            # A restored/hand-edited database can carry corrupt JSON. Treat it
            # as "not set" so defaults apply instead of failing every config
            # read (and the restore refresh path) with a 500.
            with self._settings_cache_lock:
                first_warning = key not in self._settings_corrupt_keys
                self._settings_corrupt_keys.add(key)
            if first_warning:
                logger.warning('Ignoring corrupt JSON in app_settings key %r', key)
            return None
        with self._settings_cache_lock:
            self._settings_corrupt_keys.discard(key)
        return parsed

    def has_setting(self, key: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT 1 FROM app_settings WHERE key = ?", (key,)).fetchone()
            return row is not None

    def set_setting(self, key: str, value: Any, updated_at: str) -> Any:
        # Defence-in-depth -- cosmetically identical coverage to the
        # recordings / events / camera_diagnostics lifecycle. Every
        # current caller passes ``utc_now()`` from ``app.auth.utc_now``
        # (which is canonical ``+00:00`` by construction), so the
        # helper is a no-op on the present caller base. The wrap
        # ensures a future caller -- a third-party settings sync, a
        # hand-built timestamp from a CSV ingest, a JSON-LD importer
        # -- still lands canonical on disk so an
        # ``ORDER BY updated_at`` list page or any future age-based
        # purge lex-compare behaves correctly.
        updated_at = _normalize_iso_to_utc(updated_at) or updated_at
        with self.write_slot(), self.connect() as db:
            db.execute(
                """
                INSERT INTO app_settings (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (key, json.dumps(value), updated_at),
            )
        # Invalidate the read cache so the next get_setting reflects this write.
        self.invalidate_setting_cache(key)
        return value

    def set_settings(self, values: dict[str, Any], updated_at: str) -> None:
        """Commit a group of settings together, or leave them all unchanged."""
        updated_at = _normalize_iso_to_utc(updated_at) or updated_at
        with self.write_slot(), self.connect() as db:
            for key, value in values.items():
                db.execute(
                    """
                    INSERT INTO app_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(value), updated_at),
                )
        self.invalidate_setting_cache()
