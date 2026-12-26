"""Per-IP rate limiter with exponential backoff.

Tracks failed login attempts per client IP in a sliding time window and
imposes an exponentially increasing delay before allowing the next attempt.
The delay resets to zero on a successful login or when the sliding window
empties (i.e. the IP stops hammering the endpoint).

The rate limiter is purely in-memory - no persistent state, no database
writes, no inter-process coordination. On restart the slate is clean,
which is fine: an attacker cannot pre-seed state from a previous run.

All bookkeeping uses ``time.monotonic()``, never the wall clock: a system
clock step (NTP correction, manual change, VM resume) must not shorten or
reset an in-progress login backoff. Wall-clock timestamps are reconstructed
only in :meth:`IPRateLimiter.state` for diagnostics.

Thread safety
-------------
All public methods acquire ``_lock``.  The lock is *not* re-entrant so no
public method calls another public method.
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from datetime import UTC, datetime
from typing import Any

# Entries are evicted per-IP on that IP's next request, so an IP that fails
# once and never returns (a scanner, a brute-force probe from a one-shot
# source) would otherwise linger in ``_attempts`` forever. On a host exposed
# to the internet the distinct-IP set grows without bound over weeks/months.
# A cheap global sweep every ``_GLOBAL_EVICT_INTERVAL_SECONDS`` bounds the
# dict to IPs seen within (window + sweep interval), turning the slow
# unbounded growth into a bounded working set.
_GLOBAL_EVICT_INTERVAL_SECONDS = 60.0


def _positive_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f'{name} must be a positive integer')
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{name} must be a positive integer') from exc
    if parsed < 1:
        raise ValueError(f'{name} must be a positive integer')
    return parsed


def _positive_float(value: Any, name: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{name} must be a positive number') from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f'{name} must be a positive number')
    return parsed


def _non_negative_float(value: Any, name: str) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'{name} must be a non-negative number') from exc
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError(f'{name} must be a non-negative number')
    return parsed


class IPRateLimiter:
    """Per-IP exponential-backoff rate limiter.

    Parameters
    ----------
    max_attempts
        Number of failed attempts allowed in *window_seconds* before
        backoff begins.  Default 5 (matches the auth service's
        ``max_login_attempts`` default).
    window_seconds
        Sliding time window for counting attempts.  Older attempts are
        discarded.  Default 60.
    base_delay
        Initial backoff delay in seconds (applied on the first excess
        attempt).  Default 2.0.
    max_delay
        Maximum backoff delay in seconds (capped so a burst of attempts
        does not produce an absurd wait).  Default 300.0 (5 minutes).

    Backoff formula
    ---------------
    ``delay = min(base_delay * 2 ** excess, max_delay)``

    where *excess* = (total failed attempts in the window) - *max_attempts*.
    The first excess attempt gets *base_delay* seconds, the second gets
    ``base_delay * 2``, the third ``base_delay * 4``, etc.

    The caller must wait *delay* seconds since their **last** attempt.
    If that time has already passed the remaining wait is 0.

    Attempt timestamps are monotonic, so wall-clock adjustments cannot
    expire a backoff early or make a fresh failure look old.
    """

    def __init__(
        self,
        max_attempts: int = 5,
        window_seconds: float = 60.0,
        base_delay: float = 2.0,
        max_delay: float = 300.0,
        global_evict_interval: float = _GLOBAL_EVICT_INTERVAL_SECONDS,
    ) -> None:
        self.max_attempts = _positive_int(max_attempts, 'max_attempts')
        self.window_seconds = _positive_float(window_seconds, 'window_seconds')
        self.base_delay = _non_negative_float(base_delay, 'base_delay')
        self.max_delay = _non_negative_float(max_delay, 'max_delay')
        if self.max_delay < self.base_delay:
            raise ValueError('max_delay must be greater than or equal to base_delay')
        # ip_address -> [attempt_timestamp, ...]  (newest appended)
        self._attempts: dict[str, list[float]] = {}
        self._lock = threading.Lock()
        self._global_evict_interval = max(0.0, float(global_evict_interval))
        # ``time.monotonic()`` has an arbitrary epoch (often system uptime), so
        # start below every possible reading to guarantee a sweep on the first
        # call instead of waiting for the origin to exceed the interval.
        self._last_global_evict = -math.inf

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def get_wait_seconds(self, ip: str) -> float:
        """Return the number of seconds the caller of *ip* should wait
        before attempting again.  0 means the request can proceed."""
        with self._lock:
            self._maybe_evict_all()
            self._evict_stale(ip)
            attempts = self._attempts.get(ip, [])
            if len(attempts) < self.max_attempts:
                return 0.0
            excess = len(attempts) - self.max_attempts  # 0-indexed
            # Bound the exponent before evaluating it: a burst of concurrent
            # failures must not overflow float conversion or build huge ints.
            if self.base_delay == 0:
                delay = 0.0
            elif excess >= math.log2(self.max_delay) - math.log2(self.base_delay):
                delay = self.max_delay
            else:
                delay = math.ldexp(self.base_delay, excess)
            elapsed = time.monotonic() - attempts[-1]
            return max(0.0, delay - elapsed)

    def is_rate_limited(self, ip: str) -> bool:
        """Convenience: ``True`` iff *ip* must wait before the next attempt."""
        return self.get_wait_seconds(ip) > 0

    def record_failure(self, ip: str) -> int:
        """Record a failed attempt from *ip*.

        Returns the total number of failed attempts for *ip* within the
        sliding window (useful for logging / diagnostics).
        """
        now = time.monotonic()
        with self._lock:
            self._maybe_evict_all()
            self._evict_stale(ip)
            self._attempts.setdefault(ip, []).append(now)
            return len(self._attempts[ip])

    def record_success(self, ip: str) -> None:
        """Reset the failure counter for *ip* on a successful login."""
        with self._lock:
            self._attempts.pop(ip, None)

    def state(self) -> dict[str, Any]:
        """Return a snapshot of internal state for diagnostics / tests.

        Returns a dict mapping each tracked IP to ``{'attempts': count,
        'oldest': iso_timestamp, 'newest': iso_timestamp}``.
        """
        with self._lock:
            self._evict_stale(None)
            now_mono = time.monotonic()
            wall_now = time.time()
            snapshot: dict[str, Any] = {}
            for ip, timestamps in self._attempts.items():
                snapshot[ip] = {
                    'attempts': len(timestamps),
                    'oldest': _monotonic_to_iso(timestamps[0], now_mono, wall_now) if timestamps else None,
                    'newest': _monotonic_to_iso(timestamps[-1], now_mono, wall_now) if timestamps else None,
                }
            return snapshot

    def apply_config(self, config: dict[str, Any]) -> None:
        """Atomically apply validated runtime rate-limiter settings.

        Missing keys retain their current values. Validation happens before
        acquiring the lock's mutation section, so a bad settings update cannot
        leave the limiter partially reconfigured while request threads are
        reading it.
        """
        with self._lock:
            max_attempts = self.max_attempts
            window_seconds = self.window_seconds
            base_delay = self.base_delay
            max_delay = self.max_delay
            if 'rate_limit_max_attempts' in config:
                max_attempts = _positive_int(config['rate_limit_max_attempts'], 'rate_limit_max_attempts')
            if 'rate_limit_window_seconds' in config:
                window_seconds = _positive_float(config['rate_limit_window_seconds'], 'rate_limit_window_seconds')
            if 'rate_limit_base_delay' in config:
                base_delay = _non_negative_float(config['rate_limit_base_delay'], 'rate_limit_base_delay')
            if 'rate_limit_max_delay' in config:
                max_delay = _non_negative_float(config['rate_limit_max_delay'], 'rate_limit_max_delay')
            if max_delay < base_delay:
                raise ValueError('rate_limit_max_delay must be greater than or equal to rate_limit_base_delay')
            self.max_attempts = max_attempts
            self.window_seconds = window_seconds
            self.base_delay = base_delay
            self.max_delay = max_delay
            self._evict_stale(None)

    def clear(self) -> None:
        """Reset all state (used in tests)."""
        with self._lock:
            self._attempts.clear()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _maybe_evict_all(self) -> None:
        """Run the global expired-IP sweep at most once per interval.

        Called from every public entry point while ``_lock`` is held; the
        interval throttle keeps the sweep off the hot path (a single dict
        iteration per minute is negligible even with tens of thousands of
        entries, and is what bounds long-running memory).
        """
        now = time.monotonic()
        if now - self._last_global_evict < self._global_evict_interval:
            return
        self._last_global_evict = now
        self._evict_stale(None)

    def _evict_stale(self, ip: str | None) -> None:
        """Remove attempts outside the sliding window for *ip* (or all IPs
        when *ip* is ``None``).  Caller must hold ``_lock``."""
        cutoff = time.monotonic() - self.window_seconds
        if ip is not None:
            timestamps = self._attempts.get(ip)
            if timestamps is None:
                return
            keep = [t for t in timestamps if t > cutoff]
            if keep:
                self._attempts[ip] = keep
            else:
                del self._attempts[ip]
            return
        # Global eviction
        stale_ips = [k for k, v in self._attempts.items() if all(t <= cutoff for t in v)]
        for k in stale_ips:
            del self._attempts[k]


# Module-level singleton - imported by auth_router directly.
login_limiter = IPRateLimiter()


class SlidingWindowRateLimiter:
    """Plain sliding-window counter. No exponential backoff, no penalty beyond drop.

    Round-5 (M1 + M3): a primitive API/endpoint throttling limiter that
    intentionally differs from :class:`IPRateLimiter` (which is an
    exponential-backoff limiter designed for *failed* authentication
    attempts). The sliding-window shape fits the use case:

      * admin mutations (M1): a stolen admin cookie should not be able
        to whale create/delete/write endpoints at wire speed -- an
        honest admin might legitimately issue a string of POSTs in 30
        seconds; a sliding-window cap of e.g. 60 per minute throttles a
        burst without penalising an active admin the way an exponential
        backoff would.
      * setup endpoint brute-force (M3): same shape -- 10 setup POSTs
        per 5 minutes, drop the rest.

    NOT thread-affine-friendly for large key fan-out (in-process only)
    but that matches Daygle's single-writer deployment shape.
    """

    def __init__(self, *, max_requests: int, window_seconds: float, global_evict_interval: float = _GLOBAL_EVICT_INTERVAL_SECONDS) -> None:
        self._max = int(max_requests)
        self._window = float(window_seconds)
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = {}
        self._global_evict_interval = max(0.0, float(global_evict_interval))
        # Same reason as ``IPRateLimiter``: ``time.monotonic()`` has an
        # arbitrary epoch, so start below every possible reading to sweep on
        # the first call. ``0.0`` skipped the sweep for the first interval on
        # a freshly booted host (uptime < interval).
        self._last_global_evict = -math.inf

    def is_rate_limited(self, key: str) -> bool:
        with self._lock:
            now = time.monotonic()
            self._maybe_evict_all(now)
            self._evict_stale(key, now)
            dq = self._hits.get(key)
            return dq is not None and len(dq) >= self._max

    def record(self, key: str) -> int:
        """Insert a hit for *key* and return the current hit-count in-window."""
        with self._lock:
            now = time.monotonic()
            self._maybe_evict_all(now)
            self._evict_stale(key, now)
            dq = self._hits.setdefault(key, deque())
            dq.append(now)
            return len(dq)

    def _maybe_evict_all(self, now: float) -> None:
        """Occasionally drop every key whose window has fully elapsed.

        Same bounding rationale as ``IPRateLimiter._maybe_evict_all``: without
        a global sweep, a key that is hit once and never again (e.g. a one-shot
        scanner IP against the public setup/login endpoints) stays in
        ``_hits`` forever."""
        if now - self._last_global_evict < self._global_evict_interval:
            return
        self._last_global_evict = now
        cutoff = now - self._window
        # Drop a bucket only when its NEWEST hit expired. An old first
        # hit does not make the subsequent, still-live hits disposable.
        stale_keys = [key for key, dq in self._hits.items() if not dq or dq[-1] < cutoff]
        for key in stale_keys:
            self._hits.pop(key, None)

    def _evict_stale(self, key: str, now: float) -> None:
        dq = self._hits.get(key)
        if not dq:
            return
        cutoff = now - self._window
        while dq and dq[0] < cutoff:
            dq.popleft()
        if not dq:
            self._hits.pop(key, None)


# Round-5 / M1: admin endpoint throttling, fixed at 60 requests / 60 sec
# per-IP. ``SlidingWindowRateLimiter`` has no runtime ``apply_config`` (unlike
# the login ``IPRateLimiter``); adjust the constructor arguments here to retune.
admin_limiter = SlidingWindowRateLimiter(
    max_requests=60, window_seconds=60,
)

# Round-5 / M3: setup-endpoint brute-force throttle, 10 POSTs per 5
# minutes per IP. Reasonable for LAN first-admin bootstrap (typos,
# password recalculation) while still bounding the brute-force window.
setup_limiter = SlidingWindowRateLimiter(
    max_requests=10, window_seconds=300,
)

# Blocked sign-in and setup attempts are recorded in the audit log, whose rows
# can never be deleted. One row per address per minute shows the attack; one
# per request let anyone who can reach the page fill the disk.
blocked_attempt_audit_limiter = SlidingWindowRateLimiter(
    max_requests=1, window_seconds=60,
)


def should_audit_blocked_attempt(key: str) -> bool:
    """Whether this blocked attempt gets an audit row (the first per minute does)."""
    if blocked_attempt_audit_limiter.is_rate_limited(key):
        return False  # not recorded, or a steady attack would never show up again
    blocked_attempt_audit_limiter.record(key)
    return True


def _monotonic_to_iso(ts: float, now_mono: float, wall_now: float) -> str:
    """Format a stored monotonic timestamp as a wall-clock ISO-8601 string.

    Only diagnostics use this: ``_attempts`` keeps monotonic readings so the
    backoff is immune to clock steps, and the corresponding wall-clock instant
    is reconstructed from how long ago the attempt happened.
    """
    return datetime.fromtimestamp(wall_now - (now_mono - ts), tz=UTC).isoformat()
