// models.js - Intelligence > Models (object and face-detection models plus
// the detection runtime settings). One script serves three pages, each of
// which holds only some of the sections, so every section is optional:
//   /models          (models.html)          object status + object library
//   /models/faces    (arcface.html)         face-detection status + library,
//                                           beside arcface.js (recognition)
//   /models/settings (models-settings.html) the detection settings form
// Wrapped in its own scope because arcface.js shares the Face Models page
// and declares some of the same top-level names.
(() => {
const aiForm = document.getElementById('aiSettingsForm');
const messageEl = document.getElementById('settingsMessage');
// Two separate status cards: the PRIMARY object detector and the parallel
// face-detection pass, mirroring how they actually run side by side.
const objectStatusPanel = document.getElementById('objectStatusPanel');
const faceStatusPanel = document.getElementById('faceStatusPanel');
const objectModelList = document.getElementById('objectModelList');
const faceModelList = document.getElementById('faceModelList');
const objectModelsCard = document.getElementById('objectModelsCard');
const faceModelsCard = document.getElementById('faceModelsCard');
const objectModelsEmpty = document.getElementById('objectModelsEmpty');
const faceModelsEmpty = document.getElementById('faceModelsEmpty');
// First-run state: no model installed, so object detection is off. Nothing is
// downloaded on first start any more, so this notice (plus the hint under the
// catalog) is how a new install is told what to do.
const firstRunNotice = document.getElementById('firstRunNotice');
const firstRunChooseModelBtn = document.getElementById('firstRunChooseModelBtn');
const recommendedModelName = document.getElementById('recommendedModelName');
const objectModelCount = document.getElementById('objectModelCount');
const faceModelCount = document.getElementById('faceModelCount');
const objectModelUpdatesMessage = document.getElementById('objectModelUpdatesMessage');
const faceModelUpdatesMessage = document.getElementById('faceModelUpdatesMessage');
let modelUpdateMap = {};
// Families whose "Check for updates" banner has actually run this session, so
// the post-action refresh only ever rewrites a banner the operator has seen.
const updateCheckFamilies = new Set();
// Track per-card message timeouts so rapid actions don't clear new messages
const modelMessageTimeouts = {};
// Per-card status messages, keyed by card id. Every card action ends in
// loadModels(), which rebuilds all the card DOM; without this map the
// confirmation written at the end of one action is destroyed by the next
// action's rebuild (and by a follow-up update check), leaving the operator
// with no in-page sign the previous download/update finished.
const modelCardMessages = {};

// api() is provided by web/utils.js (loaded before this script). 401 still
// throws (after redirecting to /login); reload failures on PUT
// /api/settings/ai flow through the SUCCESS branch as a 200 payload with
// `reload_succeeded: false` / `last_detector_error` rendered by renderAi()
// below, so this page's error messages come from the JSON shape rather than
// the catch handler. No local api() needed.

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
      };
      if (acronyms[normalized]) return acronyms[normalized];
      return word.charAt(0).toUpperCase() + word.slice(1).toLowerCase();
    })
    .join(' ');
}

function displayValue(value, fallback = 'None') {
  if (value === null || value === undefined || value === '') return fallback;
  return titleCaseWords(String(value));
}

function setMessage(text, isError = false) {
  if (messageEl) messageEl.textContent = text;
  if (text) window.showToast(text, isError);
}

/**
 * Show a status message inside a specific model card.
 * @param {string} modelId - The model ID (e.g. 'yolo26n')
 * @param {string} text - Message to display
 * @param {string} type - 'loading' | 'success' | 'error' | 'info'
 */
function setModelMessage(key, text, type = 'info') {
  // One card holds every variant of a model, so resolve the button's variant
  // key to that card (and key the stored message by it).
  const modelId = modelCardId(key);
  // Clear any pending timeout so rapid actions don't clear new messages
  if (modelMessageTimeouts[modelId]) {
    clearTimeout(modelMessageTimeouts[modelId]);
    delete modelMessageTimeouts[modelId];
  }
  const card = document.getElementById(`model-card-${modelId}`);
  if (!card) return;
  let msgEl = card.querySelector('.model-card-message');
  if (!msgEl) {
    msgEl = document.createElement('div');
    msgEl.className = 'model-card-message';
    const actionsEl = card.querySelector('.model-card-actions');
    if (actionsEl) {
      actionsEl.parentNode.insertBefore(msgEl, actionsEl);
    } else {
      card.appendChild(msgEl);
    }
  }
  msgEl.textContent = text;
  msgEl.className = `model-card-message model-card-message-${type}`;
  if (!text) {
    msgEl.classList.add('model-card-message-hidden');
    delete modelCardMessages[modelId];
  } else {
    modelCardMessages[modelId] = { text, type };
  }
}

function formPayload(form) {
  const data = Object.fromEntries(new FormData(form).entries());
  data.enabled = data.enabled === 'true';
  // Secondary face pass: Enabled/Disabled select posts 'true'/'false'. A
  // blank face_confidence is dropped so the stored value (default 0.45)
  // is left untouched.
  if ('face_enabled' in data) data.face_enabled = data.face_enabled === 'true';
  if ('face_confidence' in data && data.face_confidence === '') delete data.face_confidence;
  else if ('face_confidence' in data) data.face_confidence = Number(data.face_confidence);
  // ``use_io_binding`` is an Enabled/Disabled select posting 'true'/'false';
  // coerce to a real bool so the payload matches the API's JSON shape.
  if ('use_io_binding' in data) data.use_io_binding = data.use_io_binding === 'true';
  for (const key of ['iou_threshold', 'confidence']) if (data[key] !== '') data[key] = Number(data[key]);
  for (const key of ['inference_threads', 'max_concurrent_inferences']) {
    if (data[key] !== '') data[key] = Number.parseInt(data[key], 10);
    else delete data[key];
  }
  data.gpu_mem_limit = data.gpu_mem_limit_gb !== ''
    ? Math.round(parseFloat(data.gpu_mem_limit_gb) * 1024 * 1024 * 1024)
    : 0;
  delete data.gpu_mem_limit_gb;
  // confidence_only_nms is a tri-state select ('auto' | 'on' | 'off'); its
  // string value posts through as-is and validate_ai_settings normalises it.
  return data;
}

function renderStatus(status) {
  // ``Model`` is the only row whose value can be HTML markup (the
  // ``status.model_name`` branch embeds a ``<span class="muted">`` for the
  // secondary path text). Building the row with ``safeHtml`` keeps that
  // literal span intact while still passing ``status.model_name`` /
  // ``status.model_path`` through ``escapeHtml``; the no-name branch falls
  // through to a plain-text row.
  const modelRow = status.model_name
    ? safeHtml`<div><span>Model</span><strong>${status.model_name} <span class="muted" style="font-weight:400;font-size:12px">${status.model_path || ''}</span></strong></div>`
    : safeHtml`<div><span>Model</span><strong>${status.model_path || 'Not Set'}</strong></div>`;
  // Precision: show what's ACTUALLY running (after any int8/fp16 fallback),
  // and flag when it differs from what was requested so a silent fallback to
  // fp32 is visible rather than buried in the log.
  const activePrec = status.active_precision;
  const requestedPrec = String(status.precision || 'fp32').toLowerCase();
  let precisionText;
  if (!activePrec) {
    precisionText = 'N/A';
  } else if (activePrec !== requestedPrec) {
    precisionText = `${activePrec.toUpperCase()} (requested ${requestedPrec.toUpperCase()})`;
  } else {
    precisionText = activePrec.toUpperCase();
  }
  // Two separate status cards mirroring how detection actually runs:
  // the PRIMARY object detector card, and the parallel face pass card.
  // Only rows that can tell the operator something they don't already know
  // are shown: Object Detection (whose failure states carry the detail the
  // old Model Exists / Detector Loaded / ONNX Runtime Installed rows used to
  // spell out), plus what is running and how (Model, Resolution, Precision,
  // Device). The backend is always ONNX -- the validator rejects every other
  // backend -- so that row was pure noise and is gone.
  const statusText = {
    'onnx active': 'Running',
    'ai disabled': 'Disabled',
    'model missing': 'Model missing',
    'model failed': 'Model failed',
  }[String(status.mode || '').toLowerCase()] || displayValue(status.mode, 'Unknown');
  const objectRows = [
    safeHtml`<div><span>Object Detection</span><strong class="ai-mode ${String(status.mode || '').toLowerCase().replace(/\s+/g, '-')}">${statusText}</strong></div>`,
    modelRow,
    safeHtml`<div><span>Resolution</span><strong>${status.model_input_size || 'N/A'}</strong></div>`,
    safeHtml`<div><span>Precision</span><strong>${precisionText}</strong></div>`,
    // Which device inference is actually running on (resolved from ORT's live
    // provider list), so ``Device: Auto`` is unambiguous and a CUDA-to-CPU
    // fallback is visible. Also tells the operator which half of the Advanced
    // settings (CPU vs GPU group) applies to their host.
    safeHtml`<div><span>Device</span><strong>${status.active_device || 'N/A'}</strong></div>`,
  ];
  // Widescreen models only (null for a square one): the square model that runs
  // the close-ups, which would lose detail on a widescreen input.
  if (typeof status.square_model_path === 'string') {
    objectRows.push(status.square_model_path
      ? safeHtml`<div><span>Close-Ups</span><strong>${status.square_model_path.split('/').pop()}</strong></div>`
      : safeHtml`<div class="wide"><span>Close-Ups</span><strong>No square size of this model is installed, so close-ups lose some detail. Download one below; it is used automatically.</strong></div>`);
  }
  // Only surface the error row when there's an actual error -- a full-width
  // "None" row just wastes space on an otherwise healthy panel.
  if (status.last_detector_error) {
    objectRows.push(safeHtml`<div class="wide"><span>Last Detector Error</span><strong>${status.last_detector_error}</strong></div>`);
  }
  // Legacy-state warning: a face-family file in the PRIMARY object slot
  // means only faces are detected -- no objects, no object recordings. The
  // server heals this automatically at startup; show why detection looks
  // broken if it ever persists (e.g. heal could not run).
  if (status.primary_is_face_model) {
    objectRows.push(safeHtml`<div class="wide"><span style="color:var(--danger)">Object Detection</span><strong style="color:var(--danger)">${status.model_path || 'The active model'} is a face model running as the object detector - object detection is disabled. Restart the server to auto-migrate it to the Face Model slot, or select an object model above.</strong></div>`);
  }
  // First-run / missing-model call to action. Shown whenever the configured
  // object model is not on disk, which on a fresh install is the normal state:
  // nothing is downloaded at first start, so the operator has to choose a
  // model before anything is detected. The rows above still spell out the
  // technical reason; this is the "here is what to do next" panel.
  if (firstRunNotice) {
    // Gated on the master AI toggle too: with detection deliberately off,
    // "no model installed" is not the reason and the notice would just nag.
    const aiEnabled = status.enabled === undefined
      || String(status.enabled).toLowerCase() !== 'false';
    const noModel = aiEnabled && (
      status.model_exists === false
      || String(status.mode || '').toLowerCase() === 'model missing'
    );
    firstRunNotice.hidden = !noModel;
  }
  if (objectStatusPanel) objectStatusPanel.innerHTML = objectRows.join('');

  // Face pass card: always rendered so the parallel architecture stays
  // visible -- Disabled when off, Loaded/Not loaded when on.
  // Face Model mirrors the primary card's Model row: bold catalog name with
  // the path muted beside it. Load state stays on the Face Detection row
  // above and the Face Model Error row below, exactly like the object card
  // (where Status carries the state).
  const faceModelRow = status.face_model_name
    ? safeHtml`<div><span>Face Model</span><strong>${status.face_model_name} <span class="muted" style="font-weight:400;font-size:12px">${status.face_model_path || ''}</span></strong></div>`
    : safeHtml`<div><span>Face Model</span><strong>${status.face_model_path || 'Not Set'}</strong></div>`;
  // Face Confidence is intentionally NOT shown here: it defaults to inheriting
  // the global Min Confidence, so a static "Inherit Min Confidence" row was
  // noise. The value is still editable under Settings.
  const faceRows = [
    safeHtml`<div><span>Face Detection</span><strong class="ai-mode ${status.face_enabled ? 'onnx-active' : 'ai-disabled'}">${status.face_enabled ? 'Enabled' : 'Disabled'}</strong></div>`,
    faceModelRow,
  ];
  if (status.face_enabled && status.face_model_loaded === false) {
    faceRows.push(safeHtml`<div class="wide"><span style="color:var(--danger)">Face Model Error</span><strong style="color:var(--danger)">${status.face_model_path ? `Face model not found or failed to load: ${status.face_model_path}` : 'No face model selected - download one below, then choose it under Settings.'}</strong></div>`);
  }
  if (faceStatusPanel) faceStatusPanel.innerHTML = faceRows.join('');
}

function renderAi(settings) {
  if (aiForm) fillAiForm(settings);
  renderStatus(settings);
  if (settings.reload_succeeded === false) setMessage(`Settings saved, but detector reload failed: ${settings.reload_error || settings.last_detector_error}`);
  // Where the status panel is shown it already carries the error in its
  // Last Detector Error row; only echo it on pages without that panel.
  else if (messageEl) messageEl.textContent = settings.last_detector_error && !objectStatusPanel ? `Detector warning: ${settings.last_detector_error}` : '';
}

// The Settings tab's form; the other pages only show status.
function fillAiForm(settings) {
  for (const [key, value] of Object.entries(settings)) {
    const el = aiForm.elements[key];
    if (!el) continue;
    // Checkboxes reflect via ``.checked`` (``value=`` doesn't reflect state);
    // text/number/select controls use ``.value``. A select value with no
    // matching option falls back to the first option, which is the default.
    if (el.type === 'checkbox') {
      el.checked = Boolean(value);
    } else {
      el.value = String(value ?? '');
    }
  }
  if (aiForm.elements['gpu_mem_limit_gb']) {
    const limitBytes = settings.gpu_mem_limit;
    aiForm.elements['gpu_mem_limit_gb'].value = (limitBytes != null && limitBytes > 0)
      ? (limitBytes / (1024 * 1024 * 1024)).toFixed(1)
      : '0';
  }
  // Face Model Path (readonly, Advanced > Paths): mirrors the persisted
  // face_model_path without clashing with the Face Model SELECT of the same
  // settings key, which renderAi's generic loop above populates.
  if (aiForm.elements['face_model_path_display']) {
    aiForm.elements['face_model_path_display'].value = String(settings.face_model_path ?? '');
  }
  // Min Confidence: a blank field must not send '' (the backend would treat
  // it as missing and fall back to 0.45 anyway), and ``0`` is a legitimate
  // persisted value, not 'unset' - so coerce here instead of letting the
  // generic loop above pass raw values through.
  if (aiForm.elements['confidence']) {
    const conf = settings.confidence == null ? NaN : Number(settings.confidence);
    aiForm.elements['confidence'].value = Number.isFinite(conf) ? String(conf) : '0.45';
  }
  renderFilesInUse();
  syncFaceModelField();
}

// Settings tab: the model/labels paths post with the form as hidden inputs
// and are shown here as plain text - they are chosen on the model tabs.
function renderFilesInUse() {
  const target = document.getElementById('modelFilesInUse');
  if (!target || !aiForm) return;
  const rows = [
    ['Object model', aiForm.elements['model_path']?.value],
    ['Face model', aiForm.elements['face_model_path_display']?.value],
    ['Labels', aiForm.elements['labels_path']?.value],
  ];
  target.innerHTML = rows
    .map(([name, value]) => `<span>${escapeHtml(name)}: <code>${escapeHtml(value || 'Not configured')}</code></span>`)
    .join('');
}

function syncFaceModelField() {
  const field = document.getElementById('faceModelSelect');
  const toggle = aiForm?.elements['face_enabled'];
  if (!field || !toggle) return;
  setFieldInactive(field, toggle.value !== 'true', 'Used when Face Detection is enabled.');
}

// Fill one library (object or face) when this page has it.
//
// The API returns one row per installed resolution plus a "-new" download row
// for every installed model, all sharing the catalog ``id``. Rendering those
// rows 1:1 showed the same model two or three times, interleaved with the
// catalog. Group them by model instead: one card per INSTALLED model (its
// resolutions as rows inside it, plus an "add another size" control), then a
// compact catalog of the models that are not installed yet.
function renderLibrary(card, list, empty, count, familyModels) {
  if (!list) return;
  if (card) card.hidden = false;
  const groups = groupModels(familyModels);
  const installedGroups = groups.filter((g) => g.variants.length);
  const catalogGroups = groups.filter((g) => !g.variants.length);
  const sections = [];
  if (installedGroups.length) {
    sections.push(`
      <div class="model-library-section">
        <h3 class="model-library-section-title">Installed <span class="model-library-section-count">${installedGroups.length}</span></h3>
        <div class="model-card-grid">${installedGroups.map(renderInstalledCard).join('')}</div>
      </div>`);
  }
  if (catalogGroups.length) {
    sections.push(`
      <div class="model-library-section">
        <h3 class="model-library-section-title">${installedGroups.length ? 'More Models' : 'Available Models'} <span class="model-library-section-count">${catalogGroups.length}</span></h3>
        ${renderCatalog(catalogGroups)}
      </div>`);
  }
  list.innerHTML = sections.join('');
  if (empty) empty.hidden = groups.length > 0;
  if (count) {
    count.textContent = groups.length
      ? `${installedGroups.length} installed · ${groups.length} available`
      : '0 models';
  }
}

// Card keys are variant ids (``yolo26s-768``, ``yolo26s-new``) but one card
// now holds every variant of a model, so map each key to its model's card.
const cardIdByKey = {};
function modelCardId(key) {
  return cardIdByKey[key] || key;
}

function groupModels(familyModels) {
  const groups = new Map();
  for (const m of familyModels) {
    let group = groups.get(m.id);
    if (!group) {
      group = { id: m.id, base: null, variants: [] };
      groups.set(m.id, group);
    }
    cardIdByKey[m.variant_id || m.id] = m.id;
    if (m.installed) group.variants.push(m);
    else if (!group.base) group.base = m;
  }
  for (const group of groups.values()) {
    // The download row always exists, but fall back to an installed row (its
    // label carries the " · 640×640" suffix, so strip it) just in case.
    const info = group.base || group.variants[0];
    group.info = info;
    group.label = group.base ? info.label : String(info.label || '').replace(/\s·\s\d+×\d+$/, '');
    group.downloadKey = group.base ? (group.base.variant_id || group.base.id) : `${group.id}-new`;
  }
  return [...groups.values()];
}

const RESOLUTION_OPTIONS = [
  [320, '320 (Fast)'], [416, '416'], [480, '480'], [512, '512'], [640, '640 (Default)'],
  [768, '768'], [800, '800'], [896, '896'], [1024, '1024 (Accurate)'], [1280, '1280 (Max)'],
];

// 16:9 exports: the picture at the same scale as a square model of the same
// width, without the grey bars above and below it.
const WIDESCREEN_OPTIONS = ['640x384', '768x448', '832x480', '1024x576', '1280x736'];

// The size an installed row was exported at, as the API takes it: 640, or
// '640x384' for a widescreen model.
function variantSize(m) {
  return m.export_size || m.exported_imgsz || null;
}

function sizeLabel(size) {
  const text = String(size);
  return text.includes('x') ? text.replace('x', '×') : `${text}×${text}`;
}

// A size read back from the page: a number unless it is a widescreen one.
function parseSize(value) {
  if (!value) return null;
  return String(value).includes('x') ? String(value) : parseInt(value, 10);
}

// Resolution picker + Download button. Sizes already installed are disabled so
// "add another size" can never silently re-export an existing one.
function downloadControlsHtml(group, installedSizes = []) {
  const taken = new Set(installedSizes.map(String));
  // Default to 640, else the nearest larger size, else the nearest smaller.
  const preferred = [640, 768, 800, 896, 1024, 1280, 512, 480, 416, 320].find((size) => !taken.has(String(size)));
  const option = ([size, label]) => {
    const disabled = taken.has(String(size)) ? ' disabled' : '';
    const selected = size === preferred ? ' selected' : '';
    return `<option value="${size}"${disabled}${selected}>${label}${disabled ? ' - Installed' : ''}</option>`;
  };
  const options = `<optgroup label="Square">${RESOLUTION_OPTIONS.map(option).join('')}</optgroup>`
    + `<optgroup label="Widescreen (16:9 Cameras)">${WIDESCREEN_OPTIONS.map((size) => option([size, sizeLabel(size)])).join('')}</optgroup>`;
  const key = escapeHtml(group.downloadKey);
  return `
    <select class="model-res-select" data-model-id="${key}" aria-label="Export resolution for ${escapeHtml(group.label)}" title="Model export resolution  -  this determines the input size the model accepts. Higher = more accurate on small objects, slower inference. Widescreen = the same detail on a 16:9 camera for about 40% less work than the square size of the same width; keep a square size installed as well for close-ups.">${options}</select>
    <button class="btn-info model-action-btn" data-action="download" data-model-id="${key}" data-model-name="${escapeHtml(group.id)}" data-model-family="${escapeHtml(group.info.family || 'object')}" title="Install this model. It will not change the default model - press Use afterwards to switch to it, or assign it to a camera on Camera Models."${preferred === undefined ? ' disabled' : ''}>⬇ Download</button>`;
}

function cardMessageHtml(cardKey) {
  // Re-emit a message left by a previous action (see modelCardMessages) so a
  // list rebuild does not erase the proof that the last operation finished.
  const storedMessage = modelCardMessages[cardKey];
  return storedMessage
    ? `<div class="model-card-message model-card-message-${escapeHtml(storedMessage.type)}">${escapeHtml(storedMessage.text)}</div>`
    : '<div class="model-card-message model-card-message-hidden"></div>';
}

function sizeBarHtml(m) {
  const maxMb = 131;
  const barWidth = Math.min(100, Math.round((m.approx_mb / maxMb) * 100));
  return `
    <div class="model-card-size">
      <span class="model-size-value">~${escapeHtml(String(m.approx_mb))} MB</span>
      <div class="model-size-bar"><div class="model-size-fill" style="width:${barWidth}%"></div></div>
    </div>`;
}

// One installed resolution inside an installed model's card.
function renderVariantRow(m) {
  const key = escapeHtml(m.variant_id || m.id);
  const family = escapeHtml(m.family || 'object');
  const common = `data-model-id="${key}" data-model-name="${escapeHtml(m.id)}" data-model-family="${family}" data-model-size="${escapeHtml(String(variantSize(m) || ''))}"`;
  const hasUpdate = modelUpdateMap[m.id]?.update_available === true;
  const canDelete = m.can_delete !== false;
  const updateBtn = hasUpdate
    ? `<button class="btn-warning model-action-btn" data-action="update" ${common}>↻ Update</button>`
    : '';
  let actionsHtml;
  if (m.active && !canDelete) {
    actionsHtml = `<button class="btn-success model-action-btn" disabled>✓ In Use</button>${updateBtn}`;
  } else {
    actionsHtml = `
      ${m.active ? '<button class="btn-success model-action-btn" disabled>✓ In Use</button>' : `<button class="btn-success model-action-btn" data-action="use" ${common} data-model-path="${escapeHtml(m.path)}">▶ Use</button>`}
      ${updateBtn}
      ${m.used_for_close_ups ? '' : `<button class="btn-danger model-action-btn" data-action="delete" ${common}>✕ Delete</button>`}`;
  }
  const sizeText = m.size_bytes ? `${(m.size_bytes / 1048576).toFixed(0)} MB` : '';
  const meta = [sizeText, m.installed_version ? `v${m.installed_version}` : ''].filter(Boolean).join(' · ');
  return `
    <div class="model-variant-row${m.active ? ' is-active' : ''}">
      <div class="model-variant-info">
        <div class="model-variant-title">
          <strong>${variantSize(m) ? escapeHtml(sizeLabel(variantSize(m))) : 'Default size'}</strong>
          ${m.active ? '<span class="model-status model-status-active">● Active</span>' : ''}
          ${m.used_for_close_ups ? '<span class="model-status model-status-installed" title="A widescreen model in use runs its close-ups on this one, so it cannot be deleted.">Used for Close-Ups</span>' : ''}
          ${meta ? `<span class="model-version">${escapeHtml(meta)}</span>` : ''}
        </div>
        ${modelExportInfoHtml(m.export_info)}
      </div>
      <div class="model-variant-actions">${actionsHtml}</div>
    </div>`;
}

function renderInstalledCard(group) {
  const m = group.info;
  const isActive = group.variants.some((v) => v.active);
  const hasUpdate = modelUpdateMap[group.id]?.update_available === true;
  // "Recommended" rides with the server's recommended pick.
  const recommendedBadge = m.recommended
    ? '<span class="model-status model-status-recommended">Recommended</span>'
    : '';
  const statusHtml = isActive
    ? '<span class="model-status model-status-active">● Active</span>'
    : '<span class="model-status model-status-installed">○ Installed</span>';
  const updateBadge = hasUpdate ? '<span class="model-badge model-badge-update">Update Available</span>' : '';
  const sizes = group.variants.map(variantSize).filter(Boolean);
  const cardKey = group.id;
  return `
    <div class="model-card ${isActive ? 'model-card-active' : 'model-card-installed'}" id="model-card-${escapeHtml(cardKey)}">
      <div class="model-card-header">
        <div class="model-card-title">
          <h3>${escapeHtml(group.label)}</h3>
          <div class="model-card-meta">${statusHtml}${recommendedBadge}${updateBadge}</div>
        </div>
        ${sizeBarHtml(m)}
      </div>
      <p class="model-card-desc">${escapeHtml(m.description)}</p>
      <div class="model-variant-list">${group.variants.map(renderVariantRow).join('')}</div>
      ${cardMessageHtml(cardKey)}
      <div class="model-card-actions model-add-size">
        <span class="model-add-size-label">Add Another Size</span>
        ${downloadControlsHtml(group, sizes)}
      </div>
    </div>`;
}

// Catalog generation ("YOLO26", "YOLO11", "YOLOv8") from the catalog id, so
// the not-installed list can be grouped newest first.
function modelGeneration(id) {
  const match = /^yolo(v?)(\d+)/i.exec(String(id || ''));
  if (!match) return { key: 'other', label: 'Other', rank: -1 };
  return { key: `${match[1]}${match[2]}`, label: `YOLO${match[1]}${match[2]}`, rank: Number(match[2]) };
}

function renderCatalogRow(group) {
  const m = group.info;
  const cardKey = group.id;
  const recommendedBadge = m.recommended
    ? '<span class="model-status model-status-recommended">Recommended</span>'
    : '';
  return `
    <div class="model-catalog-row${m.recommended ? ' is-recommended' : ''}" id="model-card-${escapeHtml(cardKey)}">
      <div class="model-catalog-main">
        <div class="model-catalog-title"><h4>${escapeHtml(group.label)}</h4>${recommendedBadge}</div>
        <p class="model-card-desc">${escapeHtml(m.description)}</p>
      </div>
      <span class="model-catalog-size">~${escapeHtml(String(m.approx_mb))} MB</span>
      <div class="model-card-actions model-catalog-actions">${downloadControlsHtml(group)}</div>
      ${cardMessageHtml(cardKey)}
    </div>`;
}

function renderCatalog(groups) {
  const byGeneration = new Map();
  for (const group of groups) {
    const generation = modelGeneration(group.id);
    if (!byGeneration.has(generation.key)) byGeneration.set(generation.key, { ...generation, groups: [] });
    byGeneration.get(generation.key).groups.push(group);
  }
  const generations = [...byGeneration.values()].sort((a, b) => b.rank - a.rank);
  const showHeadings = generations.length > 1;
  return generations.map((generation) => `
    <div class="model-catalog-group">
      ${showHeadings ? `<h4 class="model-catalog-group-title">${escapeHtml(generation.label)}</h4>` : ''}
      <div class="model-catalog-list">${generation.groups.map(renderCatalogRow).join('')}</div>
    </div>`).join('');
}

function renderModelList(models) {
  // A library ALWAYS renders once the catalog loads, even with nothing
  // installed, so the detector slot it fills stays visible.
  const objectModels = models.filter((m) => m.family !== 'face');
  const faceModels = models.filter((m) => m.family === 'face');
  // Name the server's recommended model instead of hard-coding a model id in
  // the markup, so changing the recommendation needs no HTML edit.
  const recommended = objectModels.find((m) => m.recommended);
  if (recommendedModelName && recommended) {
    recommendedModelName.textContent = recommended.label;
  }

  renderLibrary(objectModelsCard, objectModelList, objectModelsEmpty, objectModelCount, objectModels);
  renderLibrary(faceModelsCard, faceModelList, faceModelsEmpty, faceModelCount, faceModels);

  bindModelCardActions();
}

// One-line summary of an installed model's export settings, e.g.
// "Exported: FP16 · Simplified · Opset 13 · Ultralytics 8.4.176".
function modelExportInfoHtml(info) {
  if (!info || typeof info !== 'object') return '';
  const parts = [];
  if (info.precision) parts.push(String(info.precision).toUpperCase());
  if (info.simplified === true) parts.push('Simplified');
  else if (info.simplified === false) parts.push('Not simplified');
  if (info.opset) parts.push(`Opset ${info.opset}`);
  if (info.ultralytics_version) parts.push(`Ultralytics ${info.ultralytics_version}`);
  if (!parts.length) return '';
  return `<p class="model-export-info" title="How this model file was exported, read from the file itself">Exported: ${escapeHtml(parts.join(' \u00b7 '))}</p>`;
}

// Unified click handling for every model-card action button. Re-bound on
// each renderModelList() pass because the cards are rebuilt as fresh HTML.
function bindModelCardActions() {
  document.querySelectorAll('#objectModelList .model-action-btn[data-action], #faceModelList .model-action-btn[data-action]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const action = btn.dataset.action;
      const modelId = btn.dataset.modelId;
      const modelName = btn.dataset.modelName || modelId;
      const modelPath = btn.dataset.modelPath;
      const modelSize = parseSize(btn.dataset.modelSize);
      // Resolution this action wrote, so the post-render confirmation can find
      // the card that now holds it (a download picks it from the dropdown).
      let matchedSize = modelSize;
      const isFace = btn.dataset.modelFamily === 'face';
      const originalText = btn.textContent;

      if (action === 'delete') {
        if (!confirm(`Delete ${modelId}? This cannot be undone.`)) return;
      }

      btn.disabled = true;
      btn.classList.add('model-action-loading');

      // Show progress message inside the model card
      const loadingMessages = {
        download: `Downloading ${modelId}\u2026 this may take several minutes.`,
        use: `Switching to ${modelId}\u2026`,
        update: `Updating ${modelId}\u2026 this may take several minutes.`,
        delete: `Deleting ${modelId}\u2026`,
      };
      setModelMessage(modelId, loadingMessages[action] || '', 'loading');

      try {
        let result;
        if (action === 'download') {
          btn.textContent = 'Downloading\u2026';
          // Read selected resolution from the dropdown next to the button
          const resSelect = document.querySelector(`.model-res-select[data-model-id="${modelId}"]`);
          const imgsz = resSelect ? parseSize(resSelect.value) : 640;
          matchedSize = imgsz;
          result = await api('/api/settings/ai/download-model', { method: 'POST', body: JSON.stringify({ model: modelName, imgsz }) });
        } else if (action === 'use') {
          btn.textContent = 'Switching\u2026';
          const current = await api('/api/settings/ai');
          const payload = isFace
            ? { ...current, face_model_path: modelPath, face_enabled: true }
            : { ...current, model_path: modelPath, input_size: parseInt(modelSize, 10) || current.input_size };
          result = await api('/api/settings/ai', { method: 'PUT', body: JSON.stringify(payload) });
        } else if (action === 'update') {
          btn.textContent = 'Updating\u2026';
          // Pass the family so the backend can route the rebuilt model to
          // the correct slot: face-family updates must rewire the secondary
          // face pass (face_model_path), otherwise the new ONNX lands on
          // disk but the running detector keeps pointing at the pre-update
          // file. The backend falls back to the catalog-derived label file
          // if this flag is omitted, so omitting it still does the right
          // thing for the canonical catalog entries.
          result = await api('/api/settings/ai/update-model', { method: 'POST', body: JSON.stringify({ model: modelName, imgsz: modelSize || undefined, is_face_model: isFace }) });
          // The update map and renderCard key on the CATALOG id (yolo26n) while
          // the button carries the card's variant id (yolo26n-640), so deleting
          // only the variant key cleared nothing and "Update Available" stayed
          // up until a page refresh (the in-memory map dies with the page).
          delete modelUpdateMap[modelId];
          delete modelUpdateMap[modelName];
        } else if (action === 'delete') {
          btn.textContent = 'Deleting\u2026';
          const query = modelSize ? `?imgsz=${encodeURIComponent(modelSize)}` : '';
          result = await api(`/api/settings/ai/models/${encodeURIComponent(modelName)}${query}`, { method: 'DELETE' });
          // This card is about to disappear; drop its stored message so a later
          // reinstall of the same resolution cannot resurrect "Deleted ...".
          delete modelCardMessages[modelCardId(modelId)];
        }

        // Status card: "use" returns the saved settings and download/update
        // return a detector status, but DELETE returns neither - rendering that
        // empty payload painted "Model: Not Set / Device: N/A" over a healthy
        // panel until a manual refresh, so re-fetch instead.
        if (action === 'use') {
          renderAi(result);
        } else if (result.status) {
          renderAi(result.status);
        } else {
          try {
            renderAi(await api('/api/settings/ai'));
          } catch { /* keep the panel as it stands */ }
        }
        const successMessages = {
          download: `${modelId} installed. It is not the default model - press Use to switch to it.`,
          use: isFace ? `${modelId} set as the Face Detection model.` : `Switched to ${modelId}.`,
          update: `${modelId} updated successfully.`,
          delete: `${modelId} deleted.`,
        };
        const successText = result.message || successMessages[action] || `${modelName} ${action}d.`;
        // A re-export that could not hot-swap the running detector says so
        // instead of claiming success. reload_succeeded is false whenever the
        // model simply was not the active one, so only reload_error is a fault.
        const feedback = result.reload_error
          ? { text: `${successText} Detector reload failed: ${result.reload_error}`, type: 'error' }
          : { text: successText, type: 'success' };
        // Rebuild FIRST, then confirm: loadModels() re-creates every card, so a
        // message written before it was wiped the instant it appeared - the
        // operator saw no sign the minutes-long download had finished and
        // refreshed the page to find out. The card key can change too (a first
        // install turns the catalog card into a "-new" download card plus an
        // installed-variant card), so aim at whichever card holds it now.
        await loadModels();
        setModelMessage(confirmationCardKey(modelName, matchedSize, modelId), feedback.text, feedback.type);
        // The confirmation stays until the next action on that card, the way an
        // error message already does: the toast only lives a few seconds and
        // this may be the only in-page proof the operation finished.
        //
        // One popup per action: when the updates banner is visible (a check
        // ran earlier) the settled banner is what pops, since it is the
        // summary the operator is looking at; otherwise, or on a detector
        // fault, the action's own message pops instead.
        const summaryToasted = refreshUpdateSummary(isFace ? 'face' : 'object', { toast: feedback.type !== 'error' });
        if (feedback.type === 'error' || !summaryToasted) {
          window.showToast(feedback.text, feedback.type === 'error');
        }
      } catch (error) {
        if (window.daygleAuth?.redirecting) return;
        setModelMessage(modelId, error.message, 'error');
        window.showToast(error.message, true);
        btn.disabled = false;
        btn.classList.remove('model-action-loading');
        btn.textContent = originalText;
      }
    });
  });
}

// Populate the secondary-face-model dropdown from the installed model list:
// only installed entries whose catalog entry ships the face labels file.
let lastLoadedModels = [];

// Which card should carry a confirmation AFTER the list has been rebuilt (see
// bindModelCardActions). Card keys are variant ids (`yolo26n-640`) and a first
// install swaps the catalog card (`yolo26n`) for a `-new` download card plus
// the installed variant, so the key the clicked button carried may be gone by
// the time the confirmation is written. Prefer the variant matching the
// resolution just written, then any installed card for that model, then the
// button's original card.
function confirmationCardKey(modelName, size, fallbackKey) {
  const candidates = (lastLoadedModels || []).filter((model) => model.id === modelName);
  if (!candidates.length) return fallbackKey;
  const match = (size ? candidates.find((model) => String(variantSize(model)) === String(size)) : null)
    || candidates.find((model) => model.installed)
    || candidates.find((model) => (model.variant_id || model.id) === fallbackKey)
    || candidates[0];
  return match.variant_id || match.id;
}
function populateFaceModelSelect(models, currentValue) {
  const select = document.getElementById('faceModelSelect');
  if (!select) return;
  // Only DOWNLOADED face models are selectable: the parallel pass needs a
  // real ONNX on disk, and uninstalled catalog entries would just produce a
  // MODEL MISSING state. Install more from the Models tab.
  const faceModels = (models || []).filter(
    (m) => m.installed && (m.family === 'face' || /face/i.test(m.path || ''))
  );
  const options = ['<option value="">None Installed</option>'];
  for (const model of faceModels) {
    const selected = model.path === currentValue ? ' selected' : '';
    // The label already carries the size ("YOLO11n · Face · 640×640"); only
    // add it when it is missing.
    const label = variantSize(model) && !String(model.label || '').includes('×')
      ? `${model.label} · ${sizeLabel(variantSize(model))}`
      : model.label;
    options.push(`<option value="${escapeHtml(model.path)}"${selected}>${escapeHtml(label)}</option>`);
  }
  select.innerHTML = options.join('');
}

async function loadModels() {
  try {
    const models = await api('/api/settings/ai/models');
    lastLoadedModels = models;
    renderModelList(models);
    populateFaceModelSelect(models, aiForm?.elements['face_model_path']?.value || '');
  } catch {
    for (const list of [objectModelList, faceModelList]) if (list) list.innerHTML = '';
    for (const empty of [objectModelsEmpty, faceModelsEmpty]) {
      if (!empty) continue;
      empty.hidden = false;
      empty.textContent = 'Could not load the model list.';
    }
    for (const message of [objectModelUpdatesMessage, faceModelUpdatesMessage]) {
      if (message) message.textContent = 'Could not load model list.';
    }
    window.showToast('Could not load the model list.', true);
  }
}

function updateCheckButton(button, isChecking) {
  if (!button) return;
  button.disabled = isChecking;
  button.classList.toggle('is-checking', isChecking);
  const label = button.querySelector('.model-update-check-label');
  if (label) label.textContent = isChecking ? 'Checking…' : 'Check for Updates';
}

// Text for the library-level "updates" banner, shared by the manual check and
// the refresh that runs after a card action. Without the shared maths the
// banner kept saying "N models ready to update" long after those updates had
// been applied, which read as "nothing happened - refresh the page".
function updateCheckSummary(family, errorMessage = null) {
  if (errorMessage) return { message: `Update check failed: ${errorMessage}`, isError: true };
  const familyModels = (lastLoadedModels || []).filter((model) =>
    family === 'face' ? model.family === 'face' : model.family !== 'face'
  );
  const installedCount = familyModels.filter((model) => model.installed).length;
  // One model renders several cards (the catalog entry plus one per installed
  // resolution) and all of them share its id, so count MODELS - counting cards
  // made a single pending update read as "2 object models ready to update".
  const updateCount = new Set(
    familyModels.filter((model) => modelUpdateMap[model.id]?.update_available).map((model) => model.id)
  ).size;
  if (!installedCount) {
    return {
      message: family === 'face'
        ? 'No face models installed yet. Download one, then turn on Face Detection under Settings.'
        : 'No object models installed yet.',
      isError: false,
    };
  }
  if (updateCount) {
    return { message: `${updateCount} ${family} model${updateCount === 1 ? '' : 's'} ready to update.`, isError: false };
  }
  return { message: `All installed ${family} models are up to date.`, isError: false };
}

// Re-run that maths after a download/update/delete changed what is installed,
// so a finished update also settles the banner above the library. With
// ``toast`` the banner's new text is popped too (the banner is the update
// notification, and a check earlier in the session is what put it there).
// Returns whether that popup was shown, so the caller does not queue a
// second toast for the same action.
function refreshUpdateSummary(family, { toast = false } = {}) {
  if (!updateCheckFamilies.has(family)) return false;
  const messageEl = family === 'face' ? faceModelUpdatesMessage : objectModelUpdatesMessage;
  if (!messageEl) return false;
  const before = messageEl.textContent;
  const { message, isError } = updateCheckSummary(family);
  messageEl.textContent = message;
  messageEl.className = `model-library-message ${isError ? 'is-error' : 'is-success'}`;
  // ``use`` and other actions that leave the installed list alone do not
  // change the banner, and re-popping an unchanged summary would drown out
  // the action's own message.
  if (!toast || message === before) return false;
  window.showToast(message, isError);
  return true;
}

async function checkForModelUpdates(family) {
  const buttonId = family === 'face' ? 'checkFaceModelUpdatesBtn' : 'checkObjectModelUpdatesBtn';
  const messageEl = family === 'face' ? faceModelUpdatesMessage : objectModelUpdatesMessage;
  const btn = document.getElementById(buttonId);
  updateCheckButton(btn, true);
  messageEl.textContent = 'Checking the model catalog…';
  messageEl.className = 'model-library-message is-loading';
  try {
    const result = await api('/api/settings/ai/check-model-updates');
    modelUpdateMap = {};
    for (const model of result.models || []) modelUpdateMap[model.id] = model;
    const { message, isError } = updateCheckSummary(family, result.error || null);
    if (!result.error) updateCheckFamilies.add(family);
    messageEl.textContent = message;
    messageEl.className = `model-library-message ${isError ? 'is-error' : 'is-success'}`;
    window.showToast(message, isError);
    await loadModels();
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    const message = `Update check failed: ${error.message}`;
    messageEl.textContent = message;
    messageEl.className = 'model-library-message is-error';
    window.showToast(message, true);
  } finally {
    updateCheckButton(btn, false);
  }
}

async function loadAll() {
  // nav.js's daygleAuthReady IIFE has already populated window.daygleAuth.{user, csrfToken}.
  await window.daygleAuthReady;
  const [aiSettings] = await Promise.all([api('/api/settings/ai'), loadModels()]);
  renderAi(aiSettings);
  // renderAi applies the persisted face_model_path AFTER the model list was
  // fetched, so re-populate the dropdown now that the saved value is known.
  populateFaceModelSelect(lastLoadedModels, aiForm?.elements['face_model_path']?.value || '');
}

async function runAction(buttonId, path, label) {
  const button = document.getElementById(buttonId);
  button.disabled = true;
  setMessage(`${label}...`);
  try {
    const result = await api(path, { method: 'POST' });
    renderAi(result.status || result);
    setMessage(result.message || `${label} complete.`);
    await loadModels();
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    setMessage(error.message, true);
    try { renderAi(await api('/api/settings/ai')); } catch { /* ignore refresh errors */ }
  } finally {
    button.disabled = false;
  }
}

document.querySelectorAll('.field-help').forEach((el) => {
  if (!el.title) el.title = el.textContent;
});

aiForm?.addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    const result = await api('/api/settings/ai', { method: 'PUT', body: JSON.stringify(formPayload(aiForm)) });
    renderAi(result);
    if (result.reload_succeeded !== false) {
      setMessage(result.last_detector_error
        ? `Settings saved. Detector warning: ${result.last_detector_error}`
        : 'Settings saved.');
    }
    await loadModels();
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    setMessage(error.message, true);
  }
});

aiForm?.elements['face_enabled']?.addEventListener('change', syncFaceModelField);

document.getElementById('checkModelBtn')?.addEventListener('click', () => runAction('checkModelBtn', '/api/settings/ai/check-model', 'Checking model'));
document.getElementById('reloadDetectorBtn')?.addEventListener('click', () => runAction('reloadDetectorBtn', '/api/settings/ai/reload', 'Reloading detector'));
document.getElementById('testDetectorBtn')?.addEventListener('click', () => runAction('testDetectorBtn', '/api/settings/ai/test-detector', 'Testing detector'));
document.getElementById('checkObjectModelUpdatesBtn')?.addEventListener('click', () => checkForModelUpdates('object'));
document.getElementById('checkFaceModelUpdatesBtn')?.addEventListener('click', () => checkForModelUpdates('face'));
// The first-run notice's call to action: the object catalog sits below the
// status card on the same page, so bring it into view.
if (firstRunChooseModelBtn) {
  firstRunChooseModelBtn.addEventListener('click', () => {
    objectModelsCard?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
}

loadAll().catch((error) => {
  // Skip UI updates if api() triggered a 401 redirect
  if (window.daygleAuth?.redirecting) return;
  setMessage(error.message, true);
});
})();
