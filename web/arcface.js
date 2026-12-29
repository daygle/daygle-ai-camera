// arcface.js - ArcFace embedding models page (arcface.html).
// Admin-only. Uses api() / escapeHtml / safeHtml / showToast from utils.js.

const arcfaceStatusPanel = document.getElementById('arcfaceStatusPanel');
const arcfaceModelList = document.getElementById('arcfaceModelList');
const arcfaceModelsMessage = document.getElementById('arcfaceModelsMessage');
const arcfaceModelCount = document.getElementById('arcfaceModelCount');
const arcfaceModelsCard = document.getElementById('arcfaceModelsCard');
const arcfaceModelUpdatesMessage = document.getElementById('arcfaceModelUpdatesMessage');
const checkArcfaceModelUpdatesBtn = document.getElementById('checkArcfaceModelUpdatesBtn');

function yesNo(value) {
  return value ? 'Yes' : 'No';
}

// Track per-card message timeouts so rapid actions don't clear new messages.
const modelMessageTimeouts = {};

/**
 * Show a status message inside a specific model card.
 * @param {string} modelId - The model ID (e.g. 'arcface-r100')
 * @param {string} text - Message to display (empty hides it)
 * @param {string} type - 'loading' | 'success' | 'error' | 'info'
 */
function setModelMessage(modelId, text, type = 'info') {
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
  }
}

// Status and model list load separately; keep both so the status strip can
// name the active model by its catalog label instead of a bare filename.
let lastArcfaceStatus = null;
let lastArcfaceModels = [];

function renderStatus(status) {
  if (status) lastArcfaceStatus = status;
  status = lastArcfaceStatus;
  if (!status) return;
  const fileName = status.model_path ? status.model_path.split('/').pop() : '';
  const activeModel = lastArcfaceModels.find((m) => m.active);
  const modelName = activeModel?.label || fileName || 'None selected';
  const rows = [
    safeHtml`<div><span>Face Recognition</span><strong class="ai-mode ${status.enabled ? 'onnx-active' : 'ai-disabled'}">${status.enabled ? 'Enabled' : 'Disabled'}</strong></div>`,
    safeHtml`<div><span>Embedding Model</span><strong>${modelName}</strong></div>`,
    safeHtml`<div><span>Model Loaded</span><strong>${yesNo(status.model_loaded)}${status.embedding_dim ? ` · ${status.embedding_dim}-d` : ''}</strong></div>`,
    safeHtml`<div><span>Enrolled</span><strong>${String(status.enrolled_people ?? 0)} people · ${String(status.enrolled_faces ?? 0)} faces</strong></div>`,
  ];
  let html = rows.join('');
  if (status.enabled && !status.model_loaded && status.unavailable_reason) {
    html += safeHtml`<div class="wide"><span>Reason</span><strong>${status.unavailable_reason}</strong></div>`;
  }
  arcfaceStatusPanel.innerHTML = html;
}

async function loadStatus() {
  try {
    const status = await api('/api/settings/face-recognition');
    renderStatus(status);
  } catch (err) {
    arcfaceStatusPanel.innerHTML = safeHtml`<div class="muted">${err.message || 'Failed to load status.'}</div>`;
    window.showToast(err.message || 'Failed to load status.', true);
  }
}

// Mirrors the models page card format (web/models.js): an active/
// installed/available card state, a status badge, license/dimension badges,
// a size indicator, and a Download / Use / Refresh / Delete action set.
function arcfaceCardHtml(model, maxMb) {
  const id = escapeHtml(model.id);
  const isActive = !!model.active;
  const canDelete = model.can_delete !== false;
  const cardClass = `model-card ${isActive ? 'model-card-active' : 'model-card-installed'}`;
  const statusHtml = isActive
    ? '<span class="model-status model-status-active">● Active</span>'
    : '<span class="model-status model-status-installed">○ Installed</span>';
  const barWidth = Math.min(100, Math.round(((model.approx_mb || 0) / maxMb) * 100));
  // Update = re-download the trusted catalog file (repair / refresh).
  // These are fixed pre-built files with no version feed, so unlike the
  // ONNX page there is no "update available" state to discover.
  const refreshBtn = `<button class="btn-warning model-action-btn" data-action="update" data-model-id="${id}" title="Re-download this model's file (repair / refresh)">↻ Refresh</button>`;
  let actionsHtml;
  if (isActive && !canDelete) {
    actionsHtml = `<button class="btn-success model-action-btn" disabled>✓ In Use</button>${refreshBtn}`;
  } else {
    actionsHtml = `
      ${isActive ? '<button class="btn-success model-action-btn" disabled>✓ In Use</button>' : `<button class="btn-success model-action-btn" data-action="select" data-model-id="${id}">▶ Use</button>`}
      ${refreshBtn}
      <button class="btn-danger model-action-btn" data-action="delete" data-model-id="${id}">✕ Delete</button>`;
  }
  return `
    <div class="${cardClass}" id="model-card-${id}">
      <div class="model-card-header">
        <div class="model-card-title">
          <h3>${escapeHtml(model.label)}</h3>
          <div class="model-card-meta">${statusHtml}</div>
        </div>
        <div class="model-card-size">
          <span class="model-size-value">~${escapeHtml(String(model.approx_mb))} MB</span>
          <div class="model-size-bar"><div class="model-size-fill" style="width:${barWidth}%"></div></div>
        </div>
      </div>
      <p class="model-card-desc">${escapeHtml(model.description)}</p>
      ${arcfaceBadgesHtml(model)}
      <div class="model-card-message model-card-message-hidden"></div>
      <div class="model-card-actions">${actionsHtml}</div>
    </div>`;
}

function arcfaceBadgesHtml(model) {
  return `
    <div class="model-card-meta">
      <span class="arcface-badge" title="Output embedding dimension">${escapeHtml(String(model.dim))}-d embeddings</span>
      <span class="arcface-badge" title="Model input size">${escapeHtml(String(model.input_size))}×${escapeHtml(String(model.input_size))} input</span>
      <span class="model-badge" title="License">⚖ ${escapeHtml(model.license)}</span>
    </div>`;
}

// Not-installed models: the same compact catalog row the object library uses.
function arcfaceCatalogRowHtml(model) {
  const id = escapeHtml(model.id);
  return `
    <div class="model-catalog-row" id="model-card-${id}">
      <div class="model-catalog-main">
        <div class="model-catalog-title"><h4>${escapeHtml(model.label)}</h4></div>
        <p class="model-card-desc">${escapeHtml(model.description)}</p>
        ${arcfaceBadgesHtml(model)}
      </div>
      <span class="model-catalog-size">~${escapeHtml(String(model.approx_mb))} MB</span>
      <div class="model-card-actions model-catalog-actions">
        <button class="btn-info model-action-btn" data-action="download" data-model-id="${id}">⬇ Download</button>
      </div>
      <div class="model-card-message model-card-message-hidden"></div>
    </div>`;
}

function renderModels(models) {
  lastArcfaceModels = models;
  renderStatus();
  if (!models.length) {
    arcfaceModelList.innerHTML = '';
    arcfaceModelCount.textContent = '0 installed · 0 available';
    arcfaceModelsMessage.hidden = false;
    arcfaceModelsMessage.textContent = 'No embedding models available.';
    return;
  }
  arcfaceModelsMessage.hidden = true;
  arcfaceModelsCard.hidden = false;
  const installed = models.filter((m) => m.installed);
  const available = models.filter((m) => !m.installed);
  arcfaceModelCount.textContent = `${installed.length} installed · ${models.length} available`;
  const maxMb = Math.max(1, ...models.map((m) => m.approx_mb || 0));
  const sections = [];
  if (installed.length) {
    sections.push(`
      <div class="model-library-section">
        <h3 class="model-library-section-title">Installed <span class="model-library-section-count">${installed.length}</span></h3>
        <div class="model-card-grid">${installed.map((m) => arcfaceCardHtml(m, maxMb)).join('')}</div>
      </div>`);
  }
  if (available.length) {
    sections.push(`
      <div class="model-library-section">
        <h3 class="model-library-section-title">${installed.length ? 'More Models' : 'Available Models'} <span class="model-library-section-count">${available.length}</span></h3>
        <div class="model-catalog-list">${available.map(arcfaceCatalogRowHtml).join('')}</div>
      </div>`);
  }
  arcfaceModelList.innerHTML = sections.join('');
}

// Every mutating endpoint returns the combined status + models payload, so a
// single response refreshes both the status header and the cards.
function applyModelsPayload(payload) {
  renderStatus(payload);
  renderModels(payload.models || []);
}

async function loadModels() {
  try {
    const body = await api('/api/settings/face-recognition/embedding-models');
    renderModels(body.models || []);
  } catch (err) {
    arcfaceModelsMessage.hidden = false;
    arcfaceModelsMessage.textContent = err.message || 'Failed to load models.';
    window.showToast(err.message || 'Failed to load models.', true);
  }
}

// Parity with the ONNX page's per-tab "Check for updates" affordance. The
// ArcFace catalog ships fixed pre-built files with no version feed, so this
// verifies install/active state against the server and tells the operator
// exactly what a refresh does, instead of pretending to compare versions.
function setUpdateCheckButtonState(isChecking) {
  if (!checkArcfaceModelUpdatesBtn) return;
  checkArcfaceModelUpdatesBtn.disabled = isChecking;
  checkArcfaceModelUpdatesBtn.classList.toggle('is-checking', isChecking);
  const label = checkArcfaceModelUpdatesBtn.querySelector('.model-update-check-label');
  if (label) label.textContent = isChecking ? 'Checking…' : 'Check for Updates';
}

async function checkForModelUpdates() {
  setUpdateCheckButtonState(true);
  arcfaceModelUpdatesMessage.textContent = 'Checking the embedding-model catalog…';
  arcfaceModelUpdatesMessage.className = 'model-library-message is-loading';
  try {
    const [body] = await Promise.all([
      api('/api/settings/face-recognition/embedding-models'),
      loadStatus(),
    ]);
    const models = body.models || [];
    applyModelsPayload(body);
    const installed = models.filter((m) => m.installed);
    const active = models.find((m) => m.active);
    let message;
    let isError = false;
    if (!models.length) {
      message = 'The embedding-model catalog is empty.';
      isError = true;
    } else if (!installed.length) {
      message = 'No embedding models installed yet. Download one below to get started.';
    } else if (!active) {
      message = `${installed.length} model${installed.length === 1 ? '' : 's'} installed, but none is selected. Press Use on a card to select it.`;
    } else {
      message = `${installed.length} model${installed.length === 1 ? '' : 's'} installed and ${active.label} is selected. Use ↻ Refresh on a card to re-download a model file if it looks damaged.`;
    }
    arcfaceModelUpdatesMessage.textContent = message;
    arcfaceModelUpdatesMessage.className = `model-library-message ${isError ? 'is-error' : 'is-success'}`;
    window.showToast(message, isError);
  } catch (err) {
    if (window.daygleAuth?.redirecting) return;
    const message = `Update check failed: ${err.message}`;
    arcfaceModelUpdatesMessage.textContent = message;
    arcfaceModelUpdatesMessage.className = 'model-library-message is-error';
    window.showToast(message, true);
  } finally {
    setUpdateCheckButtonState(false);
  }
}

if (checkArcfaceModelUpdatesBtn) {
  checkArcfaceModelUpdatesBtn.addEventListener('click', checkForModelUpdates);
}

const MODEL_ACTIONS = {
  download: {
    method: 'POST',
    path: (id) => `/api/settings/face-recognition/embedding-models/${encodeURIComponent(id)}/download`,
    progress: () => 'Downloading… this may take several minutes.',
    done: 'Embedding model downloaded and selected.',
    fail: 'Model download failed.',
  },
  select: {
    method: 'POST',
    path: (id) => `/api/settings/face-recognition/embedding-models/${encodeURIComponent(id)}/select`,
    progress: () => 'Switching to this model…',
    done: 'This model is now selected.',
    fail: 'Could not switch to this model.',
  },
  update: {
    method: 'POST',
    path: (id) => `/api/settings/face-recognition/embedding-models/${encodeURIComponent(id)}/update`,
    progress: () => 'Re-downloading model file…',
    done: 'Model file refreshed.',
    fail: 'Model update failed.',
  },
  delete: {
    method: 'DELETE',
    path: (id) => `/api/settings/face-recognition/embedding-models/${encodeURIComponent(id)}`,
    progress: () => 'Deleting model file…',
    done: 'Model deleted.',
    fail: 'Could not delete the model.',
    confirm: 'Delete this downloaded model file? You can download it again later.',
  },
};

async function runModelAction(action, modelId, button) {
  const spec = MODEL_ACTIONS[action];
  if (!spec) return;
  if (spec.confirm && !window.confirm(spec.confirm)) return;
  const original = button.textContent;
  button.disabled = true;
  button.classList.add('model-action-loading');
  setModelMessage(modelId, spec.progress(modelId), 'loading');
  try {
    const payload = await api(spec.path(modelId), { method: spec.method });
    applyModelsPayload(payload);
    // renderModels() just replaced the card DOM; set the message on the fresh
    // card and let it fade out on its own.
    setModelMessage(modelId, spec.done, 'success');
    window.showToast(spec.done, false);
    modelMessageTimeouts[modelId] = setTimeout(() => setModelMessage(modelId, '', 'info'), 5000);
  } catch (err) {
    setModelMessage(modelId, err.message || spec.fail, 'error');
    window.showToast(err.message || spec.fail, true);
    button.disabled = false;
    button.classList.remove('model-action-loading');
    button.textContent = original;
  }
}

arcfaceModelList.addEventListener('click', (event) => {
  const button = event.target.closest('button[data-action]');
  if (!button) return;
  runModelAction(button.dataset.action, button.dataset.modelId, button);
});

loadStatus();
loadModels();
