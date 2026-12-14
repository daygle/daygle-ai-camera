// zones.js - Zone drawing, editing, and object detection rules.
// The per-zone canvas markup (polygon, handles, ignore boxes, tripwire) lives
// in zone_canvas_markup.js, the pointer code in zone_canvas.js, the zone list
// in zone_list.js, the object/motion/face cards in zone_detection_cards.js,
// their event wiring in zone_rule_bindings.js, the polygon shape helpers in
// zone_geometry.js, the rule state helpers in zone_rule_helpers.js, the
// frame and overlay view helpers in zone_frame_view.js, the rules panel in
// zone_rules_panel.js, the zone rows in zone_row_bindings.js, the rule fields
// in zone_rule_field_bindings.js, the save state in zone_save_state.js, the
// zone normalization in zone_normalize.js, the rule option lists in
// zone_rule_options.js, and the detect window controls in
// zone_detect_window.js.
// Loaded after live.js on zones.html only. Accesses live.js globals:
//   isZonesPage, selectedCamera, liveEls, availableLabels,
//   clamp, normalizePoint, roundCoord,
//   api, cameraDetection, refreshFrame, refreshDetectionStatus,
//   CLOSE_DRAFT_DISTANCE_PX.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
let selectedZoneIndex = null;
let drawingMode = false;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
let expandedZoneRules = new Set();

// Update only the label text on the Draw polygon button so its icon (a sibling
// <svg>) survives. Setting button.textContent would replace all child nodes,
// wiping the icon.
function setAddZoneLabel(text) {
  const label = liveEls.addZoneBtn?.querySelector('.zone-btn-label');
  if (label) label.textContent = text;
}

let zoneGroupBoxColors = {};

function applyZoneCardColors(container) {
  container?.querySelectorAll('[data-zone-card-label]').forEach((card) => {
    const label = card.dataset.zoneCardLabel;
    // Group rules use their own colour. Individual detections use the shared
    // palette where the server has already resolved group inheritance.
    const groupColor = zoneGroupBoxColors[label];
    const color = /^#[0-9a-f]{6}$/i.test(groupColor || '') ? groupColor : overlayColorForDetection({ label });
    card.style.setProperty('--zone-card-accent', color);
  });
}

const zoneGroupBoxColorsReady = Promise.resolve(window.daygleAuthReady)
  .then(() => api('/api/settings/objects'))
  .then((settings) => { zoneGroupBoxColors = settings?.group_box_colors || {}; })
  .catch(() => { /* the shared overlay palette still applies */ });

Promise.all([overlayBoxColorsReady, zoneGroupBoxColorsReady]).then(() => {
  // A slow settings response must preserve any input the operator is editing.
  applyZoneCardColors(document.getElementById('objectDetectionRules'));
});

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function parseZoneRuleKey(value) {
  const [zoneIndex, ruleIndex] = String(value).split(':').map((part) => Number.parseInt(part, 10));
  return { zoneIndex, ruleIndex, rule: cameraDetection().zones[zoneIndex]?.object_rules?.[ruleIndex] };
}

async function saveZones() {
  try {
    setZoneSaving(true);
    cameraDetection().zones.forEach(normalizeZone);
    await api(`/api/cameras/${encodeURIComponent(selectedCamera.id)}`, { method: 'PUT', body: JSON.stringify(selectedCamera) });
    const payload = await api('/api/cameras');
    const cameraId = selectedCamera.id;
    cameras = payload.cameras || [];
    setSelectedCamera(cameraId);
    markZoneSaved();
    liveEls.status.textContent = 'Zones saved successfully.';
    window.showToast?.('Zones saved successfully.');
    await refreshDetectionStatus();
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    liveEls.status.textContent = error.message;
    window.showToast?.(error.message, true);
  } finally {
    setZoneSaving(false);
  }
}

document.getElementById('saveZonesBtnHeader')?.addEventListener('click', saveZones);
document.getElementById('saveZonesBtn')?.addEventListener('click', saveZones);

window.addEventListener('resize', syncZoneOverlayToImage);

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && drawingMode) {
    drawingMode = false;
    draftPolygon = null;
    setAddZoneLabel('Draw Polygon');
    renderDraftPolygon();
  }
});

window.addEventListener('beforeunload', (event) => {
  if (!hasUnsavedZoneChanges) return;
  event.preventDefault();
  event.returnValue = '';
});

document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === 's') {
    event.preventDefault();
    if (hasUnsavedZoneChanges) saveZones();
  }
});

// Ctrl/Cmd+Z undoes the most recent shape conversion (full frame / rectangle).
// Inside an editable field it is left to the browser so typing can be undone.
document.addEventListener('keydown', (event) => {
  if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
  if (String(event.key).toLowerCase() !== 'z') return;
  const target = event.target;
  if (target && typeof target.closest === 'function' && target.closest('input, textarea, select, [contenteditable]')) return;
  if (undoLastShapeConversion()) event.preventDefault();
});
