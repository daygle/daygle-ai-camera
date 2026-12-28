"""Authentication-flow APIRouter.

Handles auth state transitions (login, setup, logout).

Routes:
- POST /login      -- login
- POST /setup      -- setup
- GET  /logout     -- logout_get
- POST /logout     -- logout_post
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from app.auth import CSRF_COOKIE, CSRF_HEADER, AuthError, utc_now
from app.auth_gates import _request_ip, require_session
from app.auth_helpers import _session_cookie_name, clear_auth_cookies, delete_csrf_cookie, set_session_cookie
from app.rate_limiter import login_limiter, setup_limiter, should_audit_blocked_attempt
from app.deps import get_auth, get_auth_enabled, get_database, get_logger
from app.request_helpers import form_data
from app.api.web_router import _safe_return_to, login_page, setup_page

logger = logging.getLogger('daygle.auth')

router = APIRouter()


def _csrf_double_submit_ok(data: dict, request: Request) -> bool:
    """Constant-time double-submit CSRF check for the pre-auth forms.

    Compares the submitted ``csrf_token`` form field against the
    ``daygle_csrf`` cookie with ``hmac.compare_digest`` so the comparison cost
    does not leak token bytes through response timing. Missing values on
    either side fail closed.
    """
    submitted = data.get('csrf_token') or ''
    cookie = request.cookies.get(CSRF_COOKIE) or ''
    if not submitted or not cookie:
        return False
    return hmac.compare_digest(str(submitted).encode('utf-8'), str(cookie).encode('utf-8'))


async def _record_login_audit(write: Callable[[], None], logger) -> None:
    """Run one login audit write in the threadpool, never failing the login.

    ``/login`` is unauthenticated and attacker-reachable, and a database write
    can wait on the shared write slots and SQLite's busy timeout (up to 30 s).
    Running it inline would stall every stream and request during a burst of
    login attempts, so it is offloaded like ``auth.authenticate``. Callers pass
    a lambda wrapping a literal ``db.add_audit_log(...)`` call so the audit
    filter coverage scan (tests/test_audit_filter_coverage.py) still sees it.
    """
    try:
        await run_in_threadpool(write)
    except Exception as unexpected_exc:  # noqa: BLE001 - an audit write must never fail the login
        logger.warning('Unexpected error writing a login audit entry: %s', unexpected_exc)


@router.post('/login')
async def login(request: Request, db=Depends(get_database), auth=Depends(get_auth), auth_enabled=Depends(get_auth_enabled), logger=Depends(get_logger)):
    data = await form_data(request)
    # Double-submit CSRF check, constant-time (see middleware note).
    if not _csrf_double_submit_ok(data, request):
        return await run_in_threadpool(
            login_page, request, 'Security token expired. Try again.',
            return_to=data.get('return_to'), auth=auth, auth_enabled=auth_enabled,
        )
    username = data.get('username', '')
    ip = _request_ip(request)

    # ── Rate-limit check ─────────────────────────────────────────────
    # Exponential backoff per IP before reaching the auth service.
    # Prevents brute-force attackers from getting immediate feedback
    # (a timing oracle) and logs the first blocked attempt per minute to the
    # immutable audit trail.
    wait = login_limiter.get_wait_seconds(ip)
    if wait > 0:
        retry_after = str(int(wait) + 1)
        if should_audit_blocked_attempt(f'login:{ip}'):
            await _record_login_audit(lambda: db.add_audit_log(
                created_at=utc_now(),
                user_id=None,
                username=username or 'unknown',
                action='login',
                resource='rate_limit',
                ip_address=ip,
                status='failed',
                details={'reason': f'Rate limited - retry after {retry_after}s.'},
            ), logger)
        error_msg = f'Too many login attempts. Please wait {retry_after} seconds before trying again.'
        response = await run_in_threadpool(
            login_page, request, error_msg, return_to=data.get('return_to'),
            auth=auth, auth_enabled=auth_enabled, status_code=429,
        )
        response.headers['Retry-After'] = retry_after
        return response

    # Count the attempt before the password is checked, with no ``await`` since
    # the wait was read, and let a successful sign-in clear it. Counting it
    # afterwards let one address send many guesses at once: all of them passed
    # the check above before the first one had been counted.
    login_limiter.record_failure(ip)
    try:
        _user, token, _csrf_token, expires_at = await run_in_threadpool(auth.authenticate, username, data.get('password', ''), ip)
    except AuthError as exc:
        reason = str(exc)
        await _record_login_audit(lambda: db.add_audit_log(
            created_at=utc_now(),
            user_id=None,
            username=username,
            action='login',
            resource='session',
            ip_address=ip,
            status='failed',
            details={'reason': reason},
        ), logger)
        # Keep authentication internals out of the HTML response; the audit
        # entry retains the detailed reason for administrators. A locked
        # account deliberately gets the generic message: only accounts that
        # exist can be locked, so a distinct "locked" message would confirm
        # the username. The throttle message is kept because it applies to
        # unknown usernames and IPs alike and so reveals nothing.
        safe_error = 'Invalid username or password.'
        if str(exc) == 'Too many failed login attempts. Try again later.':
            safe_error = 'Too many failed login attempts. Try again later.'
        return await run_in_threadpool(
            login_page, request, safe_error,
            return_to=data.get('return_to'), auth=auth, auth_enabled=auth_enabled,
        )

    login_limiter.record_success(ip)
    user_id, user_name = int(_user['id']), str(_user['username'])
    await _record_login_audit(lambda: db.add_audit_log(
        created_at=utc_now(),
        user_id=user_id,
        username=user_name,
        action='login',
        resource='session',
        ip_address=ip,
        status='success',
    ), logger)
    # Honour the page the user was on before being kicked to /login. Validated
    # through the same hardened _safe_return_to() used by the GET handler so
    # no caller can craft a post-body return_to to bypass the loop guards.
    safe_return = _safe_return_to(data.get('return_to'))
    response = RedirectResponse(safe_return or '/', status_code=303)
    set_session_cookie(response, request, token, expires_at)
    delete_csrf_cookie(response)
    return response


@router.post('/setup')
async def setup(request: Request, auth=Depends(get_auth)):
    # Once an administrator exists, setup is permanently closed. Answer that
    # before touching the rate limiter so ordinary POSTs from an already-set-up
    # install (stale links, scanners, browsers retrying a cached form) never
    # spend the bootstrap budget and cannot push a real operator into 429.
    if await run_in_threadpool(auth.users_exist):
        return RedirectResponse('/login', status_code=303)
    # round-5 / M3: per-IP setup brute-force throttle. 10 POSTs per 5
    # minutes per IP. Check before reading the body, but only spend a slot
    # after the CSRF token validates, so junk requests cannot exhaust the
    # real operator's bootstrap budget. Audit-log the rate-limit drop so an
    # admin investigating later can see the prior fault.
    setup_ip = _request_ip(request)
    if setup_ip and setup_limiter.is_rate_limited(setup_ip):
        def _audit_setup_rate_limit() -> None:
            from app import state as _state
            from app.request_helpers import write_audit_log
            from app.database import EventDatabase
            # Reuse the live database singleton when the app is running and it
            # is the same database this AuthService uses: a fresh EventDatabase
            # runs the whole schema init/migration on every rate-limited request,
            # which an attacker could trigger at will. A stale singleton from an
            # earlier app (tests, reloads) must not receive this audit row.
            db_for_audit = _state.database
            if db_for_audit is None or (
                Path(db_for_audit.database_path).resolve() != Path(auth.database_path).resolve()
            ):
                db_for_audit = EventDatabase(str(auth.database_path))
            write_audit_log(
                request=request,
                database=db_for_audit,
                action='setup_rate_limited',
                resource='setup',
                status='failure',
                details={'ip': setup_ip},
            )
        try:
            if should_audit_blocked_attempt(f'setup:{setup_ip}'):
                await run_in_threadpool(_audit_setup_rate_limit)
        except Exception as exc:  # noqa: BLE001 - an audit write must never fail the request
            logger.warning('Setup audit-log write failed (%s): %s', type(exc).__name__, exc)
        raise HTTPException(
            status_code=429,
            detail='Setup rate-limited; try again in a few minutes.',
            headers={'Retry-After': '60'},
        )
    data = await form_data(request)
    if not _csrf_double_submit_ok(data, request):
        return await run_in_threadpool(
            setup_page, request, 'Security token expired. Try again.',
            auth=auth,
        )
    if setup_ip:
        setup_limiter.record(setup_ip)
    if data.get('password') != data.get('confirm_password'):
        return await run_in_threadpool(
            setup_page, request, 'Passwords do not match.',
            auth=auth,
        )
    try:
        await run_in_threadpool(
            auth.create_initial_admin,
            data.get('username', ''),
            data.get('password', ''),
            first_name=data.get('first_name', ''),
            last_name=data.get('last_name', ''),
            email=data.get('email', ''),
        )
    except AuthError:
        return await run_in_threadpool(
            setup_page,
            request,
            'Unable to create the administrator account. Check the submitted values.',
            auth=auth,
        )
    return RedirectResponse('/login', status_code=303)


@router.get('/logout')
def logout_get():
    return RedirectResponse('/login', status_code=303)


@router.post('/logout')
def logout_post(request: Request, db=Depends(get_database), auth=Depends(get_auth)):
    session = require_session(request)
    from app.request_helpers import write_audit_log
    from app.middleware import _is_same_origin

    # Preserve stale-token logout resilience, but do not accept a deliberately
    # cross-origin browser POST (for example when a cookie domain is shared).
    if request.headers.get('origin') or request.headers.get('referer'):
        same_origin, _reason = _is_same_origin(request)
        if not same_origin:
            raise HTTPException(status_code=403, detail='Origin check failed.')
    # Resilient CSRF check: if the token is stale (e.g. session timed out and was
    # re-created, or the cross-tab sync overwrote the cached token), still honour
    # the user's intent to log out. A stale CSRF token should never prevent logout.
    submitted = request.headers.get(CSRF_HEADER) or ''
    csrf_ok = bool(submitted) and hmac.compare_digest(submitted.encode('utf-8'), str(session['csrf_token']).encode('utf-8'))
    if not csrf_ok:
        write_audit_log(request, db, 'logout', 'session', details={'csrf_mismatch': True})
    else:
        write_audit_log(request, db, 'logout', 'session')
    auth.delete_session(request.cookies.get(_session_cookie_name()))
    response = JSONResponse({'ok': True})
    clear_auth_cookies(response)
    return response
