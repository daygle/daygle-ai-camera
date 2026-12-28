"""HTTP middleware for the Daygle AI Camera FastAPI app.

Two plain async callables are exported:

- ``authentication_middleware`` -- session-cookie validation, the
  initial-administrator setup gate, admin-path role checks, the admin
  mutation rate limit, and the same-origin + CSRF checks on mutating
  ``/api/*`` requests.
- ``app_navigation_middleware`` -- versions every ``/static/...`` asset URL
  in an HTML page response (``?v=<content hash>``, so a browser or CDN that
  ignores our ``no-cache`` header can never pair a new page script with a
  stale shared bundle), injects ``<script src="/static/nav.js?v=...">``
  before the closing ``</body>`` of authenticated HTML pages, and sets the
  baseline security and cache headers.

They are registered on the app at the bottom of ``app/main.py`` with
``app.middleware('http')(callable)``. The decorator form cannot live here
because it needs the live FastAPI instance, and importing ``app`` from this
module would be circular. Registration order makes
``app_navigation_middleware`` the outer wrapper: it rewrites the final HTML
response, and the sliding-session cookie written by
``authentication_middleware`` is added afterwards and therefore survives the
rewrite.

State and configuration are resolved at call time through ``app.state`` and
the config facades, so a setting saved from the UI applies without a restart.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import urllib.parse
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.responses import Response
from starlette.concurrency import run_in_threadpool

import app.state as _state
from app.auth import CSRF_HEADER, SESSION_COOKIE
from app.auth_helpers import set_session_cookie
from app.config_facades import effective_auth_config
from app.deps import get_web_dir
from app.rate_limiter import admin_limiter
ADMIN_PATHS = _state.ADMIN_PATHS
MUTATING_METHODS = _state.MUTATING_METHODS
PUBLIC_PATHS = _state.PUBLIC_PATHS
PUBLIC_PREFIXES = _state.PUBLIC_PREFIXES


def _is_same_origin(request: Request) -> tuple[bool, str]:
    try:
        return _check_same_origin(request)
    except ValueError:
        # URL ports are parsed lazily: urlsplit() alone does not validate
        # non-numeric/out-of-range ports, including trusted proxy headers.
        return False, 'Malformed origin or forwarded host'


def _check_same_origin(request: Request) -> tuple[bool, str]:
    """Same-origin check for state-changing requests (defence-in-depth vs CSRF).

    Reads ``Origin`` first, then falls back to ``Referer`` (some privacy
    extensions strip only one). Returns ``(True, '')`` on a match; on
    mismatch returns ``(False, '<reason>')``. ``Origin: null`` is treated
    as a mismatch so sandboxed iframes / ``data:`` URI exploits don't bypass
    the guard.

    Mismatch criteria on state-changing ``/api/`` requests:
      * missing BOTH Origin and Referer headers
      * scheme / host / port disagree with ``request.url``
      * ``Origin: null`` literal (privacy browser / sandboxed)
    """
    origin = request.headers.get('Origin')
    referer = request.headers.get('Referer')
    if origin is None and referer is None:
        return False, 'Missing Origin and Referer headers'
    source = origin or referer or ''
    if not source or source.strip().lower() == 'null':
        return False, (
            f'{"Origin" if origin else "Referer"} is empty/null '
            f'(sandboxed or privacy-mode browser)'
        )
    try:
        parsed = urllib.parse.urlsplit(source)
    except ValueError:
        return False, f'Unparsable {"Origin" if origin else "Referer"} value'
    # Resolve the *externally visible* scheme/host/port. ``request.url`` reflects
    # the connection uvicorn actually received, which is the INTERNAL
    # ``http://host:8080`` when a TLS-terminating reverse proxy sits in front --
    # while the browser's ``Origin`` is the EXTERNAL ``https://host``. Comparing
    # the two directly hard-403s every state-changing request in that (documented)
    # topology. When the direct peer is a trusted proxy we therefore honour
    # ``X-Forwarded-Proto`` / ``X-Forwarded-Host`` to reconstruct the external
    # origin. This reuses the same trust model as ``_request_ip`` (only peers in
    # ``auth.trusted_proxies`` can influence it), so an untrusted client cannot
    # forge the comparison target by sending its own forwarded headers.
    expected_scheme = request.url.scheme
    expected_host = request.url.hostname
    expected_port = request.url.port
    from app.auth_gates import is_trusted_proxy
    direct_peer = request.client.host if getattr(request, 'client', None) else ''
    if is_trusted_proxy(direct_peer):
        forwarded_proto = request.headers.get('x-forwarded-proto')
        if forwarded_proto:
            expected_scheme = forwarded_proto.split(',')[0].strip().lower() or expected_scheme
        forwarded_host = request.headers.get('x-forwarded-host')
        if forwarded_host:
            # First hop is the external host; may be ``host`` or ``host:port``
            # (IPv6 arrives bracketed, which ``urlsplit`` handles via ``//``).
            host_entry = forwarded_host.split(',')[0].strip()
            fparsed = urllib.parse.urlsplit(f'//{host_entry}')
            if fparsed.hostname:
                expected_host = fparsed.hostname
                expected_port = fparsed.port
    # Normalise the scheme's default port: a browser ``Origin`` omits the port
    # for 443 (https) / 80 (http), so ``https://host`` (port None) must compare
    # equal to an ``https`` request served on 443.
    def _effective_port(scheme: str, port: int | None) -> int | None:
        if port is not None:
            return port
        return {'https': 443, 'http': 80}.get(scheme)

    if (
        parsed.scheme != expected_scheme
        or parsed.hostname != expected_host
        or _effective_port(parsed.scheme, parsed.port)
        != _effective_port(expected_scheme, expected_port)
    ):
        return False, (
            f'{"Origin" if origin else "Referer"} '
            f'{parsed.scheme}://{parsed.hostname or "<empty>"}'
            f'{":" + str(parsed.port) if parsed.port else ""} '
            f'does not match request '
            f'{expected_scheme}://{expected_host}'
            f'{":" + str(expected_port) if expected_port else ""}'
        )
    return True, ''


async def authentication_middleware(request: Request, call_next):
    auth_config = effective_auth_config()
    if not auth_config.get('enabled', True):
        return await call_next(request)
    path = request.url.path
    if path in PUBLIC_PATHS or any(
        path.startswith(prefix) for prefix in PUBLIC_PREFIXES
    ):
        return await call_next(request)
    # Resolve the session first. A valid session proves the users table is
    # populated, so the setup-state query below is only needed for requests
    # that arrive without one -- every authenticated API poll used to pay for
    # an extra SQLite connection and COUNT(*) here before doing its real work.
    #
    # Same cookie default as every cookie writer (``SESSION_COOKIE``): the
    # previous ``'session'`` fallback read a different cookie than the one
    # login set whenever ``cookie_name`` was absent from the effective auth
    # config.
    _cookie_name = str(auth_config.get('cookie_name', SESSION_COOKIE))
    session = await run_in_threadpool(_state.auth.get_session, request.cookies.get(_cookie_name))
    if session is None:
        has_users = await run_in_threadpool(_state.auth.users_exist)
        if not has_users:
            if path.startswith('/api/'):
                return JSONResponse(
                    {'detail': 'Initial administrator setup is required.'},
                    status_code=403,
                )
            return RedirectResponse('/setup', status_code=303)
        if path.startswith('/api/'):
            return JSONResponse(
                {'detail': 'Authentication required'}, status_code=401,
            )
        return RedirectResponse('/login', status_code=303)
    request.state.session = session
    request.state.user = session['user']
    admin_required = (
        path in ADMIN_PATHS
        or path.startswith('/api/users')
        or path.startswith('/api/settings/ai')
        or path.startswith('/api/settings/system')
        or path.startswith('/api/update/')
        or (path.startswith('/api/cameras') and request.method in MUTATING_METHODS)
        or (path.startswith('/api/settings/alert-email') and request.method in MUTATING_METHODS)
        or (path.startswith('/api/settings/alert-push') and request.method in MUTATING_METHODS)
        or (path.startswith('/api/settings/camera-offline') and request.method in MUTATING_METHODS)
        or (
            (path.startswith('/api/events') or path.startswith('/api/alerts'))
            and 'dismiss' in path
            and (request.method in MUTATING_METHODS)
        )
    )
    if admin_required and session['user']['role'] != 'admin':
        if path.startswith('/api/'):
            return JSONResponse(
                {'detail': 'Admin access required'}, status_code=403,
            )
        # Page routes: return a proper 403 HTML page instead of raw JSON.
        # Reuse the sign-in page's layout classes (auth-shell / auth-card):
        # this used to carry `error-page` / `error-page-body`, which no stylesheet
        # ever defined, so the page rendered as unstyled text with an underlined
        # accent-on-accent link. `button-link` is the anchor-button style the
        # templates use; `.primary` only sets padding/background and would leave
        # the link underlined.
        return HTMLResponse(
            content='''<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8">
<title>Access Denied - Daygle AI Camera</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="stylesheet" href="/static/styles.css">
</head>
<body><main class="auth-shell"><section class="card auth-card">
<h1>403</h1>
<p>You need administrator access to view this page.</p>
<a href="/" class="button-link">Return to Live</a>
</section></main></body>
</html>''',
            status_code=403,
        )
    # Round-5 / M1: per-IP sliding-window throttle on admin state-changing
    # /api/* requests. Runs AFTER the role check (so 401/403 still fire
    # without spending a throttle slot on unauth'd callers) and BEFORE the
    # CSRF + Origin crypto work (so a wholesale flood cannot pin the CPU
    # round-4 H4-style). The limiter key is the client IP resolved by
    # ``app.auth_gates._request_ip`` (rightmost untrusted X-Forwarded-For hop).
    if (
        admin_required
        and session['user']['role'] == 'admin'
        and request.method in MUTATING_METHODS
        and path.startswith('/api/')
    ):
        from app.auth_gates import _request_ip
        admin_ip = _request_ip(request)
        if admin_ip and admin_limiter.is_rate_limited(admin_ip):
            return JSONResponse(
                {'detail': 'Admin endpoint rate-limited; slow down.'},
                status_code=429,
                headers={'Retry-After': '1'},
            )
        if admin_ip:
            admin_limiter.record(admin_ip)
    if (path.startswith('/api/') and request.method in MUTATING_METHODS):
        # M1: same-origin guard runs BEFORE the cookie+header CSRF check as
        # defence-in-depth. If the session cookie ever leaks cross-origin,
        # the Origin/Referer mismatch rejects the request FIRST so an
        # attacker can't ride the cookie on a /api/ POST. The pre-auth forms
        # (POST /login, POST /setup) are not under /api/ and never reach this
        # block: they return early via PUBLIC_PATHS and are guarded by their
        # own double-submit CSRF cookie in app/api/auth_router.py.
        is_same_origin, origin_reason = _is_same_origin(request)
        if not is_same_origin:
            return JSONResponse(
                {'detail': f'Origin check failed: {origin_reason}'},
                status_code=403,
            )
        csrf_header = request.headers.get(CSRF_HEADER)
        # Constant-time comparison: the CSRF token is a secret, so compare it
        # with ``hmac.compare_digest`` rather than ``==`` to close the (mostly
        # theoretical) response-timing oracle on the token bytes.
        if (
            not csrf_header
            or not isinstance(session.get('csrf_token'), str)
            or not hmac.compare_digest(csrf_header.encode('utf-8'), session['csrf_token'].encode('utf-8'))
        ):
            return JSONResponse(
                {'detail': 'CSRF token missing or invalid'}, status_code=403,
            )
    response = await call_next(request)
    # ``expires_at`` is a sliding server-side deadline. Refresh the browser
    # cookie as well, otherwise its fixed login-time expiry can discard an
    # otherwise-renewed session after the first timeout window.
    # Logout deliberately clears the cookie in its handler; do not append a
    # fresh sliding-session cookie after that response has been generated.
    if not (path == '/logout' and request.method == 'POST'):
        set_session_cookie(
            response,
            request,
            session['session_token'],
            session['expires_at'],
            auth_config=auth_config,
        )
    return response


async def _buffer_body(response) -> bytes:
    """Consume a streaming response body so it can be rewritten."""
    chunks = [chunk async for chunk in response.body_iterator]
    return b''.join(chunks)


# ── Static asset versioning (cache-busting) ────────────────────────────────
# A page load fetches utils.js and events.js independently, so anything that
# holds one of them for longer than the other (a browser `max-age`, a CDN edge
# TTL, a deploy landing mid-load) can pair a NEW page script with an OLD shared
# bundle. That is exactly the mixed-version failure behind
# ``ReferenceError: renderIncrementally is not defined`` on /events: events.js
# had been redeployed while the browser still held the previous utils.js.
#
# The origin answers an unversioned /static/* request with ``no-cache,
# must-revalidate`` (asserted by tests/test_middleware.py), but the header is
# only a request to revalidate -- it cannot help once a proxy in front of us
# has decided to rewrite it (for example a Cloudflare Browser Cache TTL that
# is not set to "Respect Existing Headers" can turn it into
# ``max-age=1800``). Versioning the URL sidesteps every layer: the rewrite
# below turns ``/static/utils.js`` into ``/static/utils.js?v=<content hash>``
# in the HTML we serve, so any change to a script changes its URL and a stale copy of
# the old URL can never be reused for the new page. HTML itself is never cached
# (``no-store``), so the version in it is always current.
#
# References that already carry a query string (a hand-pinned
# ``utils.js?v=some-name``) are left untouched -- the asset group stops at
# ``?``, so the rewrite is idempotent. A pinned script is NOT re-versioned when
# it changes, never gets the immutable caching below, and is cached apart from
# the hashed URL every other page uses, so do not pin: no page does today.
_STATIC_REF_RE = re.compile(
    r'(?P<attr>(?:src|href)\s*=\s*)(?P<quote>["\'])/static/(?P<asset>[^"\'\s?]+)(?P=quote)'
)
# Any ``/static/nav.js`` script tag counts as "the nav is already included",
# whether or not it carries a version query -- otherwise a hand-pinned URL
# would make the injection below add nav.js twice.
_NAV_SCRIPT_RE = re.compile(r'<script[^>]*\bsrc\s*=\s*["\']/static/nav\.js')
# asset -> (st_mtime_ns, st_size, hash): re-stats the file, re-reads it only
# when it actually changed, so the per-page cost is one stat per asset.
_STATIC_VERSION_CACHE: dict[str, tuple[int, int, str]] = {}


def _web_dir_or_none(request: Request) -> Path | None:
    """Resolve ``web/`` once per response instead of once per asset."""
    try:
        return get_web_dir(request)
    except Exception:  # noqa: BLE001  # pragma: no cover -- defensive: never break HTML over a version
        return None


def _static_asset_version(web_dir: Path | None, asset: str) -> str | None:
    """Short content hash for ``web/<asset>``, or ``None`` if unreadable."""
    if web_dir is None:
        return None
    file_path = web_dir / asset
    try:
        # Refuse anything that escapes web/ (assets come from our own HTML,
        # but a rewrite must never turn into a file-read primitive).
        file_path.resolve().relative_to(web_dir.resolve())
        stat = file_path.stat()
    except (OSError, ValueError):
        return None
    cached = _STATIC_VERSION_CACHE.get(asset)
    if cached and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
        return cached[2]
    try:
        digest = hashlib.sha1(file_path.read_bytes(), usedforsecurity=False).hexdigest()[:12]
    except OSError:
        return None
    _STATIC_VERSION_CACHE[asset] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def _version_static_refs(web_dir: Path | None, html: str) -> str:
    def _replace(match: re.Match) -> str:
        asset = match.group('asset')
        version = _static_asset_version(web_dir, asset)
        if not version:
            return match.group(0)
        quote = match.group('quote')
        return f'{match.group("attr")}{quote}/static/{asset}?v={version}{quote}'

    return _STATIC_REF_RE.sub(_replace, html)


# A URL whose ``?v=`` is the file's current content hash names exactly one
# version of that file, so the browser may keep it for a year without asking:
# a change to the file changes the hash the HTML links to, which is a new URL.
# Every other request (no ``?v=``, a hand-pinned ``?v=``, an outdated hash, an
# error) keeps the revalidate-every-load policy below, so a URL that could
# point at changed content is never served as immutable.
_IMMUTABLE_STATIC_CACHE_CONTROL = 'private, max-age=31536000, immutable'
_REVALIDATE_STATIC_CACHE_CONTROL = 'no-cache, must-revalidate'


def _static_cache_control(request: Request, path: str, status_code: int) -> str:
    """Cache-Control for a ``/static/*`` response."""
    requested = request.query_params.get('v')
    if requested and status_code in (200, 304):
        asset = path[len('/static/'):]
        if requested == _static_asset_version(_web_dir_or_none(request), asset):
            return _IMMUTABLE_STATIC_CACHE_CONTROL
    return _REVALIDATE_STATIC_CACHE_CONTROL


async def _versioned_html_body(request: Request, body: bytes, *, inject_nav: bool) -> bytes:
    """Version static refs in an HTML body and (optionally) add ``nav.js``.

    Decoded as UTF-8 with a latin-1 fallback so the byte round-trip is lossless
    for either encoding -- rewriting must never corrupt a page it did not need
    to touch.
    """
    codec = 'utf-8'
    try:
        text = body.decode(codec)
    except UnicodeDecodeError:
        codec = 'latin-1'
        text = body.decode(codec)
    web_dir = _web_dir_or_none(request)
    text = _version_static_refs(web_dir, text)
    if inject_nav:
        version = _static_asset_version(web_dir, 'nav.js')
        nav_url = f'/static/nav.js?v={version}' if version else '/static/nav.js'
        script = f'<script src="{nav_url}"></script>'
        marker = '</body>'
        if marker in text and not _NAV_SCRIPT_RE.search(text):
            text = text.replace(marker, script + marker)
    return text.encode(codec)


# Scripts run only from this server's own files, never inline, so a value that
# reached a page unescaped still could not run as code. Inline styles stay
# allowed: the pages set positions, widths and colours in style attributes.
CONTENT_SECURITY_POLICY = '; '.join((
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "media-src 'self' blob:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))


async def app_navigation_middleware(request: Request, call_next):
    response = await call_next(request)
    content_type = response.headers.get('content-type', '')
    path = request.url.path
    if path.startswith('/api/auth/') or path in {'/login', '/setup', '/logout'}:
        response.headers['Cache-Control'] = 'no-store, must-revalidate'
    elif path.startswith('/api/'):
        # Camera pictures, clips and event data are for the signed-in person
        # only. Without a header, a proxy or CDN told to cache this site may
        # keep a copy and hand it to someone who is not signed in.
        response.headers.setdefault('Cache-Control', 'private, no-cache')

    # ── Security response headers ────────────────────────────────────────
    # Defence-in-depth: set recommended security headers on every
    # response. These protect against clickjacking (X-Frame-Options),
    # MIME-type sniffing (X-Content-Type-Options), referrer leakage
    # (Referrer-Policy), and legacy browser features (Permissions-Policy).
    security_headers: dict[str, str] = {
        'Content-Security-Policy': CONTENT_SECURITY_POLICY,
        'X-Content-Type-Options': 'nosniff',
        'X-Frame-Options': 'DENY',
        'Referrer-Policy': 'strict-origin-when-cross-origin',
        'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    }
    # Strict-Transport-Security should only be set over HTTPS.
    if request.url.scheme == 'https':
        security_headers['Strict-Transport-Security'] = 'max-age=31536000; includeSubDomains'

    if path in PUBLIC_PATHS or not content_type.startswith('text/html'):
        # Apply security headers even on non-HTML / public responses.
        # We mutate the response headers in-place rather than creating a new
        # Response, which would consume body_iterator and break streaming
        # endpoints (e.g. recording/video streams).
        for key, value in security_headers.items():
            response.headers.setdefault(key, value)
        # Static assets (JS/CSS) must be revalidated on EVERY page load so a
        # browser never keeps executing a stale pre-update script after an
        # update rewrites web/*.js in place -- the exact failure that kept the
        # dashboard running the old UTC-date-string `since` filter ("Today"
        # stopped at 10am local for UTC+10 operators) until the tab was
        # hard-refreshed. The ETag / Last-Modified validators Starlette emits
        # make the revalidation cheap (304) when the file is unchanged.
        # The one exception is a URL carrying the file's current content hash
        # (the ``?v=`` the HTML rewrite adds): that URL can never point at
        # other content, so it is cached as immutable and costs no request at
        # all (see ``_static_cache_control``).
        # Direct assignment (not setdefault) deliberately overrides any
        # Cache-Control StaticFiles/FileResponse might emit.
        if path.startswith('/static/'):
            response.headers['Cache-Control'] = _static_cache_control(request, path, response.status_code)
        # Public HTML pages (login, setup) should also not be cached, so a
        # stale copy isn't shown after the auth state changes. They still get
        # versioned asset URLs -- a stale stylesheet is only cosmetic, but the
        # rewrite is the same code path either way. nav.js is deliberately NOT
        # injected here: the nav sidebar has no business on the login form.
        if content_type.startswith('text/html'):
            response.headers.setdefault('Cache-Control', 'no-store, must-revalidate')
            body = await _versioned_html_body(request, await _buffer_body(response), inject_nav=False)
            headers = dict(response.headers)
            headers.pop('content-length', None)
            return Response(
                content=body,
                status_code=response.status_code,
                headers=headers,
                media_type='text/html',
            )
        return response
    # Authenticated HTML: version every /static ref, then add the nav script if
    # the page did not include it itself.
    body = await _versioned_html_body(
        request,
        await _buffer_body(response),
        inject_nav=True,
    )
    headers = dict(response.headers)
    headers.pop('content-length', None)
    for key, value in security_headers.items():
        headers.setdefault(key, value)
    # Don't let the browser serve a cached copy of a protected HTML page
    # after the session has expired - otherwise the user sees stale UI.
    headers.setdefault('Cache-Control', 'no-store, must-revalidate')
    return Response(
        content=body,
        status_code=response.status_code,
        headers=headers,
        media_type='text/html',
    )
