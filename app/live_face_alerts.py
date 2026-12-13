"""Presence-gated face alert helpers for the live pipeline.

Extracted from ``app/live_monitor.py``. Each helper turns this cycle's face
matches into the alerts that are NEW in view, using the shared presence
registry. ``process_live_stream_alerts`` calls them through ``app.live_monitor``,
which re-imports the names, so the patch point does not move.
"""
from __future__ import annotations

from typing import Any

from app.event_presence import observe_presence


def _new_known_face_alerts(
    camera_id: str, matches: list[dict[str, Any]], *, absence: float, recording_id: int | None,
) -> list[dict[str, Any]]:
    """Keep one alert per person rule that is NEW in view (presence-gated)."""
    counts: dict[str, int] = {}
    for match in matches:
        key = f"person:{match.get('face_rule_id') or match.get('rule_name') or ''}"
        counts[key] = counts.get(key, 0) + 1
    new = observe_presence(camera_id, counts, absence=absence, recording_id=recording_id)
    alerts: list[dict[str, Any]] = []
    for match in matches:
        key = f"person:{match.get('face_rule_id') or match.get('rule_name') or ''}"
        if key in new:
            new.discard(key)
            alerts.append(match)
    return alerts


def _new_unknown_face_alerts(
    camera_id: str, matches: list[dict[str, Any]], *, absence: float, recording_id: int | None,
) -> list[dict[str, Any]]:
    """Keep the unknown-face rules whose stranger count in view went up.

    Each unknown rule alerts when a stranger appears, and again only when more
    strangers are in view together than before.
    """
    counts: dict[str, int] = {}
    for match in matches:
        for rule_id in match.get('face_rule_ids') or []:
            counts[f'unknown-face:{rule_id}'] = counts.get(f'unknown-face:{rule_id}', 0) + 1
    new = observe_presence(camera_id, counts, absence=absence, recording_id=recording_id)
    alerts: list[dict[str, Any]] = []
    for match in matches:
        fired = [rule_id for rule_id in match.get('face_rule_ids') or [] if f'unknown-face:{rule_id}' in new]
        if fired:
            new.difference_update(f'unknown-face:{rule_id}' for rule_id in fired)
            alerts.append({**match, 'face_rule_ids': fired})
    return alerts
