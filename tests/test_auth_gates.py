"""Tests for ``app/auth_gates.py``.

``require_admin``, ``require_user``, ``require_session``, and ``_request_ip``
live in ``app/auth_gates.py``; all routers import them directly from there.

These tests pin ``_request_ip`` behavior: loopback caller with
``X-Forwarded-For`` returns the rightmost untrusted hop (a client cannot
choose its own IP by sending the header); loopback caller without the header
returns the loopback direct; non-loopback caller ignores XFF (so a hostile
client can't spoof its IP).

End-to-end ``require_admin`` HTTP gating is covered in
``tests/test_api_auth_settings.py``.
"""

from __future__ import annotations

import sys
from pathlib import Path

from starlette.datastructures import Headers

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Load app.main first to avoid the circular-import gate where auth_gates.py
# does ``import app.main as main`` at module top.
import app.main as app_main  # noqa: E402
assert app_main is sys.modules["app.main"]


# ---------------------------------------------------------------------------
# ``_request_ip`` behavior -- loopback honors X-Forwarded-For, else direct.
# ---------------------------------------------------------------------------


class _FakeClient:
    def __init__(self, host: str | None) -> None:
        self.host = host


class _FakeRequest:
    def __init__(self, host: str | None, headers: dict[str, str]) -> None:
        self.client = _FakeClient(host) if host is not None else None
        self.headers = Headers(headers)


def test_request_ip_returns_xff_when_loopback_and_header_present():
    """Loopback connection + ``X-Forwarded-For: 1.2.3.4`` -> returns ``1.2.3.4``.

    Behind a reverse proxy the direct connection is loopback (proxy -> app)
    but the real client IP is in XFF. ``_request_ip`` must strip and pick
    the rightmost hop the trusted proxy appended.
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest("127.0.0.1", {"x-forwarded-for": "1.2.3.4"})
    assert auth_gates._request_ip(request) == "1.2.3.4"


def test_request_ip_returns_loopback_direct_when_no_xff_header():
    """Loopback connection WITHOUT XFF -> returns the direct loopback.

    Operator's curl from localhost: returns ``127.0.0.1`` (no proxy).
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest("127.0.0.1", {})
    assert auth_gates._request_ip(request) == "127.0.0.1"


def test_request_ip_honors_ipv6_loopback_xff():
    """IPv6 loopback (``::1``) + XFF must return the first XFF hop, same as IPv4."""
    import app.auth_gates as auth_gates
    request = _FakeRequest("::1", {"x-forwarded-for": "203.0.113.5"})
    assert auth_gates._request_ip(request) == "203.0.113.5"


def test_request_ip_ignores_xff_when_direct_is_non_loopback():
    """Non-loopback direct + spoofed XFF -> returns the DIRECT, NOT XFF.

    A hostile external client cannot spoof their IP via XFF if the connection
    is direct to the app. Only proxy-fronted loopback connections trust XFF.
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest(
        "198.51.100.7",
        {"x-forwarded-for": "1.2.3.4"},
    )
    assert auth_gates._request_ip(request) == "198.51.100.7", (
        "_request_ip must trust XFF ONLY when the direct connection is loopback; "
        "non-loopback direct peers can't insert a trusted XFF hop"
    )


def test_request_ip_returns_unknown_when_client_info_missing():
    """A request with ``request.client = None`` -> returns ``'unknown'``."""
    import app.auth_gates as auth_gates
    request = _FakeRequest(None, {})
    assert auth_gates._request_ip(request) == "unknown"


def test_request_ip_ignores_client_supplied_xff_prefix():
    """A client-sent ``X-Forwarded-For`` must not choose the resolved IP.

    Reverse proxies APPEND the address they received the request from, so a
    client that sends ``X-Forwarded-For: 6.6.6.6`` reaches the app as
    ``6.6.6.6, <real client>``. Returning the leftmost entry let an attacker
    rotate a fake IP per request and slip the per-IP login backoff; the
    rightmost entry (written by the trusted proxy) is the real client.
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest("127.0.0.1", {"x-forwarded-for": "6.6.6.6, 203.0.113.5"})
    assert auth_gates._request_ip(request) == "203.0.113.5"


def test_request_ip_skips_trusted_hops_in_multi_hop_chain(monkeypatch):
    """Trusted intermediate proxies are skipped; the first untrusted hop from
    the right is the client. An untrusted intermediate hop is returned rather
    than anything to its left, which it could have forged."""
    import app.auth_gates as auth_gates
    chain = {"x-forwarded-for": "6.6.6.6, 203.0.113.5, 10.0.0.1, 10.0.0.2"}
    request = _FakeRequest("127.0.0.1", chain)
    # Only loopback trusted: 10.0.0.2 is the nearest untrusted hop.
    assert auth_gates._request_ip(request) == "10.0.0.2"
    monkeypatch.setattr(auth_gates, "_trusted_proxies", lambda: frozenset({"127.0.0.1", "10.0.0.0/24"}))
    assert auth_gates._request_ip(request) == "203.0.113.5"


def test_request_ip_returns_leftmost_when_every_hop_is_trusted(monkeypatch):
    import app.auth_gates as auth_gates
    monkeypatch.setattr(auth_gates, "_trusted_proxies", lambda: frozenset({"127.0.0.1", "10.0.0.0/24"}))
    request = _FakeRequest("127.0.0.1", {"x-forwarded-for": "10.0.0.9, 10.0.0.1"})
    assert auth_gates._request_ip(request) == "10.0.0.9"


def test_request_ip_tolerates_whitespace_around_xff_hops():
    """Some proxies insert a space after the comma (``"10.0.0.1, 1.2.3.4"``);
    the client hop must still be extracted correctly.
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest("127.0.0.1", {"x-forwarded-for": " 10.0.0.1 , 1.2.3.4 "})
    assert auth_gates._request_ip(request) == "1.2.3.4"


def test_request_ip_falls_back_to_direct_when_first_xff_hop_is_empty():
    """A malformed XFF header whose first hop is empty (``", 10.0.0.1"``)
    falls back to the direct connection (the trusted-proxy IP), rather than
    returning the empty string. Defensive against header-parser quirks.
    """
    import app.auth_gates as auth_gates
    request = _FakeRequest("10.0.0.5", {"x-forwarded-for": ", 10.0.0.1"})
    assert auth_gates._request_ip(request) == "10.0.0.5"


# ---------------------------------------------------------------------------
# ``trusted_proxies`` config -- explicit trust list beyond loopback.
# ---------------------------------------------------------------------------


def test_request_ip_honors_trusted_proxies_config_for_non_loopback():
    """When ``trusted_proxies`` is configured to include a non-loopback peer,
    X-Forwarded-For from that peer IS trusted; non-listed peers fall back to
    the direct connection.

    Guards the Bug-A fix: previously ``_request_ip`` trusted XFF whenever the
    direct peer was in ``_LOOPBACK`` (``{'127.0.0.1', '::1', 'localhost'}``),
    which exposed the app to client-side IP spoofing when bound to a
    non-loopback interface (Docker bridge, LAN). The fix delegates trust to
    ``auth.trusted_proxies`` so an admin/operator must explicitly whitelist
    the upstream proxy IP.
    """
    import app.auth_gates as auth_gates
    import app.state as _state
    saved_auth_config = dict(_state.auth_config)
    _state.auth_config["trusted_proxies"] = ["10.0.0.5"]
    try:
        # 10.0.0.5 IS in trusted_proxies -- XFF honoured.
        request = _FakeRequest("10.0.0.5", {"x-forwarded-for": "192.0.2.42"})
        assert auth_gates._request_ip(request) == "192.0.2.42"

        # 127.0.0.1 NOT in trusted_proxies -- XFF ignored, direct returned.
        request = _FakeRequest("127.0.0.1", {"x-forwarded-for": "192.0.2.42"})
        assert auth_gates._request_ip(request) == "127.0.0.1"
    finally:
        _state.auth_config.clear()
        _state.auth_config.update(saved_auth_config)


def test_request_ip_accepts_trusted_proxies_as_comma_separated_string():
    """Operators may write ``trusted_proxies`` as a comma-separated string in YAML.

    Defends the convenience path: some operators prefer keeping proxy lists
    in YAML config strings; the helper must parse this form identically to
    the list form.
    """
    import app.auth_gates as auth_gates
    import app.state as _state
    saved_auth_config = dict(_state.auth_config)
    _state.auth_config["trusted_proxies"] = "10.0.0.5, 192.168.1.1 , ::1"
    try:
        request = _FakeRequest("192.168.1.1", {"x-forwarded-for": "203.0.113.7"})
        assert auth_gates._request_ip(request) == "203.0.113.7"
    finally:
        _state.auth_config.clear()
        _state.auth_config.update(saved_auth_config)


def test_request_ip_falls_back_to_loopback_when_trusted_proxies_missing():
    """When ``trusted_proxies`` is absent from both DB and YAML overrides,
    the helper falls back to ``{'127.0.0.1', '::1'}`` -- matching the legacy
    behaviour unit-tested by the five tests above.

    Critical: unit tests must not regress into AttributeError when
    ``_state.database`` is None and the auth config has no proxy key.
    """
    import app.auth_gates as auth_gates
    import app.state as _state
    saved_auth_config = dict(_state.auth_config)
    _state.auth_config.pop("trusted_proxies", None)
    try:
        request = _FakeRequest("127.0.0.1", {"x-forwarded-for": "203.0.113.7"})
        assert auth_gates._request_ip(request) == "203.0.113.7"

        # Non-loopback without explicit trust -> direct, no XFF.
        request = _FakeRequest("198.51.100.7", {"x-forwarded-for": "1.2.3.4"})
        assert auth_gates._request_ip(request) == "198.51.100.7"
    finally:
        _state.auth_config.clear()
        _state.auth_config.update(saved_auth_config)


def test_is_trusted_proxy_matches_ipv4_mapped_ipv6_peers():
    """A dual-stack listener reports an IPv4 proxy peer as ``::ffff:127.0.0.1``;
    it must match the IPv4 loopback trust entry."""
    import app.auth_gates as auth_gates
    import app.state as _state
    saved_auth_config = dict(_state.auth_config)
    _state.auth_config["trusted_proxies"] = ["127.0.0.1"]
    try:
        assert auth_gates.is_trusted_proxy("::ffff:127.0.0.1") is True
        assert auth_gates.is_trusted_proxy("::ffff:198.51.100.7") is False
    finally:
        _state.auth_config.clear()
        _state.auth_config.update(saved_auth_config)


def test_is_trusted_proxy_keeps_ipv4_mapped_ipv6_entries():
    """A proxy configured in its mapped IPv6 form still matches that peer."""
    import app.auth_gates as auth_gates
    import app.state as _state
    saved_auth_config = dict(_state.auth_config)
    _state.auth_config["trusted_proxies"] = ["::ffff:10.0.0.5", "::ffff:192.168.0.0/120"]
    try:
        assert auth_gates.is_trusted_proxy("::ffff:10.0.0.5") is True
        assert auth_gates.is_trusted_proxy("::ffff:192.168.0.9") is True
        assert auth_gates.is_trusted_proxy("::ffff:10.0.0.6") is False
    finally:
        _state.auth_config.clear()
        _state.auth_config.update(saved_auth_config)
