"""API integration tests: the Snapshots library (/api/snapshots).

The Snapshots page lists every event that captured a frame (non-empty
``snapshot_path``) and lets an admin delete a stored image without touching
the event or its recording. These tests pin the list filter, the `since`
bound, the delete semantics (file removed + path columns cleared + event
kept), and the admin gate.

Shared harness (LocalClient, _load_app, _server, _login, _setup_admin, ...)
lives in tests/support.py.
"""

from __future__ import annotations

from contextlib import closing
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tests.support import (
    add_event,
    _load_app,
    _m,
    LocalClient,
    _login,
    _server,
    _setup_admin,
    TEST_IMAGE_PNG,
)


def test_list_snapshots_returns_only_framed_events(tmp_path, monkeypatch):
    """/api/snapshots lists events with a saved frame and skips frameless ones."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        now = datetime.now(timezone.utc).isoformat()
        snapshot_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'snap.png')
        framed_id = add_event(state.database,
            created_at=now,
            source='motion',
            snapshot_path=snapshot_path,
            detections=[{'label': 'person', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.5}}],
            alert_triggered=True,
            metadata={'camera_id': 'front', 'camera_name': 'Front Door'},
        )
        state.database.add_alert(
            now, 'Front Door / person', framed_id, 'person', 0.9, 'person matched',
        )
        # Sound events are frameless and must NOT appear in the library.
        add_event(state.database,
            created_at=now, source='sound', snapshot_path=None, detections=[],
        )

        status, _headers, snapshots_page = admin.request('/api/snapshots')
        assert status == 200
        snapshots = snapshots_page['items']
        assert [snapshot['id'] for snapshot in snapshots] == [framed_id]
        snapshot = snapshots[0]
        assert snapshot['has_snapshot'] is True
        assert snapshot['detections'][0]['label'] == 'person'
        assert snapshot['alert'] is not None
        assert snapshot['metadata']['camera_name'] == 'Front Door'

        # The snapshot endpoint still serves the framed event's image.
        status, headers, body = admin.request(f'/api/events/{framed_id}/snapshot')
        assert status == 200
        assert LocalClient.header(headers, 'Content-Type') == 'image/jpeg'
        assert isinstance(body, (bytes, bytearray)) and len(body) > 0
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_list_snapshots_since_filter(tmp_path, monkeypatch):
    """The `since` bound narrows the library to recent frames."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        old = add_event(state.database,
            created_at='2026-06-01T00:00:00+00:00',
            source='motion',
            snapshot_path=state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'old.png'),
            detections=[],
        )
        recent = add_event(state.database,
            created_at='2026-06-10T00:00:00+00:00',
            source='motion',
            snapshot_path=state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'recent.png'),
            detections=[],
        )

        status, _headers, all_snapshots_page = admin.request('/api/snapshots')
        assert status == 200
        all_snapshots = all_snapshots_page['items']
        assert {snapshot['id'] for snapshot in all_snapshots} == {old, recent}

        # Local-day-start Z-suffix bound (what the frontend sends) must land
        # on the right side of the boundary after UTC normalisation.
        status, _headers, filtered = admin.request(
            '/api/snapshots?since=2026-06-05T00:00:00.000Z'
        )
        assert status == 200
        assert [snapshot['id'] for snapshot in filtered['items']] == [recent]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_delete_snapshot_removes_image_keeps_event(tmp_path, monkeypatch):
    """DELETE /api/snapshots/{id} removes the file and clears the path columns
    while leaving the event row and any linked recording intact."""
    app, database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        csrf = _login(admin)
        now = datetime.now(timezone.utc).isoformat()
        snapshot_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'del.png')
        snapshot_file = Path(snapshot_path)
        assert snapshot_file.exists()
        event_id = add_event(state.database,
            created_at=now,
            source='motion',
            snapshot_path=snapshot_path,
            detections=[{'label': 'person', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.5}}],
            metadata={'camera_id': 'front'},
        )
        recording_id = state.database.add_recording(
            event_id=event_id,
            camera_id='front',
            started_at=now,
            ended_at=now,
            duration_seconds=1.0,
            file_path=str(tmp_path / 'rec.mp4'),
            thumbnail_path=None,
            source='camera',
            created_at=now,
            trigger_type='object',
            trigger_label='person',
        )

        status, _headers, deleted = admin.request(
            f'/api/snapshots/{event_id}', method='DELETE', headers={'X-CSRF-Token': csrf},
        )
        assert status == 200
        assert deleted['ok'] is True
        assert not snapshot_file.exists(), 'snapshot image must be deleted from disk'

        # The event still exists but no longer advertises a snapshot.
        status, _headers, event = admin.request(f'/api/events/{event_id}')
        assert status == 200
        assert event['has_snapshot'] is False
        status, _headers, snap = admin.request(f'/api/events/{event_id}/snapshot')
        assert status == 404

        # The linked recording survives the snapshot delete.
        status, _headers, recording = admin.request(f'/api/recordings/{recording_id}')
        assert status == 200
        assert recording['id'] == recording_id

        # The event no longer shows up in the library.
        status, _headers, snapshots = admin.request('/api/snapshots')
        assert status == 200
        assert snapshots['items'] == []
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_a_failed_snapshot_delete_keeps_the_image(tmp_path, monkeypatch):
    """The event is updated first, so it never points at an image that is gone."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state
    snapshot_file = Path(state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'keep.png'))
    event_id = add_event(
        state.database, created_at=datetime.now(timezone.utc).isoformat(), source='motion',
        snapshot_path=str(snapshot_file), detections=[], metadata={'camera_id': 'front'},
    )

    def fail(_event_id):
        raise sqlite3.OperationalError('database is locked')

    monkeypatch.setattr(state.database, 'clear_event_snapshot', fail)
    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        csrf = _login(admin)
        status, _headers, _body = admin.request(
            f'/api/snapshots/{event_id}', method='DELETE', headers={'X-CSRF-Token': csrf},
        )
        assert status >= 500
        assert snapshot_file.exists()
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_delete_snapshot_gates_and_404s(tmp_path, monkeypatch):
    """Non-admins get 403; missing events and frameless events get 404."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        admin_csrf = _login(admin)
        status, _headers, viewer = admin.request(
            '/api/users',
            method='POST',
            json_body={'username': 'snapviewer', 'password': 'Viewer123!', 'role': 'viewer'},
            headers={'X-CSRF-Token': admin_csrf},
        )
        assert status == 200

        now = datetime.now(timezone.utc).isoformat()
        snapshot_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'gate.png')
        event_id = add_event(state.database,
            created_at=now, source='motion', snapshot_path=snapshot_path, detections=[],
        )
        frameless_id = add_event(state.database,
            created_at=now, source='sound', snapshot_path=None, detections=[],
        )

        # Viewer cannot delete (backend requires admin).
        viewer_client = LocalClient(base_url)
        viewer_csrf = _login(viewer_client, viewer['username'], 'Viewer123!')
        status, _headers, denied = viewer_client.request(
            f'/api/snapshots/{event_id}', method='DELETE', headers={'X-CSRF-Token': viewer_csrf},
        )
        assert status == 403
        assert denied['detail'] == 'Admin access required'
        assert Path(snapshot_path).exists(), 'viewer 403 must not delete the image'

        # Missing event -> 404.
        status, _headers, missing = admin.request(
            '/api/snapshots/999999', method='DELETE', headers={'X-CSRF-Token': admin_csrf},
        )
        assert status == 404

        # Frameless event -> 404 (nothing to delete).
        status, _headers, frameless = admin.request(
            f'/api/snapshots/{frameless_id}', method='DELETE', headers={'X-CSRF-Token': admin_csrf},
        )
        assert status == 404

        # Admin can still delete the real snapshot afterwards.
        status, _headers, deleted = admin.request(
            f'/api/snapshots/{event_id}', method='DELETE', headers={'X-CSRF-Token': admin_csrf},
        )
        assert status == 200
        assert deleted['ok'] is True
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_snapshots_list_requires_auth(tmp_path, monkeypatch):
    """Unauthenticated clients get 401 from /api/snapshots (middleware)."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    anonymous = LocalClient(base_url)
    try:
        _setup_admin(anonymous)
        status, _headers, body = anonymous.request('/api/snapshots')
        assert status == 401
        assert body == {'detail': 'Authentication required'}
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_list_snapshots_applies_recording_scoping(tmp_path, monkeypatch):
    """A viewer must not see a snapshot whose linked recording belongs to
    another user - /api/snapshots reuses the events router's scoping rule."""
    app, database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        admin_csrf = _login(admin)
        status, _headers, viewer = admin.request(
            '/api/users',
            method='POST',
            json_body={'username': 'scopedviewer', 'password': 'Viewer123!', 'role': 'viewer'},
            headers={'X-CSRF-Token': admin_csrf},
        )
        assert status == 200

        now = datetime.now(timezone.utc).isoformat()
        snapshot_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'scope.png')
        event_id = add_event(state.database,
            created_at=now, source='motion', snapshot_path=snapshot_path,
            detections=[{'label': 'person', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.5}}],
            metadata={'camera_id': 'front'},
        )
        recording_id = state.database.add_recording(
            event_id=event_id, camera_id='front',
            started_at=now, ended_at=now, duration_seconds=1.0,
            file_path=str(tmp_path / 'rec.mp4'), thumbnail_path=None,
            source='camera', created_at=now, trigger_type='object', trigger_label='person',
        )
        # Stamp the recording as owned by the admin (user id 1, the first
        # account created by _setup_admin); the viewer must then be scoped
        # out of the event entirely.
        with closing(sqlite3.connect(database_path)) as db, db:
            db.execute('UPDATE recordings SET owner_user_id = 1 WHERE id = ?', (recording_id,))

        viewer_client = LocalClient(base_url)
        _login(viewer_client, viewer['username'], 'Viewer123!')
        status, _headers, viewer_snapshots = viewer_client.request('/api/snapshots')
        assert status == 200
        assert viewer_snapshots['items'] == [], 'viewer must not see a snapshot owned by another user'

        # Admins still see it.
        status, _headers, admin_snapshots = admin.request('/api/snapshots')
        assert status == 200
        assert [snapshot['id'] for snapshot in admin_snapshots['items']] == [event_id]
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_retention_purge_deletes_event_when_recording_media_is_removed(tmp_path, monkeypatch):
    """Retention removes an event and its snapshot when its only recording is purged."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state
    utils = _m().utils

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        csrf = _login(admin)
        old_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'expired.png')
        recent_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'current.png')
        old_id = add_event(state.database,
            created_at='2000-01-01T00:00:00+00:00', source='motion',
            snapshot_path=old_path, detections=[],
        )
        old_recording_path = tmp_path / 'data' / 'recordings' / 'expired.mp4'
        old_recording_path.parent.mkdir(parents=True, exist_ok=True)
        old_recording_path.write_bytes(b'old media')
        state.database.add_recording(
            event_id=old_id, camera_id='front',
            started_at='2000-01-01T00:00:00+00:00',
            ended_at='2000-01-01T00:00:30+00:00', duration_seconds=30,
            file_path=str(old_recording_path), thumbnail_path=None, source='camera',
            created_at='2000-01-01T00:00:00+00:00', trigger_type='motion',
            trigger_label=None,
        )
        recent_id = add_event(state.database,
            created_at=utils.utc_now(), source='motion', snapshot_path=recent_path, detections=[],
        )
        old_sound_id = add_event(state.database,
            created_at='2000-01-01T00:00:00+00:00', source='sound',
            snapshot_path=None, detections=[],
        )

        status, _headers, purged = admin.request(
            '/api/recordings/purge', method='POST', headers={'X-CSRF-Token': csrf},
        )
        assert status == 200
        assert purged['events_purged'] == 2
        assert purged['snapshot_files_deleted'] == 1
        assert not Path(old_path).exists()
        assert not old_recording_path.exists()
        assert Path(recent_path).exists()
        assert state.database.get_event(old_id) is None
        assert state.database.get_event(old_sound_id) is None
        assert state.database.get_event(recent_id)['has_snapshot'] is True
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_snapshots_page_serves_for_authenticated_user(tmp_path, monkeypatch):
    """GET /snapshots renders the page for any authenticated user."""
    app, _database_path = _load_app(tmp_path, monkeypatch)
    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        status, _headers, body = admin.request('/snapshots')
        assert status == 200
        assert 'Snapshots' in body
        assert 'snapshotGallery' in body
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_snapshot_image_thumb_variant_downscales(tmp_path, monkeypatch):
    """``GET /api/events/{id}/snapshot?thumb=1`` serves a downscaled frame.

    The Snapshots gallery renders 208px-wide thumbnails but used to fetch -
    and annotate - the full-resolution frame for every row, which is what made
    the page slow to fill. The thumb variant downscales before drawing (one
    decode/encode, a fraction of the bytes); the plain URL keeps serving the
    full-size frame for the row's "Open" action.
    """
    import pytest
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')

    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        # Noise, not a flat frame: a solid image compresses so well that the
        # size comparison below would pass for the wrong reason.
        frame = np.random.default_rng(0).integers(0, 255, size=(720, 1280, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode('.jpg', frame)
        assert ok
        snapshot_path = state.storage.save_image_snapshot(encoded.tobytes(), 'wide.jpg')
        event_id = add_event(state.database,
            created_at=datetime.now(timezone.utc).isoformat(),
            source='motion',
            snapshot_path=snapshot_path,
            detections=[{'label': 'person', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.5}}],
            metadata={'camera_id': 'front'},
        )

        status, _headers, full_bytes = admin.request(f'/api/events/{event_id}/snapshot')
        assert status == 200
        status, _headers, thumb_bytes = admin.request(f'/api/events/{event_id}/snapshot?thumb=1')
        assert status == 200

        def width_of(jpeg_bytes):
            image = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
            assert image is not None, 'the endpoint must return a decodable JPEG'
            return image.shape[1]

        assert width_of(full_bytes) == 1280, 'the plain URL keeps serving full resolution'
        assert width_of(thumb_bytes) == 416, 'the thumb variant is downscaled to the gallery width'
        assert len(thumb_bytes) < len(full_bytes), 'the thumb must be cheaper to ship than the full frame'
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_snapshot_thumb_serves_the_capture_time_thumbnail_when_stored(tmp_path, monkeypatch):
    """``?thumb=1`` hands back the capture-time thumbnail untouched.

    The gallery loads one image per row, so decoding/annotating/re-encoding the
    full frame per request is what made the page slow. When the capture path
    stored a thumbnail, the endpoint must serve that file byte-for-byte - and
    only for the annotated variant, since the boxes are baked into it.
    """
    import pytest
    cv2 = pytest.importorskip('cv2')
    np = pytest.importorskip('numpy')

    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state

    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        frame = np.random.default_rng(1).integers(0, 255, size=(720, 1280, 3), dtype=np.uint8)
        ok, encoded = cv2.imencode('.jpg', frame)
        assert ok
        snapshot_path = state.storage.save_image_snapshot(encoded.tobytes(), 'wide.jpg')
        # Not a renderable frame (and not UTF-8, so the test client hands the
        # bytes back untouched): any re-render would come back different, so
        # byte equality proves the stored file was served as-is.
        thumb_bytes = b'\xff\xd8\xff\xe0capture-time-thumbnail\xff\xd9'
        thumbnail_path = state.storage.save_image_snapshot(thumb_bytes, 'wide.thumb.jpg')
        event_id = add_event(state.database,
            created_at=datetime.now(timezone.utc).isoformat(),
            source='motion',
            snapshot_path=snapshot_path,
            detections=[{'label': 'person', 'confidence': 0.9, 'box': {'x': 0.1, 'y': 0.1, 'width': 0.5, 'height': 0.5}}],
            metadata={'camera_id': 'front'},
            thumbnail_path=thumbnail_path,
        )

        status, _headers, served = admin.request(f'/api/events/{event_id}/snapshot?thumb=1')
        assert status == 200
        assert served == thumb_bytes, 'the stored capture-time thumbnail must be served verbatim'

        # The row's Open action still renders the full-size annotated frame.
        status, _headers, full = admin.request(f'/api/events/{event_id}/snapshot')
        assert status == 200
        assert full != thumb_bytes

        # boxes=false wants an unannotated image, which the baked-in file is
        # not - that combination keeps rendering on the fly.
        status, _headers, raw = admin.request(f'/api/events/{event_id}/snapshot?thumb=1&boxes=false')
        assert status == 200
        assert raw != thumb_bytes
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.mark.parametrize(('cat_box', 'visible_scores'), [
    ({'x': 0.710, 'y': 0.565, 'width': 0.137, 'height': 0.150}, [0.82]),
    ({'x': 0.700, 'y': 0.550, 'width': 0.171, 'height': 0.410}, [0.82, 0.77]),
], ids=['duplicate-head-box', 'nearby-person'])
def test_reclassified_snapshot_refreshes_thumbnail_and_gallery(tmp_path, monkeypatch, cat_box, visible_scores):
    app, _database_path = _load_app(tmp_path, monkeypatch)
    state = _m().state
    from app.api import events_router

    original_renderer = events_router.render_live_snapshot_jpeg_overlay
    rendered = []

    def capture_overlay(image, rows, *, max_width=None):
        rendered.append((max_width, [(row['label'], row['confidence']) for row in rows]))
        return original_renderer(image, rows, max_width=max_width)

    monkeypatch.setattr(events_router, 'render_live_snapshot_jpeg_overlay', capture_overlay)
    server, thread, base_url = _server(app)
    admin = LocalClient(base_url)
    try:
        _setup_admin(admin)
        _login(admin)
        snapshot_path = state.storage.save_image_snapshot(TEST_IMAGE_PNG, 'driveway.png')
        thumb_bytes = b'\xff\xd8\xff\xe0capture-time-thumbnail\xff\xd9'
        thumbnail_path = state.storage.save_image_snapshot(thumb_bytes, 'driveway.thumb.jpg')
        event_id = add_event(
            state.database, created_at=datetime.now(timezone.utc).isoformat(), source='rtsp',
            snapshot_path=snapshot_path, thumbnail_path=thumbnail_path,
            detections=[
                {'label': 'person', 'confidence': 0.82,
                 'box': {'x': 0.635, 'y': 0.583, 'width': 0.168, 'height': 0.415}},
                {'label': 'cat', 'confidence': 0.77, 'box': cat_box},
            ],
        )
        snapshot_url = f'/api/events/{event_id}/snapshot'
        assert admin.request(f'{snapshot_url}?thumb=1')[2] == thumb_bytes

        state.database.set_detection_verdicts(event_id, {'person': {'status': 'confirmed'}}, source='check')
        assert state.database.reclassify_event_detections(event_id, {'cat': 'person'}) == 1

        status, _headers, page = admin.request('/api/snapshots')
        assert status == 200
        event = next(event for event in page['items'] if event['id'] == event_id)
        assert [row['confidence'] for row in event['snapshot_detections']] == visible_scores
        assert [row['confidence'] for row in event['detections']] == [0.82, 0.77]
        assert event['detections'][1]['original_label'] == 'cat'

        status, _headers, updated_thumb = admin.request(f'{snapshot_url}?thumb=1')
        assert status == 200
        assert updated_thumb != thumb_bytes
        assert admin.request(snapshot_url)[0] == 200
        expected_overlay = [('person', score) for score in visible_scores]
        assert rendered == [(events_router.SNAPSHOT_THUMB_MAX_WIDTH, expected_overlay), (None, expected_overlay)]
    finally:
        server.should_exit = True
        thread.join(timeout=5)
