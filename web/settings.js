// requireElements() is provided by web/utils.js (loaded before this script).
// Fail loud if a future HTML refactor removes any of these ids so we don't
// crash with a cryptic TypeError on the first form submit below. Element
// refs further down (cameraOfflineForm, purgeRecordingsBtn, updateStatus,
// etc.) live inside their own IIFE blocks which keep the surrounding
// code defensive; only the page-spanning refs live up here.
requireElements([
  'systemMessage',
  'emailSettingsForm', 'testEmailRecipient', 'testEmailBtn',
  'pushSettingsForm', 'testPushBtn', 'startCleanBtn',
  'cloudflareTunnelForm', 'cloudflareTunnelStatus',
  'cloudflareTunnelState', 'cloudflareTunnelDetail', 'cloudflareTunnelTokenSummary',
  'cloudflareTunnelTokenIndicator', 'backupScheduleForm',
]);
const messageEl = document.getElementById('systemMessage');
let cloudflareTunnelServerStatus = null;
let cloudflareTunnelTokenDraftTouched = false;
let cloudflareTunnelAutostartDraftTouched = false;

function titleCaseWords(value) {
  return String(value || '')
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .split(' ')
    .filter(Boolean)
    .map((word) => {
      const normalized = word.toLowerCase();
      const acronyms = {
        ai: 'AI',
        api: 'API',
        fps: 'FPS',
        id: 'ID',
        iou: 'IoU',
        ocr: 'OCR',
        onnx: 'ONNX',
        onvif: 'ONVIF',
        rtsp: 'RTSP',
        ssl: 'SSL',
        tls: 'TLS',
        url: 'URL',
        ip: 'IP',
      };
      if (acronyms[normalized]) return acronyms[normalized];
      return word.charAt(0).toUpperCase() + word.slice(1).toLowerCase();
    })
    .join(' ');
}

const FIELD_LABELS = {
  snapshot_refresh_ms: 'Snapshot Refresh (ms)',
  detection_status_refresh_ms: 'Detection Status Refresh (ms)',
  detection_interval_seconds: 'Detection Interval (s)',
  face_detection_interval_seconds: 'Face Detection Interval (s)',
  motion_object_grace_seconds: 'Object Priority Window (s)',
  detection_confirm_frames: 'Confirm Frames',
  detection_confirm_window: 'Confirm Window',
  detection_confirm_iou: 'Confirm Location (IoU)',
  detection_confirm_skip_confidence: 'Skip Confirmation Above',
  detection_history_minutes: 'Detection History (min)',
  background_detection_enabled: 'Background Detection',
  periodic_scan_interval_seconds: 'Periodic Scan Interval (s)',
  motion_pixel_threshold: 'Ignore Small Light Changes',
  motion_gate_fraction: 'Wake-Up Threshold',
  motion_scale_fraction: 'Motion Score Scale',
  motion_background_alpha: 'Background Adapt Speed',
  motion_frame_width: 'Analysis Width',
  motion_frame_height: 'Analysis Height',
  ingest_frame_fps: 'Detection Frame Rate (fps)',
  snapshot_quality: 'Snapshot Quality',
  video_decode: 'Video Decoding',
  data_dir: 'Data Directory',
  snapshots_dir: 'Snapshots Directory',
  events_dir: 'Events Directory',
  recordings_dir: 'Recordings Directory',
  session_timeout_hours: 'Session Timeout Hours',
  max_login_attempts: 'Max Login Attempts',
  lockout_minutes: 'Lockout Minutes',
  trusted_proxies: 'Trusted Proxy IPs',
  from_address: 'From Address',
  use_tls: 'STARTTLS',
  use_ssl: 'SSL',
  verify_tls: 'Verify TLS Certificate',
  host: 'SMTP Host',
  port: 'Port',
  username: 'Username',
  password: 'Password',
  backend: 'Backend',
  stream_url: 'RTSP Stream URL',
  device: 'Device',
  id: 'ID',
  name: 'Name',
  width: 'Width',
  height: 'Height',
  fps: 'FPS',
  pre_event_seconds: 'Pre-Event Seconds',
  post_event_seconds: 'Minimum Post-Event Seconds',
  extension_step_seconds: 'Keep Recording After Motion (s)',
  max_clip_seconds: 'Max Clip Duration (s)',
  retention_days: 'Retention Days',
  max_storage_gb: 'Max Storage GB',
  auto_purge_enabled: 'Auto Purge',
  enabled: 'Enabled',
  continuous: 'Continuous Recording',
  rule_name: 'Rule Name',
  rule_type: 'Rule Type',
  cooldown_seconds: 'Cooldown Seconds',
  timezone: 'Timezone',
};

function labelTextForField(field) {
  if (field.dataset.cameraField) return FIELD_LABELS[field.dataset.cameraField] || titleCaseWords(field.dataset.cameraField);
  if (field.dataset.cameraRecording) return FIELD_LABELS[field.dataset.cameraRecording] || titleCaseWords(field.dataset.cameraRecording);
  if (field.name) return FIELD_LABELS[field.name] || titleCaseWords(field.name);
  const placeholder = String(field.getAttribute('placeholder') || '').trim();
  if (placeholder) {
    return placeholder
      .replace(/\s*\(e\.g\.[^)]+\)/gi, '')
      .replace(/\s*\([^)]*\)\s*$/g, '')
      .trim();
  }
  return 'Field';
}

function enhanceFormFieldLabels(root = document) {
  root.querySelectorAll('form .form-grid, form .compact-grid').forEach((grid) => {
    Array.from(grid.children).forEach((child) => {
      if (!(child instanceof HTMLElement)) return;
      if (child.tagName === 'LABEL' || child.tagName === 'BUTTON') return;
      if (!child.matches('input, select, textarea')) return;
      if (child.matches('input[type="hidden"]')) return;
      if (child.dataset.autoLabeled === 'true') return;

      const wrapper = document.createElement('label');
      const title = document.createElement('span');
      title.textContent = labelTextForField(child);
      child.replaceWith(wrapper);
      wrapper.append(title, child);
      child.dataset.autoLabeled = 'true';
    });
  });
}

enhanceFormFieldLabels();

document.querySelectorAll('.field-help').forEach((el) => {
  if (!el.title) el.title = el.textContent;
});

const emailForm = document.getElementById('emailSettingsForm');
const testEmailRecipient = document.getElementById('testEmailRecipient');
const testEmailBtn = document.getElementById('testEmailBtn');
const pushForm = document.getElementById('pushSettingsForm');
const testPushBtn = document.getElementById('testPushBtn');
const startCleanBtn = document.getElementById('startCleanBtn');

const forms = {
  live: document.getElementById('liveSettingsForm'),
  recording: document.getElementById('recordingSettingsForm'),
  retention: document.getElementById('retentionSettingsForm'),
  storage: document.getElementById('storageSettingsForm'),
  auth: document.getElementById('authSettingsForm'),
  databaseRestore: document.getElementById('databaseRestoreForm'),
  cloudflareTunnel: document.getElementById('cloudflareTunnelForm'),
  network: document.getElementById('networkAccessForm'),
  gpu: document.getElementById('gpuHealthForm'),
};
if (forms.live) bindPixelThresholdPresets(forms.live);

// Settings that only matter while another one is set a certain way.
function syncLiveFieldDependencies() {
  const form = forms.live;
  if (!form) return;
  const alwaysRun = form.elements.always_run_object_detection?.value !== 'false';
  setFieldInactive(form.elements.periodic_scan_interval_seconds, alwaysRun,
    'Not used while Always Run Object Detection is Enabled: every check already runs object detection.');
  const confirmFrames = Number.parseInt(form.elements.detection_confirm_frames?.value || '1', 10) || 1;
  for (const name of ['detection_confirm_window', 'detection_confirm_iou', 'detection_confirm_skip_confidence']) {
    setFieldInactive(form.elements[name], confirmFrames <= 1, 'Only used when Confirm Frames is above 1.');
  }
  // The legacy Simple Difference model stays selectable only while it is the
  // saved value, so an older setup keeps working but nobody new picks it.
  const algorithm = form.elements.motion_algorithm;
  const legacy = algorithm?.querySelector('option[value="diff"]');
  if (legacy) legacy.hidden = algorithm.value !== 'diff';
}
if (forms.live) {
  forms.live.addEventListener('input', syncLiveFieldDependencies);
  forms.live.addEventListener('change', syncLiveFieldDependencies);
}

// api() is provided by web/utils.js (loaded before this script). It reads
// window.daygleAuth.csrfToken for state-changing verbs, redirects to /login
// on 401, and sets Content-Type: application/json on JSON bodies. The local
// duplicate + page-local csrfToken were removed so every page shares the
// same fetch contract.

function setMessage(text, isError = false) {
  messageEl.textContent = text;
  if (text) window.showToast?.(text, isError);
}

// Wraps an async handler so the "if api() is doing a 401 redirect, bail;
// otherwise surface the error" tail lives in one place instead of being
// repeated in every submit/click handler on the page.
function guard(fn) {
  return async (...args) => {
    try {
      await fn(...args);
    } catch (error) {
      if (window.daygleAuth?.redirecting) return;
      setMessage(error.message, true);
    }
  };
}

function normalizeShadowSuppression(value) {
  if (typeof value === 'boolean') return value ? 'on' : 'off';
  const normalized = String(value ?? '').trim().toLowerCase();
  return ['on', 'off', 'auto'].includes(normalized) ? normalized : 'on';
}

// Keep the form usable with a partial/legacy API response as well as a fresh
// install. The backend owns persistence and validation; these values only
// prevent a missing key from leaving a number blank or a select on the wrong
// first option.
const FORM_DEFAULTS = {
  live: {
    snapshot_refresh_ms: 500,
    detection_status_refresh_ms: 2000,
    detection_interval_seconds: 0.5,
    face_detection_interval_seconds: 1,
    motion_object_grace_seconds: 3,
    detection_confirm_frames: 1,
    detection_confirm_window: 1,
    detection_confirm_iou: 0,
    detection_confirm_skip_confidence: 0,
    background_detection_enabled: 'true',
    always_run_object_detection: 'true',
    adaptive_detection_enabled: 'true',
    object_detection_region_boost: 'false',
    object_detection_tiling: 'off',
    object_detection_low_light: 'off',
    object_detection_second_look: 'false',
    object_detection_ai_near_miss: 'false',
    detection_history_minutes: 10,
    ingest_frame_fps: 4,
    snapshot_quality: 2,
    video_decode: 'auto',
    motion_algorithm: 'mog2',
    motion_denoise: 'true',
    motion_shadow_suppression: 'on',
    periodic_scan_interval_seconds: 0,
    motion_pixel_threshold: 30,
    motion_gate_fraction: 0.005,
    motion_scale_fraction: 0.03,
    motion_background_alpha: 0.05,
    motion_frame_width: 320,
    motion_frame_height: 240,
  },
  recording: {
    pre_event_seconds: 10,
    post_event_seconds: 15,
    extension_step_seconds: 45,
    max_clip_seconds: 300,
    retention_days: 14,
    max_storage_gb: 20,
    auto_purge_enabled: 'true',
  },
  storage: {
    data_dir: 'data',
    snapshots_dir: 'data/snapshots',
    events_dir: 'data/events',
    recordings_dir: 'data/recordings',
  },
  auth: {
    session_timeout_hours: 12,
    max_login_attempts: 5,
    lockout_minutes: 15,
  },
  network: {
    tunnel_loopback_only: 'false',
    trusted_proxies: ['127.0.0.1', '::1'],
  },
  gpu: {
    gpu_temp_warn_c: 85,
    gpu_temp_critical_c: 90,
  },
  email: {
    enabled: 'false',
    host: '',
    port: 587,
    username: '',
    password: '',
    from_address: '',
    use_tls: 'true',
    use_ssl: 'false',
    verify_tls: 'true',
  },
  push: {
    enabled: 'false',
    server_url: 'https://ntfy.sh',
    topic: '',
    priority: 'default',
    username: '',
    password: '',
  },
  cameraOffline: {
    enabled: 'false',
    offline_delay_minutes: 1,
  },
};

function fillForm(form, values, defaults = {}) {
  if (!form) return;
  const source = values || {};
  const keys = new Set([...Object.keys(defaults), ...Object.keys(source)]);
  for (const key of keys) {
    const field = form.elements[key];
    if (!field) continue;
    const value = source[key] ?? defaults[key] ?? '';
    field.value = key === 'motion_shadow_suppression'
      ? normalizeShadowSuppression(value)
      : String(value ?? '');
  }
}

// Declarative field types. A form's payload is derived by looking each field
// up here instead of maintaining a parallel list of keys per coercion kind.
// To add a setting, add its name to the matching set once.
const FIELD_TYPES = {
  boolean: new Set([
    'enabled', 'continuous', 'auto_purge_enabled', 'background_detection_enabled',
    'always_run_object_detection', 'object_detection_region_boost', 'motion_denoise',
    'object_detection_second_look',
    'object_detection_ai_near_miss',
    'adaptive_detection_enabled',
    'use_tls', 'use_ssl', 'verify_tls', 'autostart', 'tunnel_loopback_only',
  ]),
  integer: new Set([
    'width', 'height', 'fps', 'port', 'pre_event_seconds', 'post_event_seconds',
    'extension_step_seconds', 'max_clip_seconds', 'retention_days', 'max_storage_gb',
    'max_login_attempts', 'lockout_minutes', 'snapshot_refresh_ms',
    'detection_status_refresh_ms', 'motion_pixel_threshold',
    'periodic_scan_interval_seconds', 'motion_frame_width', 'motion_frame_height',
    'ingest_frame_fps', 'snapshot_quality', 'offline_delay_minutes',
    'detection_confirm_frames', 'detection_confirm_window',
    'gpu_temp_warn_c', 'gpu_temp_critical_c',
  ]),
  number: new Set([
    'detection_interval_seconds', 'face_detection_interval_seconds', 'motion_object_grace_seconds', 'detection_history_minutes',
    'motion_gate_fraction', 'motion_scale_fraction', 'motion_background_alpha',
    'detection_confirm_iou', 'detection_confirm_skip_confidence',
    'session_timeout_hours',
  ]),
  csv: new Set(['vehicle_labels', 'trusted_proxies']),
  triState: new Set(['motion_shadow_suppression']),
};

// Coerce a raw FormData object into the typed payload the API expects.
// Booleans and CSV lists always convert; numbers are left untouched when blank
// so an empty field is not sent as 0.
function coercePayload(data) {
  for (const [key, value] of Object.entries(data)) {
    if (FIELD_TYPES.boolean.has(key)) data[key] = value === 'true';
    else if (FIELD_TYPES.triState.has(key)) data[key] = normalizeShadowSuppression(value);
    else if (FIELD_TYPES.csv.has(key)) data[key] = String(value).split(',').map((item) => item.trim()).filter(Boolean);
    else if (value === '') continue;
    else if (FIELD_TYPES.integer.has(key)) data[key] = Number.parseInt(value, 10);
    else if (FIELD_TYPES.number.has(key)) data[key] = Number(value);
  }
  return data;
}

function payloadFor(form) {
  return coercePayload(Object.fromEntries(new FormData(form).entries()));
}

function emailPayload(form) {
  return payloadFor(form);
}

function renderEmail(settings) {
  if (!emailForm) return;
  fillForm(emailForm, settings, FORM_DEFAULTS.email);
  renderTestEmailRecipients();
}

function pushPayload(form) {
  return payloadFor(form);
}

function renderPush(settings) {
  if (!pushForm) return;
  fillForm(pushForm, settings, FORM_DEFAULTS.push);
  renderTestPushRecipients();
}

// Users offered by the camera offline and test email recipient pickers
// (shared with the Alerts page, see renderRecipientPicker in web/utils.js).
let recipientUsers = [];

// The test email / notification goes to the ticked users. Ticks survive a
// re-render (e.g. after saving the settings); the first render ticks the
// signed-in user when they can receive on that channel.
function renderTestRecipients(container, channel, legend, emptyNote) {
  if (!container) return;
  const rendered = container.querySelector('[data-recipient-picker]');
  const me = recipientUsers.find((user) => user.id === window.daygleAuth?.user?.id);
  const canReceive = channel === 'push' ? String(me?.ntfy_topic || '').trim() : String(me?.email || '').includes('@');
  const selected = rendered ? pickedRecipients(container) : (canReceive ? [`user:${me.id}`] : []);
  container.innerHTML = renderRecipientPicker(selected, recipientUsers, { channel, legend, emptyNote });
}

function renderTestEmailRecipients() {
  renderTestRecipients(testEmailRecipient, 'email', 'Test Email Recipients',
    'With nobody ticked, the test email goes to the From address.');
}

function renderTestPushRecipients() {
  renderTestRecipients(document.getElementById('testPushRecipients'), 'push', 'Test Notification Recipients',
    'With nobody ticked, the test notification goes to the topic above.');
}

function renderCameraOffline(settings) {
  const form = document.getElementById('cameraOfflineForm');
  fillForm(form, settings, FORM_DEFAULTS.cameraOffline);
  const picker = document.getElementById('cameraOfflineRecipients');
  if (picker) {
    picker.innerHTML = renderRecipientPicker(toRecipientRefs(settings?.recipients || [], recipientUsers), recipientUsers, {
      emptyNote: 'With nobody ticked, offline emails go to the From address set under Email Alerts.',
    });
  }
  const pushPicker = document.getElementById('cameraOfflinePushRecipients');
  if (pushPicker) {
    pushPicker.innerHTML = renderRecipientPicker(settings?.push_recipients || [], recipientUsers, {
      channel: 'push',
      emptyNote: 'With nobody ticked, offline pushes go to the shared topic set under Push Notifications.',
    });
  }
}

// The GPU Health thresholds only matter when the host has an NVIDIA GPU, so
// collapse the card when the metrics endpoint reports none. Fetched
// independently of the settings payload so a metrics error neither blocks the
// page nor hides a card that should stay visible (fail-open).
function syncGpuHealthVisibility(resources) {
  const card = document.getElementById('gpuHealthCard');
  if (card && !resources?.gpu) card.hidden = true;
}


// Deliveries the mail relay or ntfy server never accepted (app.alert_outbox).
// The server retries them on its own schedule; the buttons only force the
// timing, so nothing here is destructive.
function formatOutboxTime(epochSeconds) {
  const value = Number(epochSeconds || 0);
  return value > 0 ? new Date(value * 1000).toLocaleString() : 'now';
}

// The tab badge surfaces a stuck relay/ntfy server from any settings panel,
// not just once the operator opens the Notifications panel.
function renderOutboxBadge(total) {
  const badge = document.getElementById('notificationsOutboxBadge');
  if (!badge) return;
  const count = Number(total || 0);
  badge.hidden = count <= 0;
  badge.textContent = count > 99 ? '99+' : String(count);
}

function renderAlertOutbox(payload) {
  const section = document.getElementById('alertOutboxSection');
  const list = document.getElementById('alertOutboxList');
  const summary = document.getElementById('alertOutboxSummary');
  if (!section || !list) return;
  // Viewers may not read the queue (it lists recipient addresses): hide the
  // card instead of showing a permission error on a panel they can use.
  if (payload === null) {
    section.hidden = true;
    renderOutboxBadge(0);
    return;
  }
  section.hidden = false;
  const entries = Array.isArray(payload?.entries) ? payload.entries : [];
  const total = Number(payload?.total ?? entries.length);
  renderOutboxBadge(total);
  if (summary) {
    summary.textContent = total
      ? `${total} queued delivery(ies). The server keeps retrying each one; use Retry to try now.`
      : 'Nothing is queued: every alert was delivered.';
  }
  list.innerHTML = entries.map((entry) => {
    const target = entry.channel === 'push'
      ? (entry.topics || []).join(', ') || 'shared topic'
      : (entry.recipients || []).join(', ');
    const error = entry.last_error ? ` - last error: ${entry.last_error}` : '';
    return '<div class="alert-outbox-row">'
      + `<div><strong>${escapeHtml(entry.rule_name || 'Alert')}</strong>`
      + ` &middot; ${escapeHtml(String(entry.channel || ''))}`
      // Camera offline notices have no event.
      + `${Number(entry.event_id) ? ` &middot; event #${Number(entry.event_id)}` : ''}</div>`
      + `<div class="settings-section-subtitle">To: ${escapeHtml(target)} &middot; attempts ${Number(entry.attempts)}`
      + ` &middot; next try ${escapeHtml(formatOutboxTime(entry.next_attempt_at))}${escapeHtml(error)}</div>`
      + `<button type="button" class="btn-info" data-outbox-retry="${Number(entry.id)}">Retry</button>`
      + '</div>';
  }).join('');
  // The server queues a row only after its own transient retries fail, then
  // drains the queue on a 30s pass, so polling at the same pace surfaces a
  // stuck relay on a page left open. startPageInterval (web/utils.js) skips
  // hidden tabs and runs one tick on refocus, so a returning operator sees the
  // current count without a reload.
  if (alertOutboxPoller === null) {
    alertOutboxPoller = startPageInterval(pollAlertOutbox, ALERT_OUTBOX_REFRESH_MS) || null;
  }
}

const ALERT_OUTBOX_REFRESH_MS = 30000;
// Only starts after a successful list read: a viewer's first request 403s and
// there is nothing to poll for.
let alertOutboxPoller = null;

async function pollAlertOutbox() {
  try {
    await refreshAlertOutbox();
  } catch (error) {
    // A demoted account keeps its session but loses admin: stop asking rather
    // than failing every tick. Transient errors leave the poller running.
    if (String(error?.message || '').includes('Admin access required')) {
      // stopPageInterval (not clearInterval): it also drops the callback from
      // the shared poller set, so a tab refocus cannot run it again.
      stopPageInterval(pollAlertOutbox);
      alertOutboxPoller = null;
      renderAlertOutbox(null);
    }
  }
}

async function refreshAlertOutbox() {
  renderAlertOutbox(await api('/api/alerts/outbox'));
}


async function loadSettings() {
  // nav.js's daygleAuthReady IIFE has already fetched /api/auth/me once at
  // script-load time and populated window.daygleAuth.{user, csrfToken}; the
  // shared api() below picks up the CSRF token automatically.
  await window.daygleAuthReady;
  const [settings, emailSettings, pushSettings, cameraOfflineSettings, users, alertOutbox] = await Promise.all([
    api('/api/settings/system'),
    api('/api/settings/alert-email'),
    api('/api/settings/alert-push'),
    api('/api/settings/camera-offline'),
    // Only the offline recipient picker needs users; without them it still
    // lists the stored recipients.
    api('/api/users').catch(() => []),
    // Admin-only; a viewer gets 403 and the card stays hidden.
    api('/api/alerts/outbox').catch(() => null),
  ]);
  recipientUsers = Array.isArray(users) ? users : (users?.users || []);
  const versionEl = document.getElementById('currentVersion');
  if (versionEl && settings.version) versionEl.textContent = settings.version;
  fillForm(forms.live, settings.live, FORM_DEFAULTS.live);
  syncPixelThresholdPresets(forms.live);
  syncLiveFieldDependencies();
  fillForm(forms.recording, settings.recording, FORM_DEFAULTS.recording);
  fillForm(forms.retention, settings.recording, FORM_DEFAULTS.recording);
  fillForm(forms.storage, settings.storage, FORM_DEFAULTS.storage);
  fillForm(forms.auth, settings.auth, FORM_DEFAULTS.auth);
  renderGpuHealth(settings.system);
  api('/api/system/resources').then(syncGpuHealthVisibility).catch(() => {});
  fillForm(forms.network, {
    tunnel_loopback_only: settings.cloudflare_tunnel?.tunnel_loopback_only,
    trusted_proxies: settings.auth?.trusted_proxies,
  }, FORM_DEFAULTS.network);
  renderEmail(emailSettings);
  renderPush(pushSettings);
  renderCameraOffline(cameraOfflineSettings);
  renderAlertOutbox(alertOutbox);
  renderCloudflareTunnel(settings.cloudflare_tunnel);
  enhanceFormFieldLabels();
  messageEl.textContent = '';
}

function setCloudflareTokenIndicator(configured, hasDraft = false, source = '', willClear = false) {
  const indicator = document.getElementById('cloudflareTunnelTokenIndicator');
  if (!indicator) return;
  indicator.className = 'cloudflare-token-indicator';
  if (hasDraft) {
    indicator.textContent = 'Unsaved Token';
    indicator.classList.add('cloudflare-token-indicator-draft');
  } else if (willClear) {
    indicator.textContent = 'Will Be Removed on Save';
    indicator.classList.add('cloudflare-token-indicator-draft');
  } else if (configured && source === 'database') {
    indicator.textContent = 'Saved Securely';
    indicator.classList.add('cloudflare-token-indicator-saved');
  } else if (configured) {
    indicator.textContent = 'Configured Externally';
    indicator.classList.add('cloudflare-token-indicator-external');
  } else {
    indicator.textContent = 'Not Saved';
    indicator.classList.add('cloudflare-token-indicator-empty');
  }
}

function renderCloudflareTunnel(status) {
  const statusEl = document.getElementById('cloudflareTunnelStatus');
  const stateEl = document.getElementById('cloudflareTunnelState');
  const detailEl = document.getElementById('cloudflareTunnelDetail');
  const tokenSummaryEl = document.getElementById('cloudflareTunnelTokenSummary');
  if (!statusEl || !stateEl || !detailEl || !tokenSummaryEl) return;

  cloudflareTunnelServerStatus = status || null;
  const configured = Boolean(status?.configured);
  const running = Boolean(status?.running);
  const error = String(status?.error || '').trim();
  const source = String(status?.source || '');
  const tokenDescription = source === 'database'
    ? 'Token saved securely.'
    : 'Token is configured outside this page.';
  let state;
  let detail;
  let tone;
  if (running) {
    state = 'Tunnel Is Running';
    detail = `Cloudflared is running${status?.pid ? ` (process ${status.pid})` : ''}.`;
    tone = 'status-ok';
  } else if (!configured) {
    state = 'Tunnel Is Not Configured';
    detail = 'Add a Cloudflare token and save it before starting the service.';
    tone = 'status-warning';
  } else if (error) {
    state = 'Tunnel Needs Attention';
    detail = `${tokenDescription} Cloudflared is not running: ${error}`;
    tone = 'status-error';
  } else {
    state = 'Tunnel Is Stopped';
    detail = `${tokenDescription} Start the tunnel when you are ready to publish Daygle.`;
    tone = 'status-warning';
  }

  statusEl.className = `status-panel cloudflare-tunnel-status ${tone}`;
  stateEl.textContent = state;
  detailEl.textContent = detail;
  tokenSummaryEl.textContent = configured
    ? (source === 'database' ? 'Token Status: Saved Securely' : 'Token Status: Configured Externally')
    : 'Token Status: Not Configured';
  const draft = forms.cloudflareTunnel.elements.token.value.trim();
  setCloudflareTokenIndicator(
    configured,
    Boolean(draft),
    source,
    cloudflareTunnelTokenDraftTouched && !draft && configured,
  );

  const autostart = forms.cloudflareTunnel?.elements.autostart;
  if (autostart && !cloudflareTunnelAutostartDraftTouched && status?.autostart != null) {
    autostart.value = status.autostart ? 'true' : 'false';
  }

  const startBtn = document.getElementById('startCloudflareTunnelBtn');
  const stopBtn = document.getElementById('stopCloudflareTunnelBtn');
  const restartBtn = document.getElementById('restartCloudflareTunnelBtn');
  if (startBtn) startBtn.disabled = !configured || running;
  if (stopBtn) stopBtn.disabled = !running;
  if (restartBtn) restartBtn.disabled = !configured;
}

async function refreshCloudflareTunnel() {
  const status = await api('/api/settings/system/cloudflare-tunnel');
  renderCloudflareTunnel(status);
  return status;
}

function renderCloudflareTunnelReadError(error) {
  const statusEl = document.getElementById('cloudflareTunnelStatus');
  const stateEl = document.getElementById('cloudflareTunnelState');
  const detailEl = document.getElementById('cloudflareTunnelDetail');
  if (!statusEl || !stateEl || !detailEl) return;
  statusEl.className = 'status-panel cloudflare-tunnel-status status-error';
  stateEl.textContent = 'Tunnel Status Unavailable';
  detailEl.textContent = `Could not read the Cloudflare service status: ${error?.message || 'Unknown error'}`;
  const tokenSummaryEl = document.getElementById('cloudflareTunnelTokenSummary');
  if (tokenSummaryEl) tokenSummaryEl.textContent = 'Token Status: Unavailable';
  setCloudflareTokenIndicator(false);
  for (const id of ['startCloudflareTunnelBtn', 'stopCloudflareTunnelBtn', 'restartCloudflareTunnelBtn']) {
    const button = document.getElementById(id);
    if (button) button.disabled = true;
  }
}

forms.cloudflareTunnel?.elements.token.addEventListener('input', () => {
  cloudflareTunnelTokenDraftTouched = true;
  const draft = forms.cloudflareTunnel.elements.token.value.trim();
  const current = cloudflareTunnelServerStatus;
  setCloudflareTokenIndicator(
    Boolean(current?.configured),
    Boolean(draft),
    String(current?.source || ''),
    !draft && Boolean(current?.configured),
  );
});

forms.cloudflareTunnel?.elements.autostart.addEventListener('change', () => {
  cloudflareTunnelAutostartDraftTouched = true;
});

forms.cloudflareTunnel?.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  const saveBtn = document.getElementById('saveCloudflareTunnelBtn');
  if (saveBtn) saveBtn.disabled = true;
  try {
    const data = payloadFor(forms.cloudflareTunnel);
    if (!cloudflareTunnelTokenDraftTouched) delete data.token;
    const saved = await api('/api/settings/system/cloudflare-tunnel', {
      method: 'PUT',
      body: JSON.stringify(data),
    });
    forms.cloudflareTunnel.elements.token.value = '';
    cloudflareTunnelTokenDraftTouched = false;
    cloudflareTunnelAutostartDraftTouched = false;
    renderCloudflareTunnel(saved);
    setMessage('Cloudflare Tunnel settings saved.');
  } finally {
    if (saveBtn) saveBtn.disabled = false;
  }
}));

async function tunnelAction(action) {
  const result = await api(`/api/settings/system/cloudflare-tunnel/${action}`, { method: 'POST' });
  renderCloudflareTunnel(result);
  setMessage(`Cloudflare Tunnel ${action} requested.`);
}

document.getElementById('startCloudflareTunnelBtn')?.addEventListener('click', guard(() => tunnelAction('start')));
document.getElementById('stopCloudflareTunnelBtn')?.addEventListener('click', guard(() => tunnelAction('stop')));
document.getElementById('restartCloudflareTunnelBtn')?.addEventListener('click', guard(() => tunnelAction('restart')));

// Connector (the cloudflared binary) updates. The server does the release
// lookup and keeps the version and checksum; this only drives the card.
const CONNECTOR_POLL_INTERVAL_MS = 2000;
const CONNECTOR_POLL_TIMEOUT_MS = 10 * 60 * 1000;
// Last status the card rendered. A request that fails never returns one, and
// the card must keep the version it already knows instead of forgetting it.
let lastConnectorStatus = null;

function renderCloudflareConnector(status) {
  const statusEl = document.getElementById('cloudflareConnectorStatus');
  const stateEl = document.getElementById('cloudflareConnectorState');
  const detailEl = document.getElementById('cloudflareConnectorDetail');
  const versionEl = document.getElementById('cloudflareConnectorVersion');
  const checkBtn = document.getElementById('checkCloudflareConnectorBtn');
  const updateBtn = document.getElementById('updateCloudflareConnectorBtn');
  const outputEl = document.getElementById('cloudflareConnectorOutput');
  if (!statusEl || !stateEl || !detailEl || !versionEl) return;

  const installed = String(status?.installed_version || '').trim();
  const latest = String(status?.latest_version || '').trim();
  const update = status?.update || {};
  const busy = Boolean(update.running);
  const reason = String(status?.unavailable_reason || '').trim();
  let state;
  let detail;
  let tone = 'status-ok';

  if (busy) {
    state = 'Updating Connector…';
    detail = `Installing cloudflared ${latest || update.version || ''}; this can take a minute.`.replace('  ', ' ');
    tone = 'status-warning';
  } else if (status?.checking) {
    state = 'Checking For Updates…';
    detail = 'Comparing with the newest cloudflared release.';
  } else if (status?.read_failed) {
    // The first read never answered, so nothing was checked: say the state is
    // unknown and point at the button that will actually ask.
    state = 'Connector Status Unknown';
    detail = `${String(status.error || 'Could not read the connector version.')} Use Check Connector Updates to try again.`;
    tone = 'status-warning';
  } else if (update.lost_contact) {
    state = 'Connector Status Unknown';
    detail = `${String(update.error || 'Lost contact with Daygle while the connector was updating.')} The update may still be running; use Check Connector Updates to see where it got to.`;
    tone = 'status-warning';
  } else if (update.finished_at && update.ok && (!latest || !update.version || update.version === latest)) {
    state = 'Connector Updated';
    detail = `Cloudflared ${update.version || latest} is installed.${update.restarted_tunnel ? ' The tunnel was restarted to use it.' : ''}${update.warning ? ` ${update.warning}` : ''}`;
    tone = update.warning ? 'status-warning' : 'status-ok';
  } else if (update.finished_at && update.ok === false) {
    state = 'Connector Update Failed';
    detail = String(update.error || 'See the output below.');
    tone = 'status-error';
  } else if (status?.error && !latest) {
    state = 'Connector Check Failed';
    detail = String(status.error);
    tone = 'status-error';
  } else if (status?.update_available) {
    state = 'Connector Update Available';
    detail = `Installed ${installed || 'unknown'} \u2192 ${latest}.`;
    tone = 'status-warning';
  } else if (status?.update_available === false) {
    state = 'Connector Up To Date';
    detail = `Cloudflared ${installed || latest} is the newest release.`;
  } else {
    state = 'Connector Version Unknown';
    detail = latest
      ? `The newest release is ${latest}, but the installed version could not be read.`
      : 'Use Check Connector Updates to compare with the newest release.';
    tone = 'status-warning';
  }

  statusEl.className = `status-panel cloudflare-tunnel-status ${tone}`;
  stateEl.textContent = state;
  detailEl.textContent = detail;
  versionEl.textContent = installed
    ? `Version: ${installed}${latest && latest !== installed ? ` (latest ${latest})` : ''}`
    : 'Version: unknown';
  if (checkBtn) checkBtn.disabled = busy || Boolean(status?.checking);
  if (updateBtn) {
    updateBtn.disabled = busy || Boolean(status?.checking) || Boolean(status?.can_update) === false;
    updateBtn.style.display = status?.update_available ? '' : 'none';
  }
  if (outputEl) {
    const log = Array.isArray(update.log) ? update.log : [];
    // Show the installer's tail while it runs and on failure; hide it on a
    // clean success so the card does not keep a wall of download progress.
    const visible = busy || (update.finished_at && update.ok === false);
    outputEl.textContent = visible ? log.slice(-20).join('\n') : '';
    outputEl.style.display = outputEl.textContent ? '' : 'none';
  }
  // "Check for updates first." and a failed check's own error only repeat what
  // the card already says.
  if (reason && !busy && !status?.checking && !detail.includes(reason) && (latest || reason !== 'Check for updates first.')) {
    detailEl.textContent = `${detail} ${reason}`.trim();
  }
}

function showConnectorStatus(status) {
  lastConnectorStatus = status;
  renderCloudflareConnector(status);
  return status;
}

async function refreshCloudflareConnector() {
  return showConnectorStatus(await api('/api/settings/system/cloudflare-tunnel/connector'));
}

// A refused or dropped request never returns a status, so the handler has to
// render the failure itself; otherwise the card keeps its previous text and
// the click looks like it did nothing.
function connectorFailureMessage(prefix, error) {
  const detail = String(error?.message || '').trim().replace(/[.!?]+$/, '');
  return detail ? `${prefix}: ${detail}.` : `${prefix}; the server sent no reason.`;
}

function showConnectorLostContact(error, message = null) {
  if (window.daygleAuth?.redirecting) return;
  // A poll that fails, or that gives up, says nothing about the update itself:
  // it may have finished, or still be running. Do not call it failed; report
  // that the page lost track, keep the known version, and point at a re-check.
  const previous = lastConnectorStatus || {};
  renderCloudflareConnector({
    ...previous,
    update: {
      ...(previous.update || {}),
      lost_contact: true,
      running: false,
      error: message || connectorFailureMessage('Lost contact with Daygle while the connector was updating', error),
    },
  });
}

function showConnectorUpdateFailure(error) {
  if (window.daygleAuth?.redirecting) return;
  // Reuse the last known status so the installed version stays on the card,
  // and report through the update-failure branch: the release is known here,
  // it is the request that never reached the server.
  const previous = lastConnectorStatus || {};
  renderCloudflareConnector({
    ...previous,
    update: {
      ...(previous.update || {}),
      running: false,
      finished_at: Date.now() / 1000,
      ok: false,
      error: connectorFailureMessage('The update did not start', error),
    },
  });
}

let connectorCheckRunning = false;

async function checkCloudflareConnector() {
  if (connectorCheckRunning) return;
  connectorCheckRunning = true;
  renderCloudflareConnector({ ...(lastConnectorStatus || {}), checking: true });
  try {
    showConnectorStatus(await api('/api/settings/system/cloudflare-tunnel/connector/check', { method: 'POST' }));
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    // The request never produced a status (a 403 from a reverse proxy that
    // rewrote Host, a dropped connection, a 5xx): say so on the card instead
    // of leaving it on "Checking…" as if nothing had been tried. The
    // last known version is kept, and the stale release is dropped so the
    // update button is not offered for one this check could not confirm.
    renderCloudflareConnector({
      ...(lastConnectorStatus || {}),
      latest_version: null,
      update_available: null,
      error: connectorFailureMessage('The check did not run', error),
    });
    // Reopening the tab must not repeat a request that is being refused.
    if (lastConnectorStatus) lastConnectorStatus.check_due = false;
  } finally {
    connectorCheckRunning = false;
  }
}

document.getElementById('checkCloudflareConnectorBtn')?.addEventListener('click', guard(checkCloudflareConnector));

// Opening the Network & Access tab compares with the newest release by itself
// when the server has no recent answer (check_due), so the card does not sit on
// "Version Unknown" until someone presses the button. Other tabs ask nothing.
const networkPanel = document.getElementById('panel-network');
function checkConnectorIfDue() {
  if (networkPanel?.hidden || !lastConnectorStatus?.check_due) return;
  guard(checkCloudflareConnector)();
}
networkPanel?.addEventListener('daygle:tab-shown', checkConnectorIfDue);

document.getElementById('updateCloudflareConnectorBtn')?.addEventListener('click', guard(async () => {
  if (!window.confirm('Update the Cloudflare connector now? The tunnel restarts when the update finishes, so the site is briefly unreachable through it.')) return;
  try {
    showConnectorStatus(await api('/api/settings/system/cloudflare-tunnel/connector/update', { method: 'POST' }));
  } catch (error) {
    showConnectorUpdateFailure(error);
    return;
  }
  const deadline = Date.now() + CONNECTOR_POLL_TIMEOUT_MS;
  for (;;) {
    await new Promise((resolve) => setTimeout(resolve, CONNECTOR_POLL_INTERVAL_MS));
    let next;
    try {
      next = await refreshCloudflareConnector();
    } catch (error) {
      showConnectorLostContact(error);
      return;
    }
    if (!next?.update?.running) {
      if (next?.update?.finished_at && next.update.ok) {
        await refreshCloudflareTunnel().catch(() => {});
        setMessage('Cloudflare connector updated.');
      }
      return;
    }
    if (Date.now() > deadline) {
      // Still running when the polling window closes: the card must not sit on
      // "Updating Connector…" forever, and the update may well have finished.
      showConnectorLostContact(null, `Stopped waiting for the update after ${CONNECTOR_POLL_TIMEOUT_MS / 60000} minutes.`);
      return;
    }
  }
}));

try {
  refreshCloudflareConnector().then(checkConnectorIfDue).catch((error) => {
    if (window.daygleAuth?.redirecting) return;
    renderCloudflareConnector({
      read_failed: true,
      error: connectorFailureMessage('Could not read the connector version', error),
    });
  });
} catch {
  // The tunnel card above already surfaces a read failure; never let this
  // optional section break the rest of the settings page.
}


function bindForm(name, label, endpointName = name, payloadBuilder = null, renderer = null) {
  forms[name].addEventListener('submit', guard(async (event) => {
    event.preventDefault();
    const btn = forms[name].querySelector('[type="submit"]');
    if (btn) btn.disabled = true;
    try {
      const body = payloadBuilder ? payloadBuilder() : payloadFor(forms[name]);
      const updated = await api(`/api/settings/system/${endpointName}`, { method: 'PUT', body: JSON.stringify(body) });
      if (renderer) {
        // The GPU Health form edits Celsius values in the account's
        // temperature unit, so its renderer also rewrites the labels/bounds.
        renderer(updated);
      } else {
        const defaults = name === 'retention' ? FORM_DEFAULTS.recording : FORM_DEFAULTS[name];
        fillForm(forms[name], updated, defaults);
        if (name === 'live') {
          syncPixelThresholdPresets(forms.live);
          syncLiveFieldDependencies();
        }
      }
      setMessage(`${label} settings saved.`);
    } finally {
      if (btn) btn.disabled = false;
    }
  }));
}

// GPU Health thresholds are stored in Celsius (nvidia-smi, the payload
// validators and the Admin > System card all use Celsius) but edited in the
// account's temperature unit. renderGpuHealth() shows the saved values in that
// unit and rewrites the labels, min/max bounds, placeholders and help text to
// match; gpuPayload() converts the submitted values back to Celsius.
const GPU_TEMP_FIELDS = [
  { name: 'gpu_temp_warn_c', defaultC: 85, minC: 30, maxC: 120 },
  { name: 'gpu_temp_critical_c', defaultC: 90, minC: 40, maxC: 150 },
];

// Whole degrees in the display unit ('' when the stored value is unusable).
function gpuUnitText(celsius, unit) {
  const value = daygleTemperatureInUnit(celsius, unit);
  return value === null ? '' : String(Math.round(value));
}

function renderGpuHealth(system = {}) {
  const form = forms.gpu;
  if (!form) return;
  const unit = getDaygleTempUnit();
  const symbol = daygleTemperatureSymbol(unit);
  const values = system || {};
  for (const field of GPU_TEMP_FIELDS) {
    const input = form.elements[field.name];
    if (!input) continue;
    const celsius = values[field.name] ?? FORM_DEFAULTS.gpu[field.name] ?? field.defaultC;
    input.value = gpuUnitText(celsius, unit);
    input.min = gpuUnitText(field.minC, unit);
    input.max = gpuUnitText(field.maxC, unit);
    input.placeholder = gpuUnitText(field.defaultC, unit);
  }
  const warnDefault = formatTemperature(85, { unit });
  const criticalDefault = formatTemperature(90, { unit });
  const labels = {
    gpuWarnLabel: `Warn Temperature (${symbol})`,
    gpuCriticalLabel: `Critical Temperature (${symbol})`,
  };
  for (const [id, text] of Object.entries(labels)) {
    const label = document.getElementById(id);
    if (label) label.textContent = text;
  }
  const tips = {
    gpuWarnTip: `The dashboard GPU card turns amber at this temperature. Default: ${warnDefault}`,
    gpuCriticalTip: `The dashboard GPU card turns red at this temperature - treat it as the card's throttle limit (the Tesla P4 throttles at ~${criticalDefault}). Default: ${criticalDefault}`,
  };
  for (const [id, text] of Object.entries(tips)) {
    const tip = document.getElementById(id);
    if (!tip) continue;
    tip.dataset.tip = text;
    tip.title = text;
    tip.setAttribute('aria-label', `Help: ${text}`);
  }
  const help = document.getElementById('gpuHealthHelp');
  if (help) {
    help.textContent = `These values apply to the GPU card on Admin → System. The defaults match the Tesla P4's ~${criticalDefault} throttle ceiling; tune them to your own card's limit.`;
    help.title = help.textContent;
  }
}

// payloadFor() parses the inputs as integers in the display unit; the API
// stores Celsius, so convert the thresholds back before sending them.
function gpuPayload() {
  const data = payloadFor(forms.gpu);
  const unit = getDaygleTempUnit();
  for (const field of GPU_TEMP_FIELDS) {
    const value = data[field.name];
    if (value === undefined) continue;
    const celsius = daygleTemperatureFromUnit(value, unit);
    data[field.name] = celsius === null ? value : Math.round(celsius);
  }
  return data;
}

bindForm('live', 'Live');
bindForm('recording', 'Recording');
bindForm('retention', 'Retention', 'recording');
bindForm('storage', 'Storage');
bindForm('auth', 'Login security');
bindForm('network', 'LAN & proxy');
bindForm('gpu', 'GPU health', 'gpu', gpuPayload, renderGpuHealth);

// Refill the Live Performance form from FORM_DEFAULTS.live (the same source
// loadSettings() falls back to when the API omits a key). The change only
// lands once the user saves, so the button is safe to abandon. A server value
// can always be recovered by reloading the page before saving.
function bindDefaultsReset(buttonId, formName, label) {
  document.getElementById(buttonId)?.addEventListener('click', guard(() => {
    if (!window.confirm(`Reset ${label} to the defaults? Nothing changes until you save.`)) return;
    fillForm(forms[formName], {}, FORM_DEFAULTS.recording);
    setMessage(`${label} fields reset to defaults. Save to apply.`);
  }));
}

document.getElementById('resetLiveDefaultsBtn')?.addEventListener('click', guard(() => {
  if (!window.confirm('Reset the Live Performance form to the defaults? Nothing changes until you save.')) return;
  fillForm(forms.live, {}, FORM_DEFAULTS.live);
  syncPixelThresholdPresets(forms.live);
  syncLiveFieldDependencies();
  setMessage('Live Performance fields reset to defaults. Save to apply.');
}));
bindDefaultsReset('resetRecordingDefaultsBtn', 'recording', 'Recording Clips');
bindDefaultsReset('resetRetentionDefaultsBtn', 'retention', 'Retention');

emailForm?.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  renderEmail(await api('/api/settings/alert-email', { method: 'PUT', body: JSON.stringify(emailPayload(emailForm)) }));
  setMessage('Mail server settings saved.');
}));

pushForm?.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  renderPush(await api('/api/settings/alert-push', { method: 'PUT', body: JSON.stringify(pushPayload(pushForm)) }));
  setMessage('Push notification settings saved.');
}));

document.getElementById('cameraOfflineForm')?.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  const form = document.getElementById('cameraOfflineForm');
  const data = payloadFor(form);
  // Offline delay must be a positive integer; fall back to 1 when left blank.
  if (!Number.isFinite(data.offline_delay_minutes)) data.offline_delay_minutes = 1;
  const picker = document.getElementById('cameraOfflineRecipients');
  if (picker) data.recipients = pickedRecipients(picker);
  const pushPicker = document.getElementById('cameraOfflinePushRecipients');
  if (pushPicker) data.push_recipients = pickedRecipients(pushPicker);
  const updated = await api('/api/settings/camera-offline', { method: 'PUT', body: JSON.stringify(data) });
  renderCameraOffline(updated);
  setMessage('Camera offline alert settings saved.');
}));

testPushBtn?.addEventListener('click', guard(async () => {
  testPushBtn.disabled = true;
  setMessage('Sending test notification...');
  try {
    // Ticked users get it on their own topics; nobody ticked sends to the
    // shared topic.
    const recipients = pickedRecipients(document.getElementById('testPushRecipients'));
    const result = await api('/api/settings/alert-push/test', {
      method: 'POST',
      body: JSON.stringify({ settings: pushPayload(pushForm), recipients }),
    });
    setMessage(`Test notification sent to ${(result.topics || []).join(', ')}.`);
  } finally {
    testPushBtn.disabled = false;
  }
}));

testEmailBtn?.addEventListener('click', guard(async () => {
  const recipients = pickedRecipients(testEmailRecipient);
  testEmailBtn.disabled = true;
  setMessage('Sending test email...');
  try {
    // Ticked users resolve to their current address server-side; nobody
    // ticked sends to the From address.
    const result = await api('/api/settings/alert-email/test', {
      method: 'POST',
      body: JSON.stringify({ settings: emailPayload(emailForm), recipients }),
    });
    setMessage(`Test email sent to ${(result.recipients || []).join(', ')}.`);
  } finally {
    testEmailBtn.disabled = false;
  }
}));

document.getElementById('purgeRecordingsBtn').addEventListener('click', guard(async () => {
  const result = await api('/api/recordings/purge', { method: 'POST' });
  setMessage(`Purged ${result.purged} recording(s), deleted ${result.files_deleted} file(s).`);
}));

// Settings → Maintenance → Log Maintenance: manual clear-down of the
// diagnostic logs without touching events, recordings or settings. The
// endpoints are the same admin-gated clears the Camera Log and AI Log pages
// use (DELETE /api/camera-log, DELETE /api/ai-log); the confirm copy matches
// camera-log.js so the wording stays consistent across entry points.
document.getElementById('purgeCameraLogBtn').addEventListener('click', guard(async () => {
  if (!window.confirm('Clear all camera diagnostic events? This cannot be undone.')) return;
  const result = await api('/api/camera-log', { method: 'DELETE' });
  setMessage(`Cleared ${result.deleted} camera log event(s).`);
}));

document.getElementById('clearAiLogBtn').addEventListener('click', guard(async () => {
  if (!window.confirm('Clear all AI log events? This cannot be undone.')) return;
  const result = await api('/api/ai-log', { method: 'DELETE' });
  setMessage(`Cleared ${result.deleted} AI log event(s).`);
}));

// Undelivered alerts (app.alert_outbox): the server retries on its own; these
// buttons only let an admin force the timing.
document.getElementById('alertOutboxRefreshBtn')?.addEventListener('click', guard(async () => {
  await refreshAlertOutbox();
}));

document.getElementById('alertOutboxRetryAllBtn')?.addEventListener('click', guard(async () => {
  const result = await api('/api/alerts/outbox/retry', { method: 'POST' });
  setMessage(`${Number(result?.queued || 0)} queued delivery(ies) will be retried within the next half minute.`);
  await refreshAlertOutbox();
}));

document.getElementById('alertOutboxList')?.addEventListener('click', guard(async (event) => {
  const button = event.target.closest('[data-outbox-retry]');
  if (!button) return;
  button.disabled = true;
  try {
    const result = await api(`/api/alerts/outbox/${Number(button.dataset.outboxRetry)}/retry`, { method: 'POST' });
    setMessage(result?.status === 'delivered'
      ? 'Queued alert delivered.'
      : `Still undelivered (${result?.status || 'error'}): ${result?.error || 'no detail'}`);
  } finally {
    await refreshAlertOutbox();
  }
}));


// ─── Automatic Backups ─────────────────────────────────────────────────────
const backupForm = document.getElementById('backupScheduleForm');
let backupDrives = [];
let savedBackupDrive = '';

function backupSizeText(bytes) {
  const gb = Number(bytes) / 1024 ** 3;
  if (gb >= 1000) return `${(gb / 1024).toFixed(1)} TB`;
  if (gb >= 1) return `${gb.toFixed(gb >= 10 ? 0 : 1)} GB`;
  return `${Math.max(0.1, gb * 1024).toFixed(1)} MB`;
}

function renderBackupStatus(status) {
  const panel = document.getElementById('backupScheduleStatus');
  const last = status?.last_success
    ? `Last backup: ${formatDateTime(status.last_success)} (${backupSizeText(status.size_bytes)}), saved as ${status.file}` : '';
  const lines = [];
  if (status?.running) lines.push('A backup is being made…');
  else if (status?.error) lines.push(`The last backup failed (${formatDateTime(status.last_failure)}): ${status.error}`);
  if (last) lines.push(last);
  panel.hidden = !lines.length;
  panel.className = `status-panel ${status?.error && !status.running ? 'status-error' : 'status-ok'}`;
  panel.innerHTML = lines.map((line) => `<div>${escapeHtml(line)}</div>`).join('');
  document.getElementById('backupNowBtn').disabled = Boolean(status?.running) || !savedBackupDrive;
  if (status?.running) startPageInterval(pollBackupStatus, 3000);
  else stopPageInterval(pollBackupStatus);
}

async function pollBackupStatus() {
  try {
    renderBackupStatus((await api('/api/settings/system/backup-schedule?drives=0')).status);
  } catch { /* the next tick asks again */ }
}

// Which drives can be chosen depends on what is backed up: a full backup must
// not go to the disk the recordings are on.
function renderBackupDrives(selected) {
  const contents = backupForm.elements.contents.value;
  const options = ['<option value="">Choose a Drive</option>'];
  if (selected && !backupDrives.some((drive) => drive.path === selected)) {
    options.push(`<option value="${escapeHtml(selected)}">${escapeHtml(selected)} - Not Connected</option>`);
  }
  for (const drive of backupDrives) {
    const problem = drive.problems?.[contents] || '';
    const free = drive.free_bytes === null || drive.free_bytes === undefined ? '' : ` - ${backupSizeText(drive.free_bytes)} Free`;
    options.push(`<option value="${escapeHtml(drive.path)}"${problem && drive.path !== selected ? ' disabled' : ''}>${escapeHtml(drive.path + free)}</option>`);
  }
  backupForm.elements.drive.innerHTML = options.join('');
  backupForm.elements.drive.value = selected;
  const help = document.getElementById('backupDriveHelp');
  const notes = backupDrives.filter((drive) => drive.problems?.[contents]).map((drive) => `${drive.path}: ${drive.problems[contents]}`);
  if (!backupDrives.length) {
    notes.push('No other drive was found. Mount one on the server under /mnt, /media, /srv or /backup, then reload this page.');
  }
  help.textContent = notes.join(' ');
  help.hidden = !notes.length;
}

function syncBackupFields() {
  setFieldInactive(backupForm.elements.weekday, backupForm.elements.frequency.value !== 'weekly', 'Only used for a weekly backup.');
}

function renderBackupSchedule({ settings, status, drives }) {
  if (drives) backupDrives = drives;
  savedBackupDrive = settings.drive;
  for (const key of ['enabled', 'contents', 'frequency', 'weekday', 'time', 'keep']) {
    backupForm.elements[key].value = String(settings[key]);
  }
  renderBackupDrives(settings.drive);
  syncBackupFields();
  renderBackupStatus(status);
}

backupForm.addEventListener('change', (event) => {
  if (event.target.name === 'contents') renderBackupDrives(backupForm.elements.drive.value);
  syncBackupFields();
});

backupForm.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  const data = Object.fromEntries(new FormData(backupForm).entries());
  data.enabled = data.enabled === 'true';
  data.weekday = Number(data.weekday);
  data.keep = Number(data.keep);
  renderBackupSchedule(await api('/api/settings/system/backup-schedule', { method: 'PUT', body: JSON.stringify(data) }));
  setMessage(data.enabled ? 'Automatic backups saved.' : 'Automatic backups saved. They are off.');
}));

document.getElementById('backupNowBtn').addEventListener('click', guard(async () => {
  renderBackupStatus((await api('/api/settings/system/backup-schedule/run', { method: 'POST' })).status);
  setMessage('Backup started.');
}));

const fullBackupLink = document.getElementById('fullBackupLink');
fullBackupLink?.addEventListener('click', () => {
  // Full backups zip the database plus every recording/snapshot file, so they
  // can take a while to assemble on large libraries. Keep the user informed
  // while the browser waits for the archive to be generated.
  setMessage('Generating full backup (database + recordings + snapshots + models)...');
});

forms.databaseRestore.addEventListener('submit', guard(async (event) => {
  event.preventDefault();
  if (!window.confirm('Restore this backup? A database backup replaces site data. A full ZIP backup also restores recordings, snapshots, and model assets. The current state is saved to a safety backup first, and recordings made after this backup leave the list (their files are kept for 14 days). Everyone, including you, has to sign in again afterwards.')) return;
  const formData = new FormData(forms.databaseRestore);
  const result = await api('/api/settings/system/database/restore', { method: 'POST', body: formData });
  forms.databaseRestore.reset();
  // The restore signed everyone out, so the next request goes to the sign-in
  // page: show the result, with the safety backup's path, before that.
  window.alert(`${result.message}\n\nSafety backup, kept for 14 days: ${result.safety_backup}\n\nPlease sign in again.`);
  await loadSettings();
}));


// Separate from the other settings: looking at a network drive can take a while.
window.daygleAuthReady.then(() => api('/api/settings/system/backup-schedule')).then(renderBackupSchedule).catch((error) => {
  if (window.daygleAuth?.redirecting) return;
  const help = document.getElementById('backupDriveHelp');
  help.textContent = `Automatic backups could not be loaded: ${error.message}`;
  help.hidden = false;
});

loadSettings().catch((error) => {
  // Skip UI updates if api() triggered a 401 redirect
  if (window.daygleAuth?.redirecting) return;
  setMessage(error.message, true);
});

function initSoftwareUpdateSection() {
  const checkBtn = document.getElementById('checkUpdateBtn');
  const applyBtn = document.getElementById('applyUpdateBtn');
  const statusEl = document.getElementById('updateStatus');
  const outputEl = document.getElementById('updateOutput');
  if (!checkBtn) return;

  function showUpdateStatus(message, type = '') {
    if (!statusEl) return;
    statusEl.style.display = '';
    // Callers pass HTML-formatted messages (e.g. `<strong>Update
    // available:</strong>`) with every dynamic value routed through
    // escapeHtml() before interpolation, so innerHTML is safe here.
    // Using innerHTML rather than textContent lets semantic markup
    // (bold, links, arrows) render properly for end users.
    statusEl.innerHTML = String(message ?? '');
    statusEl.className = 'status-panel' + (type ? ` status-${type}` : '');
  }

  function showUpdateOutput(text) {
    if (!outputEl) return;
    outputEl.style.display = text ? '' : 'none';
    outputEl.textContent = text;
  }

  checkBtn.addEventListener('click', async () => {
    checkBtn.disabled = true;
    if (applyBtn) applyBtn.style.display = 'none';
    showUpdateStatus('Checking for updates...', '');
    showUpdateOutput('');
    try {
      const result = await api('/api/update/check', { method: 'POST' });
      if (result.error) {
        showUpdateStatus(`Could not reach GitHub: ${escapeHtml(result.error)}`, 'error');
        return;
      }
      const current = escapeHtml(result.current_version || 'unknown');
      const latest = escapeHtml(result.latest_version || 'unknown');
      if (result.update_available) {
        const notesHtml = result.release_notes
          ? `<p class="muted" style="margin-top:.5rem;white-space:pre-wrap">${escapeHtml(result.release_notes.slice(0, 600))}</p>`
          : '';
        showUpdateStatus(
          `<strong>Update available:</strong> v${current} &rarr; v${latest}${notesHtml}`,
          'warning',
        );
        if (applyBtn) applyBtn.style.display = '';
      } else {
        showUpdateStatus(`You are running the latest version (v${current}).`, 'ok');
      }
    } catch (err) {
      // Skip UI updates if api() triggered a 401 redirect
      if (window.daygleAuth?.redirecting) return;
      showUpdateStatus(`Check failed: ${escapeHtml(err.message)}`, 'error');
    } finally {
      checkBtn.disabled = false;
    }
  });

  applyBtn?.addEventListener('click', async () => {
    if (!confirm('Apply the update now? The service will restart automatically if running under systemd. Make sure to save any open settings first.')) return;
    applyBtn.disabled = true;
    checkBtn.disabled = true;
    showUpdateStatus('Downloading and applying update - this may take a minute...', '');
    showUpdateOutput('');
    try {
      const result = await api('/api/update/apply', { method: 'POST' });
      showUpdateOutput(result.output || '');
      if (result.ok) {
        const restartMsg = result.service_restart_scheduled
          ? ' The service is restarting - please refresh this page in a few seconds.'
          : ' Restart the service manually to apply changes.';
        showUpdateStatus(
          `Update applied successfully. New version: v${escapeHtml(result.new_version || 'unknown')}.${restartMsg}`,
          'ok',
        );
        applyBtn.style.display = 'none';
        const versionEl = document.getElementById('currentVersion');
        if (versionEl && result.new_version) versionEl.textContent = result.new_version;
      } else {
        showUpdateStatus(`Update failed. ${escapeHtml(result.message || '')} See output below for details.`, 'error');
      }
    } catch (err) {
      // Skip UI updates if api() triggered a 401 redirect
      if (window.daygleAuth?.redirecting) return;
      showUpdateStatus(`Update failed: ${escapeHtml(err.message)}`, 'error');
    } finally {
      applyBtn.disabled = false;
      checkBtn.disabled = false;
    }
  });
}

initSoftwareUpdateSection();

startCleanBtn?.addEventListener('click', guard(async () => {
  const confirmed = confirm('Start clean now? This permanently deletes events, alerts, and all recordings, including saved videos. Settings and users are kept.');
  if (!confirmed) return;

  const phrase = prompt('Type START CLEAN to confirm this irreversible action.');
  if (phrase !== 'START CLEAN') {
    setMessage('Start clean cancelled. Confirmation phrase did not match.');
    return;
  }

  startCleanBtn.disabled = true;
  setMessage('Starting clean reset...');
  try {
    const result = await api('/api/system/runtime-data', { method: 'DELETE' });
    const deleted = result?.deleted || {};
    setMessage(
      `Clean start complete. Deleted ${Number(deleted.recordings || 0)} recordings, ${Number(deleted.events || 0)} events, and ${Number(deleted.alerts || 0)} alerts. Settings were preserved.`,
    );
  } finally {
    startCleanBtn.disabled = false;
  }
}));

// ---- Tab navigation ----------------------------------------------------
// Groups the settings cards into panels switched by the tab bar. The shared
// implementation (ARIA tabs pattern + URL-hash deep-linking) lives in
// utils.js as initDaygleTabs() so the onnx page can reuse it.
initDaygleTabs();

function refreshCloudflareTunnelSafely() {
  return refreshCloudflareTunnel().catch((error) => {
    if (!window.daygleAuth?.redirecting) renderCloudflareTunnelReadError(error);
  });
}

refreshCloudflareTunnelSafely();
// startPageInterval (web/utils.js) already skips the tick while the tab is
// hidden and refreshes the tunnel status on refocus, so the manual
// document.hidden check this used to carry is no longer needed.
startPageInterval(refreshCloudflareTunnelSafely, 15000);
