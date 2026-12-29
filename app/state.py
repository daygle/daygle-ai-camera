"""Application-scoped singleton and shared-state registry.

All modules that need access to runtime singletons, shared thread-safe state,
or compile-time constants without pulling in ``app.main`` import this module
directly.

Rules:
- No imports from other ``app.*`` modules, with one deliberate exception: the
  leaf module ``app.motion_object_priority`` at the bottom of this file. It
  imports only the standard library (no ``app.*``), so it cannot close an
  import cycle back into this registry. Everything else stays stdlib-only.
- Module-level declarations only; no functions, apart from the small
  runtime-delete token helpers at the end.
- Singletons are set to ``None`` here and populated by ``app.main`` after
  each object is constructed.
"""
from __future__ import annotations

import hmac
import secrets
import threading
import time
from typing import Any

# ---------------------------------------------------------------------------
# Compile-time constants (pure values; safe to import at module top-level)
# ---------------------------------------------------------------------------

# Motion-detection frame geometry and thresholds (used as function default-arg
# values in app.zone_detection and app.detection_state at import time).
_MOTION_FRAME_W: int = 320
_MOTION_FRAME_H: int = 240
_MOTION_PIXEL_THRESHOLD: int = 30
_MOTION_GATE_FRACTION: float = 0.005
_MOTION_SCALE_FRACTION: float = 0.03
_MOTION_BACKGROUND_ALPHA: float = 0.05
# Motion background engine. ``mog2`` is the default OpenCV Gaussian-mixture
# background subtractor (handles gradual light changes, swaying foliage, and
# shadow rejection); ``diff`` selects the single-frame adaptive-diff engine
# (also used automatically when the OpenCV build lacks MOG2).
_MOTION_ALGORITHM: str = 'mog2'
# Morphological open+close on the foreground mask to erase isolated sensor
# noise (a major false-positive source on IR/night cameras) and consolidate
# motion into coherent blobs.
_MOTION_DENOISE: bool = True
# MOG2 shadow rejection: cast shadows are classified separately and dropped so
# a moving shadow does not register as motion. Tri-state: 'on' (default) always
# rejects shadows, 'off' never does, 'auto' rejects them only while the scene is
# bright (day) and disables rejection when the frame goes dark (night/IR), where
# a genuine subject is otherwise easily misread as a shadow and dropped. A bool
# (True/False) is also accepted as on/off.
_MOTION_SHADOW_SUPPRESSION: str = 'on'
# Mean-brightness threshold (0-255) below which 'auto' shadow suppression treats
# the scene as night and stops rejecting shadows.
_MOTION_NIGHT_BRIGHTNESS: float = 50.0
# MOG2 history length (number of recent frames the mixture model blends). Not
# operator-exposed; the per-frame learning rate is driven by background_alpha.
_MOTION_MOG2_HISTORY: int = 250
# A single frame changing >= 50% is treated as a camera-wide transition
# (exposure jump / IR cut / reconnect) ONLY once it has persisted for this many
# consecutive analyzed frames. A large moving object (a car sweeping close past
# the camera) also changes >= 50% but is transient - a frame or two - and must
# be reported as motion, not suppressed. A genuine light change persists, so it
# still reseeds the background after this short delay.
_MOTION_SCENE_RESET_FRAMES: int = 4

# Middleware / auth constants (moved from app.main so app.middleware can
# import them at module top-level without a circular import).
PUBLIC_PREFIXES: tuple[str, ...] = ('/static/',)
# '/healthz' is the unauthenticated liveness probe for systemd timers,
# uptime monitors, and the Docker HEALTHCHECK; it must stay free of session
# and admin gating (see tests/test_healthz.py and docs/operations.md).
PUBLIC_PATHS: frozenset[str] = frozenset({'/favicon.ico', '/healthz', '/login', '/setup'})
ADMIN_PATHS: frozenset[str] = frozenset({
    '/models', '/models/faces', '/models/cameras', '/models/sound', '/models/settings',
    '/ai', '/cameras', '/settings', '/alerts', '/system',
    '/users', '/zones', '/detection', '/detection/sounds', '/detection/faces',
    '/audit', '/camera-log', '/application-log', '/ai-log',
})
MUTATING_METHODS: frozenset[str] = frozenset({'POST', 'PUT', 'PATCH', 'DELETE'})

# ---------------------------------------------------------------------------
# Lifespan-initialized singletons (None until app.main populates them)
# ---------------------------------------------------------------------------

database: Any = None        # EventDatabase instance
auth: Any = None            # AuthService instance
recording_service: Any = None  # RecordingService instance
detector: Any = None        # AI detector (OnnxDetector or stub)
last_detector_error: str | None = None
cloudflare_tunnel_manager: Any = None  # CloudflareTunnelManager, initialized at startup


# ---------------------------------------------------------------------------
# Startup-initialized config snapshots (populated by app.main at module load)
# ---------------------------------------------------------------------------

config: dict = {}           # on-disk YAML config; static after startup
auth_config: dict = {}      # pre-stripped snapshot of config['auth']

# ---------------------------------------------------------------------------
# Camera runtime state (reassigned via app.camera_lifecycle.apply_cameras_settings)
# ---------------------------------------------------------------------------

camera: Any = None          # active camera instance (first camera, or None)
cameras_config: list = []
camera_config: dict = {}
camera_instances: dict = {}
_camera_instances_lock: threading.Lock = threading.Lock()
# Serializes the read-validate-persist sections of every cameras-config DB
# writer: the bulk/single settings API handlers, the model/label-group routers,
# and the 30s profile monitor's automation persist. Without it the monitor can
# persist a stale whole-list snapshot over a concurrent API edit (last writer
# wins resurrects a reverted edit, or re-adds a camera the API just changed).
#
# Callers hold this across the persist AND the following
# ``apply_cameras_settings`` call, so the apply is part of the same serialized
# write. That is safe because the lock order is one-way:
# ``_cameras_config_write_lock`` -> ``_apply_settings_lock``. Neither
# ``apply_cameras_settings`` nor ``apply_storage_and_recording_settings`` ever
# acquires this lock, so no thread can take them in the reverse order.
# It stays a plain Lock (not RLock) so a re-entrant acquire from inside a
# writer -- which would mean a writer calling another writer -- deadlocks
# loudly here instead of silently nesting.
_cameras_config_write_lock: threading.Lock = threading.Lock()
_camera_profile_status_lock: threading.Lock = threading.Lock()
_camera_profile_status: dict = {}
_camera_profile_monitor_stop: threading.Event = threading.Event()
_camera_profile_monitor_thread: threading.Thread | None = None

# ---------------------------------------------------------------------------
# Live-detection shared state (locks + associated dicts)
# ---------------------------------------------------------------------------

live_detection_history_lock: threading.Lock = threading.Lock()
live_detection_history: dict = {}

# Rolling per-camera window of the object labels seen in each recent detection
# cycle, used by the temporal N-of-M confirmation gate
# (``app.detection_state.confirm_object_detections``). Kept separate from
# ``live_detection_history`` (which feeds recording-playback overlays) so the
# confirmation window can size itself independently.
live_detection_confirm_lock: threading.Lock = threading.Lock()
live_detection_confirm_history: dict = {}

live_detection_status_lock: threading.Lock = threading.Lock()
live_detection_status: dict = {}

# Per-camera presence of what has already raised an event (``app.event_presence``):
# camera_id -> key ('cat', 'person:<id>', 'unknown-face:<rule>') -> entry with
# the most objects of that key seen together, when one was last seen, and the
# recording it belongs to.
live_event_presence_lock: threading.Lock = threading.Lock()
live_event_presence: dict = {}

live_detection_retry_after: dict = {}
live_detection_failure_count: dict = {}
_live_backoff_lock: threading.Lock = threading.Lock()

live_detection_worker_lock: threading.Lock = threading.Lock()
active_live_detection_cameras: set = set()
live_detection_last_checked: dict = {}
# Last epoch second the SECONDARY face pass actually ran for a camera. Kept
# apart from ``live_detection_last_checked`` (the object-detection cadence) so
# the two can run at different rates: object detection stays at the configured
# detection interval while face inference is throttled by
# ``face_detection_interval_seconds``. Only written when the pass really runs,
# so a camera with no face consumers stays eligible for its next check.
face_detection_last_checked: dict = {}

# Central live-inference scheduler (app.inference_scheduler.LiveInferenceScheduler
# or None). Every camera detection cycle -- background monitor and Live-page
# foreground alike -- is admitted through it, so a camera keeps at most one job
# waiting, the newest request wins, and the detector's inference concurrency is
# applied at one place instead of by N threads blocking on its semaphore.
# Built lazily by app.live_monitor.get_live_inference_scheduler().
live_inference_scheduler: Any = None

live_alert_monitor_stop: threading.Event = threading.Event()
live_alert_monitor_thread: threading.Thread | None = None

_periodic_scan_last_ts: dict = {}

# ---------------------------------------------------------------------------
# Frame-motion shared state
# ---------------------------------------------------------------------------

# Frame processing uses striped camera locks so independent cameras need not
# serialize behind one OpenCV subtractor call.
_FRAME_MOTION_LOCK_STRIPES = 64
_frame_motion_locks: tuple[threading.Lock, ...] = tuple(
    threading.Lock() for _ in range(_FRAME_MOTION_LOCK_STRIPES)
)
_frame_motion_prev: dict = {}
# Last analyzed thumbnail per camera. Comparing consecutive thumbnails catches
# moving subjects that occupy too few pixels to clear the adaptive-background
# gate on any single sample (especially when the ingest repeats a frame).
_frame_motion_last_frame: dict = {}
# The thumbnail analyzed before that one.
_frame_motion_earlier_frame: dict = {}
# Per camera: (FFmpeg process start, first analyzed frame capture time).
_frame_motion_ingest_window: dict[str, tuple[float, float]] = {}
# Full-resolution grayscale predecessor used to recover thin/high-frequency
# movement (tree leaves, wires, distant limbs) lost by thumbnail resizing.
_frame_motion_last_gray: dict = {}
_frame_motion_error_cameras: set = set()
# Per-camera OpenCV MOG2 background subtractor + the geometry/params it was
# built with (so a live frame-size or threshold change rebuilds it). Each camera
# is protected by its deterministic striped lock from app/detection_state.py.
# codeql[py/unused-global-variable]
_frame_motion_mog2: dict = {}
# codeql[py/unused-global-variable]
_frame_motion_mog2_meta: dict = {}
# Per-camera count of consecutive frames whose change was >= 50%. Used to tell a
# transient large moving object (a passing car) from a sustained camera-wide
# scene change; see ``_MOTION_SCENE_RESET_FRAMES``.
# codeql[py/unused-global-variable]
_frame_motion_scene_streak: dict = {}
# Per-camera shadow-inclusive MOG2 mask for the frame just measured, set only
# when shadow suppression is on (see ``shadow_inclusive_motion_mask``).
# codeql[py/unused-global-variable]
_frame_motion_shadow_mask: dict = {}
# Animals lately seen moving, per camera (see app.settled_animals).
_animal_visits: dict = {}
# PTZ / camera-motion state. ``command_until`` covers movement initiated by the
# application; ``auto_until`` is refreshed by the frame-wide motion heuristic so
# cameras that auto-track independently of the application are covered too.
_camera_motion_lock: threading.Lock = threading.Lock()
_camera_motion_state: dict = {}
# Per-camera lightweight IoU object-tracker state (app/object_tracking.py):
# {camera_id: {'tracks': [...], 'next_id': int}}. Gives each detected object a
# stable track id across detection cycles.
_object_tracks_lock: threading.Lock = threading.Lock()
# codeql[py/unused-global-variable]
_object_tracks: dict = {}
# Consecutive per-zone motion evidence used by the live alert monitor. A zone
# must be present in two analyzed frames before motion can create an event or
# recording, which filters one-frame stream/exposure artifacts.
_motion_confirm_lock: threading.Lock = threading.Lock()
# Read/written from app/detection_state.py and app/live_monitor.py via
# ``_state._motion_confirm_streaks``; CodeQL's unused-global-variable query
# does not track these cross-module attribute accesses.
# codeql[py/unused-global-variable]
_motion_confirm_streaks: dict = {}

# Object priority over motion across cycles (headlights before the car, glow
# after it). Self-locking; see app.motion_object_priority.
from app.motion_object_priority import MotionObjectArbiter  # noqa: E402

motion_object_arbiter = MotionObjectArbiter()
# Per-camera still-dwell streaks (app/object_settings.py):
# {camera_id: {label: {'still_since': epoch_seconds, 'alerted': bool}}}. The
# "still for N minutes" alert watches how long a label has been detected
# continuously still; streaks are dropped when the subject moves or vanishes.
_still_dwell_lock: threading.Lock = threading.Lock()
# codeql[py/unused-global-variable]
_still_dwell: dict = {}

# ---------------------------------------------------------------------------
# Active RTSP recordings
# ---------------------------------------------------------------------------

active_rtsp_recordings_lock: threading.Lock = threading.Lock()
active_rtsp_recordings: dict = {}
# Wall-clock end timestamp of the last completed RTSP event capture per camera,
# guarded by ``active_rtsp_recordings_lock``. Used to clamp a new clip's pre-roll
# so it does not re-capture footage the previous clip already holds (see
# ``recording_extension.start_rtsp_recording_capture``). In-memory only: after a
# restart the rolling prebuffer is empty too, so there is nothing to overlap.
last_rtsp_capture_end: dict = {}
# Whether that last completed capture ended at its Max Clip Duration ceiling,
# per camera, under the same lock. A debounced detection may roll over into a
# follow-on clip when the previous one was cut at the ceiling; after a clip that
# ended normally (its post-roll ran out) the cooldown applies as usual.
last_rtsp_capture_capped: dict = {}

# ---------------------------------------------------------------------------
# Camera health shared state
# ---------------------------------------------------------------------------

_camera_health_lock: threading.Lock = threading.Lock()
_camera_health_state: dict = {}

# ---------------------------------------------------------------------------
# Sound-monitor shared state
# ---------------------------------------------------------------------------

_sound_detectors: dict = {}
_sound_detectors_lock: threading.Lock = threading.Lock()
_sound_statuses: dict = {}
_sound_statuses_lock: threading.Lock = threading.Lock()

# ---------------------------------------------------------------------------
# Alert / storage singletons (assigned at module load by app.main)
# ---------------------------------------------------------------------------

alerts: Any = None      # AlertEngine instance
storage: Any = None     # Storage instance

# ---------------------------------------------------------------------------
# Startup-registered callables (assigned by app.main after they are defined)
# ---------------------------------------------------------------------------

camera_event_recording_config: Any = None
apply_cameras_settings: Any = None
apply_storage_and_recording_settings: Any = None
reload_detector: Any = None

# Optional secondary face detector (OnnxYoloDetector or None). Built alongside
# ``detector`` so a COCO object model and a face model can run in parallel on
# the same frame; see app.detector.create_face_detector.
face_detector: Any = None
last_face_detector_error: str | None = None

# ---------------------------------------------------------------------------
# Settings-replacement lock (Bug 6)
# ---------------------------------------------------------------------------

# Serializes ``apply_storage_and_recording_settings`` and
# ``apply_cameras_settings`` (and any future settings-replacement path)
# so a concurrent settings change cannot prime an outgoing
# RecordingService while the swap is still teardown-then-publishing the
# new one. Both functions acquire this lock for the ENTIRE duration of
# their swap; only one of them can be inside the critical section at a
# time, so ``apply_sound_settings()`` -> ``prime_rtsp_prebuffer`` cannot
# interleave with ``_state.recording_service = NEW`` and start a fresh
# ffmpeg while the OLD service's workers are still alive.
_apply_settings_lock: threading.RLock = threading.RLock()

# ---------------------------------------------------------------------------
# In-flight update guard (used by update_router)
# ---------------------------------------------------------------------------

_update_in_progress: bool = False
_update_lock: threading.Lock = threading.Lock()

# ── Runtime-data two-step delete (M2 fix) token store ──────────────────
# Each admin who requests a preview of the
# ``DELETE /api/system/runtime-data`` wipe gets a fresh 256-bit token.
# The wipe endpoint refuses to run without ``?confirm=true`` AND a header
# echoing a recent, unconsumed token for the SAME user. Tokens expire
# after ``_RUNTIME_DELETE_TOKEN_TTL_SECONDS`` (currently 30s) and are
# pruned lazily on every issue/consume call. The in-memory store is
# bound to the process lifetime, so a service restart invalidates all
# outstanding tokens (acceptable for a defensive belt-and-braces UI
# affordance on a self-hosted service).

_RUNTIME_DELETE_TOKEN_TTL_SECONDS: float = 30.0
_runtime_delete_tokens: dict = {}
_runtime_delete_lock: threading.Lock = threading.Lock()


def _prune_expired_runtime_delete_tokens(now: float) -> None:
    """Drop expired delete-confirm tokens (caller holds ``_runtime_delete_lock``)."""
    for existing_user, (_, issued_at) in list(_runtime_delete_tokens.items()):
        if now - issued_at > _RUNTIME_DELETE_TOKEN_TTL_SECONDS:
            _runtime_delete_tokens.pop(existing_user, None)


def issue_runtime_delete_token(user_id: Any) -> str:
    """Mint a fresh delete-confirm token bound to ``user_id`` and stash it.

    Lazy-prunes any pre-existing tokens older than the TTL on the way
    in - defends against the dict from a single admin who never
    follows up with a confirm.
    """
    with _runtime_delete_lock:
        now = time.time()
        _prune_expired_runtime_delete_tokens(now)
        token = secrets.token_urlsafe(32)
        _runtime_delete_tokens[user_id] = (token, now)
        return token


def consume_runtime_delete_token(user_id: Any, presented_token: str) -> str | None:
    """Validate + consume a delete-confirm token.

    Returns ``None`` on success (token matched & removed). Returns a
    short error string on any kind of mismatch - the same generic
    message is used for missing / expired / wrong-owner to defeat
    timing-based / enumeration side channels. ``user_id`` is the
    resolved id from the *currently-authenticated* session, so a
    token issued to admin A cannot be redeemed by admin B even if
    the header leaks.
    """
    with _runtime_delete_lock:
        now = time.time()
        _prune_expired_runtime_delete_tokens(now)
        entry = _runtime_delete_tokens.pop(user_id, None)
        if entry is None:
            return 'Token not recognised; please request a new preview first.'
        stored_token, _issued_at = entry
        # Constant-time comparison: the token is a 256-bit secret, so compare
        # it the same way as the CSRF/session secrets rather than with ``!=``.
        # As bytes: ``compare_digest`` raises on non-ASCII strings.
        if not isinstance(presented_token, str) or not hmac.compare_digest(
            stored_token.encode('utf-8'), presented_token.encode('utf-8', 'surrogatepass'),
        ):
            return 'Token invalid or has already been used.'
        return None
