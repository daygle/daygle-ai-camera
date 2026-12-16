"""Write event metadata without discarding keys from legacy JSON."""

from __future__ import annotations

import json
import sqlite3
from typing import Any


def patch_event_metadata(db: sqlite3.Connection, event_id: int, patch: dict[str, Any]) -> bool:
    """Apply a JSON merge patch within the caller's write transaction."""
    patch_json = json.dumps(patch)
    cursor = db.execute(
        "UPDATE events SET metadata = json_patch(COALESCE(NULLIF(metadata, ''), '{}'), ?) "
        "WHERE id = ? AND (metadata IS NULL OR metadata = '' OR json_valid(metadata))",
        (patch_json, event_id),
    )
    if cursor.rowcount:
        return True

    # The UPDATE established a write transaction even when it matched no rows.
    # Recover metadata written by Python's older encoder, which accepted NaN
    # and Infinity. Use null for those numbers and keep the remaining fields.
    row = db.execute('SELECT metadata FROM events WHERE id = ?', (event_id,)).fetchone()
    if row is None:
        return False
    try:
        metadata = json.loads(row['metadata'], parse_constant=lambda _value: None)
        if not isinstance(metadata, dict):
            raise ValueError('expected an object')
        normalized = json.dumps(metadata, allow_nan=False)
    except (TypeError, ValueError, RecursionError) as exc:
        raise sqlite3.OperationalError('Event metadata cannot be safely updated.') from exc

    db.execute('UPDATE events SET metadata = json_patch(?, ?) WHERE id = ?', (normalized, patch_json, event_id))
    return True
