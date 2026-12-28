"""Events APIRouter.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response

from app.auth_gates import require_admin, require_user
from app.deps import get_database
from app.label_groups import cached_label_groups, expand_label_filter
from app.request_helpers import DbRowId, write_audit_log
from app.media_utils import safe_storage_path, unlink_event_media
from app.live_snapshot import (
    SNAPSHOT_THUMB_MAX_WIDTH,
    filter_object_priority_detections,
    overlay_detection_rows,
    reclassified_snapshot_detections,
    render_live_snapshot_jpeg_overlay,
)
from app.pagination import decode_cursor, encode_cursor

router = APIRouter()


def _scope_event_recordings(event: dict, user: dict) -> dict | None:
    """Hide recordings owned by another user from event payloads.

    An event that has recordings but no visible recording is hidden entirely;
    otherwise its metadata and detections would still disclose a private clip.
    Events without recordings remain visible because they are system events.
    """
    if str(user.get('role') or '').strip().lower() == 'admin':
        return event
    recordings = event.get('recordings') or []
    user_id = int(user.get('id') or 0)
    visible = [
        recording for recording in recordings
        if recording.get('owner_user_id') is None
        or int(recording.get('owner_user_id') or 0) == user_id
    ]
    # Event-level detections and metadata describe the whole event, so keeping
    # a mixed event would still disclose details about a recording the viewer
    # cannot access. Hide the complete event whenever any linked recording is
    # outside the viewer's scope.
    if len(visible) != len(recordings):
        return None
    event['recordings'] = visible
    event['recording_status'] = 'linked' if visible else 'none'
    return event


@router.get('/api/events')
def events(
    request: Request,
    label: str | None = Query(None, description='An object label, or group:<name> for every object in that group.'),
    limit: int = Query(100, ge=1, le=500),
    cursor: str | None = Query(None),
    alerted_only: bool = False,
    with_recording: bool = False,
    since: str | None = Query(None),
    until: str | None = Query(None, description='ISO timestamp; include events created at or before this time.'),
    camera_id: str | None = Query(None, max_length=200),
    q: str | None = Query(None, max_length=300, description='Keywords; every word must be the event id or appear in a label, zone, camera, AI tag/description or face name.'),
    face: str | None = Query(None, max_length=200, description='Recognised face: any, unknown, id:<person_id> or name:<name>.'),
    sort: str = Query('newest', pattern='^(newest|oldest)$'),
    ai_check: str | None = Query(None, pattern='^(filtered|confirmed|unverified|object_confirmed|object_rejected)$',
                                 description='AI verification verdict: filtered, confirmed or unverified; or the '
                                             'per-detection verdict: object_confirmed or object_rejected.'),
    false_positive: str | None = Query(None, pattern='^(only|hide)$', description='False positives: only to list just them, hide to leave them out.'),
    ai_tag: str | None = Query(None, max_length=200, description='A tag the AI model gave, whatever the detector called the object.'),
    db=Depends(get_database),
):
    user = require_user(request)
    try:
        decoded = decode_cursor(cursor, 'events', sort) if cursor else None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    owner_user_id = None if str(user.get('role') or '').lower() == 'admin' else int(user['id'])
    event_list, next_cursor = db.search_events_page(
        label=expand_label_filter(label) if label else None,
        limit=limit,
        alerted_only=alerted_only,
        with_recording=with_recording,
        since=since,
        cursor=decoded,
        owner_user_id=owner_user_id,
        until=until,
        camera_id=camera_id,
        query=q,
        face=face,
        sort=sort,
        ai_check=ai_check,
        false_positive=false_positive,
        ai_tag=ai_tag,
    )
    scoped = [_scope_event_recordings(event, user) for event in event_list]
    return {
        'items': [event for event in scoped if event is not None],
        'next_cursor': (
            encode_cursor('events', sort, next_cursor[0], next_cursor[1])
            if next_cursor else None
        ),
    }


@router.get('/api/library/facets')
def library_facets(
    request: Request,
    kind: str = Query(..., pattern='^(events|snapshots|recordings)$'),
    since: str | None = Query(None),
    until: str | None = Query(None),
    db=Depends(get_database),
):
    """Label, group, AI tag and face options for the shared filter bar (web/library_filters.js).

    Counts cover the requested time window and honour the viewer's recording
    scope, so a viewer never sees labels or faces from another user's clips.
    """
    user = require_user(request)
    owner_user_id = None if str(user.get('role') or '').lower() == 'admin' else int(user['id'])
    return db.library_facets(
        kind, since=since, until=until, owner_user_id=owner_user_id, label_groups=cached_label_groups(),
    )


@router.get('/api/event-search')
def event_search(
    request: Request,
    q: str = Query('', max_length=300),
    limit: int = Query(50, ge=1, le=200),
):
    """Plain-English search over AI event descriptions (see app.ai_search).

    A sync route, so FastAPI runs it in the threadpool: interpreting the
    question can take a model round-trip.
    """
    from app.ai_search import search_events

    user = require_user(request)
    owner_user_id = None if str(user.get('role') or '').lower() == 'admin' else int(user['id'])
    result = search_events(q, limit=limit, owner_user_id=owner_user_id)
    scoped = [_scope_event_recordings(event, user) for event in result['items']]
    return {'items': [event for event in scoped if event is not None], 'interpretation': result['interpretation']}


@router.get('/api/events/{event_id}')
def event_detail(event_id: DbRowId, request: Request, db=Depends(get_database)):
    user = require_user(request)
    event = db.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail='Event not found')
    scoped = _scope_event_recordings(event, user)
    if scoped is None:
        raise HTTPException(status_code=404, detail='Event not found')
    return scoped


@router.get('/api/events/{event_id}/snapshot')
def event_snapshot(
    event_id: DbRowId,
    request: Request,
    boxes: bool = Query(True, description='Draw green detection boxes on the snapshot (as in alert emails).'),
    thumb: bool = Query(False, description='Serve a 416px-wide gallery thumbnail.'),
    db=Depends(get_database),
):
    """Serve the event's saved snapshot, annotated with the same green
    detection boxes the alert emails use (via ``render_live_snapshot_jpeg_overlay``).

    Sound events and any event captured without a frame have no snapshot and
    return 404 - the client uses ``has_snapshot`` on the event payload to decide
    whether to offer the "open snapshot" action.
    """
    user = require_user(request)
    event = db.get_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail='Event not found')
    # Same visibility rule as event_detail: hide events whose linked recordings
    # are outside the viewer's scope (returns None -> 404, no existence leak).
    if _scope_event_recordings(event, user) is None:
        raise HTTPException(status_code=404, detail='Event not found')
    snapshot_path = safe_storage_path(event.get('snapshot_path'), roots=('snapshots_dir',))
    if snapshot_path is None or not snapshot_path.exists() or not snapshot_path.is_file():
        raise HTTPException(status_code=404, detail='Event snapshot not found')
    detections = event.get('detections') or []
    revised_detections = reclassified_snapshot_detections(detections) if boxes else None
    if thumb and boxes and revised_detections is None:
        # Capture-time thumbnail: serve the stored file verbatim instead of
        # decoding, annotating and re-encoding the full-resolution frame for
        # every gallery row. Only for the annotated variant - the stored file
        # has the boxes baked in, so ``boxes=false`` keeps rendering on the fly.
        thumbnail_path = safe_storage_path(event.get('thumbnail_path'), roots=('snapshots_dir',))
        if thumbnail_path is not None and thumbnail_path.exists() and thumbnail_path.is_file():
            return Response(
                content=thumbnail_path.read_bytes(),
                media_type='image/jpeg',
                headers={'Cache-Control': 'private, max-age=300'},
            )
    raw_bytes = snapshot_path.read_bytes()
    # Render older events without stored thumbnails and events whose labels
    # have changed since their capture-time thumbnail was drawn.
    if revised_detections is not None:
        detections = revised_detections
    overlay_detections = filter_object_priority_detections(
        overlay_detection_rows(detections)
    ) if boxes else []
    image_bytes = render_live_snapshot_jpeg_overlay(
        raw_bytes,
        overlay_detections,
        max_width=SNAPSHOT_THUMB_MAX_WIDTH if thumb else None,
    )
    return Response(
        content=image_bytes,
        media_type='image/jpeg',
        headers={'Cache-Control': 'private, no-cache' if revised_detections is not None else 'private, max-age=300'},
    )


@router.delete('/api/events/{event_id}')
def delete_event(event_id: DbRowId, request: Request, db=Depends(get_database)):
    require_admin(request)
    event = db.delete_event(event_id)
    if event is None:
        raise HTTPException(status_code=404, detail='Event not found')
    unlink_event_media((event.get('snapshot_path'), event.get('thumbnail_path')))
    write_audit_log(request, db, 'delete', 'event', event_id)
    return {'ok': True}


@router.delete('/api/events')
def delete_all_events(request: Request, db=Depends(get_database)):
    require_admin(request)
    media_paths: list[str] = []
    deleted = db.delete_all_events(media_paths=media_paths)
    unlink_event_media(media_paths)
    write_audit_log(request, db, 'delete_all', 'events', details={'count': deleted})
    return {'ok': True, 'deleted': deleted}
