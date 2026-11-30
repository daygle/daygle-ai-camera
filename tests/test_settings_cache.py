"""Regression tests for the per-instance settings read cache.

``get_setting`` is on the detection hot path (every camera cycle reads
``live`` / ``objects`` / ``ai``), and each read otherwise opens a fresh SQLite
connection. The cache removes that churn while keeping identical semantics:
every read returns a fresh, independently-mutable object, and any write is
reflected immediately.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager

import pytest

from app.auth import utc_now
from app.database import EventDatabase


def _db(tmp_path) -> EventDatabase:
    return EventDatabase(str(tmp_path / 'settings.sqlite3'))


def test_get_setting_reflects_writes_immediately(tmp_path):
    db = _db(tmp_path)
    assert db.get_setting('objects') is None
    db.set_setting('objects', {'default_mode': 'moving'}, utc_now())
    assert db.get_setting('objects') == {'default_mode': 'moving'}
    # A second write must be seen on the next read (cache invalidated on write).
    db.set_setting('objects', {'default_mode': 'any'}, utc_now())
    assert db.get_setting('objects') == {'default_mode': 'any'}


def test_multi_setting_write_is_atomic_and_invalidates_cache(tmp_path):
    db = _db(tmp_path)
    db.set_setting('cloudflare_tunnel', {'tunnel_loopback_only': False}, utc_now())
    db.set_setting('auth', {'trusted_proxies': []}, utc_now())
    assert db.get_setting('cloudflare_tunnel')['tunnel_loopback_only'] is False
    assert db.get_setting('auth')['trusted_proxies'] == []
    with db.connect() as conn:
        conn.execute("CREATE TRIGGER reject_auth BEFORE UPDATE ON app_settings "
                     "WHEN NEW.key = 'auth' BEGIN SELECT RAISE(ABORT, 'rejected'); END")
    with pytest.raises(sqlite3.IntegrityError, match='rejected'):
        db.set_settings({'cloudflare_tunnel': {'tunnel_loopback_only': True},
                         'auth': {'trusted_proxies': ['127.0.0.1']}}, utc_now())
    db.invalidate_setting_cache()
    assert db.get_setting('cloudflare_tunnel') == {'tunnel_loopback_only': False}
    assert db.get_setting('auth') == {'trusted_proxies': []}
    with db.connect() as conn:
        conn.execute('DROP TRIGGER reject_auth')
    db.set_settings({'cloudflare_tunnel': {'tunnel_loopback_only': True},
                     'auth': {'trusted_proxies': ['127.0.0.1']}}, utc_now())
    assert db.get_setting('cloudflare_tunnel') == {'tunnel_loopback_only': True}
    assert db.get_setting('auth') == {'trusted_proxies': ['127.0.0.1']}


def test_cached_read_returns_independent_object(tmp_path):
    db = _db(tmp_path)
    db.set_setting('objects', {'default_mode': 'moving', 'labels': {}}, utc_now())
    first = db.get_setting('objects')
    first['default_mode'] = 'MUTATED'
    first['labels']['car'] = 'still'
    # Mutating a returned value must not corrupt the cache for the next reader.
    assert db.get_setting('objects') == {'default_mode': 'moving', 'labels': {}}


def test_invalidate_setting_cache_forces_reread(tmp_path):
    db = _db(tmp_path)
    db.set_setting('storage', {'data_dir': '/a'}, utc_now())
    assert db.get_setting('storage') == {'data_dir': '/a'}  # populates cache
    # Simulate a write that bypasses set_setting (e.g. the restore path).
    with db.connect() as conn:
        import json
        conn.execute(
            "UPDATE app_settings SET value = ? WHERE key = 'storage'",
            (json.dumps({'data_dir': '/b'}),),
        )
    db.invalidate_setting_cache('storage')
    assert db.get_setting('storage') == {'data_dir': '/b'}


def test_absent_key_is_cached_as_none(tmp_path):
    db = _db(tmp_path)
    assert db.get_setting('missing') is None
    assert db.get_setting('missing') is None  # served from cache, still None
    db.set_setting('missing', {'x': 1}, utc_now())
    assert db.get_setting('missing') == {'x': 1}  # write invalidates the None entry


def test_read_after_a_concurrent_write_does_not_serve_stale_cache(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.set_setting('objects', {'default_mode': 'moving'}, utc_now())
    connect = db.connect

    @contextmanager
    def write_after_read():
        with connect() as connection:
            yield connection
        monkeypatch.setattr(db, 'connect', connect)
        db.set_setting('objects', {'default_mode': 'any'}, utc_now())

    monkeypatch.setattr(db, 'connect', write_after_read)
    assert db.get_setting('objects') == {'default_mode': 'moving'}
    assert db.get_setting('objects') == {'default_mode': 'any'}


def test_single_setting_write_keeps_other_cache_entries(tmp_path, monkeypatch):
    db = _db(tmp_path)
    db.set_setting('objects', {'default_mode': 'moving'}, utc_now())
    assert db.get_setting('objects') == {'default_mode': 'moving'}
    db.set_setting('system', {'updated': True}, utc_now())

    def unexpected_connect():
        pytest.fail('an unrelated settings write evicted a warm cache entry')

    monkeypatch.setattr(db, 'connect', unexpected_connect)
    assert db.get_setting('objects') == {'default_mode': 'moving'}
