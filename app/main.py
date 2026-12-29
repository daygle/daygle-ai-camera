from __future__ import annotations
import json
import logging
import logging.handlers
import subprocess  # noqa: F401 -- tests monkeypatch via main.subprocess
import threading  # noqa: F401 -- tests monkeypatch via main.threading.Thread
import app.state as state
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from app.alerts import AlertEngine
from app.auth import AuthService
from app.database import EventDatabase
from app.detector import create_detector
from app.email_alerts import EmailAlertService  # noqa: F401 -- tests monkeypatch via main.EmailAlertService
from app.push_notifications import PushNotificationService  # noqa: F401 -- tests monkeypatch via main.PushNotificationService
from app.recordings import RecordingService
from app.settings import load_settings
from app.cloudflare_tunnel import (
    CloudflareTunnelManager,
    CloudflareTunnelSecretStore,
    resolve_cloudflare_tunnel_settings,
)
from app.storage import Storage

from app.ai_settings import log_detector_initialization
from app.camera_instance import create_camera_instances
from app.config_facades import effective_auth_config, effective_ai_config, effective_cameras_config, effective_recording_config, effective_storage_config
from app.diagnostics import log_camera_diagnostic
from app.alert_outbox import start_worker as start_alert_outbox_worker, stop_worker as stop_alert_outbox_worker
from app.false_positives import start_checker as start_false_positive_checker, stop_checker as stop_false_positive_checker
from app.live_monitor import start_live_alert_monitor, stop_live_alert_monitor
from app.profile_automation import start_profile_monitor, stop_profile_monitor
from app.scheduled_backup import start_scheduler as start_backup_scheduler, stop_scheduler as stop_backup_scheduler
from app.postprocess_pool import shutdown_pools
from app.sound_monitor import apply_sound_settings, stop_sound_monitor

# How long shutdown waits for in-flight post-process jobs (Item 12) before
# giving up on the threads. Bounded so a wedged ffmpeg render cannot hold the
# service restart open indefinitely.
POSTPROCESS_SHUTDOWN_TIMEOUT_SECONDS = 5.0

_logger = logging.getLogger('daygle.ai')


def _configure_file_logging() -> None:
    log_dir = Path(__file__).resolve().parent.parent / 'data' / 'logs'
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / 'app.log'
    root = logging.getLogger()
    for existing in root.handlers:
        if isinstance(existing, logging.handlers.RotatingFileHandler) and existing.baseFilename == str(log_path):
            return
    handler = logging.handlers.RotatingFileHandler(log_path, maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(name)s %(message)s'))
    if not root.handlers:
        logging.basicConfig(level=logging.INFO)
    root.addHandler(handler)
    root.setLevel(logging.INFO)


class _DropInvalidHttpRequestNoise(logging.Filter):
    """Drop uvicorn's 'Invalid HTTP request received.' protocol warning.

    Browsers speaking HTTPS-first (or a reverse-proxy health check) send a TLS
    handshake to the plain-HTTP port; uvicorn logs one such WARNING per
    connection via the ``uvicorn.error`` logger, flooding the admin log viewer
    with benign noise. This filter drops that exact message at the source so it
    never reaches stderr/journald, while leaving every other uvicorn log intact.
    """

    _NEEDLE = 'Invalid HTTP request received'

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            return self._NEEDLE not in record.getMessage()
        except Exception:  # noqa: BLE001 - a logging filter must never raise
            return True


class _DropSuccessfulAccessLogNoise(logging.Filter):
    """Drop uvicorn access-log lines for successful (2xx/3xx) requests.

    The dashboard polls several endpoints every 10-30s, so uvicorn's
    per-request access logs (one INFO line each) dominate the admin log
    viewer. Successful requests carry no diagnostic value there, so they are
    dropped while 4xx/5xx are kept -- client and server errors stay visible.

    Uvicorn logs access records as ``'%s - "%s %s HTTP/%s" %d'`` with
    ``record.args = (client, method, path, http_version, status_code)``. If
    that shape ever changes, the filter degrades safely to a no-op (keeps the
    line) rather than hiding anything unexpected.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5 and isinstance(args[4], int):
            return not (200 <= args[4] < 400)
        return True


def _suppress_uvicorn_request_noise() -> None:
    uvicorn_error = logging.getLogger('uvicorn.error')
    if not any(isinstance(f, _DropInvalidHttpRequestNoise) for f in uvicorn_error.filters):
        uvicorn_error.addFilter(_DropInvalidHttpRequestNoise())
    uvicorn_access = logging.getLogger('uvicorn.access')
    if not any(isinstance(f, _DropSuccessfulAccessLogNoise) for f in uvicorn_access.filters):
        uvicorn_access.addFilter(_DropSuccessfulAccessLogNoise())


_configure_file_logging()
_suppress_uvicorn_request_noise()
config = load_settings()
state.config = config
auth_config = config.get('auth', {})
state.auth_config = auth_config

# Singletons are None until _startup() runs (called from lifespan or test bootstrap).
recording_service: Any = None
auth: Any = None
alerts: Any = None


def _startup() -> None:
    """Create and register all application singletons.

    Called from ``app_lifespan`` when the server starts, and explicitly from
    ``tests/support.py::_load_app`` for tests that exercise internal logic
    without starting an HTTP server. Idempotent: a second call is a no-op so
    test monkeypatches applied after the first call are preserved when the
    lifespan also calls this.
    """
    global recording_service, auth, alerts
    if state.database is not None:
        return
    database = EventDatabase(config['storage']['database'])
    state.database = database
    persisted_tunnel = database.get_setting('cloudflare_tunnel')
    tunnel_store = CloudflareTunnelSecretStore(config['storage']['database'])
    tunnel_settings = resolve_cloudflare_tunnel_settings(
        config,
        persisted_tunnel,
        persisted_token=tunnel_store.read(),
    )
    state.cloudflare_tunnel_manager = CloudflareTunnelManager(tunnel_settings)
    state.camera_config = {}
    state.cameras_config = []
    state.camera_instances = {}
    state.camera = None
    storage = Storage({**config, 'storage': effective_storage_config()})
    state.storage = storage
    recording_service = RecordingService({**config, 'storage': effective_storage_config(), 'recording': effective_recording_config()})
    state.recording_service = recording_service
    auth = AuthService(config['storage']['database'], effective_auth_config())
    state.auth = auth
    # Publish camera configuration and instances before constructing the
    # detector. INT8 quantization runs during detector construction, so this
    # ordering lets its camera-aware calibration sample real frames on the
    # initial startup as well as on later detector reloads.
    # Day/Night profiles are shared, linked presets: link cameras saved by an
    # older version (keeping exactly what they run) and refresh every camera
    # from its profile before the runtime config is built.
    try:
        from app.profile_presets import migrate_stored_camera_profiles
        migrate_stored_camera_profiles(database)
    except Exception as exc:  # noqa: BLE001 - never block start-up on a profile migration
        _logger.warning('Camera profile migration failed: %s', exc)
    cameras_config = effective_cameras_config()
    state.cameras_config = cameras_config
    camera_config = cameras_config[0] if cameras_config else {}
    state.camera_config = camera_config
    camera_instances = create_camera_instances(cameras_config)
    state.camera_instances = camera_instances
    state.camera = camera_instances[camera_config['id']] if camera_config else None
    state.detector = create_detector(effective_ai_config())
    state.last_detector_error = getattr(state.detector, 'unavailable_reason', None)
    from app.detector import create_face_detector
    state.face_detector = create_face_detector(effective_ai_config())
    state.last_face_detector_error = getattr(state.face_detector, 'unavailable_reason', None) if state.face_detector else None
    alerts = AlertEngine([])
    state.alerts = alerts
    state.recording_service.diagnostic_callback = log_camera_diagnostic


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    _startup()
    try:
        state.database.relink_moved_recordings()
    except Exception:
        _logger.warning('Looking for moved recordings failed', exc_info=True)
    removed = state.database.cleanup_incomplete_recordings()
    if removed:
        _logger.info(f'Cleaned up {len(removed)} incomplete recording(s) from previous session')
    # Reclaim what a crashed session left behind: render/transcode intermediates
    # and footage the database never learned about. This runs BEFORE
    # ``start_live_alert_monitor()`` starts the ingest and continuous workers, so
    # nothing is being written yet; the sweep's age guard covers a later call.
    try:
        from app.backup import unknown_footage_cutoff
        from app.recording_files import sweep_orphaned_recording_artifacts
        swept = sweep_orphaned_recording_artifacts(
            state.recording_service.recordings_dir,
            referenced_paths=state.database.recording_file_paths(),
            keep_unknown_until=unknown_footage_cutoff(),
        )
        if swept['files_deleted'] or swept['staging_dirs']:
            _logger.info(
                'Startup sweep removed %d orphaned recording artifact(s) (%d bytes; '
                '%d temp file(s), %d orphaned chunk(s), %d stale ingest segment(s), %d staging dir(s))',
                swept['files_deleted'], swept['bytes_deleted'], swept['temp_files'],
                swept['orphaned_chunks'], swept['ingest_segments'], swept['staging_dirs'],
            )
    except Exception:
        _logger.warning('Startup recording artifact sweep failed', exc_info=True)
    try:
        from app.backup import clean_up_backup_files
        clean_up_backup_files(at_startup=True)
    except Exception:
        _logger.warning('Startup backup file clean-up failed', exc_info=True)
    log_detector_initialization()
    # No model download here on purpose: a clean install stays without one
    # until an admin installs one from the Object Models tab, and the ONNX
    # page's Status tab reports detection as off with a link to do it.
    start_live_alert_monitor()
    start_profile_monitor()
    # Re-sends alert deliveries the transports could not hand over in an
    # earlier session (mail relay or ntfy unreachable).
    start_alert_outbox_worker()
    # Checks new object events for false positives while the AI is idle
    # (does nothing unless the AI false-positive check is turned on).
    start_false_positive_checker()
    start_backup_scheduler()

    def _run_periodic_retention() -> None:
        from app.backup import clean_up_backup_files, purge_recordings_by_policy
        from app.false_positives import purge_false_positives_by_policy
        # Clips copied over after the folder was changed. Not part of the
        # retention policy: it must also run with Auto Purge off.
        try:
            state.database.relink_moved_recordings()
        except Exception:
            _logger.warning('Looking for moved recordings failed', exc_info=True)
        try:
            purge_recordings_by_policy()
        except Exception:
            _logger.warning('Periodic recording retention failed', exc_info=True)
        try:
            clean_up_backup_files()
        except Exception:
            _logger.warning('Backup file clean-up failed', exc_info=True)
        try:
            purge_false_positives_by_policy()
        except Exception:
            _logger.warning('Periodic false-positive purge failed', exc_info=True)
        # Expired sessions, old login attempts, camera-log rows and the
        # face-recognition retention purges. Each step is best effort.
        if state.auth is not None:
            state.auth.cleanup_expired_sessions()

    state.database.start_maintenance(callback=_run_periodic_retention)
    apply_sound_settings()
    tunnel_manager = state.cloudflare_tunnel_manager
    if tunnel_manager is not None and tunnel_manager.autostart:
        try:
            tunnel_manager.start()
        except Exception as exc:  # noqa: BLE001 - the tunnel is optional; the LAN service still starts
            _logger.warning('Cloudflare Tunnel startup failed; LAN service remains available: %s', exc)
    try:
        yield
    finally:
        stop_alert_outbox_worker()
        stop_false_positive_checker()
        stop_backup_scheduler()
        stop_live_alert_monitor()
        stop_profile_monitor()
        stop_sound_monitor()
        state.recording_service.stop_prebuffer_workers()
        state.recording_service.stop_all_continuous_recordings()
        # All pool submitters are stopped. Shut bounded pools before database
        # teardown, allowing active deliveries a brief completion window and
        # abandoning any excess queue safely.
        shutdown_pools(timeout=POSTPROCESS_SHUTDOWN_TIMEOUT_SECONDS)
        if state.database is not None:
            state.database.stop_maintenance()
        if state.cloudflare_tunnel_manager is not None:
            state.cloudflare_tunnel_manager.stop()


# No /docs or /redoc: FastAPI's API browsers run scripts from a public CDN, and
# on this origin those could do anything the signed-in user can.
app = FastAPI(title='Daygle AI Camera', lifespan=app_lifespan, docs_url=None, redoc_url=None)


@app.exception_handler(json.JSONDecodeError)
async def _malformed_json_body(_request, _exc: json.JSONDecodeError):
    # ``await request.json()`` raises JSONDecodeError on a malformed body;
    # without this handler every JSON route answered that client error with
    # an HTTP 500 (and an error-level traceback in the application log).
    return JSONResponse({'detail': 'Request body must be valid JSON.'}, status_code=400)


BASE_DIR = Path(__file__).resolve().parent.parent
static_dir = BASE_DIR / 'web'
if static_dir.exists():
    app.mount('/static', StaticFiles(directory=static_dir), name='static')

from app.api.sound_router import router as sound_router
app.include_router(sound_router)
from app.api.settings_ai_router import router as settings_ai_router
app.include_router(settings_ai_router)
from app.api.settings_face_recognition_router import router as settings_face_recognition_router
app.include_router(settings_face_recognition_router)
from app.api.persons_router import router as persons_router
app.include_router(persons_router)
from app.api.face_detection_rules_router import router as face_detection_rules_router
app.include_router(face_detection_rules_router)
from app.api.unknown_faces_router import router as unknown_faces_router
app.include_router(unknown_faces_router)
from app.api.objects_router import router as objects_router
app.include_router(objects_router)
from app.api.label_groups_router import router as label_groups_router
app.include_router(label_groups_router)
from app.api.recordings_router import router as recordings_router
app.include_router(recordings_router)
from app.api.cameras_router import router as cameras_router
app.include_router(cameras_router)
from app.api.camera_models_router import router as camera_models_router
app.include_router(camera_models_router)
from app.api.events_router import router as events_router
app.include_router(events_router)
from app.api.snapshots_router import router as snapshots_router
app.include_router(snapshots_router)
from app.api.alerts_router import router as alerts_router
app.include_router(alerts_router)
from app.api.users_router import router as users_router
app.include_router(users_router)
from app.api.alert_email_router import router as alert_email_router
app.include_router(alert_email_router)
from app.api.alert_push_router import router as alert_push_router
app.include_router(alert_push_router)
from app.api.alert_outbox_router import router as alert_outbox_router
app.include_router(alert_outbox_router)
from app.api.ai_verification_router import router as ai_verification_router
app.include_router(ai_verification_router)
from app.api.ollama_router import router as ollama_router
app.include_router(ollama_router)
from app.api.false_positives_router import router as false_positives_router
app.include_router(false_positives_router)
from app.api.camera_offline_router import router as camera_offline_router
app.include_router(camera_offline_router)
from app.api.status_router import router as status_router
app.include_router(status_router)
from app.api.settings_system_router import router as settings_system_router
app.include_router(settings_system_router)
from app.api.live_router import router as live_router
app.include_router(live_router)
from app.api.admin_router import router as admin_router
app.include_router(admin_router)
from app.api.camera_log_router import router as camera_log_router
app.include_router(camera_log_router)
from app.api.ai_log_router import router as ai_log_router
app.include_router(ai_log_router)
from app.api.app_log_router import router as app_log_router
app.include_router(app_log_router)
from app.api.update_router import router as update_router
app.include_router(update_router)
from app.api.utility_router import router as utility_router
app.include_router(utility_router)
from app.api.web_router import router as web_router
app.include_router(web_router)
from app.api.auth_router import router as auth_router
app.include_router(auth_router)
from app.middleware import authentication_middleware, app_navigation_middleware
app.middleware('http')(authentication_middleware)
app.middleware('http')(app_navigation_middleware)

if __name__ == '__main__':
    from app.server import main as run_server
    run_server()
