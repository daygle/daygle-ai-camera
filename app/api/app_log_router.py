"""Application log router - streams journalctl output for daygle-ai-camera."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import subprocess
from datetime import date, datetime, UTC
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.auth_gates import require_admin
from app.request_helpers import parse_log_date
from app.utils import local_day_bounds_to_utc

router = APIRouter()

_PRIORITY_LABEL: dict[str, str] = {
    '0': 'EMERG',
    '1': 'ALERT',
    '2': 'CRIT',
    '3': 'ERROR',
    '4': 'WARNING',
    '5': 'NOTICE',
    '6': 'INFO',
    '7': 'DEBUG',
}

# UI level filter -> most verbose syslog priority it includes (each level
# also includes everything more severe, as journalctl ``-p`` would).
_LEVEL_FILTER_MAX_PRIORITY: dict[str, int] = {
    'error': 3,
    'warning': 4,
    'notice': 5,
    'info': 6,
    'debug': 7,
}
_LABEL_PRIORITY: dict[str, int] = {label: int(priority) for priority, label in _PRIORITY_LABEL.items()}
# Journal entries read per request. Level filtering happens after parsing (a
# line's real level often comes from its text, which journalctl cannot see), so
# a filtered view reads further back to still fill a page.
_JOURNAL_LINES = 1000
_JOURNAL_LINES_FILTERED = 5000

_SERVICE = 'daygle-ai-camera'
# Per-line read limit for the live ``journalctl -f`` pipe (asyncio's default
# StreamReader limit is 64 KiB). Longer entries are skipped, not fatal.
_STREAM_LINE_LIMIT_BYTES = 1024 * 1024

# Benign uvicorn protocol noise: a browser's HTTPS-first attempt (or a proxy
# health check) sends a TLS handshake to the plain-HTTP port, which uvicorn
# rejects one-per-connection. New occurrences are already dropped at the source
# (see ``main._suppress_uvicorn_request_noise``); this also hides any already
# recorded in the journal so the viewer stays clean.
_NOISE_MESSAGE = 'Invalid HTTP request received'

# Successful (2xx/3xx) uvicorn access lines: e.g.
#   192.168.30.2:47614 - "GET /api/stats HTTP/1.1" 200 OK
# The dashboard polls constantly, so these dominate the viewer while carrying
# no diagnostic value. New ones are already dropped at the source (see
# ``main._DropSuccessfulAccessLogNoise``); this also hides any already recorded
# in the journal. 4xx/5xx access lines don't match, so errors stay visible.
_ACCESS_OK_RE = re.compile(r'"\w+ .+ HTTP/[\d.]+" (?:2\d\d|3\d\d)\b')
_SOUND_DETECTION_NOISE_RE = re.compile(r'^Sound detected on ')


def _is_noise(entry: dict) -> bool:
    message = str(entry.get('message', ''))
    return (
        _NOISE_MESSAGE in message
        or bool(_ACCESS_OK_RE.search(message))
        or bool(_SOUND_DETECTION_NOISE_RE.search(message))
    )


# Strip the syslog-style level prefix from a raw log message.
# Journalctl MESSAGE fields typically start with "LEVEL:     " (uvicorn access
# logs) or "LEVEL:logger.name:" (app logger). Since the parser returns ``level``
# as a separate field, stripping this prefix makes all log entries align
# cleanly in the viewer. Safe no-op on messages without a level prefix.
#
# The optional middle part is the Python logger name (``logging``'s default
# ``LEVEL:name:message`` format); it is captured to tag each entry with a
# ``source``. uvicorn's own formatter writes ``LEVEL:`` + padding with no
# logger name, so a level prefix without a name is the web server.
_LEVEL_PREFIX_PATTERN = re.compile(r'^(?P<level>[A-Z]+):(?:(?P<logger>[A-Za-z_][\w.]*):)?\s*')

# The service writes its logs to stdout/stderr, which the journal records at
# priority 6 (INFO) whatever their real severity. The real level is in the
# text instead, so it is read from there:
#   * Python logging / uvicorn prefix: ``WARNING:daygle.ai.rtsp_broker:...``
#   * cloudflared lines the tunnel forwards: ``cloudflared: <time> ERR ...``
#   * OpenCV's own stderr: ``[ WARN:1@4212.700] ...`` / ``[ERROR:1@...] ...``
_PYTHON_LEVELS: dict[str, str] = {
    'CRITICAL': 'CRIT',
    'ERROR': 'ERROR',
    'WARNING': 'WARNING',
    'INFO': 'INFO',
    'DEBUG': 'DEBUG',
}
_CLOUDFLARED_LEVEL_PATTERN = re.compile(r'^cloudflared: \S+ (?P<level>PNC|FTL|ERR|WRN|INF|DBG)\b')
_CLOUDFLARED_LEVELS: dict[str, str] = {
    'PNC': 'CRIT',
    'FTL': 'CRIT',
    'ERR': 'ERROR',
    'WRN': 'WARNING',
    'INF': 'INFO',
    'DBG': 'DEBUG',
}
_OPENCV_LEVEL_PATTERN = re.compile(r'^\[\s*(?P<level>FATAL|ERROR|WARN|INFO|DEBUG|VERBOSE)[:\]]')
_OPENCV_LEVELS: dict[str, str] = {
    'FATAL': 'CRIT',
    'ERROR': 'ERROR',
    'WARN': 'WARNING',
    'INFO': 'INFO',
    'DEBUG': 'DEBUG',
    'VERBOSE': 'DEBUG',
}

# Application Log ``source`` for each logger. App modules log on children of
# ``daygle.ai`` named for their area (``daygle.ai.recording`` etc.), so the
# area is the third segment. A few older loggers keep their own names.
# Keep the keys in step with the Source filter in web/application-log.html.
_AREA_SOURCES = frozenset({
    'cameras', 'recording', 'ptz', 'rtsp_broker',
    'detection', 'analysis', 'models', 'ollama', 'faces', 'sound',
    'alerts',
    'auth', 'storage', 'updates', 'tunnel',
})
_LOGGER_SOURCES: dict[str, str] = {
    'daygle.auth': 'auth',
    'daygle.notifications': 'alerts',
    'daygle.sound': 'sound',
    'app.storage': 'storage',
    'app.frame_capture_clock': 'cameras',
    'app.middleware': 'web',
}


def _source_for(logger_name: str | None, had_level_prefix: bool) -> str:
    """Map a journal line's logger name to its Application Log source."""
    if not logger_name:
        # ``LEVEL:`` with no logger name is uvicorn; no prefix at all is raw
        # process output (ffmpeg stderr, tracebacks, prints).
        return 'web' if had_level_prefix else 'other'
    if logger_name in _LOGGER_SOURCES:
        return _LOGGER_SOURCES[logger_name]
    if logger_name.startswith('uvicorn'):
        return 'web'
    parts = logger_name.split('.')
    if parts[:2] == ['daygle', 'ai'] and len(parts) > 2 and parts[2] in _AREA_SOURCES:
        return parts[2]
    return 'core'


def _level_for(priority: str, prefix_level: str | None, message: str) -> str:
    """Severity label for a journal line, preferring the level in its text.

    ``priority`` is the journal PRIORITY, ``prefix_level`` the Python logging
    level prefix (already stripped from ``message``), if any.
    """
    journal_level = _PRIORITY_LABEL.get(priority, 'INFO')
    text_level = _PYTHON_LEVELS.get(prefix_level or '')
    # A forwarded cloudflared/OpenCV line carries its own level, which is more
    # specific than the INFO it was relayed at. A deliberate DEBUG demotion
    # (e.g. cloudflared's client-closed noise) is kept.
    if text_level in (None, 'INFO'):
        embedded = _CLOUDFLARED_LEVEL_PATTERN.match(message)
        if embedded:
            text_level = _CLOUDFLARED_LEVELS[embedded.group('level')]
        else:
            embedded = _OPENCV_LEVEL_PATTERN.match(message)
            if embedded:
                text_level = _OPENCV_LEVELS[embedded.group('level')]
    if text_level is None:
        return journal_level
    # Priority 6 is the journal's default for stdout/stderr, so it says nothing
    # and the text wins. Any other priority was set on purpose (systemd's own
    # messages, a future journal handler): keep the more severe of the two.
    if priority == '6':
        return text_level
    return min(journal_level, text_level, key=lambda label: _LABEL_PRIORITY.get(label, 6))


def _passes_level_filter(entry: dict, level: str | None) -> bool:
    max_priority = _LEVEL_FILTER_MAX_PRIORITY.get(level or '')
    if max_priority is None:
        return True
    return _LABEL_PRIORITY.get(str(entry.get('level')), 6) <= max_priority


def _log_date_range(date_from: str | None, date_to: str | None) -> tuple[date | None, date | None]:
    parsed_from = parse_log_date(date_from, 'date_from')
    parsed_to = parse_log_date(date_to, 'date_to')
    if parsed_from and parsed_to and parsed_from > parsed_to:
        raise HTTPException(status_code=400, detail='date_from must not be after date_to.')
    return parsed_from, parsed_to


def _parse_entry(raw: dict) -> dict:
    ts_us = raw.get('__REALTIME_TIMESTAMP', '')
    try:
        ts = datetime.fromtimestamp(int(ts_us) / 1_000_000, tz=UTC).isoformat()
    except (ValueError, TypeError, OverflowError, OSError):
        ts = ''
    priority = str(raw.get('PRIORITY', '6'))
    message = raw.get('MESSAGE', '')
    if isinstance(message, list):
        try:
            message = bytes(message).decode('utf-8', errors='replace')
        except (TypeError, ValueError):
            message = repr(message)
    message = str(message)
    # Strip redundant syslog level prefix - the ``level`` field already
    # carries the severity, so "INFO:     " or "INFO:daygle.ai:" etc. from
    # the raw message is just visual noise in the viewer.
    prefix = _LEVEL_PREFIX_PATTERN.match(message)
    source = _source_for(prefix.group('logger') if prefix else None, prefix is not None)
    if prefix:
        message = message[prefix.end():]
    return {
        'timestamp': ts,
        'level': _level_for(priority, prefix.group('level') if prefix else None, message),
        'message': message,
        'source': source,
    }


@router.get('/api/application-log')
def get_app_log(
    request: Request,
    lines: int = Query(200, ge=1, le=1000),
    level: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    tz_offset_minutes: int | None = Query(
        None, ge=-840, le=840,
        description="Browser Date.getTimezoneOffset(); resolves date_from/date_to in the viewer's local day. Omit for UTC days.",
    ),
    tz_end_offset_minutes: Annotated[int | None, Query(
        ge=-840, le=840, description="Browser timezone offset at midnight after date_to.",
    )] = None,
):
    require_admin(request)
    parsed_from, parsed_to = _log_date_range(date_from, date_to)
    # Resolve the requested calendar days in the viewer's timezone, then hand
    # journalctl absolute ``@<epoch>`` bounds so the window is unambiguous
    # regardless of the server's own timezone (mirrors /api/recordings/timeline).
    try:
        start, end = local_day_bounds_to_utc(
            parsed_from.isoformat() if parsed_from else None,
            parsed_to.isoformat() if parsed_to else None,
            tz_offset_minutes,
            end_offset_minutes=tz_end_offset_minutes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    # Keep user-controlled pagination out of the subprocess argument list.
    # The query parameter is applied to the parsed entries below instead.
    # The level filter is applied to the parsed entries, not with journalctl
    # ``-p``: the journal records the service's output at INFO, so ``-p`` would
    # drop the warnings and errors whose level is only known from their text.
    # The line count is a literal, so no request-derived value reaches
    # journalctl.
    journal_lines = _JOURNAL_LINES_FILTERED if level in _LEVEL_FILTER_MAX_PRIORITY else _JOURNAL_LINES
    cmd = ['journalctl', '-u', _SERVICE, '-n', str(journal_lines), '-o', 'json', '--no-pager']
    if start:
        cmd += ['--since', f'@{int(start.timestamp())}']
    if end:
        # ``end`` is the exclusive next-day boundary; journalctl ``--until`` is
        # inclusive at microsecond precision.
        cmd += ['--until', f'@{int(end.timestamp()) - 1}.999999']
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        entries: list[dict] = []
        for raw_line in result.stdout.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                entry = _parse_entry(json.loads(line))
            except (ValueError, TypeError, AttributeError):
                # Skip an unparseable journal line. Deliberately not logged:
                # the warning would land in the very journal being read.
                continue
            if _is_noise(entry) or not _passes_level_filter(entry, level):
                continue
            entries.append(entry)
        # journalctl returns the newest entries within the fixed upper bound;
        # preserve the requested page size without passing user input to it.
        return {'entries': entries[-lines:]}
    except FileNotFoundError:
        return {'entries': [], 'unavailable': True}
    except subprocess.TimeoutExpired:
        return {'entries': [], 'error': 'journalctl timed out'}


@router.get('/api/application-log/stream')
async def stream_app_log(request: Request):
    require_admin(request)

    async def generate():
        cmd = ['journalctl', '-u', _SERVICE, '-f', '-n', '0', '-o', 'json', '--no-pager']
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                # One JSON journal entry per line; a long MESSAGE (traceback,
                # ffmpeg stderr) easily exceeds asyncio's 64 KiB default.
                limit=_STREAM_LINE_LIMIT_BYTES,
            )
        except FileNotFoundError:
            yield 'data: {"error":"journalctl not available"}\n\n'
            return
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=30.0)
                except TimeoutError:
                    yield ': keepalive\n\n'
                    continue
                except ValueError:
                    # A line beyond the limit: StreamReader has already
                    # discarded it, so skip that entry instead of ending the
                    # admin's live stream with an unhandled exception.
                    continue
                if not raw_line:
                    break
                line_str = raw_line.decode('utf-8', errors='replace').strip()
                if not line_str:
                    continue
                try:
                    entry = _parse_entry(json.loads(line_str))
                except (ValueError, TypeError, AttributeError):
                    # Skip it; logging here would feed back into this stream.
                    continue
                if _is_noise(entry):
                    continue
                yield f'data: {json.dumps(entry)}\n\n'
        finally:
            with contextlib.suppress(ProcessLookupError):
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except TimeoutError:
                proc.kill()
                # Reap the killed child so it does not linger as a zombie.
                await proc.wait()

    return StreamingResponse(
        generate(),
        media_type='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
