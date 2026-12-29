"""Snapshots APIRouter.

The Snapshots library (web/snapshots.html, under the Clips menu) lists every
event that captured a frame - ``events`` rows with a non-empty
``snapshot_path`` - and lets an admin remove a stored image. Deleting a
snapshot only clears the image file + path columns on the event; the event
row itself (and any linked recording) is untouched. That keeps the
destructive boundary distinct from ``DELETE /api/events/{id}``, which
removes the whole event.

Per-user recording scoping is shared with the events router so a viewer
never sees a snapshot whose linked recording belongs to someone else.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth_gates import require_admin, require_user
from app.deps import get_database
from app.label_groups import expand_label_filter
# Shared with the events router so the Snapshots library honours the exact
# same per-user recording scope (an event whose linked recording belongs to
# another user is hidden entirely). Kept on events_router as the canonical
# home; if it ever moves, update this import in lockstep.
from app.api.events_router import _scope_event_recordings
from app.live_snapshot import reclassified_snapshot_detections
from app.media_utils import unlink_event_media
from app.pagination import decode_cursor, encode_cursor
from app.request_helpers import DbRowId, write_audit_log

router = APIRouter()


@router.get('/api/snapshots')
def snapshots(
    request: Request,
    limit: int = Query(100, ge=1, le=500),
    cursor: str | None = Query(None),
    since: str | None = Query(None),
    until: str | None = Query(None, description='ISO timestamp; include snapshots captured at or before this time.'),
    label: str | None = Query(None, max_length=200, description='An object label, or group:<name> for every object in that group.'),
    camera_id: str | None = Query(None, max_length=200),
    q: str | None = Query(None, max_length=300, description='Keywords; every word must be the event id or appear in a label, zone, camera, AI tag/description or face name.'),
    alerted_only: bool = False,
    face: str | None = Query(None, max_length=200, description='Recognised face: any, unknown, id:<person_id> or name:<name>.'),
    sort: str = Query('newest', pattern='^(newest|oldest)$'),
    false_positive: str | None = Query(None, pattern='^(only|hide)$', description='False positives: only to list just them, hide to leave them out.'),
    ai_tag: str | None = Query(None, max_length=200, description='A tag the AI model gave, whatever the detector called the object.'),
    db=Depends(get_database),
):
    """List a cursor page (newest first by default) of events that saved a frame.

    Takes the same filters as ``/api/events`` so the Snapshots page can share
    the Events page's filter bar.
    """
    user = require_user(request)
    try:
        decoded = decode_cursor(cursor, 'snapshots', sort) if cursor else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    owner_user_id = None if str(user.get('role') or '').lower() == 'admin' else int(user['id'])
    snapshot_list, next_cursor = db.list_snapshots_page(
        limit=limit,
        since=since,
        cursor=decoded,
        owner_user_id=owner_user_id,
        until=until,
        label=expand_label_filter(label) if label else None,
        camera_id=camera_id,
        query=q,
        alerted_only=alerted_only,
        face=face,
        sort=sort,
        false_positive=false_positive,
        ai_tag=ai_tag,
    )
    items = []
    for event in snapshot_list:
        scoped = _scope_event_recordings(event, user)
        if scoped is None:
            continue
        revised_detections = reclassified_snapshot_detections(scoped.get('detections') or [])
        if revised_detections is not None:
            scoped = {**scoped, 'snapshot_detections': revised_detections}
        items.append(scoped)
    return {
        'items': items,
        'next_cursor': (
            encode_cursor('snapshots', sort, next_cursor[0], next_cursor[1])
            if next_cursor else None
        ),
    }


@router.delete('/api/snapshots/{event_id}')
def delete_snapshot(event_id: DbRowId, request: Request, db=Depends(get_database)):
    """Delete the stored snapshot image for an event (admin only).

    Removes the image file(s) from disk and clears ``snapshot_path`` /
    ``thumbnail_path`` on the event, so the event stays visible but stops
    advertising ``has_snapshot``. The event itself and any linked recording
    are left intact - to remove those use DELETE /api/events/{event_id} or
    DELETE /api/recordings/{recording_id}.
    """
    require_admin(request)
    event = db.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail='Event not found')
    if not event.get('snapshot_path'):
        raise HTTPException(status_code=404, detail='Snapshot not found')
    # Database first, so a failure cannot leave the event pointing at a missing file.
    db.clear_event_snapshot(event_id)
    unlink_event_media((event.get('snapshot_path'), event.get('thumbnail_path')))
    write_audit_log(request, db, 'delete', 'snapshot', event_id)
    return {'ok': True}
