"""Camera-instance creation helpers.

Owns three helpers for creating OpenCV/RTSP camera instances and reading
ingest frames from the recording service.

- ``create_camera(settings)`` -- instantiate one ``OpenCvStreamCamera``
- ``create_camera_instances(settings_list)`` -- build the full id-to-camera dict
- ``read_ingest_frame(camera_id)`` -- pull the latest JPEG from the ingest
  prebuffer and decode it to ``(bgr_image, frame_dict)``
"""

from __future__ import annotations

import logging
from typing import Any

import app.state as _state
from app.camera_backend import OpenCvStreamCamera
from app.utils import build_stream_url

logger = logging.getLogger('daygle.ai.cameras')


def read_ingest_frame(camera_id: str) -> tuple[Any, dict[str, Any]] | None:
    """Decode the latest frame the shared per-camera ingest wrote.

    Returns ``(bgr_image, frame_dict)`` or ``None`` when no fresh frame is
    available yet (ingest warming up or camera offline).
    """
    service = _state.recording_service
    read_detection_frame = getattr(service, 'latest_detection_frame_jpeg', None)
    if callable(read_detection_frame):
        sample = read_detection_frame(camera_id)
        if sample is None:
            return None
        jpeg_bytes, captured_ts, ingest_started_at = sample
    else:
        sample = service.latest_frame_jpeg(camera_id)
        if sample is None:
            return None
        jpeg_bytes, captured_ts = sample
        ingest_started_at = None
    import cv2
    import numpy as np
    image = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if image is None:
        return None
    height, width = image.shape[:2]
    frame = {
        'frame_number': 0,
        'timestamp': captured_ts,
        'width': int(width),
        'height': int(height),
        'ingest_started_at': ingest_started_at,
    }
    return (image, frame)


def create_camera(settings: dict[str, Any]) -> Any:
    width = int(settings.get('width', 1280))
    height = int(settings.get('height', 720))
    raw_fps = settings.get('fps')
    try:
        fps = int(raw_fps) if raw_fps is not None else None
        if fps is not None and fps <= 0:
            fps = None
    except (TypeError, ValueError):
        fps = None
    stale = settings.get('stale_frame_grabs')
    return OpenCvStreamCamera(
        build_stream_url(settings), width=width, height=height, fps=fps, stale_frame_grabs=stale,
        enabled=settings.get('enabled') is not False,
    )


def create_camera_instances(settings_list: list[dict[str, Any]]) -> dict[str, Any]:
    return {str(settings['id']): create_camera(settings) for settings in settings_list}
