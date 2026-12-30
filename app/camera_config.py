"""Camera settings: id normalisation, defaults, rename and redaction.

- ``normalize_camera_id`` -- regex-based id normaliser.
- ``normalize_camera_settings`` -- full settings normaliser that layers
  defaults and recursively normalises the nested ``detection`` /
  ``recording`` / ``ptz`` sub-dicts.
- ``_migrate_camera_id`` -- moves in-memory detection and motion state plus
  the on-disk ingest directories when an operator renames a camera id.
- ``_redact_camera`` -- strips ``password`` from a camera record and adds a
  ``has_password`` hint.
- ``redact_camera_secrets`` -- stricter redaction for ``/api/config``:
  ``_redact_camera`` plus masking of credentials embedded in ``stream_url``.
- ``viewer_camera_settings`` -- the only camera fields viewer accounts get.
- ``without_recipients`` -- nested settings with alert recipients removed.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import app.state as _state
from app.camera_id import camera_storage_key, normalize_camera_id  # re-export
from app.recording_settings import (
    _normalize_camera_sound_settings,
    apply_active_camera_detection_profile,
    normalize_camera_ptz_settings,
    normalize_camera_recording_settings,
)
from app.utils import (
    camera_default_name,
    default_camera_detection_settings,
    normalize_bool_setting,
    normalize_ptz_motion_detection,
)
from app.zone_schema import normalize_label_list, normalize_monitoring_zones

logger = logging.getLogger('daygle.ai.cameras')


def _positive_int(value: Any, default: int, *, maximum: int = 16384) -> int:
    """Coerce a stored numeric setting to a positive int, else *default*."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if parsed <= 0:
        return default
    return min(maximum, parsed)


def normalize_camera_settings(
    settings: dict[str, Any],
    index: int = 1,
) -> dict[str, Any]:
    camera_settings = dict(settings or {})
    camera_settings['id'] = normalize_camera_id(
        camera_settings.get('id'),
        f'camera-{index}',
    )
    camera_settings['name'] = camera_default_name(
        camera_settings,
        f'Camera {index}',
    )
    camera_settings['enabled'] = normalize_bool_setting(camera_settings.get('enabled'), True)
    camera_settings['backend'] = str(
        camera_settings.get('backend') or 'onvif'
    ).lower()
    camera_settings['width'] = _positive_int(camera_settings.get('width'), 1280)
    camera_settings['height'] = _positive_int(camera_settings.get('height'), 720)
    raw_fps = camera_settings.get('fps')
    if raw_fps is None or (isinstance(raw_fps, str) and not raw_fps.strip()):
        camera_settings['fps'] = None
    else:
        try:
            parsed_fps = int(raw_fps)
        except (TypeError, ValueError, OverflowError):
            parsed_fps = 0
        camera_settings['fps'] = parsed_fps if parsed_fps > 0 else None
    camera_settings['timezone'] = str(camera_settings.get('timezone') or 'UTC').strip() or 'UTC'
    for _location_key, _low, _high in (
        ('latitude', -90.0, 90.0),
        ('longitude', -180.0, 180.0),
    ):
        try:
            _location_value = float(camera_settings.get(_location_key))
            camera_settings[_location_key] = round(max(_low, min(_high, _location_value)), 6)
        except (TypeError, ValueError):
            camera_settings[_location_key] = None
    # Match the ``fps`` handling above: an empty/whitespace string (the form's
    # blank "Auto" value, or a restored/legacy config) means "no override" ->
    # None, rather than reaching ``int('')`` and raising ValueError out of every
    # ``effective_cameras_config`` read.
    raw_stale = camera_settings.get('stale_frame_grabs')
    if raw_stale is None or (isinstance(raw_stale, str) and not raw_stale.strip()):
        camera_settings['stale_frame_grabs'] = None
    else:
        try:
            parsed_stale = int(raw_stale)
        except (TypeError, ValueError, OverflowError):
            parsed_stale = 0
        camera_settings['stale_frame_grabs'] = parsed_stale if parsed_stale > 0 else None
    detection = default_camera_detection_settings()
    if isinstance(camera_settings.get('detection'), dict):
        detection.update(camera_settings['detection'])
    detection['object_detection_enabled'] = normalize_bool_setting(
        detection.get('object_detection_enabled'), True,
    )
    detection['ptz_motion_detection'] = normalize_ptz_motion_detection(
        detection.get('ptz_motion_detection'),
    )
    detection['object_labels'] = normalize_label_list(
        detection.get('object_labels', []),
    )
    detection['zones'] = normalize_monitoring_zones(
        detection.get('zones', []),
    )
    detection['sound'] = _normalize_camera_sound_settings(
        detection.get('sound'),
    )
    # Per-camera YOLO model assignment (app/camera_models.py). Tolerant on
    # read: an invalid stored override is dropped (self-heals to the global
    # default detector) rather than breaking every effective_cameras_config
    # read. Valid overrides are re-canonicalised to the project-relative form.
    from app.camera_models import normalize_camera_labels_path, normalize_camera_model_path
    _model_path = normalize_camera_model_path(detection.get('model_path'))
    if _model_path is None:
        detection.pop('model_path', None)
        detection.pop('labels_path', None)
    else:
        detection['model_path'] = _model_path
        _labels_path = normalize_camera_labels_path(detection.get('labels_path'))
        if _labels_path is None:
            detection.pop('labels_path', None)
        else:
            detection['labels_path'] = _labels_path
    camera_settings['detection'] = detection
    camera_settings['recording'] = normalize_camera_recording_settings(
        camera_settings.get('recording'),
    )
    camera_settings['ptz'] = normalize_camera_ptz_settings(
        camera_settings.get('ptz'),
    )
    apply_active_camera_detection_profile(camera_settings)
    return camera_settings


def camera_id_renames(
    old_configs: list[dict[str, Any]],
    new_settings: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return unambiguous ``(old_id, new_id)`` camera-id renames between two
    camera lists.

    ``update_cameras`` receives the WHOLE new camera list alongside the current
    one. Pairing the two **positionally** (``zip``) is wrong the moment the lists
    differ in length: adding, removing, or reordering a camera shifts every
    later entry, so a delete would pair an unrelated old/new camera and
    "migrate" one camera's live-detection state and on-disk ingest dirs onto
    another -- silently corrupting them.

    A rename is therefore acted on only when it is unambiguous: exactly one id
    disappears from the old list and exactly one new id appears. Adds (nothing
    disappears), deletes (nothing appears), enable/disable toggles (no id
    change), and reorders (same id set) all yield no pairs and thus no
    migration. Multiple renames in a single save are deliberately not guessed
    at either -- their ids stay unmigrated (state is re-keyed fresh on the next
    cycle) rather than being paired incorrectly.
    """
    old_ids = [str(cfg.get('id') or '') for cfg in old_configs]
    new_ids = [str(cfg.get('id') or '') for cfg in new_settings]
    old_set = {i for i in old_ids if i}
    new_set = {i for i in new_ids if i}
    # dict.fromkeys preserves first-seen order while de-duplicating, so a
    # repeated id cannot make a single rename look like several.
    removed = [i for i in dict.fromkeys(old_ids) if i and i not in new_set]
    added = [i for i in dict.fromkeys(new_ids) if i and i not in old_set]
    if len(removed) == 1 and len(added) == 1:
        return [(removed[0], added[0])]
    return []


def _migrate_camera_id(old_id: str, new_id: str) -> None:
    """Rename ``old_id`` -> ``new_id`` across in-memory state and on-disk
    ingest dirs in one lock-protected sweep.

    Called by ``app/api/cameras_router.py::update_cameras`` when an
    operator renames a camera's id; tolerates missing / colliding
    targets by either popping in-memory state or skipping the rename
    if the destination dir already exists (the latter guards against
    silently clobbering an unrelated camera's frames).
    """
    old_key = camera_storage_key(old_id)
    new_key = camera_storage_key(new_id)
    with _state.live_detection_history_lock:
        if old_id in _state.live_detection_history:
            _state.live_detection_history[new_id] = (
                _state.live_detection_history.pop(old_id)
            )
    from app.detection_state import frame_motion_locks
    # Lock every stripe in stable order so active detection cannot race a move.
    with frame_motion_locks():
        for mapping_name in (
            '_frame_motion_prev',
            '_frame_motion_last_frame',
            '_frame_motion_earlier_frame',
            '_frame_motion_last_gray',
            '_frame_motion_mog2',
            '_frame_motion_mog2_meta',
            '_frame_motion_scene_streak',
            '_frame_motion_shadow_mask',
            '_animal_visits',
        ):
            mapping = getattr(_state, mapping_name)
            if old_id in mapping:
                mapping[new_id] = mapping.pop(old_id)
        if old_id in _state._frame_motion_error_cameras:
            _state._frame_motion_error_cameras.discard(old_id)
            _state._frame_motion_error_cameras.add(new_id)
    with _state._apply_settings_lock:
        service = _state.recording_service
        if service is not None:
            for base in (
                service.prebuffer_dir,
                service.frames_dir,
                service.audio_dir,
            ):
                old_dir = base / old_key
                new_dir = base / new_key
                if old_dir.exists() and (not new_dir.exists()):
                    try:
                        old_dir.rename(new_dir)
                    except OSError as exc:
                        logger.warning(
                            'Could not rename ingest dir %s \u2192 %s: %s',
                            old_dir,
                            new_dir,
                            exc,
                        )


def _redact_camera(cam: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``cam`` with the ``password`` field stripped and
    replaced by a ``has_password`` boolean, so API responses never echo
    raw ONVIF credentials back to the operator UI.
    """
    out = {k: v for k, v in cam.items() if k != 'password'}
    out['has_password'] = bool(cam.get('password'))
    return out


def redact_camera_secrets(cam: dict[str, Any]) -> dict[str, Any]:
    """Strict redaction for the camera records in an admin's ``/api/config``.

    ``_redact_camera`` covers the cameras endpoints, where the admin UI needs
    the stored fields back. On top of the password strip this variant removes URL userinfo, query and fragment from ``stream_url`` because
    any of them may contain credentials. The masked URL keeps scheme, host,
    port and path; the stored configuration is never modified.
    """
    out = _redact_camera(cam)
    if out.get('path'):
        out['path'] = str(out['path']).split('?', 1)[0].split('#', 1)[0]
    stream_url = str(out.get('stream_url') or '')
    if stream_url:
        try:
            parsed = urlsplit(stream_url)
            hostname, port = parsed.hostname, parsed.port
            if not parsed.scheme or not hostname:
                raise ValueError('Invalid stream URL')
            netloc = f'[{hostname}]' if ':' in hostname else hostname
            if port is not None:
                netloc = f'{netloc}:{port}'
            out['has_stream_url_credentials'] = parsed.username is not None
            out['stream_url'] = urlunsplit((parsed.scheme, netloc, parsed.path, '', ''))
        except ValueError:
            # Old or restored configuration may predate URL validation.
            # Never return an unparseable URL that could contain secrets.
            out['stream_url'] = ''
            out['has_stream_url_credentials'] = False
    else:
        out['has_stream_url_credentials'] = False
    return out


# What the live page and the mobile app read. An allowlist, so a field added to
# the camera settings later stays private until it is listed here.
_VIEWER_CAMERA_FIELDS = (
    'id', 'name', 'enabled', 'backend', 'timezone', 'width', 'height', 'fps', 'flip',
    'detection', 'recording', 'ptz', 'detection_profiles',
)
_RECIPIENT_FIELDS = frozenset({'email_recipients', 'push_recipients'})


def without_recipients(value: Any) -> Any:
    """Copy nested settings with every alert recipient list emptied."""
    if isinstance(value, dict):
        return {k: [] if k in _RECIPIENT_FIELDS else without_recipients(v) for k, v in value.items()}
    if isinstance(value, list):
        return [without_recipients(item) for item in value]
    return value


def viewer_camera_settings(cam: dict[str, Any]) -> dict[str, Any]:
    """The camera record a viewer account may read.

    Leaves out how to reach the camera (address, username and stream URL: some
    brands carry the password in the URL's path), where it is, and who gets
    its alerts.
    """
    return {key: without_recipients(cam[key]) for key in _VIEWER_CAMERA_FIELDS if key in cam}
