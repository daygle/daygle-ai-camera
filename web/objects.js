// objects.js - Per-label still/moving object detection settings and overlay
// box colours (Objects page).
// Loaded on objects.html only. Uses api() / escapeHtml / titleCase /
// showToast from web/utils.js.

// Icon-only row buttons, as on Recordings / Events (name in title and aria-label).
const OBJECT_ICON_RESET = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v6h6"/></svg>';
const OBJECT_ICON_EDIT = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/></svg>';
const OBJECT_ICON_TRASH = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>';

const defaultSelect = document.querySelector('select[name="default_mode"]');
const tableBody = document.getElementById('objectsTableBody');
const tableWrap = document.getElementById('objectsTableWrap');
const emptyEl = document.getElementById('objectsEmpty');
const messageEl = document.getElementById('objectsMessage');
const saveBtn = document.getElementById('saveObjectsBtn');
const saveBtnHeader = document.getElementById('saveObjectsBtnHeader');

const groupsMessage = document.getElementById('groupsMessage');
const groupNameInput = document.getElementById('groupNameInput');
const groupMembersChips = document.getElementById('groupMembersChips');
const groupMembersToggle = document.getElementById('groupMembersToggle');
const groupMembersDropdown = document.getElementById('groupMembersDropdown');
const groupMembersFilter = document.getElementById('groupMembersFilter');
const groupMembersOptions = document.getElementById('groupMembersOptions');
const groupAddBtn = document.getElementById('groupAddBtn');
const groupCancelBtn = document.getElementById('groupCancelBtn');
const groupModesBody = document.getElementById('groupModesBody');
const groupModesTableWrap = document.getElementById('groupModesTableWrap');
const groupModesEmpty = document.getElementById('groupModesEmpty');
const saveBar = document.getElementById('objectsSaveBar');
const objectsFilter = document.getElementById('objectsFilter');
const objectsChangedOnly = document.getElementById('objectsChangedOnly');
const objectsCount = document.getElementById('objectsCount');
const objectsFilterEmpty = document.getElementById('objectsFilterEmpty');
// Classes edited this session stay visible under "Changed only" even when set
// back to Inherit, so a row never vanishes from under the pointer.
const touchedLabels = new Set();

// ── Multi-select state ──────────────────────────────────────────────────
const selectedMembers = new Set();

const MODE_LABELS = {
  any: 'Moving & Still',
  moving: 'Moving Only',
  still: 'Still Only',
};

function modeLabel(mode) {
  return MODE_LABELS[mode] || 'Moving & Still';
}

// Mirror the backend's per-label resolution (app/object_settings.py
// motion_mode_for_label): the mode a class INHERITS when it has no per-object
// override is its most specific covering group's mode (fewest members wins,
// ties broken alphabetically), otherwise the global default. Keeps the
// per-object Effective column and the "Inherit (…)" hint honest once group
// modes exist -- without this they would ignore groups and mislead.
function groupFallbackMode(label) {
  const l = String(label || '').toLowerCase();
  let best = null; // { size, name, mode }
  for (const [name, mode] of Object.entries(groupModes)) {
    const members = groups[name];
    if (!Array.isArray(members) || !members.includes(l)) continue;
    const size = members.length;
    if (!best || size < best.size || (size === best.size && name < best.name)) {
      best = { size, name, mode };
    }
  }
  return best ? best.mode : (defaultSelect.value || 'moving');
}

// The box colour a class INHERITS when it has no colour of its own: its most
// specific covering group's colour, otherwise the default. Mirrors the
// backend's overlay_box_colors (app/object_settings.py) - same precedence as
// groupFallbackMode above.
function groupFallbackColor(label) {
  const l = String(label || '').toLowerCase();
  let best = null; // { size, name, color }
  for (const [name, color] of Object.entries(groupBoxColors)) {
    const members = groups[name];
    if (!Array.isArray(members) || !members.includes(l)) continue;
    const size = members.length;
    if (!best || size < best.size || (size === best.size && name < best.name)) {
      best = { size, name, color };
    }
  }
  return best ? best.color : DEFAULT_BOX_COLOR;
}

let hasUnsavedChanges = false;
let availableLabels = [];
let labels = {}; // label -> 'any' | 'moving' | 'still' (explicit overrides only)
let stillAlerts = {}; // label -> minutes for the "still for N minutes" dwell alert
let boxColors = {}; // label -> '#rrggbb' overlay box colour (explicit overrides only)
let groupBoxColors = {}; // group name -> '#rrggbb' overlay box colour

// The colour an object's box uses when it has no override - mirrors
// OBJECT_OVERLAY_COLOR in web/overlay.js (not loaded on this page).
const DEFAULT_BOX_COLOR = '#47d6ff';
// Motion boxes are not an object class, so their colour is stored under the
// reserved 'motion' key of box_colors and set by its own picker (Detection
// Behavior card). The default mirrors MOTION_OVERLAY_COLOR in web/overlay.js.
const MOTION_BOX_COLOR_KEY = 'motion';
const DEFAULT_MOTION_BOX_COLOR = '#49e6a3';
const motionBoxColorInput = document.getElementById('motionBoxColorInput');
const motionBoxColorReset = document.getElementById('motionBoxColorReset');
// Sound types use their sound id ('dog_bark') as the key in the same
// box_colors map; the default mirrors the sound pill colour in styles.css.
const soundColorsBody = document.getElementById('soundColorsBody');
const DEFAULT_SOUND_BOX_COLOR = '#a855f7';
const HEX_COLOR_RE = /^#[0-9a-f]{6}$/i;
let groups = {}; // group name -> [member labels]
let groupModes = {}; // group name -> 'any' | 'moving' | 'still'
let editingGroupName = null; // set while editing an existing group

// Read the still-alert inputs currently in the DOM back into ``stillAlerts``
// so an INTERACTIVE re-render (a mode / group change) does not discard values
// the operator has typed but not yet saved. Only used by ``rerenderObjectTable``
// -- the server-authoritative ``render`` path deliberately skips it so a value
// the backend clamped (e.g. a capped still-alert threshold) is not overwritten
// by the raw text still sitting in the input.
function syncStillAlertsFromDom() {
  if (!tableBody) return;
  tableBody.querySelectorAll('input[data-still-alert]').forEach((input) => {
    const label = input.dataset.stillAlert;
    const minutes = Number.parseInt(input.value, 10) || 0;
    if (minutes > 0) stillAlerts[label] = minutes;
    else delete stillAlerts[label];
  });
}

// Re-render the per-object table after an interactive change, preserving any
// unsaved still-alert edits. Use this (not renderTable) from event handlers.
function rerenderObjectTable() {
  syncStillAlertsFromDom();
  renderTable();
}

function markUnsaved() {
  if (hasUnsavedChanges) return;
  hasUnsavedChanges = true;
  if (saveBar) saveBar.hidden = false;
}

function markSaved() {
  hasUnsavedChanges = false;
  if (saveBar) saveBar.hidden = true;
}

// A class differs from its defaults when it has its own mode, a still alert
// or its own box colour (read from the inputs, which hold unsaved edits).
function objectIsChanged(label) {
  if (labels[label] || boxColors[label] || touchedLabels.has(label)) return true;
  const input = tableBody?.querySelector(`input[data-still-alert="${CSS.escape(label)}"]`);
  return (Number.parseInt(input?.value, 10) || 0) > 0;
}

// Search and "Changed only" HIDE rows rather than dropping them: Save reads
// the still-alert minutes from every row's input.
function applyObjectFilter() {
  if (!tableBody) return;
  const query = String(objectsFilter?.value || '').trim().toLowerCase();
  const changedOnly = Boolean(objectsChangedOnly?.checked) && !query;
  const rows = [...tableBody.querySelectorAll('tr[data-object-label]')];
  let shown = 0;
  let changed = 0;
  for (const row of rows) {
    const label = row.dataset.objectLabel;
    const isChanged = objectIsChanged(label);
    if (isChanged) changed += 1;
    const matches = query
      ? label.toLowerCase().includes(query) || titleCase(label).toLowerCase().includes(query)
      : (!changedOnly || isChanged);
    row.hidden = !matches;
    if (matches) shown += 1;
  }
  if (objectsCount) {
    objectsCount.textContent = `${changed} of ${rows.length} changed${shown !== rows.length ? ` · showing ${shown}` : ''}`;
  }
  if (objectsFilterEmpty) {
    objectsFilterEmpty.hidden = shown > 0 || !rows.length;
    objectsFilterEmpty.textContent = query
      ? `No object matches "${query}".`
      : 'Every object uses its defaults. Turn off "Changed only" to see and change all of them.';
  }
}

function renderTable() {
  if (!availableLabels.length) {
    tableWrap.hidden = true;
    emptyEl.hidden = false;
    return;
  }
  tableWrap.hidden = false;
  emptyEl.hidden = true;
  // Face has its own detection-mode control on the Face Recognition page, so
  // it is not rendered as a row here. Any persisted face override still sits
  // in ``labels`` and round-trips unchanged when this page saves.
  const tableLabels = availableLabels.filter((label) => String(label).trim().toLowerCase() !== 'face');
  tableBody.innerHTML = tableLabels.map((label) => {
    const title = escapeHtml(titleCase(label));
    const override = labels[label];
    // Effective and the "Inherit (…)" hint follow the same precedence the
    // backend uses: per-object override > most specific covering group > default.
    const fallback = groupFallbackMode(label);
    const effective = override || fallback;
    const stillMinutes = stillAlerts[label] || 0;
    const boxColor = boxColors[label];
    return `
      <tr data-object-label="${escapeHtml(label)}">
        <td class="cell-label">${title}</td>
        <td>
          <select data-object-mode="${escapeHtml(label)}" aria-label="Detection mode for ${title}">
            <option value="inherit" ${override ? '' : 'selected'}>Inherit (${escapeHtml(modeLabel(fallback))})</option>
            <option value="any" ${override === 'any' ? 'selected' : ''}>Moving &amp; Still</option>
            <option value="moving" ${override === 'moving' ? 'selected' : ''}>Moving Only</option>
            <option value="still" ${override === 'still' ? 'selected' : ''}>Still Only</option>
          </select>
        </td>
        <td><span class="model-status ${effective === 'any' ? 'model-status-installed' : 'model-status-active'}">${escapeHtml(modeLabel(effective))}</span></td>
        <td data-label="Still Alert After (min)">
          <input type="number" min="0" step="1" inputmode="numeric" class="still-alert-input" value="${stillMinutes}" data-still-alert="${escapeHtml(label)}" aria-label="Still alert after minutes for ${title}" title="Alert after this object has been detected continuously still for this many minutes (0 = off)">
        </td>
        <td data-label="Box Colour">
          <span class="box-color-cell">
            <input type="color" class="box-color-input" value="${escapeHtml(boxColor || groupFallbackColor(label))}" data-box-color="${escapeHtml(label)}" aria-label="Box colour for ${title}" title="Colour of the ${title} box and label on Live, playback and snapshots">
            <button type="button" class="secondary activity-item-action activity-item-action-icon box-color-reset" data-box-color-reset="${escapeHtml(label)}" ${boxColor ? '' : 'hidden'} title="Reset: return ${title} to its group's box colour, or the default" aria-label="Reset box colour for ${title}">${OBJECT_ICON_RESET}</button>
          </span>
        </td>
      </tr>`;
  }).join('');

  tableBody.querySelectorAll('select[data-object-mode]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = select.dataset.objectMode;
      const value = select.value;
      if (value === 'inherit') delete labels[label];
      else labels[label] = value;
      touchedLabels.add(label);
      rerenderObjectTable();
      markUnsaved();
    });
  });

  tableBody.querySelectorAll('input[data-still-alert]').forEach((input) => {
    // Values are read fresh from the inputs at save time, so this listener
    // only needs to flag the form dirty.
    input.addEventListener('change', () => {
      touchedLabels.add(input.dataset.stillAlert);
      markUnsaved();
    });
  });

  tableBody.querySelectorAll('input[data-box-color]').forEach((input) => {
    input.addEventListener('input', () => {
      const label = input.dataset.boxColor;
      boxColors[label] = input.value.toLowerCase();
      touchedLabels.add(label);
      const reset = tableBody.querySelector(`button[data-box-color-reset="${CSS.escape(label)}"]`);
      if (reset) reset.hidden = false;
      markUnsaved();
    });
  });

  tableBody.querySelectorAll('button[data-box-color-reset]').forEach((button) => {
    button.addEventListener('click', () => {
      const label = button.dataset.boxColorReset;
      delete boxColors[label];
      const input = tableBody.querySelector(`input[data-box-color="${CSS.escape(label)}"]`);
      if (input) input.value = groupFallbackColor(label);
      button.hidden = true;
      markUnsaved();
    });
  });
  applyObjectFilter();
}

function render(settings) {
  defaultSelect.value = settings.default_mode || 'moving';
  labels = {};
  if (settings.labels && typeof settings.labels === 'object') {
    for (const [label, mode] of Object.entries(settings.labels)) {
      if (MODE_LABELS[mode]) labels[label] = mode;
    }
  }
  stillAlerts = {};
  if (settings.still_alerts && typeof settings.still_alerts === 'object') {
    for (const [label, minutes] of Object.entries(settings.still_alerts)) {
      const parsed = Number.parseInt(minutes, 10);
      if (Number.isFinite(parsed) && parsed > 0) stillAlerts[label] = parsed;
    }
  }
  boxColors = {};
  if (settings.box_colors && typeof settings.box_colors === 'object') {
    for (const [label, color] of Object.entries(settings.box_colors)) {
      if (HEX_COLOR_RE.test(String(color || ''))) boxColors[label] = String(color).toLowerCase();
    }
  }
  groupBoxColors = {};
  if (settings.group_box_colors && typeof settings.group_box_colors === 'object') {
    for (const [group, color] of Object.entries(settings.group_box_colors)) {
      if (HEX_COLOR_RE.test(String(color || ''))) groupBoxColors[group] = String(color).toLowerCase();
    }
  }
  groupModes = {};
  if (settings.group_modes && typeof settings.group_modes === 'object') {
    for (const [group, mode] of Object.entries(settings.group_modes)) {
      if (MODE_LABELS[mode]) groupModes[group] = mode;
    }
  }
  renderMotionBoxColor();
  renderSoundColors();
  renderTable();
  renderGroupModes();
}

function renderMotionBoxColor() {
  const color = boxColors[MOTION_BOX_COLOR_KEY];
  if (motionBoxColorInput) motionBoxColorInput.value = color || DEFAULT_MOTION_BOX_COLOR;
  if (motionBoxColorReset) motionBoxColorReset.hidden = !color;
}

motionBoxColorInput?.addEventListener('input', () => {
  boxColors[MOTION_BOX_COLOR_KEY] = motionBoxColorInput.value.toLowerCase();
  if (motionBoxColorReset) motionBoxColorReset.hidden = false;
  markUnsaved();
});

motionBoxColorReset?.addEventListener('click', () => {
  delete boxColors[MOTION_BOX_COLOR_KEY];
  renderMotionBoxColor();
  markUnsaved();
});

function renderSoundColors() {
  if (!soundColorsBody) return;
  soundColorsBody.innerHTML = [...SOUND_CLASS_IDS].map((id) => {
    const name = escapeHtml(titleCase(id.replace(/_/g, ' ')));
    const color = boxColors[id];
    return `
      <tr data-sound-label="${escapeHtml(id)}">
        <td class="cell-label">${name}</td>
        <td data-label="Pill Colour">
          <span class="box-color-cell">
            <input type="color" class="box-color-input" value="${escapeHtml(color || DEFAULT_SOUND_BOX_COLOR)}" data-sound-box-color="${escapeHtml(id)}" aria-label="Pill colour for ${name}" title="Colour of the ${name} sound pill on Live, playback and snapshots">
            <button type="button" class="secondary activity-item-action activity-item-action-icon box-color-reset" data-sound-box-color-reset="${escapeHtml(id)}" ${color ? '' : 'hidden'} title="Reset: return ${name} to the default sound pill colour" aria-label="Reset box colour for ${name}">${OBJECT_ICON_RESET}</button>
          </span>
        </td>
      </tr>`;
  }).join('');
  soundColorsBody.querySelectorAll('input[data-sound-box-color]').forEach((input) => {
    input.addEventListener('input', () => {
      const id = input.dataset.soundBoxColor;
      boxColors[id] = input.value.toLowerCase();
      const reset = soundColorsBody.querySelector(`button[data-sound-box-color-reset="${CSS.escape(id)}"]`);
      if (reset) reset.hidden = false;
      markUnsaved();
    });
  });
  soundColorsBody.querySelectorAll('button[data-sound-box-color-reset]').forEach((button) => {
    button.addEventListener('click', () => {
      const id = button.dataset.soundBoxColorReset;
      delete boxColors[id];
      const input = soundColorsBody.querySelector(`input[data-sound-box-color="${CSS.escape(id)}"]`);
      if (input) input.value = DEFAULT_SOUND_BOX_COLOR;
      button.hidden = true;
      markUnsaved();
    });
  });
}

// ─── Object Groups ────────────────────────────────────────────────────────

function parseMembers() {
  // Read from the multi-select chip set, not a text input.
  return [...selectedMembers].sort();
}

function renderGroupModes() {
  if (!groupModesBody) return;
  const names = Object.keys(groups).sort();
  if (!names.length) {
    if (groupModesTableWrap) groupModesTableWrap.hidden = true;
    if (groupModesEmpty) groupModesEmpty.hidden = false;
    return;
  }
  if (groupModesTableWrap) groupModesTableWrap.hidden = false;
  if (groupModesEmpty) groupModesEmpty.hidden = true;
  const defaultMode = defaultSelect.value || 'moving';
  groupModesBody.innerHTML = names.map((name) => {
    const title = escapeHtml(titleCase(name));
    const members = (groups[name] || []).map((member) => titleCase(member)).join(', ');
    const override = groupModes[name];
    const groupColor = groupBoxColors[name];
    return `
      <tr data-group-mode="${escapeHtml(name)}">
        <td class="cell-label">${title}</td>
        <td class="muted" data-label="Members">${escapeHtml(members || 'No members')}</td>
        <td>
          <select data-group-mode-select="${escapeHtml(name)}" aria-label="Detection mode for ${title}">
            <option value="inherit" ${override ? '' : 'selected'}>Inherit (${escapeHtml(modeLabel(defaultMode))})</option>
            <option value="any" ${override === 'any' ? 'selected' : ''}>Moving &amp; Still</option>
            <option value="moving" ${override === 'moving' ? 'selected' : ''}>Moving Only</option>
            <option value="still" ${override === 'still' ? 'selected' : ''}>Still Only</option>
          </select>
        </td>
        <td data-label="Box Colour">
          <span class="box-color-cell">
            <input type="color" class="box-color-input" value="${escapeHtml(groupColor || DEFAULT_BOX_COLOR)}" data-group-box-color="${escapeHtml(name)}" aria-label="Box colour for ${title}" title="Colour of the box and label for every ${title} member without its own colour">
            <button type="button" class="secondary activity-item-action activity-item-action-icon box-color-reset" data-group-box-color-reset="${escapeHtml(name)}" ${groupColor ? '' : 'hidden'} title="Reset: return ${title} to the default box colour" aria-label="Reset box colour for ${title}">${OBJECT_ICON_RESET}</button>
          </span>
        </td>
        <td class="group-actions-cell">
          <span class="group-row-actions">
            <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-delete" data-group-remove="${escapeHtml(name)}" title="Remove group" aria-label="Remove ${title}">${OBJECT_ICON_TRASH}</button>
            <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-edit" data-group-edit="${escapeHtml(name)}" title="Edit group" aria-label="Edit ${title}">${OBJECT_ICON_EDIT}</button>
          </span>
        </td>
      </tr>`;
  }).join('');
  groupModesBody.querySelectorAll('[data-group-edit]').forEach((btn) => {
    btn.addEventListener('click', () => startEditGroup(btn.dataset.groupEdit));
  });
  groupModesBody.querySelectorAll('[data-group-remove]').forEach((btn) => {
    btn.addEventListener('click', () => removeGroup(btn.dataset.groupRemove));
  });
  groupModesBody.querySelectorAll('input[data-group-box-color]').forEach((input) => {
    input.addEventListener('input', () => {
      const name = input.dataset.groupBoxColor;
      groupBoxColors[name] = input.value.toLowerCase();
      const reset = groupModesBody.querySelector(`button[data-group-box-color-reset="${CSS.escape(name)}"]`);
      if (reset) reset.hidden = false;
      rerenderObjectTable();  // members without their own colour now inherit this one
      markUnsaved();
    });
  });
  groupModesBody.querySelectorAll('button[data-group-box-color-reset]').forEach((button) => {
    button.addEventListener('click', () => {
      const name = button.dataset.groupBoxColorReset;
      delete groupBoxColors[name];
      const input = groupModesBody.querySelector(`input[data-group-box-color="${CSS.escape(name)}"]`);
      if (input) input.value = DEFAULT_BOX_COLOR;
      button.hidden = true;
      rerenderObjectTable();
      markUnsaved();
    });
  });
  groupModesBody.querySelectorAll('select[data-group-mode-select]').forEach((select) => {
    select.addEventListener('change', () => {
      const name = select.dataset.groupModeSelect;
      const value = select.value;
      if (value === 'inherit') delete groupModes[name];
      else groupModes[name] = value;
      renderGroupModes();
      rerenderObjectTable();  // a group mode change shifts the per-object Effective column
      markUnsaved();
    });
  });
}

function resetGroupForm() {
  editingGroupName = null;
  groupNameInput.value = '';
  selectedMembers.clear();
  renderChips();
  renderDropdownOptions();
  groupAddBtn.textContent = 'Add Group';
  groupCancelBtn.hidden = true;
  closeMultiSelect();
}

function startEditGroup(name) {
  editingGroupName = name;
  groupNameInput.value = titleCase(name);
  selectedMembers.clear();
  for (const member of (groups[name] || [])) selectedMembers.add(member);
  renderChips();
  renderDropdownOptions();
  groupAddBtn.textContent = 'Save Group';
  groupCancelBtn.hidden = false;
  groupNameInput.focus();
}

async function persistGroups(next, renames = {}) {
  try {
    // renames ({old: new}) lets the server point zone rules that name a
    // renamed group at its new name.
    const result = await api('/api/settings/label_groups', {
      method: 'PUT',
      body: JSON.stringify({ groups: next, renames }),
    });
    groups = (result && result.groups) || {};
    renderGroupModes();
    rerenderObjectTable();  // membership changes shift which classes a group covers
    groupsMessage.textContent = 'Object groups saved.';
    window.showToast('Object groups saved.');
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    groupsMessage.textContent = error.message;
    window.showToast(error.message, true);
  }
}

async function saveGroup() {
  const name = groupNameInput.value.trim().toLowerCase();
  const members = parseMembers();
  if (!name) {
    window.showToast('Enter a group name.', true);
    return;
  }
  if (/\s|,/.test(name)) {
    window.showToast('Group name must be a single word (no spaces or commas).', true);
    return;
  }
  if (!members.length) {
    window.showToast('Add at least one member label.', true);
    return;
  }
  if (name !== editingGroupName && Object.prototype.hasOwnProperty.call(groups, name)) {
    window.showToast('A group with that name already exists.', true);
    return;
  }
  const next = { ...groups };
  const renames = {};
  if (editingGroupName && editingGroupName !== name) {
    renames[editingGroupName] = name;
    delete next[editingGroupName];
    if (Object.prototype.hasOwnProperty.call(groupModes, editingGroupName)) {
      groupModes[name] = groupModes[editingGroupName];
      delete groupModes[editingGroupName];
    }
    if (Object.prototype.hasOwnProperty.call(groupBoxColors, editingGroupName)) {
      groupBoxColors[name] = groupBoxColors[editingGroupName];
      delete groupBoxColors[editingGroupName];
    }
  }
  next[name] = members;
  await persistGroups(next, renames);
  resetGroupForm();
}

async function removeGroup(name) {
  // Saves immediately (and zone rules naming the group stop matching), so ask.
  if (!window.confirm(`Remove the ${titleCase(name)} group? This saves straight away.`)) return;
  const next = { ...groups };
  delete next[name];
  delete groupModes[name];
  delete groupBoxColors[name];
  if (editingGroupName === name) resetGroupForm();
  await persistGroups(next);
}

async function loadAll() {
  await window.daygleAuthReady;
  const [objectSettings, aiSettings, groupSettings] = await Promise.all([
    api('/api/settings/objects'),
    api('/api/settings/ai'),
    api('/api/settings/label_groups'),
  ]);
  availableLabels = Array.isArray(aiSettings.available_labels)
    ? aiSettings.available_labels.filter((label) => String(label || '').trim())
    : [];
  groups = (groupSettings && groupSettings.groups) || {};
  render(objectSettings);
  renderDropdownOptions();
}

// ── Multi-select UI ────────────────────────────────────────────────────

function renderChips() {
  if (!groupMembersChips) return;
  const labels = [...selectedMembers].sort();
  groupMembersChips.innerHTML = labels.map((label) =>
    `<span class="multi-select-chip">${escapeHtml(titleCase(label))}<span class="multi-select-chip-remove" data-remove="${escapeHtml(label)}" title="Remove ${escapeHtml(titleCase(label))}">&times;</span></span>`
  ).join('');
  groupMembersChips.querySelectorAll('.multi-select-chip-remove').forEach((el) => {
    el.addEventListener('click', (e) => {
      e.stopPropagation();
      selectedMembers.delete(el.dataset.remove);
      renderChips();
      renderDropdownOptions();
    });
  });
  // Update toggle placeholder
  if (groupMembersToggle) {
    const span = groupMembersToggle.querySelector('span:first-child');
    if (span) {
      span.textContent = labels.length ? `${labels.length} selected` : 'Select objects…';
    }
  }
}

function renderDropdownOptions() {
  if (!groupMembersOptions) return;
  // Explain an empty list instead of opening a blank dropdown (matches the
  // wording of the #objectsEmpty message on the same page).
  if (!availableLabels.length) {
    groupMembersOptions.innerHTML = '<div class="multi-select-empty">No labels are available yet. Install and load an ONNX model on the ONNX page first.</div>';
    return;
  }
  const filter = (groupMembersFilter?.value || '').trim().toLowerCase();
  const filtered = filter
    ? availableLabels.filter((label) => label.includes(filter))
    : availableLabels;
  if (!filtered.length) {
    groupMembersOptions.innerHTML = '<div class="multi-select-empty">No matching labels.</div>';
    return;
  }
  groupMembersOptions.innerHTML = filtered.map((label) => {
    const checked = selectedMembers.has(label) ? ' checked' : '';
    return `<label class="multi-select-option"><input type="checkbox" value="${escapeHtml(label)}"${checked}><span class="multi-select-option-label">${escapeHtml(titleCase(label))}</span></label>`;
  }).join('');
  groupMembersOptions.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
    cb.addEventListener('change', () => {
      if (cb.checked) selectedMembers.add(cb.value);
      else selectedMembers.delete(cb.value);
      renderChips();
      renderDropdownOptions();
    });
  });
}

function openMultiSelect() {
  if (!groupMembersDropdown || !groupMembersToggle) return;
  groupMembersDropdown.hidden = false;
  groupMembersToggle.setAttribute('aria-expanded', 'true');
  renderDropdownOptions();
  if (groupMembersFilter) {
    groupMembersFilter.value = '';
    groupMembersFilter.focus();
  }
}

function closeMultiSelect() {
  if (!groupMembersDropdown || !groupMembersToggle) return;
  groupMembersDropdown.hidden = true;
  groupMembersToggle.setAttribute('aria-expanded', 'false');
}

defaultSelect.addEventListener('change', () => {
  rerenderObjectTable();
  renderGroupModes();  // the default drives every "Inherit (…)" hint / Effective cell
  markUnsaved();
});

async function saveObjects() {
  try {
    saveBtn.disabled = true;
    if (saveBtnHeader) saveBtnHeader.disabled = true;
    const stillAlertsPayload = {};
    tableBody.querySelectorAll('input[data-still-alert]').forEach((input) => {
      const label = input.dataset.stillAlert;
      const minutes = Number.parseInt(input.value, 10) || 0;
      if (minutes > 0) stillAlertsPayload[label] = minutes;
    });
    const groupModesPayload = {};
    for (const [group, mode] of Object.entries(groupModes)) {
      if (Object.prototype.hasOwnProperty.call(groups, group)) groupModesPayload[group] = mode;
    }
    const groupBoxColorsPayload = {};
    for (const [group, color] of Object.entries(groupBoxColors)) {
      if (Object.prototype.hasOwnProperty.call(groups, group)) groupBoxColorsPayload[group] = color;
    }
    const payload = {
      default_mode: defaultSelect.value || 'moving',
      labels,
      group_modes: groupModesPayload,
      still_alerts: stillAlertsPayload,
      box_colors: boxColors,
      group_box_colors: groupBoxColorsPayload,
    };
    const result = await api('/api/settings/objects', { method: 'PUT', body: JSON.stringify(payload) });
    render(result);
    markSaved();
    messageEl.textContent = 'Object detection behavior saved.';
    window.showToast('Object detection behavior saved.');
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    messageEl.textContent = error.message;
    window.showToast(error.message, true);
  } finally {
    saveBtn.disabled = false;
    if (saveBtnHeader) saveBtnHeader.disabled = false;
  }
}

saveBtn.addEventListener('click', saveObjects);
objectsFilter?.addEventListener('input', applyObjectFilter);
objectsChangedOnly?.addEventListener('change', applyObjectFilter);
saveBtnHeader?.addEventListener('click', saveObjects);

groupAddBtn?.addEventListener('click', saveGroup);
groupCancelBtn?.addEventListener('click', resetGroupForm);

// Multi-select toggle: open/close dropdown
groupMembersToggle?.addEventListener('click', (e) => {
  e.preventDefault();
  if (groupMembersDropdown?.hidden) openMultiSelect();
  else closeMultiSelect();
});

// Filter as you type in the dropdown search
groupMembersFilter?.addEventListener('input', renderDropdownOptions);

// Close dropdown when clicking outside the multi-select
document.addEventListener('click', (e) => {
  const container = document.getElementById('groupMembersSelect');
  if (container && !container.contains(e.target)) closeMultiSelect();
});

// Prevent dropdown from closing when clicking inside it
groupMembersDropdown?.addEventListener('click', (e) => {
  e.stopPropagation();
});

window.addEventListener('beforeunload', (event) => {
  if (!hasUnsavedChanges) return;
  event.preventDefault();
  event.returnValue = '';
});

loadAll().catch((error) => {
  if (window.daygleAuth?.redirecting) return;
  messageEl.textContent = error.message;
});
