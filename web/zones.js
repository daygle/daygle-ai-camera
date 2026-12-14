// zones.js - Zone drawing, editing, and object detection rules.
// The per-zone canvas markup (polygon, handles, ignore boxes, tripwire) lives
// in zone_canvas_markup.js, the pointer code in zone_canvas.js, the zone list
// in zone_list.js, the object/motion/face cards in zone_detection_cards.js,
// their event wiring in zone_rule_bindings.js, the polygon shape helpers in
// zone_geometry.js, the rule state helpers in zone_rule_helpers.js, the
// frame and overlay view helpers in zone_frame_view.js, and the rules panel
// in zone_rules_panel.js.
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

function normalizeZone(zone) {
  const sourcePoints = Array.isArray(zone.points) && zone.points.length >= 3 ? zone.points : rectanglePoints(zone);
  zone.points = sourcePoints.map(normalizePoint);
  zone.object_rules = normalizeObjectRules(zone);
  zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((rule) => rule.label);
  // Derive the `monitor_motion` flag from the rule list, matching what the
  // backend's normalize_monitoring_zones() stores, so the live page reads the
  // same value before the next reload.
  zone.monitor_motion = zone.object_rules.some(
    (rule) => String(rule.label || '').trim().toLowerCase() === 'motion'
      && rule.enabled !== false
  );
  // Same derived flag for the Faces axis.
  zone.monitor_faces = zone.object_rules.some(
    (rule) => String(rule.label || '').trim().toLowerCase() === 'face'
      && rule.enabled !== false
  );
  // Normalise (or drop) the optional line-crossing tripwire so the in-memory
  // shape matches what the backend stores: a valid line is clamped/rounded, an
  // absent or degenerate one is removed so the zone keeps its canonical shape.
  const tripwire = normalizeTripwire(zone.tripwire);
  if (tripwire) zone.tripwire = tripwire;
  else if ('tripwire' in zone) delete zone.tripwire;
  // Same for the optional multi-object co-presence rule.
  const coPresence = normalizeCoPresence(zone.co_presence);
  if (coPresence) zone.co_presence = coPresence;
  else if ('co_presence' in zone) delete zone.co_presence;
  // Same for the optional loiter rule (Tier 2): normalise when present, drop
  // otherwise so a zone without one keeps its canonical shape.
  const loiter = normalizeLoiter(zone.loiter);
  if (loiter) zone.loiter = loiter;
  else if ('loiter' in zone) delete zone.loiter;
  // And the optional unusual time-of-day rule (Tier 2).
  const timeRule = normalizeTime(zone.time_of_day);
  if (timeRule) zone.time_of_day = timeRule;
  else if ('time_of_day' in zone) delete zone.time_of_day;
  // And the optional activity-spike rule (Tier 2).
  const activity = normalizeActivity(zone.activity_spike);
  if (activity) zone.activity_spike = activity;
  else if ('activity_spike' in zone) delete zone.activity_spike;
  updateZoneBounds(zone);
  return zone;
}

// Umbrella group labels: a single rule that matches ANY member class. The
// groups are managed on the Objects page (app/label_groups.py) and loaded by
// live.js into labelGroupNames, so renamed or new groups show up here as-is.
// Useful when a subject is easily mislabeled between related classes (e.g. an
// IR-lit cat read as a dog).
function objectGroupLabels() {
  return (labelGroupNames || []).map((name) => ({ value: name, label: titleCase(name) }));
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rules_panel.js
function objectRuleOptions(selectedLabel) {
  const groupLabels = objectGroupLabels();
  const groupValues = new Set(groupLabels.map((group) => group.value));
  // Group names are rendered as dedicated options below, so keep them out of the
  // per-class list even when one is the currently selected value.
  const labels = [...new Set([...availableLabels, selectedLabel].filter((l) => Boolean(l) && l !== 'motion' && l !== 'face' && !groupValues.has(l)))];
  // Display labels in title case for readability; the value attribute stays
  // raw lowercase because rule.label is the canonical lookup key used by
  // defaultObjectRule, normalizeObjectRules, and backend filters.
  const coco = labels.map((label) => `<option value="${escapeHtml(label)}" ${label === selectedLabel ? 'selected' : ''}>${escapeHtml(titleCase(label))}</option>`).join('');
  const groups = groupLabels.map((group) => `<option value="${escapeHtml(group.value)}" ${group.value === selectedLabel ? 'selected' : ''}>${escapeHtml(group.label)}</option>`).join('');
  // Motion is not an object class: it gets its own dedicated per-zone card
  // (renderMotionCard) with a single toggle, so it stays out of this list.
  return `<option value="">Add Object...</option><optgroup label="Groups">${groups}</optgroup>${coco}`;
}

// Detect From / Detect Until for a zone rule. Outside the window the rule
// neither records nor alerts; "Any time" (or equal ends) means always.
function detectWindowSelect(value, key, field) {
  const options = ['<option value="">Any Time</option>'];
  for (let hour = 0; hour < 24; hour += 1) for (let minute = 0; minute < 60; minute += 15) {
    const time = `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
    options.push(`<option value="${time}"${time === value ? ' selected' : ''}>${time}</option>`);
  }
  if (value && !options.some((option) => option.includes(`"${value}"`))) options.push(`<option value="${escapeHtml(value)}" selected>${escapeHtml(value)}</option>`);
  return `<select class="zone-detect-window" data-zone-detect-window="${key}" data-window-field="${field}">${options.join('')}</select>`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_detection_cards.js
function detectWindowFields(rule, key, lower) {
  const title = `Only record and alert on ${lower} between these times. Any time = always.`;
  return `
    <label class="zone-detect-field" title="${escapeHtml(title)}"><span class="zone-detect-field-label">Detect From</span>${detectWindowSelect(rule?.active_start, key, 'active_start')}</label>
    <label class="zone-detect-field" title="${escapeHtml(title)}"><span class="zone-detect-field-label">Detect Until</span>${detectWindowSelect(rule?.active_end, key, 'active_end')}</label>`;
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

let hasUnsavedZoneChanges = false;

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function markZoneUnsaved() {
  if (hasUnsavedZoneChanges) return;
  hasUnsavedZoneChanges = true;
  const btn = document.getElementById('saveZonesBtnHeader');
  if (btn) btn.style.display = '';
  liveEls.status.textContent = 'Unsaved changes - click Save Zones to apply.';
  liveEls.status.classList.add('has-unsaved');
  // Reveal the per-area Save buttons while there is something to save.
  liveEls.zoneList?.classList.add('has-unsaved');
}

function markZoneSaved() {
  hasUnsavedZoneChanges = false;
  const btn = document.getElementById('saveZonesBtnHeader');
  if (btn) btn.style.display = 'none';
  liveEls.status.classList.remove('has-unsaved');
  liveEls.zoneList?.classList.remove('has-unsaved');
}

// Disable every Save control (header button, the detection-scope Save Zones
// button, and each per-area Save button) while a save is in flight. Look the
// buttons up live from the DOM so a missing one is simply skipped instead of
// throwing.
function setZoneSaving(saving) {
  document.querySelectorAll('#saveZonesBtnHeader, #saveZonesBtn, [data-save-zone]').forEach((btn) => {
    btn.disabled = saving;
  });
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
