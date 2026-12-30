const liveEls = {
  frame: document.getElementById('liveFrame'),
  frameWrap: document.getElementById('liveFrameWrap'),
  status: document.getElementById('liveStatus'),
  pulse: document.getElementById('livePulse'),
  frameTitle: document.getElementById('liveFrameTitle'),
  cameraEmpty: document.getElementById('liveCameraEmpty'),
  streamDetailsCard: document.getElementById('streamDetailsCard'),
  streamDetailBackend: document.getElementById('streamDetailBackend'),
  streamDetailResolution: document.getElementById('streamDetailResolution'),
  streamDetailFps: document.getElementById('streamDetailFps'),
  streamDetailFpsLive: document.getElementById('streamDetailFpsLive'),
  streamDetailQueue: document.getElementById('streamDetailQueue'),
  detectionSubtitle: document.getElementById('liveDetectionSubtitle'),
  detectionStatus: document.getElementById('liveDetectionStatus'),
  detectionState: document.getElementById('liveDetectionState'),
  soundState: document.getElementById('liveSoundState'),
  soundStatus: document.getElementById('liveSoundStatus'),
  visionLane: document.getElementById('liveVisionLane'),
  visionBody: document.getElementById('liveVisionBody'),
  hearingBody: document.getElementById('liveHearingBody'),
  faceLane: document.getElementById('liveFaceLane'),
  faceState: document.getElementById('liveFaceState'),
  faceBody: document.getElementById('liveFaceBody'),
  faceStatus: document.getElementById('liveFaceStatus'),
  motionLane: document.getElementById('liveMotionLane'),
  motionState: document.getElementById('liveMotionState'),
  motionBar: document.getElementById('liveMotionBar'),
  motionValue: document.getElementById('liveMotionValue'),
  motionCaption: document.getElementById('liveMotionCaption'),
  motionFrame: document.getElementById('liveMotionFrame'),
  motionZones: document.getElementById('liveMotionZones'),
  monitorPill: document.getElementById('liveMonitorPill'),
  monitorPillText: document.getElementById('liveMonitorPillText'),
  liveAiTrackToggle: document.getElementById('liveAiTrackToggle'),
  liveAiTrackGroup: document.getElementById('liveAiTrackGroup'),
  liveAiTrackCanvas: document.getElementById('liveAiTrackCanvas'),
  livePtzToggle: document.getElementById('livePtzToggle'),
  livePtzToggleGroup: document.getElementById('livePtzToggleGroup'),
  cameraSelect: document.getElementById('cameraSelect'),
  cameraControlGroup: document.getElementById('cameraControlGroup'),
  cameraGrid: document.getElementById('cameraGrid'),
  // Zones-page drawing elements (null on live page - harmless)
  zoneOverlay: document.getElementById('zoneOverlay'),
  zoneList: document.getElementById('zoneList'),
  addZoneBtn: document.getElementById('addZoneBtn'),
  fullFrameZoneBtn: document.getElementById('fullFrameZoneBtn'),
};

// View mode: 'single' (one camera at a time) or 'all' (grid of every camera).
// Live-only; the zones page never enters 'all' mode.
let viewMode = 'single';

const pageMode = document.querySelector('[data-live-page]')?.dataset.livePage || 'live';
const isZonesPage = pageMode === 'zones';
const DEFAULT_SNAPSHOT_REFRESH_MS = 500;
const DEFAULT_DETECTION_STATUS_REFRESH_MS = 2000;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
const CLOSE_DRAFT_DISTANCE_PX = 20;
let refreshTimer;
let detectionStatusTimer;
// Blob URLs are used for the single-camera image so the browser can read the
// server's X-Frame-Timestamp response header; an <img src> request cannot expose
// response headers to JavaScript. Keep the previous URL alive until the new
// image has loaded so a refresh never produces a transient blank frame.
let liveFrameObjectUrl = '';
let liveFramePreviousObjectUrl = '';
let snapshotRefreshMs = DEFAULT_SNAPSHOT_REFRESH_MS;
let detectionStatusRefreshMs = DEFAULT_DETECTION_STATUS_REFRESH_MS;
// CSRF token is now shared via window.daygleAuth (set by loadAuth() via
// setApiAuth from web/utils.js), so there's no page-local `csrfToken`.
let cameras = [];
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
let availableLabels = [];
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
let labelGroupNames = [];
let selectedCamera = null;
// Whether the selected camera has motion zones (and so per-zone meters).
let selectedCameraHasMotionZones = false;
// Runtime stream metadata is populated from /api/status. Camera configuration
// may intentionally leave FPS on Auto, so never render the old 15 FPS fallback
// when the backend has a better source-rate value.
const cameraRuntimeFps = {};
// The stream's measured size per camera, or null while it is not known. The
// saved width and height are defaults, so they are never shown as the stream's.
const cameraRuntimeResolution = {};

let configuredLabels = null;
// Labels the server says the selected camera watches, from the latest status
// payload (``watched_labels``). The server resolves them with the matcher the
// alert engine uses, so umbrella group rules (a ``pet`` rule watches ``cat``),
// label aliases, alert-only rules and camera allow-lists all agree with what
// actually alerts and records. ``configuredLabels`` is only the fallback for an
// older server that does not send the list.
let serverWatchedLabels = null;

// On by default; users can opt out per-browser via the toggle. The overlay only
// replays the background monitor's detections (already computed server-side
// for alerts/recording), so it never runs its own inference and adds no
// detector load - just the detection-status JSON poll and canvas drawing.
let liveAiTrackEnabled = true;
let liveAiTrackDetections = null;
let liveAiTrackPrevDetections = null;
// Source-clock time (ms) of each detection sample. The server now sends the
// ingest file's capture timestamp with the status payload; using that instead
// of the API response arrival time is what keeps boxes attached to the frame
// actually visible. The fallback is performance.now() for older servers or
// direct-camera responses that do not carry a timestamp.
let liveAiTrackCaptureMs = 0;
let liveAiTrackPrevCaptureMs = 0;
let liveAiTrackUsesFrameTimestamp = false;
// Capture timestamp (seconds) of the image currently displayed: the source
// clock the RAF loop places boxes at.
let liveAiTrackFrameTimestamp = 0;
// updated_at of the last ingested sample without a frame timestamp, so polling
// faster than the monitor's detection interval does not re-ingest the same
// cycle (which would zero out the projection velocity).
let lastServerTrackUpdatedAt = null;
// How much older than the shown check an answer may be and still count as late.
const LIVE_AI_TRACK_LATE_ANSWER_MS = 5000;
// Boxes are fetched with each new picture, but no faster than this while PTZ
// control speeds the picture up: checks do not run any faster then.
const LIVE_BOXES_MIN_INTERVAL_MS = 400;
let liveBoxesRequestedAt = -Infinity;
let liveBoxesLoading = false;
let liveRafId = null;
// The status endpoint is polled every 2s by default, so allow projection over
// one full poll interval. A hard cap still prevents an old box from drifting
// indefinitely when inference or the status feed stalls.
const LIVE_AI_TRACK_MAX_LEAD_MS = 2500;
// Stop drawing once the monitor stops reporting (camera backoff, detector
// stalled) so the last box does not linger after the object has left. The
// window is a few monitor cycles wide; an empty cycle clears boxes sooner.
const LIVE_AI_TRACK_STALE_MS = 3000;

// api() is provided by web/utils.js (loaded before this script) - it reads
// the CSRF token from window.daygleAuth.csrfToken, sets Content-Type
// application/json on JSON-bodied requests, and handles 401 redirects so
// every page shares identical auth and error semantics.

// Build the live overlay's label allow-list from the SELECTED camera's own
// object rules only. Scoping per camera prevents a label configured on one
// camera (e.g. a "car" rule on Front Yard) from surfacing detections on a
// different camera's live view, where the server still reports every class the
// shared detector found. Rebuilt whenever the selected camera changes.
function rebuildConfiguredLabels() {
  if (!selectedCamera) {
    configuredLabels = null;
    return;
  }
  const labels = new Map([['motion', 0.45]]);
  const setMin = (label, conf) => {
    if (!label) return;
    if (!labels.has(label) || conf < labels.get(label)) labels.set(label, conf);
  };
  for (const zone of (selectedCamera?.detection?.zones || [])) {
    for (const rule of (zone?.object_rules || [])) {
      // Delivery lives on the rule's alert schedules; the rule-level flags are
      // the legacy shape, still honoured for older saved configs.
      const delivers = rule.email_enabled === true || rule.push_enabled === true
        || (rule.alert_schedules || []).some((s) => s?.email_enabled === true || s?.push_enabled === true);
      if (rule.enabled !== false && (delivers || rule.record_on_detect !== false)) {
        const label = String(rule.label || '').trim().toLowerCase();
        setMin(label, Number(rule.min_confidence ?? 0.5));
      }
    }
  }
  configuredLabels = labels;
}

// Whether a detected label belongs on the live view (boxes and Vision chips).
function liveLabelWatched(label) {
  const key = String(label || '').trim().toLowerCase();
  if (key === 'motion') return true;
  if (serverWatchedLabels) return serverWatchedLabels.has(key);
  return !configuredLabels || configuredLabels.has(key);
}

function clearLiveOverlay() {
  if (!liveEls.liveAiTrackCanvas) return;
  const ctx = liveEls.liveAiTrackCanvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, liveEls.liveAiTrackCanvas.width, liveEls.liveAiTrackCanvas.height);
}

function drawLiveOverlay() {
  if (!liveEls.liveAiTrackCanvas || !liveEls.frame) return;
  resizeOverlayCanvas(liveEls.liveAiTrackCanvas, liveEls.frame);
  const ctx = liveEls.liveAiTrackCanvas.getContext('2d');
  if (!ctx) return;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.clearRect(0, 0, liveEls.liveAiTrackCanvas.width, liveEls.liveAiTrackCanvas.height);
  if (!liveAiTrackEnabled || !liveAiTrackDetections?.length) return;

  // The image response includes the exact ingest-file capture timestamp. Use
  // that source clock for both staleness and projection. The picture is a
  // still JPEG replaced every snapshot refresh, so boxes are placed at the
  // moment THAT frame was captured: advancing the clock while the same frame
  // stays on screen slid every moving box ahead of the frozen picture, then
  // snapped it back when the next frame loaded. Falling back to the browser
  // monotonic clock preserves behaviour against older servers (and never
  // compares an epoch timestamp with performance.now()).
  const sourceNowMs = liveAiTrackUsesFrameTimestamp && liveAiTrackFrameTimestamp > 0
    ? liveAiTrackFrameTimestamp * 1000
    : performance.now();

  // Drop boxes whose source sample has gone stale (slow/stalled inference) so the
  // overlay clears instead of trailing the object after it has left the frame.
  if (liveAiTrackCaptureMs > 0 && sourceNowMs - liveAiTrackCaptureMs > LIVE_AI_TRACK_STALE_MS) {
    liveAiTrackDetections = null;
    liveAiTrackPrevDetections = null;
    return;
  }

  let detections = liveAiTrackDetections;
  if (liveAiTrackPrevDetections && liveAiTrackPrevCaptureMs > 0) {
    detections = projectDetections(
      liveAiTrackPrevDetections,
      liveAiTrackDetections,
      liveAiTrackPrevCaptureMs,
      liveAiTrackCaptureMs,
      sourceNowMs,
      LIVE_AI_TRACK_MAX_LEAD_MS,
    );
  }

  detections = detections.filter((d) => liveLabelWatched(d.label));
  drawDetectionBoxesOnCanvas(liveEls.liveAiTrackCanvas, detections, liveEls.frame);
}

function startLiveRaf() {
  if (liveRafId !== null) return;
  function loop() {
    if (!liveAiTrackEnabled || isAllCameraMode()) {
      liveRafId = null;
      return;
    }
    drawLiveOverlay();
    liveRafId = requestAnimationFrame(loop);
  }
  liveRafId = requestAnimationFrame(loop);
}

function stopLiveRaf() {
  if (liveRafId !== null) {
    cancelAnimationFrame(liveRafId);
    liveRafId = null;
  }
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
function cameraDetection() {
  selectedCamera.detection ||= { zones: [] };
  selectedCamera.detection.zones ||= [];
  return selectedCamera.detection;
}

function clamp(value, min = 0, max = 1) {
  return Math.max(min, Math.min(max, value));
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
function normalizePoint(point) {
  return { x: clamp(Number(point?.x) || 0), y: clamp(Number(point?.y) || 0) };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts (zones page script)
function roundCoord(value) {
  return Math.round(clamp(value) * 10000) / 10000;
}

function snapshotUrl(camera = selectedCamera, width = 0) {
  const cameraId = encodeURIComponent(camera?.id || '');
  const size = width ? `&width=${width}` : '';
  return `/api/live/snapshot?camera_id=${cameraId}${size}&t=${Date.now()}`;
}

// Grid tiles only need a frame as wide as they are drawn. Rounded up to a
// step so every tile of one size shares the server's cached downscale.
const GRID_FRAME_WIDTH_STEP = 320;
const GRID_FRAME_STALL_MS = 10000;

function gridFrameWidth(image) {
  const drawn = (image.clientWidth || 0) * (window.devicePixelRatio || 1);
  if (!drawn) return GRID_FRAME_WIDTH_STEP * 2;
  return Math.min(3840, Math.max(GRID_FRAME_WIDTH_STEP, Math.ceil(drawn / GRID_FRAME_WIDTH_STEP) * GRID_FRAME_WIDTH_STEP));
}

function isAllCameraMode() {
  return pageMode === 'live' && viewMode === 'all';
}

async function refreshFrame() {
  if (!selectedCamera || document.hidden) return;
  if (isAllCameraMode()) {
    renderCameraGridFrames();
    return;
  }
  if (selectedCamera.enabled === false) {
    liveEls.frame.removeAttribute('src');
    liveEls.status.textContent = 'Camera is switched off';
    markLiveOffline();
    return;
  }
  if (liveEls.frame.dataset.loading === 'true') return;
  liveEls.frame.dataset.loading = 'true';
  const requestedCamera = selectedCamera;
  // A request that never completes (half-open connection, stalled proxy) left
  // ``loading`` set forever, so every later tick bailed above and the picture
  // froze until a reload. Give up after the same stall window the grid tiles
  // use; the next tick then starts a fresh request.
  const controller = typeof AbortController === 'function' ? new AbortController() : null;
  const stallTimer = controller ? setTimeout(() => controller.abort(), GRID_FRAME_STALL_MS) : null;
  try {
    const response = await fetch(snapshotUrl(), {
      cache: 'no-store',
      credentials: 'same-origin',
      headers: { Accept: 'image/jpeg' },
      signal: controller?.signal,
    });
    if (!response.ok) throw new Error(`Snapshot request failed (${response.status})`);
    const frameTimestamp = Number(response.headers.get('X-Frame-Timestamp'));
    liveEls.frame.dataset.frameTimestamp = Number.isFinite(frameTimestamp) && frameTimestamp > 0
      ? String(frameTimestamp)
      : '';
    const blob = await response.blob();
    if (selectedCamera?.id !== requestedCamera?.id) {
      // Switched cameras mid-request: drop the old camera's frame rather than
      // flash it under the new camera's name. The next tick fetches the new one.
      liveEls.frame.dataset.loading = 'false';
      return;
    }
    const nextObjectUrl = URL.createObjectURL(blob);
    liveFramePreviousObjectUrl = liveFrameObjectUrl;
    liveFrameObjectUrl = nextObjectUrl;
    liveEls.frame.src = nextObjectUrl;
  } catch (error) {
    liveEls.frame.dataset.loading = 'false';
    if (!window.daygleAuth?.redirecting) {
      liveEls.status.textContent = error?.name === 'AbortError'
        ? 'Live footage is taking too long to load. Retrying...'
        : error.message;
      markLiveOffline();
    }
  } finally {
    if (stallTimer !== null) clearTimeout(stallTimer);
  }
}

function renderCameraGridFrames() {
  if (!liveEls.cameraGrid) return;
  liveEls.cameraGrid.querySelectorAll('img[data-camera-id]').forEach((image) => {
    // A tile still loading its last frame keeps it: replacing src would
    // abort that download, and on a slow link no frame would ever finish.
    // One stalled for GRID_FRAME_STALL_MS is given up on.
    const since = Number(image.dataset.loadingSince) || 0;
    if (since && Date.now() - since < GRID_FRAME_STALL_MS) return;
    const camera = cameras.find((item) => item.id === image.dataset.cameraId);
    if (camera?.enabled === false) return;
    image.dataset.loadingSince = String(Date.now());
    image.src = snapshotUrl(camera, gridFrameWidth(image));
  });
}

function settleGridFrame(event) {
  if (event.target instanceof HTMLImageElement && event.target.dataset.cameraId) {
    delete event.target.dataset.loadingSince;
  }
}

// load/error do not bubble: listen in the capture phase for every tile.
liveEls.cameraGrid?.addEventListener('load', settleGridFrame, true);
liveEls.cameraGrid?.addEventListener('error', settleGridFrame, true);

// True when the backend reports a live measured source rate (source
// 'detected') for this camera. Configured and fallback values are static
// metadata, so they render without the live pulse indicator.
function cameraFpsIsLive(camera) {
  const runtime = cameraRuntimeFps[camera?.id];
  const detectedFps = Number(runtime?.detected);
  return runtime?.source === 'detected' && Number.isFinite(detectedFps) && detectedFps > 0;
}

function cameraDisplayFps(camera) {
  const runtime = cameraRuntimeFps[camera?.id];
  const runtimeSource = runtime?.source;
  const detectedFps = Number(runtime?.detected);
  if (cameraFpsIsLive(camera)) return detectedFps;
  if (runtimeSource === 'configured') {
    const configuredFps = Number(runtime?.configured);
    if (Number.isFinite(configuredFps) && configuredFps > 0) return configuredFps;
  }
  // A fallback effective value is an internal buffer-drain default, not the
  // camera's source rate; never present it as hardware FPS. A configured value
  // is safe to show while the runtime probe is still warming up.
  const configuredFps = Number(camera?.fps);
  return Number.isFinite(configuredFps) && configuredFps > 0 ? configuredFps : null;
}

function noteCameraResolution(cameraId, streamStatus) {
  const { width, height } = streamStatus?.resolution || {};
  const detected = streamStatus?.resolution_source === 'detected' && width > 0 && height > 0;
  cameraRuntimeResolution[cameraId] = detected ? { width, height } : null;
}

function formatCameraResolution(camera, separator = '×') {
  const size = cameraRuntimeResolution[camera?.id];
  return size ? `${size.width}${separator}${size.height}` : 'Detecting resolution…';
}

function formatCameraFps(camera) {
  const fps = cameraDisplayFps(camera);
  if (fps == null) {
    return cameraRuntimeFps[camera?.id] ? 'Detecting FPS…' : 'FPS unavailable';
  }
  // A measured source rate is often fractional (e.g. 24.967 from ffprobe),
  // so pin it to one decimal - the trailing digit keeps a measured reading
  // visually distinct from a whole-number configured rate. Configured rates
  // are integers set by the operator, so they render as-is.
  if (cameraFpsIsLive(camera)) return `${fps.toFixed(1)} fps`;
  return `${Math.round(fps)} fps`;
}

function cameraTileMeta(camera) {
  if (camera.enabled === false) return 'Switched off';
  return `${formatCameraResolution(camera)} · ${formatCameraFps(camera)}`;
}

function renderCameraGrid() {
  if (!liveEls.cameraGrid) return;
  const existingIds = Array.from(liveEls.cameraGrid.querySelectorAll('img[data-camera-id]'))
    .map((image) => image.dataset.cameraId);
  if (existingIds.length === cameras.length
      && existingIds.every((id, index) => id === String(cameras[index].id))) {
    // Polls only change runtime resolution and FPS metadata: update tile text in place so
    // in-flight frames and the stalled-load guard keep their DOM nodes.
    liveEls.cameraGrid.querySelectorAll('.live-camera-tile').forEach((tile, index) => {
      const camera = cameras[index];
      const nameEl = tile.querySelector('.live-camera-tile-name');
      if (nameEl) nameEl.textContent = camera.name || camera.id;
      const metaEl = tile.querySelector('.live-camera-tile-meta');
      if (metaEl) metaEl.textContent = cameraTileMeta(camera);
    });
    renderCameraGridFrames();
    return;
  }
  liveEls.cameraGrid.innerHTML = cameras.map((camera) => {
    const off = camera.enabled === false;
    return `
      <article class="live-camera-tile">
        <div class="live-camera-tile-image">
          <img data-camera-id="${escapeHtml(camera.id)}" alt="${escapeHtml(camera.name || camera.id)} live footage"${off ? ' hidden' : ''} />
          <div class="live-status ${off ? 'live-status-offline' : 'live-status-online'}">${off ? 'OFF' : 'LIVE'}</div>
        </div>
        <div class="live-camera-tile-info">
          <div class="live-camera-tile-name">${escapeHtml(camera.name || camera.id)}</div>
          <div class="live-camera-tile-meta">${escapeHtml(cameraTileMeta(camera))}</div>
        </div>
      </article>
    `;
  }).join('');
  renderCameraGridFrames();
}

function syncViewMode() {
  const allMode = isAllCameraMode();
  // With no cameras the empty state owns the card: keep the black frame,
  // camera picker and stream details hidden whichever view is selected.
  const noCameras = cameras.length === 0;
  if (liveEls.frameWrap) liveEls.frameWrap.hidden = allMode || noCameras;
  if (liveEls.cameraGrid) liveEls.cameraGrid.hidden = !allMode || noCameras;
  if (liveEls.cameraControlGroup) liveEls.cameraControlGroup.hidden = allMode || noCameras;
  if (liveEls.liveAiTrackGroup) liveEls.liveAiTrackGroup.hidden = allMode || noCameras;
  if (liveEls.streamDetailsCard) liveEls.streamDetailsCard.hidden = allMode || noCameras;
  if (allMode) {
    clearLiveOverlay();
    renderCameraGrid();
  }
  restartDetectionStatusTimer();
  refreshDetectionStatus();
  updatePtzVisibility();
}

function updateFrameHeader(camera) {
  if (!camera) return;
  if (liveEls.frameTitle) {
    liveEls.frameTitle.textContent = camera.name || camera.id || 'Camera';
  }
  const backend = camera.backend === 'rtsp' ? 'RTSP' : 'ONVIF';
  const res = formatCameraResolution(camera, ' × ');
  const fps = formatCameraFps(camera);
  if (liveEls.streamDetailBackend) liveEls.streamDetailBackend.textContent = backend;
  if (liveEls.streamDetailResolution) liveEls.streamDetailResolution.textContent = res;
  if (liveEls.streamDetailFps) liveEls.streamDetailFps.textContent = fps;
  // Toggle the live-measured pulse indicator: visible only while the backend
  // reports a detected source rate, so a static configured value stays calm.
  const fpsIsLive = cameraFpsIsLive(camera);
  if (liveEls.streamDetailFps) liveEls.streamDetailFps.classList.toggle('fps-live', fpsIsLive);
  if (liveEls.streamDetailFpsLive) liveEls.streamDetailFpsLive.hidden = !fpsIsLive;
}

function updateEmptyState() {
  if (!liveEls.cameraEmpty) return;
  if (cameras.length === 0) {
    liveEls.cameraEmpty.hidden = false;
    if (liveEls.frameWrap) liveEls.frameWrap.hidden = true;
    if (liveEls.cameraGrid) liveEls.cameraGrid.hidden = true;
    if (liveEls.cameraControlGroup) liveEls.cameraControlGroup.hidden = true;
    if (liveEls.liveAiTrackGroup) liveEls.liveAiTrackGroup.hidden = true;
    if (liveEls.livePtzToggleGroup) liveEls.livePtzToggleGroup.hidden = true;
    if (liveEls.streamDetailsCard) liveEls.streamDetailsCard.hidden = true;
    const detectionCard = document.getElementById('liveDetectionCard');
    if (detectionCard) detectionCard.hidden = true;
    // Zones page: the whole editor needs a camera, so the empty state
    // replaces it rather than leaving a black canvas and live Draw buttons.
    const zonesLayout = document.getElementById('zonesLayout');
    if (zonesLayout) zonesLayout.hidden = true;
  } else {
    liveEls.cameraEmpty.hidden = true;
  }
}

// Summarise the sound detector's status the same way as objects: a persistent
// state chip (Listening / Heard / Sound Off), a list of heard-sound pills, and a
// diagnostic message explaining why a heard sound did or didn't alert.
function summarizeSoundStatus(soundStatus, soundEnabled) {
  if (!soundEnabled) {
    return { soundState: { label: 'Sound Off', state: 'disabled' }, soundChips: [], soundMessage: '' };
  }
  const soundChips = [];
  let heard = false;
  // A sound that fired within the last minute shows as a "Heard" pill.
  if (soundStatus && soundStatus.last_detected_at) {
    const ageMs = Date.now() - Date.parse(soundStatus.last_detected_at);
    if (ageMs < 60000) {
      soundChips.push({ label: soundStatus.last_class_label || soundStatus.last_class || 'sound', confidence: Number(soundStatus.last_confidence || 0) });
      heard = true;
    }
  }
  // The server explains the current listening snapshot: a sound heard below its
  // alert threshold, or one suppressed because its rule is still in cooldown -
  // the sound counterpart to the object "outside zones / in cooldown" message.
  let soundMessage = '';
  const reason = soundStatus && soundStatus.reason;
  if (reason && (reason.code === 'cooldown' || reason.code === 'below_threshold')) {
    const label = reason.class_label || reason.class || 'Sound';
    const conf = Math.round(Number(reason.confidence || 0) * 100);
    if (reason.code === 'cooldown') {
      const remain = Math.round(Number(reason.cooldown_remaining || 0));
      soundMessage = `${label} heard (${conf}%) - alert rule in cooldown${remain ? ` (${remain}s left)` : ''}.`;
    } else {
      const thr = Math.round(Number(reason.threshold || 0) * 100);
      soundMessage = `${label} heard (${conf}%) - below alert threshold (${thr}%).`;
    }
    // Surface the heard-but-not-alerted sound as a pill too (faint when it never
    // crossed the threshold), unless a fired "Heard" pill already covers it.
    if (!heard) {
      soundChips.push({ label, confidence: Number(reason.confidence || 0), isBelowThreshold: reason.code === 'below_threshold' });
    }
  }
  return {
    soundState: heard ? { label: 'Heard', state: 'detected' } : { label: 'Listening', state: 'idle' },
    soundChips,
    soundMessage,
  };
}

// Build a structured summary of the monitor's latest cycle so the renderer
// can split the visual into a state chip, per-label chips, and a status line.
function summarizeDetectionStatus(payload, soundStatus = null, soundEnabled = false) {
  const sound = summarizeSoundStatus(soundStatus, soundEnabled);
  if (!payload) {
    return {
      state: 'idle', stateLabel: 'Idle', chips: [], faceChips: [],
      faceEnabled: undefined, faceLoaded: false, ...sound,
      message: 'Live AI status unavailable.',
    };
  }

  // Build a highest-confidence map of detected labels (filtered to active rules).
  // Object confidence normally arrives on each detection, while the backend's
  // status map preserves it for transitions that only carry detected_labels.
  const confMap = new Map();
  const confidenceFor = (value) => {
    const numeric = Number(value);
    return Number.isFinite(numeric) ? Math.max(0, Math.min(1, numeric)) : null;
  };
  const confidenceHints = payload.detection_confidences || {};
  for (const d of (payload.detections || [])) {
    const label = String(d.label || '').trim().toLowerCase();
    const conf = confidenceFor(d.confidence) ?? confidenceFor(confidenceHints[label]);
    if (!label) continue;
    if (!liveLabelWatched(label)) continue;
    if (!confMap.has(label) || (conf != null && (confMap.get(label) == null || conf > confMap.get(label)))) {
      confMap.set(label, conf);
    }
  }
  for (const label of (payload.detected_labels || [])) {
    const l = String(label || '').trim().toLowerCase();
    const hinted = confidenceFor(confidenceHints[l]);
    if (l && liveLabelWatched(l)
      && (!confMap.has(l) || (hinted != null && (confMap.get(l) == null || hinted > confMap.get(l))))) {
      confMap.set(l, hinted);
    }
  }
  const chips = Array.from(confMap.entries())
    .sort((a, b) => b[1] - a[1])
    .map(([label, confidence]) => ({ label, confidence, isSound: false }));
  const labelStr = chips.length
    ? chips.map((c) => c.confidence != null ? `${sentenceCase(c.label)} (${Math.round(c.confidence * 100)}%)` : sentenceCase(c.label)).join(', ')
    : null;

  // Faces lane: the parallel face pass reports its detections mixed in with
  // the object detections, so pull ``face``-labelled ones out here and label
  // them with the recognised identity (or "Unknown face") instead of letting
  // them fall through the object-rule filter. Dedupe per identity, keeping the
  // best confidence, like the object chips do per label.
  const faceChips = [];
  {
    const bestFace = new Map();
    for (const d of (payload.detections || [])) {
      if (String(d.label || '').trim().toLowerCase() !== 'face') continue;
      const conf = confidenceFor(d.confidence) ?? confidenceFor(confidenceHints.face);
      const name = String(d.person_name || '').trim();
      const key = name || (d.recognized ? 'Unknown face' : 'Face');
      if (!bestFace.has(key) || (conf != null && (bestFace.get(key) == null || conf > bestFace.get(key)))) {
        bestFace.set(key, conf);
      }
    }
    for (const [key, conf] of bestFace.entries()) faceChips.push({ label: key, confidence: conf });
    faceChips.sort((a, b) => b.confidence - a.confidence);
  }
  const faceEnabled = typeof payload.face_enabled === 'boolean' ? payload.face_enabled : undefined;
  const faceLoaded = payload.face_model_loaded === true;

  const motionData = {
    motion_confidence: payload.motion_confidence,
    motion_fraction: payload.motion_fraction,
    motion_signal: payload.motion_signal,
    motion_zones: Array.isArray(payload.motion_zones) ? payload.motion_zones : null,
  };

  if (payload.state === 'alerted') {
    const alerts = (payload.triggered_alerts || []).map((a) => a.rule_name).join(', ') || 'unknown rule';
    const parts = [`Alert triggered - ${alerts}`];
    if (labelStr) parts.push(`detected ${labelStr}`);
    if (payload.object_reason?.code === 'below_threshold') {
      const threshold = confidenceFor(payload.object_reason.threshold);
      parts.push(`${sentenceCase(payload.object_reason.label || 'Object')} below alert threshold${threshold != null ? ` (${Math.round(threshold * 100)}%)` : ''}`);
    }
    if (payload.recording_state) parts.push(`recording ${payload.recording_state}${payload.recording_id ? ` #${payload.recording_id}` : ''}`);
    return {
      state: 'alerted', stateLabel: 'Alerted', chips, faceChips,
      faceEnabled, faceLoaded, ...sound, message: parts.join('; ') + '.', ...motionData,
    };
  }

  if (payload.state === 'checked') {
    if (!labelStr) {
      return {
        state: 'monitoring', stateLabel: 'Monitoring', chips, faceChips,
        faceEnabled, faceLoaded, ...sound, message: '', ...motionData,
      };
    }
    const reason = String(payload.reason || '');
    const objectReason = payload.object_reason;
    let suffix;
    if (objectReason?.code === 'below_threshold') {
      const threshold = confidenceFor(objectReason.threshold);
      suffix = `below alert threshold${threshold != null ? ` (${Math.round(threshold * 100)}%)` : ''}`;
    } else if (/nothing new in view/i.test(reason)) suffix = 'already in view (no new event)';
    else if (/no alert rule|no matching|no new alert/i.test(reason)) suffix = 'no matching alert rule';
    else if (/no detections matched/i.test(reason)) suffix = 'outside monitored zones';
    else suffix = reason || 'no alert triggered';
    return {
      state: 'detected', stateLabel: 'Detected', chips, faceChips,
      faceEnabled, faceLoaded, ...sound, message: `Detected ${labelStr} - ${suffix}.`, ...motionData,
    };
  }

  const fallback = String(payload.reason || payload.ai_error || 'waiting for frames');
  return {
    state: payload.state || 'idle',
    stateLabel: payload.state ? payload.state[0].toUpperCase() + payload.state.slice(1) : 'Idle',
    chips,
    faceChips,
    faceEnabled,
    faceLoaded,
    ...sound,
    message: `Live AI: ${payload.state || 'waiting'} - ${fallback}`,
    ...motionData,
  };
}

// Sentence case for text shown in the Vision/Hearing lanes: only the first
// letter is capitalised, so multi-word detection labels read "Traffic light"
// rather than the Title Case "Traffic Light".
function sentenceCase(value) {
  const s = String(value || '').replace(/[-_]+/g, ' ').trim();
  return s ? s.charAt(0).toUpperCase() + s.slice(1) : '';
}

// Build one "detected item" row for a sense lane: label, a confidence meter,
// and the percent. Labels without a score (e.g. an un-enriched
// `detected_labels` fallback) show the label alone with no meter.
function detectionRowHtml(label, confidence, { faint = false, alerted = false } = {}) {
  const numericConfidence = Number(confidence);
  const conf = Number.isFinite(numericConfidence) ? Math.max(0, Math.min(1, numericConfidence)) : null;
  const hasPct = conf != null;
  const pct = Math.round((conf || 0) * 100);
  const classes = 'sense-det' + (faint ? ' sense-det-faint' : '') + (alerted ? ' sense-det-alert' : '');
  const pctHtml = hasPct ? `<span class="sense-det-pct">${pct}%</span>` : '';
  const meterHtml = hasPct ? `<span class="sense-meter"><i style="width:${pct}%"></i></span>` : '';
  return `<div class="${classes}">`
    + `<span class="sense-det-label">${escapeHtml(sentenceCase(label))}</span>`
    + pctHtml + meterHtml
    + '</div>';
}

// Empty-lane placeholder. `tick` shows the affirmative green check and is used
// ONLY for a confirmed all-clear; every other empty state gets a neutral line.
function senseEmptyHtml(text, { tick = false } = {}) {
  const tickHtml = tick ? '<span class="sense-empty-tick">✓</span>' : '';
  return `<div class="sense-empty">${tickHtml}${escapeHtml(text)}</div>`;
}

function renderDetectionStatus(summary) {
  const objChips = summary.chips || [];
  const soundState = summary.soundState || { label: 'Listening', state: 'idle' };
  const soundChips = summary.soundChips || [];
  const alerted = summary.state === 'alerted';

  // Keep the card subtitle explanatory only. Current detections belong in the
  // dedicated Vision and Hearing lanes below, so repeating them here makes the
  // status card feel duplicated whenever an item is detected.
  if (liveEls.detectionSubtitle) {
    liveEls.detectionSubtitle.textContent = 'What the AI is currently seeing, hearing, and recognizing on the live feed.';
  }

  // Monitor pill: a "live" affordance that dims when the status feed is down.
  if (liveEls.monitorPill) {
    const offline = summary.state === 'error';
    liveEls.monitorPill.classList.toggle('is-offline', offline);
    if (liveEls.monitorPillText) liveEls.monitorPillText.textContent = offline ? 'Paused' : 'Live';
  }

  // ── Vision lane ──────────────────────────────────────────────
  if (liveEls.visionLane) liveEls.visionLane.classList.toggle('sense-lane-alerted', alerted);
  if (liveEls.detectionState) {
    liveEls.detectionState.textContent = summary.stateLabel || 'Monitoring';
    liveEls.detectionState.className = 'sense-badge ' + (
      alerted ? 'sense-badge-alert' :
      summary.state === 'detected' ? 'sense-badge-detected' :
      summary.state === 'error' ? 'sense-badge-alert' :
      'sense-badge-idle'
    );
  }
  if (liveEls.visionBody) {
    if (objChips.length) {
      liveEls.visionBody.innerHTML = objChips.map((c) => detectionRowHtml(c.label, c.confidence, { alerted })).join('');
    } else if (summary.state === 'monitoring') {
      // Confirmed empty check - the only case that earns the affirmative "Clear".
      liveEls.visionBody.innerHTML = senseEmptyHtml('Clear', { tick: true });
    } else if (summary.state === 'waiting') {
      liveEls.visionBody.innerHTML = senseEmptyHtml('Waiting for first detection…');
    } else if (summary.state === 'skipped' || summary.state === 'error') {
      liveEls.visionBody.innerHTML = senseEmptyHtml('Detection unavailable');
    } else {
      // idle / all-cameras / no payload: don't assert anything about the frame.
      liveEls.visionBody.innerHTML = senseEmptyHtml('No detection data');
    }
  }

  // ── Hearing lane ─────────────────────────────────────────────
  // The inline all-cameras/error summaries carry no soundState, so the sound
  // status is genuinely unknown there - don't fall back to a "Listening" claim.
  const hasSound = !!summary.soundState;
  if (liveEls.soundState) {
    liveEls.soundState.textContent = hasSound ? soundState.label : '-';
    liveEls.soundState.className = 'sense-badge ' + (
      soundState.state === 'detected' ? 'sense-badge-heard' :
      soundState.state === 'disabled' ? 'sense-badge-off' :
      'sense-badge-idle'
    );
  }
  if (liveEls.hearingBody) {
    if (soundChips.length) {
      liveEls.hearingBody.innerHTML = soundChips.map((c) => detectionRowHtml(c.label, c.confidence, { faint: !!c.isBelowThreshold })).join('');
    } else if (!hasSound) {
      liveEls.hearingBody.innerHTML = senseEmptyHtml('Sound status unavailable');
    } else if (soundState.state === 'disabled') {
      liveEls.hearingBody.innerHTML = senseEmptyHtml('Sound detection disabled');
    } else {
      liveEls.hearingBody.innerHTML = senseEmptyHtml('Quiet', { tick: true });
    }
  }

  // Contextual status lines carry alert/diagnostic context only; each stays
  // hidden when it has nothing to say. Objects and sounds get their own line.
  if (liveEls.detectionStatus) {
    liveEls.detectionStatus.textContent = summary.message || '';
    liveEls.detectionStatus.hidden = !summary.message;
    liveEls.detectionStatus.classList.toggle('sense-lane-note-warn', alerted);
  }
  if (liveEls.soundStatus) {
    liveEls.soundStatus.textContent = summary.soundMessage || '';
    liveEls.soundStatus.hidden = !summary.soundMessage;
  }

  // ── Faces lane ──────────────────────────────────────────────
  // The parallel face pass contributes detections with identity annotations;
  // render them here. Unknown face state (synthetic all-cameras/error
  // summaries) mirrors the Hearing lane: '-' badge, no claim about the frame.
  const faceChips = summary.faceChips || [];
  const faceKnown = summary.faceEnabled != null;
  if (liveEls.faceLane) liveEls.faceLane.classList.toggle('sense-lane-alerted', faceChips.length > 0 && alerted);
  let faceStateText;
  let faceStateClass;
  let faceBodyHtml;
  if (faceChips.length) {
    faceStateText = 'Detected';
    faceStateClass = 'sense-badge-face';
    faceBodyHtml = faceChips.map((c) => detectionRowHtml(c.label, c.confidence, { alerted })).join('');
  } else if (!faceKnown) {
    faceStateText = '-';
    faceStateClass = 'sense-badge-idle';
    faceBodyHtml = senseEmptyHtml('Face status unavailable');
  } else if (!summary.faceEnabled) {
    faceStateText = 'Off';
    faceStateClass = 'sense-badge-off';
    faceBodyHtml = senseEmptyHtml('Face detection disabled');
  } else if (!summary.faceLoaded) {
    faceStateText = 'Off';
    faceStateClass = 'sense-badge-off';
    faceBodyHtml = senseEmptyHtml('Face model not loaded');
  } else {
    faceStateText = 'Monitoring';
    faceStateClass = 'sense-badge-idle';
    faceBodyHtml = senseEmptyHtml('No faces', { tick: true });
  }
  if (liveEls.faceState) {
    liveEls.faceState.textContent = faceStateText;
    liveEls.faceState.className = 'sense-badge ' + faceStateClass;
  }
  if (liveEls.faceBody) liveEls.faceBody.innerHTML = faceBodyHtml;

  // ── Motion lane ─────────────────────────────────────────────
  // With motion zones the lane shows one meter per zone, each in the units
  // its trigger is set in (the share of THAT zone's pixels that changed), so
  // "fill past the tick" really means the zone will fire. A camera without
  // motion zones falls back to the whole-frame changed-pixel bar.
  const motionZones = !isAllCameraMode() && Array.isArray(summary.motion_zones) ? summary.motion_zones : [];
  const motionFraction = summary.motion_fraction != null ? summary.motion_fraction : null;
  if (liveEls.motionZones) {
    liveEls.motionZones.hidden = motionZones.length === 0;
    liveEls.motionZones.innerHTML = motionZones.map((level) => motionZoneMeterHtml(level, { showState: motionZones.length > 1 })).join('');
  }
  if (liveEls.motionFrame) liveEls.motionFrame.hidden = motionZones.length > 0;
  if (liveEls.motionBar && motionZones.length === 0) {
    const barPct = motionFraction != null ? Math.min(1, motionFraction) * 100 : 0;
    liveEls.motionBar.style.width = barPct + '%';
    if (liveEls.motionValue) {
      liveEls.motionValue.textContent = motionFraction != null ? formatMotionShare(motionFraction) : '0%';
    }
  }
  if (liveEls.motionCaption) {
    const parts = [];
    if (motionFraction != null) parts.push(`Whole Frame: ${formatMotionShare(motionFraction)} Changed`);
    if (!isAllCameraMode() && motionZones.length === 0 && !selectedCameraHasMotionZones) {
      parts.push('No Motion Zones Configured');
    }
    liveEls.motionCaption.textContent = parts.join(' · ');
  }
  if (liveEls.motionState) {
    let motionState = 'quiet';
    if (motionZones.length) {
      motionState = overallMotionZoneState(motionZones);
    } else if (motionFraction != null && motionFraction >= MOTION_QUIET_FRACTION) {
      motionState = 'moving';
    }
    const badge = MOTION_ZONE_STATES[motionState];
    liveEls.motionState.textContent = badge.label;
    liveEls.motionState.className = 'sense-badge ' + badge.badge;
    liveEls.motionState.title = badge.help;
  }
}

// Feed the background monitor's object detections from a status payload into
// the overlay. Only cycles that actually ran inference ('checked'/'alerted')
// are trusted; 'error'/'skipped'/'waiting' leave the current boxes in place
// until the stale guard clears them.
function ingestServerTrackDetections(payload) {
  if (!liveAiTrackEnabled || !payload || !['checked', 'alerted'].includes(payload.state)) return;
  // The motion-only telemetry update is published before inference starts. Do
  // not let that transient empty sample clear the last good box while ONNX is
  // still running; the completed status update will arrive in the same cycle.
  if (payload.reason === 'Motion sample measured.') return;
  const frameTimestamp = Number(payload.frame_timestamp);
  const hasFrameTimestamp = Number.isFinite(frameTimestamp) && frameTimestamp > 0;
  if (hasFrameTimestamp && liveAiTrackUsesFrameTimestamp && liveAiTrackCaptureMs > 0) {
    // One check is served many times (the motion meter updates in between), and
    // two requests can answer out of order. Only a newer check moves the boxes;
    // a clock that was set back further than a late answer is accepted.
    const olderBy = liveAiTrackCaptureMs - frameTimestamp * 1000;
    if (olderBy >= 0 && olderBy < LIVE_AI_TRACK_LATE_ANSWER_MS) return;
  } else if (!hasFrameTimestamp && payload.updated_at && payload.updated_at === lastServerTrackUpdatedAt) {
    return;
  }
  lastServerTrackUpdatedAt = payload.updated_at || null;
  // Do not calculate a velocity between an epoch timestamp and performance.now():
  // the first sample on a new clock has no predecessor.
  const sameClock = liveAiTrackUsesFrameTimestamp === hasFrameTimestamp;
  liveAiTrackUsesFrameTimestamp = hasFrameTimestamp;
  liveAiTrackPrevDetections = sameClock ? liveAiTrackDetections : null;
  liveAiTrackPrevCaptureMs = sameClock ? liveAiTrackCaptureMs : 0;
  liveAiTrackDetections = (payload.detections || [])
    .filter((d) => d && d.box && !d.motion_event && String(d.label || '').trim().toLowerCase() !== 'motion')
    // track_id rides along so the overlay can show each object's stable
    // identity; motion_state shows the still/moving classification.
    .map((d) => ({ label: d.label, confidence: d.confidence, box: d.box, motion_state: d.motion_state, track_id: d.track_id }));
  liveAiTrackCaptureMs = hasFrameTimestamp ? frameTimestamp * 1000 : performance.now();
  drawLiveOverlay();
}

// The status card refreshes every couple of seconds, which is longer than a
// check takes, so the boxes would trail what is on screen. Ask for the latest
// ones with each new picture instead (one small request, never two at a time).
async function refreshLiveBoxes() {
  if (!liveEls.liveAiTrackCanvas || !liveAiTrackEnabled || liveBoxesLoading) return;
  if (document.hidden || !selectedCamera || isAllCameraMode()) return;
  const now = performance.now();
  if (now - liveBoxesRequestedAt < LIVE_BOXES_MIN_INTERVAL_MS) return;
  liveBoxesRequestedAt = now;
  liveBoxesLoading = true;
  const requestedCamera = selectedCamera;
  try {
    const payload = await api(`/api/live/detection-status?camera_id=${encodeURIComponent(requestedCamera.id)}`);
    if (selectedCamera?.id === requestedCamera.id && !isAllCameraMode()) ingestServerTrackDetections(payload);
  } catch {
    // The status card reports a server that does not answer.
  } finally {
    liveBoxesLoading = false;
  }
}

function detectionStatusInterval() {
  return detectionStatusRefreshMs;
}

function restartDetectionStatusTimer() {
  if (detectionStatusTimer) clearInterval(detectionStatusTimer);
  detectionStatusTimer = setInterval(refreshDetectionStatus, detectionStatusInterval());
}

async function refreshDetectionStatus() {
  if (!liveEls.detectionStatus) return;
  // Mirror refreshFrame: a backgrounded tab has nothing on screen to update
  // (the frame is paused and the browser has suspended the overlay RAF), so
  // skip the poll entirely instead of firing 3 requests every 2s per tick
  // (one /api/status PER CAMERA in all-cameras mode). visibilitychange below
  // resumes immediately on refocus so the status is never left stale.
  if (document.hidden) return;
  if (isAllCameraMode()) {
    // The grid has no selected-camera status request, but each tile still needs
    // runtime source metadata. Fetch status independently so Auto cameras do
    // not remain stuck on a configuration fallback.
    await Promise.all(cameras.map(async (camera) => {
      if (!camera?.id) return;
      try {
        const streamStatus = await api(`/api/status?camera_id=${encodeURIComponent(camera.id)}`);
        if (streamStatus?.fps) cameraRuntimeFps[camera.id] = streamStatus.fps;
        if (streamStatus) noteCameraResolution(camera.id, streamStatus);
      } catch {
        // A single offline camera should not prevent the other tiles updating.
      }
    }));
    renderCameraGrid();
    renderDetectionStatus({
      state: 'idle',
      stateLabel: 'All Cameras',
      chips: [],
      message: 'Live AI: showing all cameras. Select one camera for detailed status.',
    });
    return;
  }
  if (!selectedCamera) return;
  // The camera can change while these requests are in flight; a response for
  // the previous camera must not be rendered (its boxes drawn, its FPS stored)
  // against the newly selected one.
  const requestedCamera = selectedCamera;
  try {
    const cameraId = encodeURIComponent(requestedCamera.id);
    // Check camera-level sound detection enabled state
    const soundEnabled = selectedCamera.detection?.sound?.enabled === true;
    // The sound status endpoint now carries its own diagnostics/reason (heard,
    // below threshold, in cooldown), so the client no longer re-derives them.
    const [payload, soundStatus, streamStatus] = await Promise.all([
      api(`/api/live/detection-status?camera_id=${cameraId}`),
      api(`/api/sound/status?camera_id=${cameraId}`).catch(() => null),
      api(`/api/status?camera_id=${cameraId}`).catch(() => null),
    ]);
    if (selectedCamera?.id !== requestedCamera?.id || isAllCameraMode()) return;
    serverWatchedLabels = Array.isArray(payload?.watched_labels)
      ? new Set(payload.watched_labels.map((label) => String(label || '').trim().toLowerCase()))
      : null;
    if (streamStatus?.fps) {
      cameraRuntimeFps[requestedCamera.id] = streamStatus.fps;
      noteCameraResolution(requestedCamera.id, streamStatus);
      updateFrameHeader(requestedCamera);
    }
    ingestServerTrackDetections(payload);
    renderInferenceTiming(payload);
    renderPtzTracking(payload?.ptz_tracking);
    renderDetectionStatus(summarizeDetectionStatus(payload, soundStatus, soundEnabled));
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    if (selectedCamera?.id !== requestedCamera?.id) return;
    renderDetectionStatus({
      state: 'error',
      stateLabel: 'Error',
      chips: [],
      message: `Live AI status unavailable: ${error.message}`,
    });
  }
}

// The central inference scheduler reports how long a camera waited for the
// shared inference slot separately from how long its cycle then took. Both are
// shown together because they mean different things: a growing wait is the
// detector being oversubscribed, a long run is a slow model.
function renderInferenceTiming(payload) {
  const el = liveEls.streamDetailQueue;
  if (!el) return;
  const wait = Number(payload?.inference_wait_ms);
  const run = Number(payload?.inference_ms);
  if (!Number.isFinite(wait) || !Number.isFinite(run)) {
    el.textContent = '-';
    return;
  }
  const format = (ms) => (ms >= 1000 ? `${(ms / 1000).toFixed(1)}s` : `${Math.round(ms)}ms`);
  el.textContent = `Wait ${format(wait)} / Run ${format(run)}`;
}

// A zone (or the whole frame) under this share of changed pixels reads Quiet:
// sensor noise leaves a few stray pixels set on a still scene. Mirrors
// QUIET_FRACTION in app/motion_levels.py.
const MOTION_QUIET_FRACTION = 0.001;

const MOTION_ZONE_STATES = {
  quiet: { label: 'Quiet', badge: 'sense-badge-idle', help: 'Nothing is moving in this area.' },
  moving: { label: 'Moving', badge: 'sense-badge-detected', help: 'Something is moving, but not enough (or not for long enough) to trigger.' },
  triggered: { label: 'Triggered', badge: 'sense-badge-alert', help: 'Motion passed the trigger and can record or alert.' },
};

// A share of changed pixels for people: "0.4%", "2%", "12%".
function formatMotionShare(fraction) {
  const percent = Math.max(0, Number(fraction) || 0) * 100;
  if (percent === 0) return '0%';
  if (percent < 0.1) return '<0.1%';
  if (percent < 10) return `${Number(percent.toFixed(1))}%`;
  return `${Math.round(percent)}%`;
}

function overallMotionZoneState(levels) {
  if (levels.some((level) => level.state === 'triggered')) return 'triggered';
  if (levels.some((level) => level.state === 'moving')) return 'moving';
  return 'quiet';
}

// One zone's meter: the bar runs to twice the trigger, so the trigger tick
// sits in the middle and "past the tick" reads as "will fire". A lone zone
// passes showState: false, since the lane's own badge already says the same.
function motionZoneMeterHtml(level, { showState = true } = {}) {
  const state = MOTION_ZONE_STATES[level?.state] ? level.state : 'quiet';
  const badge = MOTION_ZONE_STATES[state];
  const trigger = Math.max(0, Number(level?.trigger) || 0);
  const hasFraction = level?.fraction != null && Number.isFinite(Number(level.fraction));
  const fraction = hasFraction ? Math.max(0, Number(level.fraction)) : 0;
  const fullScale = trigger > 0 ? trigger * 2 : 0.01;
  const barPct = Math.min(100, (fraction / fullScale) * 100);
  const reading = hasFraction ? `${formatMotionShare(fraction)} Moving` : 'Not Measured';
  const parts = [reading, `Triggers at ${formatMotionShare(trigger)}`];
  const needed = Number(level?.checks_needed) || 0;
  const seen = Number(level?.checks_seen) || 0;
  if (state === 'moving' && level?.above_trigger && needed > 1) parts.push(`Check ${Math.max(1, seen)} of ${needed}`);
  const peakMinutes = Math.round((Number(level?.peak_window_seconds) || 600) / 60);
  const peak = level?.peak_fraction != null
    ? `<p class="motion-zone-peak">Highest in the Last ${peakMinutes} Minutes: ${formatMotionShare(level.peak_fraction)}</p>`
    : '';
  return `<div class="motion-zone-meter is-${state}">
    <div class="motion-zone-head">
      <span class="motion-zone-name">${escapeHtml(level?.zone_name || 'Zone')}</span>
      ${showState ? `<span class="sense-badge ${badge.badge}" title="${escapeHtml(badge.help)}">${badge.label}</span>` : ''}
    </div>
    <div class="motion-bar-wrap motion-zone-bar" role="meter" aria-valuemin="0" aria-valuemax="${(fullScale * 100).toFixed(3)}" aria-valuenow="${(fraction * 100).toFixed(3)}" aria-label="${escapeHtml(`${level?.zone_name || 'Zone'}: ${parts.join(', ')}`)}">
      <div class="motion-bar" style="width: ${barPct.toFixed(1)}%"></div>
      ${trigger > 0 ? '<span class="motion-trigger-tick" style="left: 50%"></span>' : ''}
    </div>
    <p class="motion-zone-reading">${escapeHtml(parts.join(' · '))}</p>
    ${peak}
  </div>`;
}

// True when the camera has at least one enabled motion zone, i.e. the live
// monitor will publish per-zone meters for it.
function cameraHasMotionZones(camera) {
  const zones = (camera && camera.detection && camera.detection.zones) || [];
  return zones.some((zone) => zone.enabled !== false && zone.monitor_motion !== false && (zone.object_rules || []).some((r) => (
    String(r.label || '').trim().toLowerCase() === 'motion' && r.enabled !== false
  )));
}

function setSelectedCamera(cameraId) {
  selectedCamera = cameras.find((camera) => camera.id === cameraId) || cameras[0];
  if (!selectedCamera) return;
  selectedCameraHasMotionZones = cameraHasMotionZones(selectedCamera);
  rebuildConfiguredLabels();
  serverWatchedLabels = null;
  liveAiTrackDetections = null;
  liveAiTrackPrevDetections = null;
  liveAiTrackCaptureMs = 0;
  liveAiTrackPrevCaptureMs = 0;
  lastServerTrackUpdatedAt = null;
  clearLiveOverlay();
  if (liveEls.cameraSelect) liveEls.cameraSelect.value = selectedCamera.id;
  updateFrameHeader(selectedCamera);
  if (isZonesPage && typeof renderZones === 'function') {
    // selectedZoneIndex, updateZonesStats, renderZones come from the zone scripts
    selectedZoneIndex = null;
    updateZonesStats();
    renderZones();
  }
  refreshFrame();
  refreshDetectionStatus();
  updatePtzVisibility();
}

function renderCameraOptions() {
  liveEls.cameraSelect.innerHTML = cameras.map((camera) => `<option value="${escapeHtml(camera.id)}">${escapeHtml(camera.name || camera.id)}</option>`).join('');
  setSelectedCamera(liveEls.cameraSelect.value || cameras[0]?.id);
}

// Release the frame blob the <img> no longer shows. Called on BOTH load and
// error: refreshFrame() overwrites liveFramePreviousObjectUrl on every tick, so
// a frame that failed to decode (no 'load') used to leak its blob - one JPEG
// per failed tick for as long as a camera kept sending bad frames.
function revokePreviousLiveFrameUrl() {
  if (liveFramePreviousObjectUrl && liveFramePreviousObjectUrl !== liveFrameObjectUrl) {
    URL.revokeObjectURL(liveFramePreviousObjectUrl);
    liveFramePreviousObjectUrl = '';
  }
}

liveEls.frame.addEventListener('load', () => {
  liveEls.frame.dataset.loading = 'false';
  // Shape the video box to the stream (see .live-frame in styles.css) so a
  // wide picture is not letterboxed inside a tall black box on phones.
  const { naturalWidth, naturalHeight } = liveEls.frame;
  if (naturalWidth > 0 && naturalHeight > 0) {
    liveEls.frame.style.setProperty('--live-aspect', `${naturalWidth} / ${naturalHeight}`);
  }
  liveAiTrackFrameTimestamp = Number(liveEls.frame.dataset.frameTimestamp) || 0;
  revokePreviousLiveFrameUrl();
  if (isZonesPage) syncZoneOverlayToImage(); // syncZoneOverlayToImage defined in web/zone_frame_view.js
  liveEls.status.textContent = selectedCamera?.name || 'Camera';
  liveEls.status.classList.add('live-status-online');
  liveEls.status.classList.remove('live-status-offline');
  if (liveEls.pulse) {
    liveEls.pulse.classList.add('online');
    liveEls.pulse.classList.remove('offline');
  }
  if (liveAiTrackEnabled && !isAllCameraMode()) {
    startLiveRaf();
    refreshLiveBoxes();
  } else {
    stopLiveRaf();
  }
});

function markLiveOffline() {
  liveEls.status.classList.add('live-status-offline');
  liveEls.status.classList.remove('live-status-online');
  if (liveEls.pulse) {
    liveEls.pulse.classList.add('offline');
    liveEls.pulse.classList.remove('online');
  }
}

liveEls.frame.addEventListener('error', () => {
  liveEls.frame.dataset.loading = 'false';
  revokePreviousLiveFrameUrl();
  clearLiveOverlay();
  // The stream is gone, so any measured-FPS pulse is stale: hide the Live
  // indicator and drop the pulsing class until the next good status poll.
  if (liveEls.streamDetailFps) liveEls.streamDetailFps.classList.remove('fps-live');
  if (liveEls.streamDetailFpsLive) liveEls.streamDetailFpsLive.hidden = true;
  liveEls.status.textContent = selectedCamera?.name
    ? `${selectedCamera.name} - Unable to load live footage. Retrying...`
    : 'Unable to load live footage. Retrying...';
  markLiveOffline();
});

window.addEventListener('resize', drawLiveOverlay);

// While the tab is hidden refreshFrame and refreshDetectionStatus both no-op
// (see their document.hidden guards). Their intervals keep ticking, so on
// refocus the next frame is at most snapshotRefreshMs away but the status is up
// to detectionStatusRefreshMs (2s) away - refresh both at once so the page is
// current the instant it is looked at again rather than showing a stale card.
document.addEventListener('visibilitychange', () => {
  if (document.hidden) return;
  refreshFrame();
  refreshDetectionStatus();
});

if (liveEls.liveAiTrackToggle) {
  // Storage access can throw (privacy modes, sandboxed frames); fall back to
  // the default instead of aborting the rest of the page wiring (the codebase
  // convention: every localStorage access is guarded).
  let savedTrack = null;
  try { savedTrack = localStorage.getItem(LIVE_AI_TRACK_KEY); } catch (_err) { /* storage disabled - keep default */ }
  liveAiTrackEnabled = savedTrack !== '0';
  liveEls.liveAiTrackToggle.checked = liveAiTrackEnabled;
  liveEls.liveAiTrackToggle.addEventListener('change', () => {
    liveAiTrackEnabled = Boolean(liveEls.liveAiTrackToggle.checked);
    try { localStorage.setItem(LIVE_AI_TRACK_KEY, liveAiTrackEnabled ? '1' : '0'); } catch (_err) { /* storage disabled / quota - silently no-op */ }
    liveAiTrackDetections = null;
    liveAiTrackPrevDetections = null;
    liveAiTrackCaptureMs = 0;
    liveAiTrackPrevCaptureMs = 0;
    lastServerTrackUpdatedAt = null;
    clearLiveOverlay();
    restartDetectionStatusTimer();
    if (liveAiTrackEnabled && !isAllCameraMode()) {
      refreshDetectionStatus();
      startLiveRaf();
    } else {
      stopLiveRaf();
    }
  });
}

liveEls.cameraSelect.addEventListener('change', () => setSelectedCamera(liveEls.cameraSelect.value));
document.querySelectorAll('[data-view-mode]').forEach((btn) => {
  btn.addEventListener('click', () => {
    viewMode = btn.dataset.viewMode;
    document.querySelectorAll('[data-view-mode]').forEach((b) => {
      const active = b === btn;
      b.classList.toggle('active', active);
      b.setAttribute('aria-selected', String(active));
    });
    syncViewMode();
  });
});

// ─── PTZ Controls ─────────────────────────────────────────────────────────────

const ptzOverlay = document.getElementById('ptzOverlay');

// Cameras whose ONVIF service/profile caches have been warmed this page load.
const ptzWarmedCameras = new Set();

function updatePtzVisibility() {
  if (!ptzOverlay) return;
  // Moving a camera is admin only; viewers would get buttons that always fail.
  const enabled = selectedCamera?.ptz?.enabled === true && !isAllCameraMode()
    && window.daygleAuth?.user?.role === 'admin';
  if (liveEls.livePtzToggleGroup) liveEls.livePtzToggleGroup.hidden = !enabled;
  const toggled = liveEls.livePtzToggle ? liveEls.livePtzToggle.checked : true;
  ptzOverlay.hidden = !enabled || !toggled;
  // Listing presets makes the server discover the camera's ONVIF services and
  // PTZ profile now, so the first button press does not pay for those extra
  // round-trips. Fire-and-forget.
  if (enabled && !ptzWarmedCameras.has(selectedCamera.id)) {
    ptzWarmedCameras.add(selectedCamera.id);
    api(`/api/cameras/${encodeURIComponent(selectedCamera.id)}/ptz/presets`).catch(() => {});
  }
}

// Auto-tracking line in the Vision lane, from the live detection status.
function renderPtzTracking(tracking) {
  const el = document.getElementById('ptzTrackingStatus');
  if (!el) return;
  const autoTrack = selectedCamera?.ptz?.auto_track;
  if (!tracking || !autoTrack?.enabled) {
    el.hidden = true;
    el.textContent = '';
    return;
  }
  const wanted = (autoTrack.labels || []).map((label) => titleCase(label)).join(', ');
  let text;
  if (tracking.state === 'tracking') {
    text = `Auto-Tracking: Following ${titleCase(tracking.label || 'object')}`;
  } else if (tracking.state === 'paused') {
    text = `Auto-Tracking Paused for Manual Control (Resumes in ${Math.ceil(Number(tracking.resumes_in) || 0)} s)`;
  } else if (tracking.state === 'returning') {
    text = 'Auto-Tracking: Returning to Home Position';
  } else {
    text = `Auto-Tracking: Watching for ${wanted || 'Objects'}`;
  }
  el.textContent = text;
  el.dataset.state = tracking.state || 'idle';
  el.hidden = false;
}

// PTZ commands go out one at a time. A held button re-sends its move every
// ~70% of the step duration; on a slow camera those requests used to pile up
// and arrive late (or after the release's stop), so the camera lagged behind
// the button and then drifted. Now only one request is in flight: a repeat
// move while one is pending is dropped (the pending one already keeps the
// camera moving), and any other command waits its turn and replaces whatever
// was queued, so the latest intent - usually Stop - always goes out last.
let ptzInFlight = null;
let ptzQueued = null;

async function postPtz(cameraId, command) {
  try {
    await api(`/api/cameras/${encodeURIComponent(cameraId)}/ptz`, {
      method: 'POST',
      body: JSON.stringify({ command }),
    });
  } catch (err) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    console.warn('PTZ command failed:', command, err.message);
    window.showToast?.(`PTZ error: ${err.message}`, true);
  }
}

function sendPtz(command, { repeat = false } = {}) {
  if (!selectedCamera) return;
  const cameraId = selectedCamera.id;
  if (ptzInFlight) {
    if (!repeat) ptzQueued = { cameraId, command };
    return;
  }
  ptzInFlight = postPtz(cameraId, command).finally(() => {
    ptzInFlight = null;
    const next = ptzQueued;
    ptzQueued = null;
    if (next && next.cameraId === selectedCamera?.id) sendPtz(next.command);
  });
}

// Visual-feedback helpers for the PTZ overlay: pressed/active CSS state on
// the pressed button plus the "Moving" status pill in the top-right corner.
function setPtzMoving(btn, isMoving) {
  if (btn) btn.setAttribute('data-moving', isMoving ? 'true' : 'false');
  const status = document.getElementById('ptzStatus');
  if (status) {
    // The global [hidden] rule is !important, so the pill must drop the
    // attribute to show at all (it was never visible before).
    status.hidden = !isMoving;
    status.setAttribute('data-visible', isMoving ? 'true' : 'false');
    status.textContent = isMoving
      ? `${clampStepDuration(selectedCamera?.ptz?.step_duration).toFixed(1)} s step`
      : '';
  }
  if (ptzOverlay) ptzOverlay.classList.toggle('ptz-overlay--active', isMoving);
}

const PTZ_STEP_DURATION_DEFAULT = 0.4;   // seconds - matches normalize_camera_ptz_settings default
const PTZ_STEP_DURATION_MIN = 0.1;
const PTZ_STEP_DURATION_MAX = 5.0;

function clampStepDuration(raw) {
  const n = Number.parseFloat(raw);
  if (!Number.isFinite(n)) return PTZ_STEP_DURATION_DEFAULT;
  return Math.min(Math.max(n, PTZ_STEP_DURATION_MIN), PTZ_STEP_DURATION_MAX);
}

let ptzHoldTimer = null;
let ptzActiveBtn = null;

// While the camera moves, poll the picture faster so the operator sees where
// it is pointing sooner (the normal snapshot refresh is ~500 ms).
const PTZ_FAST_FRAME_MS = 150;
let ptzFastFrameTimer = null;

function setPtzFastFrames(on) {
  if (ptzFastFrameTimer !== null) {
    clearInterval(ptzFastFrameTimer);
    ptzFastFrameTimer = null;
  }
  if (on) ptzFastFrameTimer = setInterval(refreshFrame, PTZ_FAST_FRAME_MS);
}

function endPtzHold({ sendStop = true } = {}) {
  if (ptzHoldTimer !== null) {
    clearInterval(ptzHoldTimer);
    ptzHoldTimer = null;
  }
  setPtzFastFrames(false);
  const heldBtn = ptzActiveBtn;
  ptzActiveBtn = null;
  setPtzMoving(heldBtn, false);
  if (!heldBtn) return;
  const stopCmd = heldBtn.dataset.ptzStop;
  if (sendStop && stopCmd) sendPtz(stopCmd);
}

if (ptzOverlay) {
  // Global release handlers (capture phase) so we catch the release even if
  // the cursor leaves the overlay, the browser tab loses focus mid-hold,
  // or the touch is cancelled by the OS.
  const releaseHold = () => endPtzHold();
  document.addEventListener('mouseup', releaseHold, true);
  document.addEventListener('touchend', releaseHold, true);
  document.addEventListener('touchcancel', releaseHold, true);
  document.addEventListener('pointerup', releaseHold, true);
  window.addEventListener('blur', releaseHold);
  window.addEventListener('pointercancel', releaseHold);

  ptzOverlay.querySelectorAll('[data-ptz]').forEach((btn) => {
    const startCmd = btn.dataset.ptz;
    const stopCmd = btn.dataset.ptzStop;

    const startHold = (e) => {
      e.preventDefault();
      // Switching directions mid-hold: stop cleanly before starting the new
      // direction so the camera's SOAP Timeout window resets cleanly.
      if (ptzActiveBtn !== null) endPtzHold();

      // Instant one-shot: Stop/Home button has `data-ptz="stop"` and no
      // `data-ptz-stop` (and zooms without stop token still one-shot).
      if (!stopCmd || startCmd === 'stop') {
        sendPtz(startCmd);
        return;
      }

      ptzActiveBtn = btn;
      setPtzMoving(btn, true);

      // First ContinuousMove: the backend emits ONVIF <Timeout> at the
      // configured step duration, so the camera self-stops if our explicit
      // Stop call is dropped on the wire.
      sendPtz(startCmd);

      // Re-issue every ~70% of the step duration so the camera's self-stop
      // timeout never fires while the user is still holding the button.
      const stepDuration = clampStepDuration(selectedCamera?.ptz?.step_duration);
      const refreshMs = Math.max(50, Math.round(stepDuration * 700));
      ptzHoldTimer = setInterval(() => {
        if (ptzActiveBtn === btn) sendPtz(startCmd, { repeat: true });
      }, refreshMs);
      setPtzFastFrames(true);
    };

    btn.addEventListener('mousedown', startHold);
    btn.addEventListener('touchstart', startHold, { passive: false });
    // Release is handled globally via the capture-phase listeners above.
  });
}

liveEls.livePtzToggle?.addEventListener('change', () => updatePtzVisibility());

// The zone scripts load AFTER this one on the Zones page (see web/zones.html) so
// they can read liveEls at load time. The camera list can come back while they
// are still arriving, and starting the zone editor then threw "renderZones is
// not defined": the zone list stayed empty and the Add Zone buttons stayed dead.
// Wait for them once, before the first render. Every later camera switch is
// safe, because by then the load event has fired.
function whenZoneScriptsReady() {
  if (!isZonesPage || typeof renderZones === 'function') return Promise.resolve();
  if (document.readyState !== 'loading') return Promise.resolve();
  return new Promise((resolve) => {
    document.addEventListener('DOMContentLoaded', () => resolve(), { once: true });
  });
}

async function init() {
  // nav.js kicks off the shared /api/auth/me at script load; awaiting
  // daygleAuthReady here means this page never issues its own duplicate
  // /api/auth/me on bootstrap.
  await window.daygleAuthReady;
  try {
    const runtime = await api('/api/config');
    const live = runtime.live || {};
    // Zones-page motion guidance reuses the same effective global tuning values
    // that the live monitor uses. Per-camera overrides are applied by the zone editor.
    window.daygleLiveConfig = live;
    snapshotRefreshMs = Number.parseInt(live.snapshot_refresh_ms || DEFAULT_SNAPSHOT_REFRESH_MS, 10);
    detectionStatusRefreshMs = Number.parseInt(live.detection_status_refresh_ms || DEFAULT_DETECTION_STATUS_REFRESH_MS, 10);
  } catch {
    snapshotRefreshMs = DEFAULT_SNAPSHOT_REFRESH_MS;
    detectionStatusRefreshMs = DEFAULT_DETECTION_STATUS_REFRESH_MS;
  }
  if (isZonesPage) {
    try {
      const aiSettings = await api('/api/settings/ai');
      availableLabels = aiSettings.available_labels || [];
    } catch {
      availableLabels = [];
    }
    try {
      // Object groups are user-managed on the Objects page, so read the
      // current set (names only) instead of a hard-coded list.
      const groupSettings = await api('/api/settings/label_groups');
      labelGroupNames = Object.keys((groupSettings && groupSettings.groups) || {}).sort();
    } catch {
      labelGroupNames = [];
    }
  }
  // configuredLabels is built per selected camera inside setSelectedCamera
  // (called from renderCameraOptions below) once the camera list is loaded.
  const payload = await api('/api/cameras');
  cameras = payload.cameras || [];
  updateEmptyState();
  // Start the zone editor only once its scripts exist: this reply can beat them.
  await whenZoneScriptsReady();
  renderCameraOptions();
  if (isZonesPage && typeof bindZoneDrawing === 'function') bindZoneDrawing(); // bindZoneDrawing defined in web/zone_canvas.js
  syncViewMode();
  refreshTimer = setInterval(refreshFrame, snapshotRefreshMs);
  restartDetectionStatusTimer();
}

init().catch((error) => {
  // Skip UI updates if api() triggered a 401 redirect
  if (window.daygleAuth?.redirecting) return;
  liveEls.status.textContent = error.message;
});
window.addEventListener('beforeunload', () => {
  clearInterval(refreshTimer);
  clearInterval(detectionStatusTimer);
  if (liveFrameObjectUrl) URL.revokeObjectURL(liveFrameObjectUrl);
  if (liveFramePreviousObjectUrl) URL.revokeObjectURL(liveFramePreviousObjectUrl);
});
