requireElements(['cameraSelect', 'zoneSelect', 'alertTypeSelect', 'addAlertBtn', 'saveAlertsBtn', 'alertsList']);

let cameras = [];
let soundClasses = [];
let enrolledPeople = [];
let alertUsers = [];
let faceRulesPayload = { rules: [] };
let cameraIndex = 0;
let zoneIndex = 0;
let alertType = 'object';
// The AI model server's recent state (GET /api/settings/ai-verification/status),
// so a policy with AI Verify on warns when the model is failing: verification
// fails open, and every alert would otherwise go out unchecked in silence.
let aiVerifyStatus = null;

const $ = (id) => document.getElementById(id);
const currentCamera = () => cameras[cameraIndex];
const currentZone = () => currentCamera()?.detection?.zones?.[zoneIndex];
const currentPeopleRules = () => (faceRulesPayload.rules || []).filter((rule) => {
  const cameraMatches = !rule.camera_id || String(rule.camera_id) === String(currentCamera()?.id || '');
  const zoneMatches = !rule.zone_id || String(rule.zone_id) === String(currentZone()?.id || '');
  return cameraMatches && zoneMatches;
});
const currentRules = () => {
  if (alertType === 'sound') return currentCamera()?.detection?.sound?.rules || [];
  if (alertType === 'people') return currentPeopleRules();
  if (alertType === 'tripwire') {
    const wire = currentZone()?.tripwire;
    return wire ? [wire] : [];
  }
  if (alertType === 'co_presence') {
    const rule = currentZone()?.co_presence;
    return rule ? [rule] : [];
  }
  if (alertType === 'loiter') {
    const rule = currentZone()?.loiter;
    return rule ? [rule] : [];
  }
  if (alertType === 'time') {
    const rule = currentZone()?.time_of_day;
    return rule ? [rule] : [];
  }
  if (alertType === 'activity') {
    const rule = currentZone()?.activity_spike;
    return rule ? [rule] : [];
  }
  if (alertType === 'ai_tags') {
    const rule = currentZone()?.ai_tags;
    return rule ? [rule] : [];
  }
  return currentZone()?.object_rules || [];
};

function defaultPeopleRule(personId, personName) {
  const cameraId = String(currentCamera()?.id || '');
  const zoneId = String(currentZone()?.id || '');
  const unknown = !personId;
  return {
    id: unknown ? `_unknown:${cameraId}:${zoneId}` : `zone:${zoneId}:person:${personId}`,
    person_id: unknown ? null : personId,
    name: personName || 'Unknown Person',
    enabled: true,
    email_enabled: false,
    push_enabled: false,
    email_recipients: '',
    push_recipients: [],
    min_confidence: null,
    camera_id: cameraId,
    zone_id: zoneId,
  };
}

function isWithinDetectWindow(start, end, nowHm, equalMeansAlways = true) {
  const startText = String(start || '').trim();
  const endText = String(end || '').trim();
  if (!startText || !endText || (equalMeansAlways && startText === endText)) return true;
  return startText <= endText
    ? startText <= nowHm && nowHm <= endText
    : nowHm >= startText || nowHm <= endText;
}

function clockInTimezone(date, timezone) {
  const options = { timeZone: timezone || 'UTC', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };
  let parts;
  try {
    parts = new Intl.DateTimeFormat('en-GB', options).formatToParts(date);
  } catch {
    parts = new Intl.DateTimeFormat('en-GB', { ...options, timeZone: 'UTC' }).formatToParts(date);
  }
  const hour = parts.find((part) => part.type === 'hour')?.value || '00';
  const minute = parts.find((part) => part.type === 'minute')?.value || '00';
  return `${hour}:${minute}`;
}

// Behaviour rules (tripwire, co-presence, loiter, unusual time, activity and
// AI tags) always detect while enabled; only their notify window gates
// delivery, so their badge reports whether an alert would go out now instead
// of a static "Enabled". People rules have no notify window and keep the
// simple Enabled/Disabled state.
const BEHAVIOUR_POLICY_TYPES = new Set(['tripwire', 'co_presence', 'loiter', 'time', 'activity', 'ai_tags']);

function policyStatus(rule, type, now = new Date(), timezone = window.daygleAuth?.user?.timezone || 'UTC') {
  if (rule.enabled === false) return { className: 'is-disabled', label: 'Disabled', title: 'This policy is disabled.' };
  const nowHm = clockInTimezone(now, timezone);
  if (BEHAVIOUR_POLICY_TYPES.has(type)) {
    if (!(rule.email_enabled || rule.push_enabled)) {
      return { className: 'is-enabled', label: 'Enabled', title: 'Enabled, but no email or push is on, so no alerts will be sent now.' };
    }
    return isWithinDetectWindow(rule.notify_start, rule.notify_end, nowHm)
      ? { className: 'is-in-schedule-alert', label: 'In Schedule (Alert)', title: 'Enabled, within its notify window, and alerts will be sent now.' }
      : { className: 'is-out-of-schedule', label: 'Outside Schedule', title: 'Enabled, but outside its notify window, so no alerts will be sent now.' };
  }
  if (type !== 'object' && type !== 'sound') return { className: 'is-enabled', label: 'Enabled', title: 'This policy is enabled.' };
  const schedules = type === 'object' ? ensureAlertSchedules(rule) : [rule];
  // Equal start/end windows mean "any time" on every backend gate
  // (AlertEngine._is_active_now, alert_dispatch._rule_notify_active_now),
  // including sound rules - so the badge must not show "Outside schedule"
  // for the 1439 minutes an equal window does not literally match. The
  // detect window is the rule's own (set on the Zones page for objects).
  if (!isWithinDetectWindow(rule.active_start, rule.active_end, nowHm)) {
    return { className: 'is-out-of-schedule', label: 'Outside Schedule', title: 'Enabled, but outside its detect window.' };
  }
  // Mirrors alert_dispatch._rule_notify_active_now: an alert is only sent
  // when a schedule has a channel on and its alert window covers now.
  const alerting = schedules.some((schedule) => (schedule.email_enabled || schedule.push_enabled)
    && isWithinDetectWindow(schedule.notify_start, schedule.notify_end, nowHm));
  return alerting
    ? { className: 'is-in-schedule-alert', label: 'In Schedule (Alert)', title: 'Enabled, within its detect window, and alerts will be sent now.' }
    : { className: 'is-in-schedule', label: 'In Schedule', title: 'Enabled and within its detect window, but no alerts will be sent now.' };
}

function defaultAlertSchedule() {
  return {
    id: `schedule-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    email_enabled: false,
    push_enabled: false,
    email_recipients: [],
    push_recipients: [],
    notify_start: null,
    notify_end: null,
  };
}

function ensureAlertSchedules(rule) {
  const raw = Array.isArray(rule.alert_schedules) ? rule.alert_schedules : [];
  const seenIds = new Set();
  rule.alert_schedules = raw.filter((schedule) => schedule && typeof schedule === 'object').map((schedule, index) => {
    const baseId = String(schedule.id || `schedule-${index + 1}`);
    let id = baseId;
    let duplicate = 2;
    while (seenIds.has(id)) id = `${baseId}-${duplicate++}`;
    seenIds.add(id);
    return {
      ...schedule,
      id,
      email_enabled: schedule.email_enabled === true,
      push_enabled: schedule.push_enabled === true,
      email_recipients: normalizeEmailList(schedule.email_recipients),
      push_recipients: normalizeEmailList(schedule.push_recipients),
      notify_start: schedule.notify_start || null,
      notify_end: schedule.notify_end || null,
    };
  });
  if (!rule.alert_schedules.length) rule.alert_schedules = [defaultAlertSchedule()];
  rule.email_enabled = rule.alert_schedules.some((schedule) => schedule.email_enabled);
  rule.push_enabled = rule.alert_schedules.some((schedule) => schedule.push_enabled);
  rule.email_recipients = [...new Set(rule.alert_schedules.flatMap((schedule) => schedule.email_recipients))];
  return rule.alert_schedules;
}

// The recipient picker helpers (toRecipientRefs, renderRecipientPicker,
// pickedRecipients) live in web/utils.js, shared with the Settings page's
// camera offline alerts.
const PUSH_PICKER = { channel: 'push', emptyNote: 'With nobody ticked, pushes go to the shared topic set in Settings.' };
// Converts every stored recipient list on the page to user references (see
// toRecipientRefs). Runs once after load so the page and the next save use them.
function migrateRecipients() {
  const convert = (holder) => {
    if (holder && holder.email_recipients !== undefined) holder.email_recipients = toRecipientRefs(holder.email_recipients, alertUsers);
  };
  cameras.forEach((camera) => {
    (camera.detection?.sound?.rules || []).forEach(convert);
    (camera.detection?.zones || []).forEach((zone) => {
      (zone.object_rules || []).forEach((rule) => { (rule.alert_schedules || []).forEach(convert); ensureAlertSchedules(rule); });
      ['tripwire', 'co_presence', 'loiter', 'time_of_day', 'activity_spike', 'ai_tags'].forEach((key) => convert(zone[key]));
    });
  });
  (faceRulesPayload.rules || []).forEach(convert);
}

function defaultRule(label = 'person', type = alertType) {
  if (type === 'sound') {
    const sound = soundClasses.find((item) => item.id === label);
    return { class: label, name: sound?.label || label, enabled: true, record_on_detect: true, confidence_threshold: sound?.default_threshold ?? 0.35, cooldown_seconds: sound?.default_cooldown ?? 30, email_enabled: false, email_recipients: [], push_enabled: false, push_recipients: [], active_start: null, active_end: null, notify_start: null, notify_end: null };
  }
  return { id: `${label}-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, label, enabled: true, record_on_detect: true, min_confidence: label === 'motion' || label === 'face' ? 0.45 : 0.5, max_confidence: 1, ai_verify: false, ai_verify_skip_above: 1, email_enabled: false, email_recipients: [], push_enabled: false, push_recipients: [], active_start: null, active_end: null, notify_start: null, notify_end: null, alert_schedules: [defaultAlertSchedule()] };
}

// The rule's detect window is edited on the Zones page; shown here because
// alerts only go out inside it.
function detectWindowNote(rule) {
  const start = String(rule.active_start || '').trim();
  const end = String(rule.active_end || '').trim();
  const span = start && end && start !== end ? `${start} - ${end}` : 'any time';
  return `<p class="form-help muted alerts-detect-window-note">Detects ${escapeHtml(span)}, set on the <a href="/zones">Zones</a> page. Alerts are only sent inside this window.</p>`;
}

function renderObjectSchedules(rule, ruleIndex, schedules) {
  return `${detectWindowNote(rule)}<div class="alerts-schedule-list">${schedules.map((schedule, scheduleIndex) => `
    <section class="alerts-schedule-entry" data-schedule-index="${scheduleIndex}">
      <header class="alerts-schedule-head"><strong>Schedule ${scheduleIndex + 1}</strong>${schedules.length > 1 ? `<button class="secondary alerts-schedule-remove" data-remove-schedule="${ruleIndex}" data-schedule-index="${scheduleIndex}" type="button" aria-label="Remove schedule ${scheduleIndex + 1}">Remove</button>` : ''}</header>
      <div class="alerts-channel-row"><label><input data-field="email_enabled" type="checkbox" ${schedule.email_enabled ? 'checked' : ''}> Email</label><label><input data-field="push_enabled" type="checkbox" ${schedule.push_enabled ? 'checked' : ''}> Push</label></div>
      <div class="alerts-policy-grid alerts-schedule-grid">
        <label><span>Alert From</span>${timeSelect(schedule.notify_start, 'data-field="notify_start"')}</label>
        <label><span>Alert Until</span>${timeSelect(schedule.notify_end, 'data-field="notify_end"')}</label>
      </div>
      ${renderRecipientPicker(schedule.email_recipients, alertUsers)}
      ${renderRecipientPicker(schedule.push_recipients, alertUsers, PUSH_PICKER)}
    </section>`).join('')}<button class="secondary alerts-schedule-add" data-add-schedule="${ruleIndex}" type="button">＋ Add Schedule</button></div>`;
}

function timeSelect(value, attr) {
  const options = ['<option value="">Any Time</option>'];
  for (let hour = 0; hour < 24; hour += 1) for (let minute = 0; minute < 60; minute += 15) {
    const time = `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
    options.push(`<option value="${time}" ${time === value ? 'selected' : ''}>${time}</option>`);
  }
  // A time saved off the quarter hour (through the API, or by an older page)
  // is still in force, so it must not read as Any Time.
  if (value && !options.some((option) => option.includes(`"${value}"`))) options.push(`<option value="${escapeHtml(value)}" selected>${escapeHtml(value)}</option>`);
  return `<select ${attr}>${options.join('')}</select>`;
}

function renderSelectors() {
  $('cameraSelect').innerHTML = cameras.map((camera, index) => `<option value="${index}">${escapeHtml(camera.name || camera.id)}</option>`).join('') || '<option>No Cameras</option>';
  $('cameraSelect').value = String(cameraIndex);
  const zones = currentCamera()?.detection?.zones || [];
  zoneIndex = Math.min(zoneIndex, Math.max(0, zones.length - 1));
  $('zoneSelect').innerHTML = zones.map((zone, index) => `<option value="${index}">${escapeHtml(zone.name || `Zone ${index + 1}`)}</option>`).join('') || '<option>No Zones</option>';
  $('zoneSelect').value = String(zoneIndex);
  $('zoneSelect').disabled = alertType === 'sound' || !zones.length;
  // Objects and sounds are assigned on the Zones/Sounds pages and appear here
  // automatically, so only recognized-person alerts are added from this page.
  $('addAlertBtn').style.display = alertType === 'people' ? '' : 'none';
  const hint = $('alertScopeHint');
  if (hint) {
    hint.textContent = alertType === 'object'
      ? 'Objects, motion, and faces are assigned - and set to record - per area on the Zones page. Here you choose how each one notifies you. Each alerts once when it appears and not again while it stays in view; another of the same type, or a different type, alerts on its own.'
      : alertType === 'sound'
        ? 'Sound classes are assigned - and set to record - per camera on the Sounds page. Here you choose how each one notifies you.'
        : alertType === 'tripwire'
          ? 'Line crossings are drawn - and set to record - per area on the Zones page. Here you choose how each one notifies you.'
          : alertType === 'co_presence'
            ? 'Co-presence rules are enabled - and set to record - per area on the Zones page. Here you choose how each one notifies you.'
            : alertType === 'loiter'
            ? 'Loitering is enabled - and set to record - per area on the Zones page. Here you choose how each one notifies you.'
            : alertType === 'time'
              ? 'Unusual time-of-day is enabled - and set to record - per area on the Zones page. Here you choose how each one notifies you.'
              : alertType === 'activity'
                ? 'Activity spike is enabled - and set to record - per area on the Zones page. Here you choose how each one notifies you.'
                : alertType === 'ai_tags'
                  ? 'AI tag alerts (what the local AI model names, e.g. "ladder") are set up per area on the Zones page. Here you choose how each one notifies you.'
                  : 'Add recognized-person and stranger alerts here. Enrol people on the Face Recognition page.';
  }
}

// Human summary of a co-presence rule's condition, shown above its delivery
// settings (the condition itself is edited on the Zones page).
function coPresenceSummary(rule) {
  const allOf = (rule.all_of || []).map(titleCase);
  const anyOf = (rule.any_of || []).map(titleCase);
  if (!allOf.length && !anyOf.length) return 'No objects chosen yet - add them on the Zones page.';
  const parts = [];
  if (allOf.length) parts.push(allOf.join(' + '));
  if (anyOf.length) parts.push(`at least one of ${anyOf.join(', ')}`);
  return `Alerts when ${parts.join(' and ')} are seen together within ${rule.window_seconds ?? 15}s.`;
}

function ruleLabel(rule) {
  if (alertType === 'sound') return titleCase(rule.name || soundClasses.find((item) => item.id === rule.class)?.label || rule.class);
  if (alertType === 'people') return rule.name || 'Unknown Person';
  if (alertType === 'tripwire') return titleCase(rule.name || 'Tripwire');
  if (alertType === 'co_presence') {
    // Use the same "<zone> · <rule name>" text the monitor writes into the alert
    // history, so one rule cannot look like two different policies. The object
    // set is shown in coPresenceSummary() in the policy details instead.
    const name = String(rule.name || 'Co-presence').trim() || 'Co-presence';
    const zoneName = String(currentZone()?.name || currentZone()?.id || '').trim() || 'zone';
    return `${zoneName} · ${name}`;
  }
  if (alertType === 'loiter') return titleCase(rule.name || 'Loitering');
  if (alertType === 'time') return titleCase(rule.name || 'Unusual Time');
  if (alertType === 'activity') return titleCase(rule.name || 'Activity Spike');
  if (alertType === 'ai_tags') return `${rule.name || 'AI tag alert'}${(rule.tags || []).length ? ` (${rule.tags.join(', ')})` : ''}`;
  return String(rule.label || '').replace(/\b\w/g, (char) => char.toUpperCase());
}

// Only recognized-person policies still pick their subject here; objects and
// sound classes are fixed by their assignment on the Zones and Sounds pages.
function ruleOptions(rule) {
  const people = [{ id: '', name: 'Unknown Person' }, ...(enrolledPeople || []).map((person) => ({ id: String(person.id), name: person.name }))];
  return people.map((person) => `<option value="${escapeHtml(person.id)}" ${String(rule.person_id || '') === person.id ? 'selected' : ''}>${escapeHtml(person.name)}</option>`).join('');
}

function scopeLabel() {
  if (alertType === 'sound') return currentCamera() ? `Camera Sound · ${currentCamera().name || currentCamera().id}` : 'Camera Sound';
  return currentZone() ? `Zone · ${currentZone().name || `Zone ${zoneIndex + 1}`}` : 'Zone';
}

// Sound alerts are per-camera and never need a zone; object and
// recognized-person policies are scoped to a specific zone.
function scopeRequiresZone() {
  return alertType !== 'sound';
}

function updatePolicyStatus(row, rule) {
  const status = policyStatus(rule, alertType);
  row.classList.remove('is-enabled', 'is-in-schedule', 'is-in-schedule-alert', 'is-out-of-schedule', 'is-disabled');
  row.classList.add(status.className);
  row.title = status.title;
  const state = row.querySelector('.alerts-policy-state');
  if (state) state.textContent = status.label;
}

function refreshPolicyStatuses() {
  const rules = currentRules();
  $('alertsList').querySelectorAll('.alerts-policy-row').forEach((row) => {
    const rule = rules[Number(row.dataset.ruleIndex)];
    if (rule) updatePolicyStatus(row, rule);
  });
}

function renderPolicies() {
  const rules = currentRules();
  if (!currentCamera()) {
    $('alertsList').innerHTML = '<div class="empty">No cameras configured. Add one on the <a href="/cameras">Cameras</a> page, then create alert policies here.</div>';
    return;
  }
  if (scopeRequiresZone() && !currentZone()) {
    $('alertsList').innerHTML = '<div class="empty">Draw a zone on the Zones page first, then add object or person policies here.</div>';
    return;
  }
  if (!rules.length) {
    const emptyMessage = alertType === 'object'
      ? 'No objects are assigned to this area yet. Open the <a href="/zones">Zones</a> page to add object, motion, or face detection, then configure alerts here.'
      : alertType === 'sound'
        ? 'No sound classes are assigned to this camera yet. Open the <a href="/detection/sounds">Sounds</a> page to enable classes, then configure alerts here.'
        : alertType === 'tripwire'
          ? 'No line crossing is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on Line crossing and draw a line, then set its alerts here.'
          : alertType === 'co_presence'
            ? 'No co-presence rule is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on Co-presence and pick the objects that must be seen together, then set its alerts here.'
            : alertType === 'loiter'
            ? 'No loitering rule is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on Loitering, then set its alerts here.'
            : alertType === 'time'
              ? 'No unusual time-of-day rule is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on Unusual Time, then set its alerts here.'
              : alertType === 'activity'
                ? 'No activity-spike rule is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on Activity Spike, then set its alerts here.'
                : alertType === 'ai_tags'
                  ? 'No AI tag alert is configured for this area yet. Open the <a href="/zones">Zones</a> page, turn on AI tag alert and add the things to watch for, then set its alerts here.'
                  : 'No recognized-person alert policies yet. Add one below to get started.';
    $('alertsList').innerHTML = `<div class="empty">${emptyMessage}</div>`;
    return;
  }
  const statusNow = new Date();
  // Object alerts can ask the local vision model (Intelligence > AI) to confirm
  // the object before notifying; motion and face rules have nothing to check.
  const aiColumn = alertType === 'object';
  const aiVerifiable = (rule) => aiColumn && !['motion', 'face'].includes(String(rule.label || '').toLowerCase());
  $('alertsList').innerHTML = `${aiColumn ? '<p class="alerts-ai-warning" data-ai-warning role="status" hidden></p>' : ''}<div class="cameras-table-wrap alerts-policy-table-wrap"><table class="rule-table alerts-policy-table${aiColumn ? ' has-ai-column' : ''}"><thead><tr><th scope="col">Policy</th><th scope="col">Scope</th><th scope="col">Enabled</th><th scope="col">Email</th><th scope="col">Push</th>${aiColumn ? '<th scope="col" class="alerts-ai-verify-col" title="The AI model confirms the object is really there before notifying">AI Verify</th>' : ''}<th class="cell-center" scope="col">Actions</th></tr></thead><tbody>${rules.map((rule, index) => {
    const people = alertType === 'people';
    const sound = alertType === 'sound';
    const tripwire = alertType === 'tripwire';
    const coPresence = alertType === 'co_presence';
    const loiter = alertType === 'loiter';
    const time = alertType === 'time';
    const activity = alertType === 'activity';
    const aiTags = alertType === 'ai_tags';
    // Tripwire, loiter, unusual-time and activity-spike are single per-zone
    // behaviour rules: no confidence axis, and detection runs whenever enabled,
    // so they show only a Notify window (no Detect-from/until) - just how each
    // one notifies you.
    const behaviour = tripwire || coPresence || loiter || time || activity || aiTags;
    // A motion policy fires on its area's trigger ("trigger when X% of this
    // area moves"), set on the Zones page; it has no confidence window to edit.
    const motionPolicy = alertType === 'object' && String(rule.label || '').trim().toLowerCase() === 'motion';
    const schedules = alertType === 'object' ? ensureAlertSchedules(rule) : [];
    const emailEnabled = alertType === 'object' ? schedules.some((schedule) => schedule.email_enabled) : rule.email_enabled;
    const pushEnabled = alertType === 'object' ? schedules.some((schedule) => schedule.push_enabled) : rule.push_enabled;
    const status = policyStatus(rule, alertType, statusNow);
    const policyNote = people
      ? 'Recognized-person and stranger alerts use the face recognition rule store.'
      : sound
        ? 'Assigned on the Sounds page. Removing here unassigns this sound class from the camera.'
        : tripwire
          ? 'Drawn on the Zones page. Removing here deletes the line from the area.'
          : coPresence
            ? 'Set up on the Zones page. Removing here turns co-presence alerts off for the area.'
            : loiter
            ? 'Enabled on the Zones page. Removing here turns loitering off for the area.'
            : time
              ? 'Enabled on the Zones page. Removing here turns unusual-time off for the area.'
              : activity
                ? 'Enabled on the Zones page. Removing here turns activity-spike off for the area.'
                : aiTags
                  ? 'Set up on the Zones page. The AI model, not the object detector, sees these: alerts carry no confidence score. Removing here turns the AI tag alert off for the area.'
                  : 'Assigned on the Zones page. Removing here unassigns this item from the area.';
    return `
    <tr class="alerts-policy-row ${status.className}" data-rule-index="${index}" title="${escapeHtml(status.title)}">
      <td class="alerts-policy-name" data-label="Policy"><strong>${escapeHtml(ruleLabel(rule))}</strong><span>Policy ${index + 1}</span><span class="alerts-policy-state">${escapeHtml(status.label)}</span></td>
      <td data-label="Scope">${escapeHtml(scopeLabel())}</td>
      <td data-label="Enabled"><label class="alerts-table-toggle"><input data-field="enabled" type="checkbox" ${rule.enabled !== false ? 'checked' : ''}><span>${rule.enabled !== false ? 'On' : 'Off'}</span></label></td>
      <td data-label="Email"><label class="alerts-table-toggle"><input data-field="email_enabled" type="checkbox" ${emailEnabled ? 'checked' : ''}><span>${emailEnabled ? 'On' : 'Off'}</span></label></td>
      <td data-label="Push"><label class="alerts-table-toggle"><input data-field="push_enabled" type="checkbox" ${pushEnabled ? 'checked' : ''}><span>${pushEnabled ? 'On' : 'Off'}</span></label></td>
      ${aiColumn ? `<td class="alerts-ai-verify-col" data-label="AI Verify">${aiVerifiable(rule) ? `<label class="alerts-table-toggle" title="The AI model confirms the ${escapeHtml(rule.label)} is really there before notifying. Set the model up under Intelligence &gt; AI."><input data-field="ai_verify" type="checkbox" ${rule.ai_verify ? 'checked' : ''}><span>${rule.ai_verify ? 'On' : 'Off'}</span></label>` : '<span class="muted">-</span>'}</td>` : ''}
      <td class="alerts-table-actions" data-label="Actions"><button class="secondary activity-item-action activity-item-action-icon activity-item-action-delete alerts-policy-remove" data-delete-rule type="button" title="Remove alert policy" aria-label="Remove ${escapeHtml(ruleLabel(rule))}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg></button><button class="secondary activity-item-action activity-item-action-icon activity-item-action-edit alerts-policy-expand" data-expand-policy="${index}" type="button" aria-expanded="false" aria-controls="alert-policy-settings-${index}" title="Edit alert policy" aria-label="Edit ${escapeHtml(ruleLabel(rule))}">${ICONS.edit}</button></td>
    </tr>
    <tr class="alerts-policy-details-row" id="alert-policy-settings-${index}" data-policy-details-for="${index}" hidden><td colspan="${aiColumn ? 7 : 6}">
    <article class="alerts-policy ${rule.enabled !== false ? 'is-enabled' : ''}" data-rule-index="${index}">
      <div class="alerts-policy-head"><div><span class="zones-panel-kicker">${escapeHtml(scopeLabel())} · Policy ${index + 1}</span><h3>${escapeHtml(ruleLabel(rule))}</h3></div><button type="button" class="secondary alerts-policy-collapse" data-collapse-policy="${index}" title="Collapse policy settings" aria-label="Collapse ${escapeHtml(ruleLabel(rule))} settings">${ICONS.chevronUp}</button></div>
      <div class="alerts-policy-grid">
        ${people ? `<label><span>Person</span><select data-field="person_id">${ruleOptions(rule)}</select></label>` : ''}
        ${motionPolicy ? '<p class="form-help muted alerts-motion-trigger-note">Motion fires when its area passes the trigger set on the Zones page (&ldquo;Trigger when X% of this area moves&rdquo;).</p>' : ''}
        ${coPresence ? `<p class="form-help muted alerts-copresence-note">${escapeHtml(coPresenceSummary(rule))} Set on the <a href="/zones">Zones</a> page.</p>` : ''}
        ${coPresence ? `<label class="alerts-copresence-suppress" title="Skip the ordinary Cat / Person alerts for the same moment; only the co-presence alert is sent."><input data-field="suppress_object_alerts" type="checkbox" ${rule.suppress_object_alerts ? 'checked' : ''}> Suppress single-object alerts for these objects</label>` : ''}
        ${!people && !sound && !behaviour && !motionPolicy ? '<label><span>Maximum Confidence</span><input data-field="max_confidence" type="number" min="0" max="1" step="0.01" value="' + escapeHtml(String(rule.max_confidence ?? 1)) + '"></label>' : ''}
        ${aiVerifiable(rule) ? `<label><span>AI Verify Skip Above <span class="info-tip" role="img" data-tip="With AI Verify on, alerts at or above this confidence are sent without asking the model, so it only checks borderline ones. 1 = check every alert. Default: 1" title="With AI Verify on, alerts at or above this confidence are sent without asking the model, so it only checks borderline ones. 1 = check every alert. Default: 1" tabindex="0" aria-label="Help: With AI Verify on, alerts at or above this confidence are sent without asking the model, so it only checks borderline ones. 1 = check every alert. Default: 1"></span></span><input data-field="ai_verify_skip_above" type="number" min="0" max="1" step="0.01" value="${escapeHtml(String(rule.ai_verify_skip_above ?? 1))}"></label>` : ''}
        ${aiVerifiable(rule) && (currentCamera()?.detection?.zones || []).length > 1 ? `<div class="alerts-ai-apply"><button type="button" class="secondary" data-apply-ai-verify="${index}" title="Copy this policy's AI Verify setting and Skip Above value to the ${escapeHtml(String(rule.label || ''))} policies in every other zone on this camera">Apply AI Verify to All Zones</button></div>` : ''}
        ${alertType === 'object' || people ? '' : `<label><span>Cooldown (Seconds)</span><input data-field="cooldown_seconds" type="number" min="0" max="3600" step="5" value="${escapeHtml(String(rule.cooldown_seconds ?? 60))}"></label>`}
      </div>
      ${alertType === 'object' ? renderObjectSchedules(rule, index, schedules) : people ? '' : behaviour
        ? `<div class="alerts-policy-grid alerts-schedule-grid"><label><span>Alert From</span>${timeSelect(rule.notify_start, 'data-field="notify_start"')}</label><label><span>Alert Until</span>${timeSelect(rule.notify_end, 'data-field="notify_end"')}</label></div>`
        : `<div class="alerts-policy-grid alerts-schedule-grid"><label><span>Detect From</span>${timeSelect(rule.active_start, 'data-field="active_start"')}</label><label><span>Detect Until</span>${timeSelect(rule.active_end, 'data-field="active_end"')}</label><label><span>Alert From</span>${timeSelect(rule.notify_start, 'data-field="notify_start"')}</label><label><span>Alert Until</span>${timeSelect(rule.notify_end, 'data-field="notify_end"')}</label></div>`}
      ${alertType === 'object' ? '' : renderRecipientPicker(rule.email_recipients, alertUsers)}
      ${alertType === 'object' ? '' : renderRecipientPicker(rule.push_recipients, alertUsers, PUSH_PICKER)}
      <p class="muted alerts-policy-note">${policyNote}</p>
    </article></td></tr>`;
  }).join('')}</tbody></table></div>`;
  renderAiVerifyWarning();
  $('alertsList').querySelectorAll('[data-field]').forEach((field) => field.addEventListener('change', () => {
    const policyRow = field.closest('[data-rule-index], [data-policy-details-for]');
    const index = Number(policyRow.dataset.ruleIndex ?? policyRow.dataset.policyDetailsFor);
    const rule = rules[index];
    const key = field.dataset.field;
    const scheduleEntry = alertType === 'object' ? field.closest('[data-schedule-index]') : null;
    const schedule = scheduleEntry ? ensureAlertSchedules(rule)[Number(scheduleEntry.dataset.scheduleIndex)] : null;
    const summary = $('alertsList').querySelector(`.alerts-policy-row[data-rule-index="${index}"]`);
    const details = $('alertsList').querySelector(`[data-policy-details-for="${index}"]`);
    if (schedule) {
      if (field.type === 'checkbox') schedule[key] = field.checked;
      else schedule[key] = field.value || null;
      ensureAlertSchedules(rule);
      [summary, details].forEach((container) => container?.querySelectorAll(`[data-field="${key}"]`).forEach((matchingField) => {
        const isSummary = Boolean(matchingField.closest('.alerts-policy-row'));
        if (key === 'email_enabled' || key === 'push_enabled') {
          if (!isSummary && matchingField.closest('[data-schedule-index]') !== scheduleEntry) return;
          const aggregate = rule.alert_schedules.some((entry) => entry[key]);
          matchingField.checked = isSummary ? aggregate : schedule[key];
          const state = matchingField.closest('label')?.querySelector('span');
          if (state && isSummary) state.textContent = aggregate ? 'On' : 'Off';
        } else if (matchingField !== field && matchingField.closest('[data-schedule-index]') === scheduleEntry) {
          matchingField.value = schedule[key] || '';
        }
      }));
    } else if (field.type === 'checkbox') {
      if (alertType === 'object' && (key === 'email_enabled' || key === 'push_enabled')) {
        ensureAlertSchedules(rule).forEach((entry) => { entry[key] = field.checked; });
        ensureAlertSchedules(rule);
        details?.querySelectorAll(`[data-field="${key}"]`).forEach((matchingField) => { matchingField.checked = field.checked; });
      } else rule[key] = field.checked;
      [summary, details].forEach((container) => container?.querySelectorAll(`[data-field="${key}"]`).forEach((matchingField) => {
        matchingField.checked = field.checked;
        const state = matchingField.closest('label')?.querySelector('span');
        if (state && container === summary) state.textContent = field.checked ? 'On' : 'Off';
        else if (state && key === 'enabled') state.textContent = field.checked ? 'Enabled' : 'Disabled';
      }));
      if (key === 'enabled') {
        details?.querySelector('.alerts-policy')?.classList.toggle('is-enabled', rule.enabled !== false);
      }
    } else if (key === 'person_id') {
      rule.person_id = field.value || null;
      rule.name = enrolledPeople.find((person) => String(person.id) === field.value)?.name || 'Unknown Person';
      $('alertsList').querySelector(`.alerts-policy-row[data-rule-index="${index}"] .alerts-policy-name strong`).textContent = ruleLabel(rule);
      $('alertsList').querySelector(`[data-policy-details-for="${index}"] h3`).textContent = ruleLabel(rule);
    } else rule[key] = field.value || null;
    if (key === 'class') rule.name = soundClasses.find((sound) => sound.id === field.value)?.label || field.value;
    if (summary) updatePolicyStatus(summary, rule);
  }));
  $('alertsList').querySelectorAll('[data-recipient-picker]').forEach((picker) => picker.addEventListener('change', () => {
    const policyRow = picker.closest('[data-policy-details-for]');
    const rule = rules[Number(policyRow.dataset.policyDetailsFor)];
    const picked = pickedRecipients(picker);
    const key = picker.dataset.recipientPicker === 'push' ? 'push_recipients' : 'email_recipients';
    const scheduleEntry = alertType === 'object' ? picker.closest('[data-schedule-index]') : null;
    if (scheduleEntry) {
      ensureAlertSchedules(rule)[Number(scheduleEntry.dataset.scheduleIndex)][key] = picked;
      ensureAlertSchedules(rule);
    } else {
      // People (face) rules store email recipients as a comma-separated string.
      rule[key] = alertType === 'people' && key === 'email_recipients' ? picked.join(', ') : picked;
    }
  }));
  $('alertsList').querySelectorAll('[data-add-schedule]').forEach((button) => button.addEventListener('click', () => {
    const rule = rules[Number(button.dataset.addSchedule)];
    ensureAlertSchedules(rule).push(defaultAlertSchedule());
    renderPolicies();
    const details = $('alertsList').querySelector(`[data-policy-details-for="${button.dataset.addSchedule}"]`);
    if (details) details.hidden = false;
    const expand = $('alertsList').querySelector(`[data-expand-policy="${button.dataset.addSchedule}"]`);
    if (expand) { expand.setAttribute('aria-expanded', 'true'); expand.classList.add('is-open'); }
  }));
  $('alertsList').querySelectorAll('[data-remove-schedule]').forEach((button) => button.addEventListener('click', () => {
    const rule = rules[Number(button.dataset.removeSchedule)];
    const schedules = ensureAlertSchedules(rule);
    schedules.splice(Number(button.dataset.scheduleIndex), 1);
    ensureAlertSchedules(rule);
    renderPolicies();
    const details = $('alertsList').querySelector(`[data-policy-details-for="${button.dataset.removeSchedule}"]`);
    if (details) details.hidden = false;
    const expand = $('alertsList').querySelector(`[data-expand-policy="${button.dataset.removeSchedule}"]`);
    if (expand) { expand.setAttribute('aria-expanded', 'true'); expand.classList.add('is-open'); }
  }));
  $('alertsList').querySelectorAll('[data-apply-ai-verify]').forEach((button) => button.addEventListener('click', () => {
    const rule = rules[Number(button.dataset.applyAiVerify)];
    const changed = applyAiVerifyToCameraZones(currentCamera(), rule);
    const label = titleCase(String(rule.label || ''));
    if (!changed) {
      window.showToast?.(`No other zone on this camera has a ${label} alert. Add ${label} to a zone on the Zones page first.`, true);
      return;
    }
    const state = rule.ai_verify ? `On${Number(rule.ai_verify_skip_above ?? 1) < 1 ? `, skip above ${rule.ai_verify_skip_above}` : ''}` : 'Off';
    window.showToast?.(`AI Verify (${state}) applied to ${label} in ${changed} other zone${changed === 1 ? '' : 's'}. Click Save to keep it.`);
  }));
  $('alertsList').querySelectorAll('[data-expand-policy]').forEach((button) => button.addEventListener('click', () => {
    const index = button.dataset.expandPolicy;
    const details = $('alertsList').querySelector(`[data-policy-details-for="${index}"]`);
    const expanded = button.getAttribute('aria-expanded') === 'true';
    details.hidden = expanded;
    if (!expanded) details.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    $('alertsList').querySelectorAll(`[data-expand-policy="${index}"]`).forEach((expandButton) => {
      expandButton.setAttribute('aria-expanded', String(!expanded));
      expandButton.classList.toggle('is-open', !expanded);
      expandButton.title = expanded ? 'Edit alert policy' : 'Close alert policy settings';
      expandButton.setAttribute('aria-label', `${expanded ? 'Edit' : 'Close'} ${ruleLabel(rules[Number(index)])} settings`);
    });
  }));
  $('alertsList').querySelectorAll('[data-collapse-policy]').forEach((button) => button.addEventListener('click', () => {
    const index = button.dataset.collapsePolicy;
    const details = $('alertsList').querySelector(`[data-policy-details-for="${index}"]`);
    const expandButton = $('alertsList').querySelector(`[data-expand-policy="${index}"]`);
    if (!details || !expandButton) return;
    details.hidden = true;
    expandButton.setAttribute('aria-expanded', 'false');
    expandButton.classList.remove('is-open');
    expandButton.title = 'Edit alert policy';
    expandButton.setAttribute('aria-label', `Edit ${ruleLabel(rules[Number(index)])}`);
  }));
  $('alertsList').querySelectorAll('[data-delete-rule]').forEach((button) => {
    const card = button.closest('[data-rule-index]');
    const rule = rules[Number(card.dataset.ruleIndex)];
    button.addEventListener('click', () => {
      if (alertType === 'people') {
        const actualIndex = (faceRulesPayload.rules || []).indexOf(rule);
        if (actualIndex >= 0) faceRulesPayload.rules.splice(actualIndex, 1);
      } else if (alertType === 'tripwire') {
        // The tripwire is a single per-zone object drawn on Zones; removing its
        // policy here deletes the line.
        const zone = currentZone();
        if (zone) delete zone.tripwire;
      } else if (alertType === 'co_presence') {
        const zone = currentZone();
        if (zone) delete zone.co_presence;
      } else if (alertType === 'loiter') {
        const zone = currentZone();
        if (zone) delete zone.loiter;
      } else if (alertType === 'time') {
        const zone = currentZone();
        if (zone) delete zone.time_of_day;
      } else if (alertType === 'activity') {
        const zone = currentZone();
        if (zone) delete zone.activity_spike;
      } else if (alertType === 'ai_tags') {
        const zone = currentZone();
        if (zone) delete zone.ai_tags;
      } else {
        const allRules = alertType === 'sound' ? currentCamera().detection.sound.rules : currentZone().object_rules;
        const actualIndex = allRules.indexOf(rule);
        if (actualIndex >= 0) allRules.splice(actualIndex, 1);
      }
      renderPolicies();
    });
  });
}

// "Apply AI Verify to All Zones": copy a policy's AI Verify tick and Skip
// Above value onto the policies for the same object in the camera's other
// zones, so a camera with many zones is set once. Zones without a policy for
// that object are left alone (objects are assigned on the Zones page).
// Returns how many other zones' policies changed; Save persists them.
function applyAiVerifyToCameraZones(camera, sourceRule) {
  const label = String(sourceRule?.label || '').trim().toLowerCase();
  if (!label) return 0;
  let changed = 0;
  (camera?.detection?.zones || []).forEach((zone) => {
    const targets = (zone.object_rules || []).filter((rule) => rule !== sourceRule
      && String(rule.label || '').trim().toLowerCase() === label);
    if (!targets.length || (zone.object_rules || []).includes(sourceRule)) return;
    targets.forEach((rule) => {
      rule.ai_verify = Boolean(sourceRule.ai_verify);
      rule.ai_verify_skip_above = sourceRule.ai_verify_skip_above ?? 1;
    });
    changed += 1;
  });
  return changed;
}

function aiVerifyWarningText(rules, status) {
  if (!status || !rules.some((rule) => rule.ai_verify && !['motion', 'face'].includes(String(rule.label || '').toLowerCase()))) return '';
  if (status.configured === false) {
    return 'AI Verify is on, but no AI model is set up, so these alerts are sent unverified. Set the model up under Intelligence > AI.';
  }
  if (status.state === 'error') {
    return `AI Verify is on, but the AI model is failing${status.last_error ? ` (${status.last_error})` : ''}, so alerts are being sent unverified. Check Intelligence > AI.`;
  }
  return '';
}

function renderAiVerifyWarning() {
  const el = $('alertsList')?.querySelector('[data-ai-warning]');
  if (!el) return;
  const text = alertType === 'object' && currentCamera() && currentZone() ? aiVerifyWarningText(currentRules(), aiVerifyStatus) : '';
  el.textContent = text;
  el.hidden = !text;
}

function loadAiVerifyStatus() {
  return api('/api/settings/ai-verification/status').then((status) => {
    aiVerifyStatus = status;
    renderAiVerifyWarning();
  }).catch(() => {});
}

$('alertsList').addEventListener('change', (event) => {
  if (event.target?.dataset?.field === 'ai_verify') renderAiVerifyWarning();
});

window.addEventListener('daygle:auth-state-changed', refreshPolicyStatuses);
window.daygleAuthReady?.then(loadAiVerifyStatus);
startPageInterval(loadAiVerifyStatus, 60_000);
window.daygleAuthReady?.then(refreshPolicyStatuses);
// Policy status polling stops while the tab is hidden and refreshes once on
// refocus, so a background Alerts tab stops re-checking every rule.
// startPageInterval is defined in web/utils.js.
startPageInterval(refreshPolicyStatuses, 30_000);

$('cameraSelect').addEventListener('change', () => { cameraIndex = Number($('cameraSelect').value); zoneIndex = 0; renderSelectors(); renderPolicies(); });
$('zoneSelect').addEventListener('change', () => { zoneIndex = Number($('zoneSelect').value); renderPolicies(); });
$('alertTypeSelect').addEventListener('change', () => { alertType = $('alertTypeSelect').value; renderSelectors(); renderPolicies(); });
// Objects and sound classes are assigned on the Zones and Sounds pages, so the
// only thing added from here is a recognized-person alert. The button is hidden
// for the other alert types (see renderSelectors).
$('addAlertBtn').addEventListener('click', () => {
  if (alertType !== 'people' || !currentCamera() || !currentZone()) return;
  const existing = currentPeopleRules();
  const candidates = [{ id: '', name: 'Unknown Person' }, ...(enrolledPeople || []).map((person) => ({ id: String(person.id), name: person.name }))];
  const available = candidates.find((person) => !existing.some((rule) => String(rule.person_id || '') === person.id));
  if (!available) {
    window.showToast?.('Every enrolled person already has an alert in this zone.', true);
    return;
  }
  faceRulesPayload.rules.push(defaultPeopleRule(available.id, available.name));
  renderPolicies();
});

$('saveAlertsBtn').addEventListener('click', async () => {
  const button = $('saveAlertsBtn'); button.disabled = true;
  const redraw = () => { renderSelectors(); renderPolicies(); };
  try {
    cameras.forEach((camera) => {
      (camera.detection?.zones || []).forEach((zone) => {
        zone.object_rules = (zone.object_rules || []).map((rule, index) => ({ ...defaultRule(rule.label, 'object'), ...rule, id: rule.id || `${rule.label}-${index + 1}`, alert_schedules: ensureAlertSchedules(rule) }));
        zone.object_labels = zone.object_rules.filter((rule) => !['motion', 'face'].includes(rule.label)).map((rule) => rule.label);
      });
      if (camera.detection?.sound) camera.detection.sound.rules = (camera.detection.sound.rules || []).map((rule) => ({ ...defaultRule(rule.class, 'sound'), ...rule }));
    });
    if (alertType === 'people') {
      faceRulesPayload = await api('/api/settings/face-detection-rules', { method: 'PUT', body: JSON.stringify({ rules: faceRulesPayload.rules || [] }) });
    } else {
      const result = await api('/api/cameras', { method: 'PUT', body: JSON.stringify({ cameras }) });
      cameras = result.cameras || cameras;
      faceRulesPayload = await api('/api/settings/face-detection-rules', { method: 'PUT', body: JSON.stringify({ rules: faceRulesPayload.rules || [] }) });
    }
    redraw();
    window.showToast?.('Alert policies saved.');
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    // Save rebuilds every rule object, and a camera PUT that succeeded has
    // already replaced `cameras`, so redraw on failure too: otherwise the
    // policy controls keep editing rule objects the next Save never sends.
    redraw();
    window.showToast?.(error.message, true);
  } finally { button.disabled = false; }
});

(async function init() {
  try {
    const [cameraPayload, soundPayload, peoplePayload, rulesPayload, usersPayload] = await Promise.all([
      api('/api/cameras'), api('/api/sound/classes'), api('/api/persons'), api('/api/settings/face-detection-rules'),
      // The recipient picker lists users; if this fails the page still works
      // and already-stored addresses stay listed and ticked.
      api('/api/users').catch(() => []),
    ]);
    alertUsers = Array.isArray(usersPayload) ? usersPayload : (usersPayload?.users || []);
    cameras = cameraPayload.cameras || [];
    soundClasses = soundPayload.classes || [];
    enrolledPeople = peoplePayload.persons || [];
    faceRulesPayload = rulesPayload || { rules: [] };
    cameras.forEach((camera) => (camera.detection?.zones || []).forEach((zone) => {
      zone.object_rules ||= [];
      zone.object_rules.forEach(ensureAlertSchedules);
    }));
    migrateRecipients();
    renderSelectors(); renderPolicies();
  } catch (error) { $('alertsList').innerHTML = `<div class="empty">${escapeHtml(error.message)}</div>`; }
}());
