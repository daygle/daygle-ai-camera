// GENERATED FILE - do not edit. Built by scripts/build_zones_bundle.mjs from
// the web/zone_*.js sources, concatenated in load order. Edit the sources,
// then run: npm run build:zones

// ---- web/zone_rule_shapes.js ----
// Rule shapes for the Zones page, split out of web/zones.js: the per-zone
// behaviour rules (tripwire, co-presence, AI tag alert, loiter, unusual time
// and activity spike), their alert schedules, and the shared On/Off pill used
// by every detection table.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/utils.js and
// before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs) and shares its names through the
// page globals, exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js. The pure geometry/normalisation
// helpers stay in web/utils.js; these functions locate and materialise the
// rule on the in-memory zone and build its markup.

// ─── Behavioural tripwire (line crossing) ──────────────────────────────────
// A zone's optional directional line-crossing counter, stored on
// ``zone.tripwire``. The pure geometry/normalisation lives in web/utils.js
// (tripwireDefaultLine, normalizeTripwire, tripwireForwardNormal, …); these
// helpers locate/materialise the rule on the in-memory zone, mirroring the
// motion/face card pattern.

function tripwireOf(zone) {
  return zone && zone.tripwire && typeof zone.tripwire === 'object' ? zone.tripwire : null;
}

// Turn a tripwire on: reuse the existing one (re-enabling it) or seed a fresh
// one with a default line spanning the zone, which the user then drags into
// place on the footage.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureTripwire(zone) {
  const existing = tripwireOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  const line = tripwireDefaultLine(zone);
  zone.tripwire = {
    enabled: true,
    name: 'Tripwire',
    a: line.a,
    b: line.b,
    direction: 'both',
    labels: [],
    cooldown_seconds: 30,
    record_on_detect: true,
    // Delivery (email/push/recipients/quiet-hours) is configured on the Alerts
    // page, matching object/sound rules; these defaults keep the shape intact
    // until then.
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    notify_start: null,
    notify_end: null,
  };
  return zone.tripwire;
}

// ─── Multi-object co-presence (cat AND person, dog AND person, ...) ────────
// A zone's optional co-presence rule, stored on ``zone.co_presence``: fires
// when every label in ``all_of`` (and at least one in ``any_of``, when that
// list is used) has been seen in the area inside ``window_seconds``. Detection
// config lives on the Zones card; email/push/quiet-hours on the Alerts page,
// like the other behaviour rules.
function coPresenceOf(zone) {
  return zone && zone.co_presence && typeof zone.co_presence === 'object' ? zone.co_presence : null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureCoPresence(zone) {
  const existing = coPresenceOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  zone.co_presence = {
    enabled: true,
    name: 'Co-presence',
    all_of: [],
    any_of: [],
    window_seconds: 15,
    cooldown_seconds: 60,
    record_on_detect: true,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    push_recipients: [],
    notify_start: null,
    notify_end: null,
    suppress_object_alerts: false,
  };
  return zone.co_presence;
}

// ─── Behavioural loiter rule (Tier 2: statistical long-dwell) ───────────────
// A zone's optional loitering detector, stored on ``zone.loiter``. Detection
// config (min dwell, sensitivity, which objects, record) lives on the Zones
// card; email/push/quiet-hours are configured on the Alerts page, like the
// tripwire and object/sound rules.
// ─── AI tag alert (local vision model) ─────────────────────────────────────
// A zone's optional AI tag alert, stored on ``zone.ai_tags``: fires when the
// local AI model's description of an event in this zone names one of the
// tags (app/ai_tag_alerts.py). Tags + match mode live on the Zones card;
// email/push/quiet-hours on the Alerts page, like the behaviour rules.
const AI_TAG_MATCH_OPTIONS = [
  ['both', 'Tags or Description'],
  ['tags', 'Tags Only'],
  ['description', 'Description Only'],
];

function aiTagsOf(zone) {
  return zone && zone.ai_tags && typeof zone.ai_tags === 'object' ? zone.ai_tags : null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureAiTags(zone) {
  const existing = aiTagsOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  zone.ai_tags = {
    enabled: true,
    name: 'AI Tag Alert',
    tags: [],
    match: 'both',
    cooldown_seconds: 300,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    notify_start: null,
    notify_end: null,
  };
  return zone.ai_tags;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function normalizeAiTagInput(value) {
  return String(value || '').toLowerCase().replace(/_/g, ' ').split(/\s+/).filter(Boolean).join(' ');
}

function aiTagChips(rule, zoneIndex) {
  const tags = rule && Array.isArray(rule.tags) ? rule.tags : [];
  if (!tags.length) return '<span class="tripwire-any">No tags yet - add what to watch for</span>';
  return tags.map((tag, tagIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(tag)}<button type="button" class="tripwire-chip-remove" data-ai-tags-remove="${zoneIndex}:${tagIndex}" title="Stop watching for ${escapeHtml(tag)}" aria-label="Stop watching for ${escapeHtml(tag)}">×</button></span>`
  )).join('');
}

function aiTagsBody(rule, zoneIndex) {
  const match = rule.match || 'both';
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-ai-tags-name="${zoneIndex}" value="${escapeHtml(rule.name || 'AI Tag Alert')}" maxlength="60" placeholder="AI Tag Alert" />
        </label>
        <label class="sound-rule-field">
          <span>Match In</span>
          <select data-ai-tags-match="${zoneIndex}" title="Where the AI must name it: its tag list, its description sentence, or either.">
            ${AI_TAG_MATCH_OPTIONS.map(([value, label]) => `<option value="${value}"${value === match ? ' selected' : ''}>${escapeHtml(label)}</option>`).join('')}
          </select>
        </label>
        <label class="sound-rule-field">
          <span>Cooldown (s)</span>
          <input type="number" data-ai-tags-cooldown="${zoneIndex}" min="0" max="86400" step="30" value="${escapeHtml(rule.cooldown_seconds ?? 300)}" title="Minimum time between AI Tag Alerts for this area." />
        </label>
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>Watch For</span>
        <div class="tripwire-labels" data-ai-tags-list="${zoneIndex}">${aiTagChips(rule, zoneIndex)}</div>
        <input type="text" class="ai-tags-add" data-ai-tags-add="${zoneIndex}" maxlength="30" placeholder="Add a thing, e.g. ladder, then Enter" aria-label="Add something for the AI to watch for" />
      </div>
      <p class="muted tripwire-hint">Alerts when the local AI model's description of an event in this area names one of these. Unconfirmed: only the AI saw it, and alerts arrive a few seconds after the event. Every event on this camera is described while this is on.</p>
    </div>`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderAiTagsCard(zone, zoneIndex) {
  const rule = aiTagsOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--teal${enabled ? ' is-enabled' : ''}" data-zone-ai-tags-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">🤖</span><strong>AI Tag Alert</strong><span class="muted zone-tripwire-sub">Alert when the AI model sees something, e.g. a ladder</span></div>
        ${ruleToggleCell(`data-ai-tags-enabled="${zoneIndex}"`, enabled, 'Enable AI Tag Alerts for this area', false)}
      </div>
      ${enabled ? aiTagsBody(rule, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to be alerted when the local AI model names something here that object detection has no class for, like a ladder, parcel or hi-vis vest.</p>'}
    </div>`;
}

function loiterOf(zone) {
  return zone && zone.loiter && typeof zone.loiter === 'object' ? zone.loiter : null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureLoiter(zone) {
  const existing = loiterOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  zone.loiter = {
    enabled: true,
    name: 'Loitering',
    labels: [],
    min_dwell_seconds: 30,
    sensitivity: 3,
    cooldown_seconds: 120,
    record_on_detect: true,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    notify_start: null,
    notify_end: null,
  };
  return zone.loiter;
}

// ─── Behavioural unusual time-of-day rule (Tier 2) ──────────────────────────
// A zone's optional unusual-time detector, stored on ``zone.time_of_day``.
// Detection config (threshold, which objects, record) lives on the Zones card;
// email/push/quiet-hours are configured on the Alerts page.
function timeOf(zone) {
  return zone && zone.time_of_day && typeof zone.time_of_day === 'object' ? zone.time_of_day : null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureTime(zone) {
  const existing = timeOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  zone.time_of_day = {
    enabled: true,
    name: 'Unusual Time',
    labels: [],
    threshold: 0.15,
    cooldown_seconds: 1800,
    record_on_detect: true,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    notify_start: null,
    notify_end: null,
  };
  return zone.time_of_day;
}

// ─── Behavioural activity-spike rule (Tier 2) ───────────────────────────────
function activityOf(zone) {
  return zone && zone.activity_spike && typeof zone.activity_spike === 'object' ? zone.activity_spike : null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function ensureActivity(zone) {
  const existing = activityOf(zone);
  if (existing) {
    existing.enabled = true;
    return existing;
  }
  zone.activity_spike = {
    enabled: true,
    name: 'Activity Spike',
    labels: [],
    min_count: 5,
    sensitivity: 3,
    cooldown_seconds: 900,
    record_on_detect: true,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    notify_start: null,
    notify_end: null,
  };
  return zone.activity_spike;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function normalizeAlertSchedules(rule) {
  const source = Array.isArray(rule.alert_schedules) && rule.alert_schedules.length
    ? rule.alert_schedules
    : [{ id: 'schedule-1' }];
  const schedules = source.filter((schedule) => schedule && typeof schedule === 'object').map((schedule, index) => ({
    ...schedule,
    id: String(schedule.id || `schedule-${index + 1}`),
    email_enabled: schedule.email_enabled === true,
    push_enabled: schedule.push_enabled === true,
    email_recipients: normalizeEmailList(schedule.email_recipients),
    notify_start: schedule.notify_start || null,
    notify_end: schedule.notify_end || null,
  }));
  const first = schedules[0];
  rule.alert_schedules = schedules;
  rule.email_enabled = schedules.some((schedule) => schedule.email_enabled);
  rule.push_enabled = schedules.some((schedule) => schedule.push_enabled);
  rule.email_recipients = [...new Set(schedules.flatMap((schedule) => schedule.email_recipients))];
  if (first) {
    for (const key of ['notify_start', 'notify_end']) rule[key] = first[key];
  }
  return schedules;
}

// Shared On/Off pill used in every detection-table cell (Detect + Record),
// so object, motion, face and sound rows all render identically.
function ruleToggleCell(attr, on, title, disabled) {
  return `<label class="toggle-control zone-rule-toggle" title="${escapeHtml(title)}"><input type="checkbox" ${attr}${on ? ' checked' : ''}${disabled ? ' disabled' : ''} /><span>${on ? 'On' : 'Off'}</span></label>`;
}

// ---- web/zone_rule_cards.js ----
// Zone rule cards for the Zones page, split out of web/zones.js: the card
// markup for the per-zone behaviour rules (line crossing, co-presence,
// loitering, unusual time and activity spike) - the segmented direction
// control, the label chips and pickers, the editable body of each card, and
// the card shell itself.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_shapes.js and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs), and
// shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js. The rule
// shapes (tripwireOf, ensureTripwire, ...) live in web/zone_rule_shapes.js;
// these functions only build markup from them.

// Segmented direction control for a tripwire card. Forward = an object moving
// from the LEFT of the drawn line to its RIGHT (the arrow side).
function tripwireDirectionOptions(current) {
  const options = [
    ['forward', 'Arrow Way', 'Count only crossings that travel the way the arrow points (left → right of the line).'],
    ['backward', 'Against', 'Count only crossings that travel against the arrow (right → left of the line).'],
    ['both', 'Both', 'Count a crossing in either direction.'],
  ];
  return options.map(([value, label, title]) => (
    `<button type="button" class="zone-shape-option tripwire-dir-option${value === current ? ' is-active' : ''}" data-tripwire-direction-set="${value}" aria-pressed="${value === current}" title="${escapeHtml(title)}">${label}</button>`
  )).join('');
}

// Removable chips for the object labels a tripwire counts ([] = any object).
function tripwireLabelChips(wire, zoneIndex) {
  const labels = wire && Array.isArray(wire.labels) ? wire.labels : [];
  if (!labels.length) return '<span class="tripwire-any">Any Object</span>';
  return labels.map((label, labelIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(titleCase(label))}<button type="button" class="tripwire-chip-remove" data-tripwire-label-remove="${zoneIndex}:${labelIndex}" title="Stop counting ${escapeHtml(titleCase(label))}" aria-label="Stop counting ${escapeHtml(titleCase(label))}">×</button></span>`
  )).join('');
}

// "+ Limit to object" picker: available classes/groups not already chosen.
function tripwireLabelAddOptions(selected) {
  const chosen = new Set((selected || []).map((label) => String(label).toLowerCase()));
  const groupLabels = objectGroupLabels();
  const groupValues = new Set(groupLabels.map((group) => group.value));
  const labels = [...new Set(availableLabels.filter((label) => (
    label && label !== 'motion' && label !== 'face' && !groupValues.has(label) && !chosen.has(label)
  )))];
  const coco = labels.map((label) => `<option value="${escapeHtml(label)}">${escapeHtml(titleCase(label))}</option>`).join('');
  const groups = groupLabels.filter((group) => !chosen.has(group.value))
    .map((group) => `<option value="${escapeHtml(group.value)}">${escapeHtml(group.label)}</option>`).join('');
  return `<option value="">+ Limit to Object…</option>${groups ? `<optgroup label="Groups">${groups}</optgroup>` : ''}${coco}`;
}

// Toggle field used inside the detection-card grids: the label sits above the
// On/Off pill so every field in a row aligns on the same baseline.
function tripwireToggleField(label, attr, on, title) {
  return `<div class="sound-rule-field"><span>${escapeHtml(label)}</span>${ruleToggleCell(attr, on, title, false)}</div>`;
}

// The editable body of an enabled tripwire card. Detection only (line,
// direction, which objects count, record); email/push/quiet-hours are
// configured on the Alerts page, like object and sound rules.
function tripwireBody(wire, zoneIndex) {
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-tripwire-name="${zoneIndex}" value="${escapeHtml(wire.name || 'Tripwire')}" maxlength="60" placeholder="Tripwire" />
        </label>
        ${tripwireToggleField('Record', `data-tripwire-record="${zoneIndex}"`, wire.record_on_detect !== false, 'Record a clip when the line is crossed')}
      </div>
      <div class="sound-rule-field">
        <span>Direction</span>
        <div class="zone-shape-toggle tripwire-direction" role="group" aria-label="Counting direction" data-tripwire-direction-for="${zoneIndex}">${tripwireDirectionOptions(wire.direction || 'both')}</div>
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>Counts</span>
        <div class="tripwire-labels" data-tripwire-labels="${zoneIndex}">${tripwireLabelChips(wire, zoneIndex)}</div>
        <select class="rule-add-select tripwire-label-add" data-tripwire-label-add="${zoneIndex}" aria-label="Limit which objects this line counts">${tripwireLabelAddOptions(wire.labels)}</select>
      </div>
      <p class="muted tripwire-hint">Drag the two dots on the footage to place the line. The arrow shows the “forward” direction.</p>
    </div>`;
}

// Per-zone line-crossing card, rendered under the detection table. Off by
// default; enabling it seeds a line across the zone to drag into position.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderTripwireCard(zone, zoneIndex) {
  const wire = tripwireOf(zone);
  const enabled = Boolean(wire && wire.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--amber${enabled ? ' is-enabled' : ''}" data-zone-tripwire-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">⤢</span><strong>Line Crossing</strong><span class="muted zone-tripwire-sub">Alert when an object crosses a line you draw</span></div>
        ${ruleToggleCell(`data-tripwire-enabled="${zoneIndex}"`, enabled, 'Enable a directional line-crossing counter for this area', false)}
      </div>
      ${enabled ? tripwireBody(wire, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to draw a line across the footage and get alerted when a tracked object crosses it in the direction you choose.</p>'}
    </div>`;
}

function coPresenceChips(rule, zoneIndex, field) {
  const labels = rule && Array.isArray(rule[field]) ? rule[field] : [];
  if (!labels.length) {
    return `<span class="tripwire-any">${field === 'all_of' ? 'No objects yet' : 'None (optional)'}</span>`;
  }
  return labels.map((label, labelIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(titleCase(label))}<button type="button" class="tripwire-chip-remove" data-co-presence-remove="${zoneIndex}:${field}:${labelIndex}" title="Stop requiring ${escapeHtml(titleCase(label))}" aria-label="Stop requiring ${escapeHtml(titleCase(label))}">×</button></span>`
  )).join('');
}

// The editable body of an enabled co-presence card. Detection only (which
// objects, how recent a sighting counts, record); delivery on the Alerts page.
function coPresenceBody(rule, zoneIndex) {
  const allOf = Array.isArray(rule.all_of) ? rule.all_of : [];
  const anyOf = Array.isArray(rule.any_of) ? rule.any_of : [];
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-co-presence-name="${zoneIndex}" value="${escapeHtml(rule.name || 'Co-presence')}" maxlength="60" placeholder="Co-presence" />
        </label>
        <label class="sound-rule-field">
          <span>Seen Within (s)</span>
          <input type="number" data-co-presence-window="${zoneIndex}" min="1" max="300" step="1" value="${escapeHtml(rule.window_seconds ?? 15)}" title="How recently each object must have been seen to count as together. A few seconds rides out a cat sitting down or a box flickering for a frame." />
        </label>
        ${tripwireToggleField('Record', `data-co-presence-record="${zoneIndex}"`, rule.record_on_detect !== false, 'Record a clip when the objects are seen together')}
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>All Of These</span>
        <div class="tripwire-labels" data-co-presence-all="${zoneIndex}">${coPresenceChips(rule, zoneIndex, 'all_of')}</div>
        <select class="rule-add-select tripwire-label-add" data-co-presence-add="${zoneIndex}:all_of" aria-label="Add an object that must be present">${tripwireLabelAddOptions(allOf)}</select>
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>At Least One Of</span>
        <div class="tripwire-labels" data-co-presence-any="${zoneIndex}">${coPresenceChips(rule, zoneIndex, 'any_of')}</div>
        <select class="rule-add-select tripwire-label-add" data-co-presence-add="${zoneIndex}:any_of" aria-label="Add an alternative object">${tripwireLabelAddOptions([...allOf, ...anyOf])}</select>
      </div>
      <p class="muted tripwire-hint">Alerts when every object in <strong>All of these</strong> - and at least one from <strong>At least one of</strong>, when that list is used - has been seen in this area within the window. One alert per episode; it re-arms once they are no longer together.</p>
    </div>`;
}

// Per-zone co-presence card, rendered under the line-crossing card. Off by
// default; enabling it lets the operator pick the objects that must be seen
// together (e.g. Person + Pet for "a person and a cat or dog").
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderCoPresenceCard(zone, zoneIndex) {
  const rule = coPresenceOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--cyan${enabled ? ' is-enabled' : ''}" data-zone-co-presence-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">🐾</span><strong>Co-presence</strong><span class="muted zone-tripwire-sub">Alert only when several kinds of object are there together</span></div>
        ${ruleToggleCell(`data-co-presence-enabled="${zoneIndex}"`, enabled, 'Enable co-presence alerts for this area', false)}
      </div>
      ${enabled ? coPresenceBody(rule, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to alert only when objects are together - a cat and a person, a dog and a person - instead of on either one alone.</p>'}
    </div>`;
}

// Removable chips for the object labels a loiter rule counts ([] = any object).
function loiterLabelChips(rule, zoneIndex) {
  const labels = rule && Array.isArray(rule.labels) ? rule.labels : [];
  if (!labels.length) return '<span class="tripwire-any">Any Object</span>';
  return labels.map((label, labelIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(titleCase(label))}<button type="button" class="tripwire-chip-remove" data-loiter-label-remove="${zoneIndex}:${labelIndex}" title="Stop counting ${escapeHtml(titleCase(label))}" aria-label="Stop counting ${escapeHtml(titleCase(label))}">×</button></span>`
  )).join('');
}

// The editable body of an enabled loiter card. Detection only (min dwell,
// sensitivity, which objects, record); email/push/quiet-hours are configured on
// the Alerts page, like the tripwire and object/sound rules.
function loiterBody(rule, zoneIndex) {
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-loiter-name="${zoneIndex}" value="${escapeHtml(rule.name || 'Loitering')}" maxlength="60" placeholder="Loitering" />
        </label>
        <label class="sound-rule-field">
          <span>Min Dwell (s)</span>
          <input type="number" data-loiter-min-dwell="${zoneIndex}" min="1" step="1" value="${escapeHtml(rule.min_dwell_seconds ?? 30)}" title="An object must stay at least this many seconds before it can count as loitering." />
        </label>
        <label class="sound-rule-field">
          <span>Sensitivity</span>
          <input type="number" data-loiter-sensitivity="${zoneIndex}" min="0" max="10" step="0.5" value="${escapeHtml(rule.sensitivity ?? 3)}" title="How far above the zone's normal dwell before it counts (× the normal spread). Lower = more sensitive; 0 = fire at the minimum dwell." />
        </label>
        ${tripwireToggleField('Record', `data-loiter-record="${zoneIndex}"`, rule.record_on_detect !== false, 'Record a clip when loitering is detected')}
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>Counts</span>
        <div class="tripwire-labels" data-loiter-labels="${zoneIndex}">${loiterLabelChips(rule, zoneIndex)}</div>
        <select class="rule-add-select tripwire-label-add" data-loiter-label-add="${zoneIndex}" aria-label="Limit which objects this rule counts">${tripwireLabelAddOptions(rule.labels)}</select>
      </div>
      <p class="muted tripwire-hint">Learns this area's normal dwell over time, then alerts on an unusually long stay.</p>
    </div>`;
}

// Per-zone loitering card, rendered under the line-crossing card. Off by
// default; enabling it starts learning the zone's normal dwell.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderLoiterCard(zone, zoneIndex) {
  const rule = loiterOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--violet${enabled ? ' is-enabled' : ''}" data-zone-loiter-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">⏲</span><strong>Loitering</strong><span class="muted zone-tripwire-sub">Alert when an object lingers far longer than normal</span></div>
        ${ruleToggleCell(`data-loiter-enabled="${zoneIndex}"`, enabled, 'Enable statistical loitering detection for this area', false)}
      </div>
      ${enabled ? loiterBody(rule, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to learn this area\'s normal dwell time and get alerted when something stays unusually long.</p>'}
    </div>`;
}

// Removable chips for the object labels an unusual-time rule counts.
function timeLabelChips(rule, zoneIndex) {
  const labels = rule && Array.isArray(rule.labels) ? rule.labels : [];
  if (!labels.length) return '<span class="tripwire-any">Any Object</span>';
  return labels.map((label, labelIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(titleCase(label))}<button type="button" class="tripwire-chip-remove" data-time-label-remove="${zoneIndex}:${labelIndex}" title="Stop counting ${escapeHtml(titleCase(label))}" aria-label="Stop counting ${escapeHtml(titleCase(label))}">×</button></span>`
  )).join('');
}

// The editable body of an enabled unusual-time card. Detection only (rarity
// threshold, which objects, record); email/push/quiet-hours on the Alerts page.
// The threshold is stored as a 0..1 fraction but shown as a percentage.
function timeBody(rule, zoneIndex) {
  const percent = Math.round(Math.max(0, Math.min(1, Number(rule.threshold ?? 0.15))) * 100);
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-time-name="${zoneIndex}" value="${escapeHtml(rule.name || 'Unusual Time')}" maxlength="60" placeholder="Unusual Time" />
        </label>
        <label class="sound-rule-field">
          <span>Flag Under (%)</span>
          <input type="number" data-time-threshold="${zoneIndex}" min="0" max="100" step="1" value="${escapeHtml(percent)}" title="Consider an hour unusual when this area normally has activity on at most this percent of days. Lower = only the rarest hours fire." />
        </label>
        ${tripwireToggleField('Record', `data-time-record="${zoneIndex}"`, rule.record_on_detect !== false, 'Record a clip when activity happens at an unusual time')}
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>Counts</span>
        <div class="tripwire-labels" data-time-labels="${zoneIndex}">${timeLabelChips(rule, zoneIndex)}</div>
        <select class="rule-add-select tripwire-label-add" data-time-label-add="${zoneIndex}" aria-label="Limit which objects this rule counts">${tripwireLabelAddOptions(rule.labels)}</select>
      </div>
      <p class="muted tripwire-hint">Learns which hours this area is normally active (needs about a week), then alerts on activity at a normally-quiet hour.</p>
    </div>`;
}

// Per-zone unusual time-of-day card, rendered under the loitering card. Off by
// default; enabling it starts learning the zone's normal active hours.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderTimeCard(zone, zoneIndex) {
  const rule = timeOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--sky${enabled ? ' is-enabled' : ''}" data-zone-time-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">🕒</span><strong>Unusual Time</strong><span class="muted zone-tripwire-sub">Alert on activity at a normally-quiet hour</span></div>
        ${ruleToggleCell(`data-time-enabled="${zoneIndex}"`, enabled, 'Enable unusual time-of-day detection for this area', false)}
      </div>
      ${enabled ? timeBody(rule, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to learn which hours this area is normally active and get alerted when something shows up at an odd hour.</p>'}
    </div>`;
}

// Removable chips for the object labels an activity-spike rule counts.
function activityLabelChips(rule, zoneIndex) {
  const labels = rule && Array.isArray(rule.labels) ? rule.labels : [];
  if (!labels.length) return '<span class="tripwire-any">Any Object</span>';
  return labels.map((label, labelIndex) => (
    `<span class="zone-object-chip tripwire-chip">${escapeHtml(titleCase(label))}<button type="button" class="tripwire-chip-remove" data-activity-label-remove="${zoneIndex}:${labelIndex}" title="Stop counting ${escapeHtml(titleCase(label))}" aria-label="Stop counting ${escapeHtml(titleCase(label))}">×</button></span>`
  )).join('');
}

// The editable body of an enabled activity-spike card. Detection only (min
// count, sensitivity, which objects, record); delivery on the Alerts page.
function activityBody(rule, zoneIndex) {
  return `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Name</span>
          <input type="text" data-activity-name="${zoneIndex}" value="${escapeHtml(rule.name || 'Activity Spike')}" maxlength="60" placeholder="Activity Spike" />
        </label>
        <label class="sound-rule-field">
          <span>Min Count</span>
          <input type="number" data-activity-min-count="${zoneIndex}" min="1" step="1" value="${escapeHtml(rule.min_count ?? 5)}" title="At least this many distinct objects in an hour before a burst can fire (a floor under the learned normal)." />
        </label>
        <label class="sound-rule-field">
          <span>Sensitivity</span>
          <input type="number" data-activity-sensitivity="${zoneIndex}" min="0" max="10" step="0.5" value="${escapeHtml(rule.sensitivity ?? 3)}" title="How far above the hour's normal count before it counts as a spike (x the normal spread). Lower = more sensitive." />
        </label>
        ${tripwireToggleField('Record', `data-activity-record="${zoneIndex}"`, rule.record_on_detect !== false, 'Record a clip when an activity spike is detected')}
      </div>
      <div class="sound-rule-field tripwire-labels-field">
        <span>Counts</span>
        <div class="tripwire-labels" data-activity-labels="${zoneIndex}">${activityLabelChips(rule, zoneIndex)}</div>
        <select class="rule-add-select tripwire-label-add" data-activity-label-add="${zoneIndex}" aria-label="Limit which objects this rule counts">${tripwireLabelAddOptions(rule.labels)}</select>
      </div>
      <p class="muted tripwire-hint">Learns how busy this area normally is each hour (needs about a week), then alerts on an unusual burst.</p>
    </div>`;
}

// Per-zone activity-spike card, rendered under the unusual-time card.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderActivityCard(zone, zoneIndex) {
  const rule = activityOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  return `
    <div class="zone-tripwire-card zone-card--rose${enabled ? ' is-enabled' : ''}" data-zone-activity-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">📈</span><strong>Activity Spike</strong><span class="muted zone-tripwire-sub">Alert on an unusual burst of activity for the hour</span></div>
        ${ruleToggleCell(`data-activity-enabled="${zoneIndex}"`, enabled, 'Enable activity-spike detection for this area', false)}
      </div>
      ${enabled ? activityBody(rule, zoneIndex) : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to learn how busy this area normally is and get alerted on an unusual burst of activity.</p>'}
    </div>`;
}

// ---- web/zone_rule_helpers.js ----
// The per-zone rule state helpers for the Zones page, split out of
// web/zones.js: the motion trigger presets and their clamping, the object
// and face rule lookup and defaults, the optional object size/shape limits
// and normalizeObjectRules.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_cards.js and before the card renderers and web/zone_page_events.js
// (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page globals,
// exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// The rules are plain object rules on the backend (label motion or face,
// plus one rule per object class): these helpers locate or materialize
// them, and normalizeObjectRules rebuilds the full rule shape that the card
// renderers, the binders and the save path all send back.

// Coerce a per-zone motion override to a clamped number, or null ("inherit").
// Blank/empty/non-numeric all become null so clearing the field drops the
// override rather than sending 0. Mirrors the backend _optional_fraction.
function optionalFraction(value, min, max) {
  if (value == null || value === '') return null;
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return Math.round(Math.max(min, Math.min(max, number)) * 1e6) / 1e6;
}

// "Trigger when X% of this zone moves" presets. Mirrors the backend bounds in
// app/zone_schema.py (MOTION_TRIGGER_MIN / MOTION_TRIGGER_MAX).
const MOTION_TRIGGER_PRESETS = [
  { value: 0.005, label: 'Very Sensitive' },
  { value: 0.01, label: 'Sensitive' },
  { value: 0.02, label: 'Normal' },
  { value: 0.04, label: 'Relaxed' },
];
const MOTION_TRIGGER_MIN = 0.0005;
const MOTION_TRIGGER_MAX = 0.5;
const DEFAULT_MOTION_TRIGGER = 0.02;
const MAX_MOTION_CONFIRM_CYCLES = 5;
const DEFAULT_MOTION_CONFIRM_CYCLES = 2;

// The share of the zone's pixels that must change for its motion to count.
// A motion rule without one runs at the default (matches app/zone_schema.py).
function effectiveMotionTrigger(rule) {
  return optionalFraction(rule?.trigger_fraction, MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX) ?? DEFAULT_MOTION_TRIGGER;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function motionTriggerPreset(trigger) {
  return MOTION_TRIGGER_PRESETS.find((preset) => Math.abs(preset.value - trigger) < 1e-6) || null;
}

function motionConfirmCycles(rule) {
  const cycles = Number.parseInt(rule?.confirm_cycles ?? DEFAULT_MOTION_CONFIRM_CYCLES, 10);
  if (!Number.isFinite(cycles)) return DEFAULT_MOTION_CONFIRM_CYCLES;
  return Math.max(1, Math.min(MAX_MOTION_CONFIRM_CYCLES, cycles));
}

// Store a trigger on the rule. Motion fires on the trigger alone, so the
// backend opens the confidence window to match (app/zone_schema.py).
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function setMotionTrigger(rule, trigger) {
  rule.trigger_fraction = optionalFraction(trigger, MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX) ?? DEFAULT_MOTION_TRIGGER;
  rule.min_confidence = 0;
  rule.max_confidence = 1;
}

function defaultObjectRule(label = '') {
  const normalized = String(label || '').trim().toLowerCase();
  // Motion and faces are non-object-class axes with a 0.45 canonical default
  // (matching zone_motion_min_confidence and the global Face Confidence
  // setting); object classes default to 0.5.
  const baseConfidence = normalized === 'motion' ? 0 : (normalized === 'face' ? 0.45 : 0.5);
  return {
    label: normalized,
    enabled: true,
    record_on_detect: true,
    min_confidence: baseConfidence,
    max_confidence: 1,
    // "Trigger when X% of this zone moves" and "Must last: N checks" (motion
    // rule only). A new motion rule starts on Normal.
    trigger_fraction: normalized === 'motion' ? DEFAULT_MOTION_TRIGGER : null,
    confirm_cycles: normalized === 'motion' ? DEFAULT_MOTION_CONFIRM_CYCLES : null,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    active_start: null,
    active_end: null,
    notify_start: null,
    notify_end: null,
  };
}

// Motion is stored as a plain object rule (label 'motion') on the backend so
// the runtime gating (confidence window, record, cooldown, alerts, schedule)
// stays identical, but the GUI presents it as its own card with a single
// toggle instead of a row in the object table. These helpers locate or
// materialize the underlying rule.
function motionRuleOf(zone) {
  if (!zone || !Array.isArray(zone.object_rules)) return null;
  return zone.object_rules.find((rule) => String(rule.label || '').trim().toLowerCase() === 'motion') || null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function ensureMotionRule(zone) {
  const existing = motionRuleOf(zone);
  if (existing) return existing;
  const rule = defaultObjectRule('motion');
  zone.object_rules.push(rule);
  return rule;
}

// Canonical per-axis confidence defaults shared by every normalization path.
function baseConfidenceFor(label) {
  const normalized = String(label || '').trim().toLowerCase();
  return (normalized === 'motion' || normalized === 'face') ? 0.45 : 0.5;
}

// Faces follow the exact motion pattern: stored as a plain object rule
// (label 'face') so backend gating (confidence window, record, alerts,
// schedule) stays identical, presented as its own card. A camera
// with at least one enabled Face rule scopes ALL face processing to those
// zones -- faces detected elsewhere are dropped before recognition runs.
function faceRuleOf(zone) {
  if (!zone || !Array.isArray(zone.object_rules)) return null;
  return zone.object_rules.find((rule) => String(rule.label || '').trim().toLowerCase() === 'face') || null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function ensureFaceRule(zone) {
  const existing = faceRuleOf(zone);
  if (existing) return existing;
  const rule = defaultObjectRule('face');
  zone.object_rules.push(rule);
  return rule;
}

// Optional object size / shape limits (object rules only). Mirrors
// app/zone_schema.py::_object_box_limits: area is the box's share of the frame,
// aspect is width / height in real pixels, null = no limit, and a max below its
// min is raised to the min.
const BOX_AREA_MIN = 0.0001;
const BOX_AREA_MAX = 1;
const BOX_ASPECT_MIN = 0.05;
const BOX_ASPECT_MAX = 20;

function objectBoxLimits(rule) {
  const label = String(rule?.label || '').trim().toLowerCase();
  if (label === 'motion' || label === 'face') {
    return { min_box_area: null, max_box_area: null, min_aspect_ratio: null, max_aspect_ratio: null };
  }
  const minArea = optionalFraction(rule.min_box_area, BOX_AREA_MIN, BOX_AREA_MAX);
  let maxArea = optionalFraction(rule.max_box_area, BOX_AREA_MIN, BOX_AREA_MAX);
  if (minArea != null && maxArea != null) maxArea = Math.max(minArea, maxArea);
  const minAspect = optionalFraction(rule.min_aspect_ratio, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  let maxAspect = optionalFraction(rule.max_aspect_ratio, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  if (minAspect != null && maxAspect != null) maxAspect = Math.max(minAspect, maxAspect);
  return { min_box_area: minArea, max_box_area: maxArea, min_aspect_ratio: minAspect, max_aspect_ratio: maxAspect };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
function objectBoxLimitCount(rule) {
  return ['min_box_area', 'max_box_area', 'min_aspect_ratio', 'max_aspect_ratio'].filter((key) => rule[key] != null).length;
}

// Size & Shape panels the operator has open, keyed by "zoneIndex:rule id", so a
// re-render (toggling Detect, editing a value) does not snap them shut.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
const openObjectLimitPanels = new Set();

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
function normalizeObjectRules(zone) {
  if (Array.isArray(zone.object_rules) && zone.object_rules.length) {
    return zone.object_rules.map((rule, ruleIndex) => ({ ...defaultObjectRule(rule?.label), ...rule, id: rule?.id || `${String(rule?.label || 'rule').trim().toLowerCase()}-${ruleIndex + 1}` }))
      .map((rule) => ({
        ...rule,
        label: String(rule.label || '').trim().toLowerCase(),
        enabled: rule.enabled !== false,
        record_on_detect: rule.record_on_detect !== false,
        // The detect window (rule-level) gates recording and alerts.
        active_start: rule.active_start || null,
        active_end: rule.active_end || null,
        min_confidence: clamp(Number(rule.min_confidence ?? baseConfidenceFor(rule.label)), 0, 1),
        // Upper bound of the confidence window. Defaults to 1 (no cap) and is
        // never allowed below min_confidence so the [min, max] band is valid.
        max_confidence: Math.max(
          clamp(Number(rule.min_confidence ?? baseConfidenceFor(rule.label)), 0, 1),
          clamp(Number(rule.max_confidence ?? 1), 0, 1),
        ),
        trigger_fraction: String(rule.label || '').trim().toLowerCase() === 'motion'
          ? effectiveMotionTrigger(rule) : null,
        confirm_cycles: String(rule.label || '').trim().toLowerCase() === 'motion'
          ? motionConfirmCycles(rule) : null,
        ...objectBoxLimits(rule),
      }))
      .map((rule) => {
        // Schedules are the source of truth; this also sets the rule-level
        // email/push/window summary the editor shows.
        normalizeAlertSchedules(rule);
        return rule;
      })
      .filter((rule) => Boolean(rule.label));
  }
  return [];
}

// ---- web/zone_editor_state.js ----
// The page state for the Zones editor, split out of web/zones.js: the index of
// the selected area, the polygon drawing flag and the set of expanded rule
// cards. web/zones.js held nothing else, so this file replaces it on
// web/zones.html and the old script tag is gone.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after live.js and before
// web/zone_canvas.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It only declares the three names and
// reads nothing at load time, and the page shares them exactly as before the
// split. Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// web/zone_canvas.js reassigns selectedZoneIndex and drawingMode as the pointer
// code runs, web/zone_list.js and web/zone_row_bindings.js read
// selectedZoneIndex to mark the selected row, and web/zone_rule_bindings.js
// adds to expandedZoneRules when a rule card opens or closes.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
let selectedZoneIndex = null;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
let drawingMode = false;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
let expandedZoneRules = new Set();

// ---- web/zone_rule_options.js ----
// The rule option lists for the Zones page, split out of web/zones.js: the
// umbrella group labels from the Objects page, and the Add Object list of
// object classes and groups.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/live.js and
// before web/zone_rules_panel.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). The
// rule cards call it at render time, so their load order does not matter.
// It shares its names through the page globals, exactly as before the
// split. Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// objectGroupLabels runs from the rule cards, objectRuleOptions from the
// rules panel. Both read the group and label lists live.js loaded, so a
// renamed or new group shows up on the next render.

// Umbrella group labels: a single rule that matches ANY member class. The
// groups are managed on the Objects page (app/label_groups.py) and loaded by
// live.js into labelGroupNames, so renamed or new groups show up here as-is.
// Useful when a subject is easily mislabeled between related classes (e.g. an
// IR-lit cat read as a dog).
function objectGroupLabels() {
  return (labelGroupNames || []).map((name) => ({ value: name, label: titleCase(name) }));
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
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

// ---- web/zone_card_colors.js ----
// The card accent colours for the Zones page, split out of web/zones.js: the
// per-group colours from the Objects settings, the fallback to the shared
// overlay palette, and the first paint once both colour tables are in.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/overlay.js and
// web/live.js, and before web/zone_rules_panel.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// A group colour must be a plain six digit hex, else the shared overlay colour
// for that label wins. The first paint waits for both colour tables and only
// recolours the cards; it never rewrites the panel markup, so a slow settings
// response cannot steal focus from a field the operator is typing in.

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

// ---- web/zone_add_label.js ----
// The Add Zone button label for the Zones page, split out of web/zones.js.
// setAddZoneLabel updates only the text node in the Draw polygon button so the
// icon beside it (a sibling <svg>) survives; setting button.textContent would
// replace every child node and wipe that icon.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after live.js, before
// web/zone_canvas.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It reads the liveEls global that
// live.js declares, and shares setAddZoneLabel through the page globals exactly
// as before the split. zone_canvas.js calls it on every drawing-mode change and
// zone_page_events.js calls it when Escape leaves drawing mode.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function setAddZoneLabel(text) {
  const label = liveEls.addZoneBtn?.querySelector('.zone-btn-label');
  if (label) label.textContent = text;
}

// ---- web/zone_canvas.js ----
// Canvas draw and drag for the Zones page, split out of web/zones.js: the
// polygon drafting flow, the zone/point/tripwire dragging, and the
// full-frame shortcut - everything that turns a pointer event on the frame
// overlay into a zone edit.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/live.js and
// before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs), and shares its names through
// the page globals, exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// Load order matters twice here. This script reads liveEls at load time for
// the button listeners, so it must come AFTER live.js. It reads and writes
// the page state declared in web/zone_editor_state.js (selectedZoneIndex,
// drawingMode) and calls its render/normalise helpers at pointer time, so
// zone_editor_state.js must have loaded before the first click - which it has,
// because both scripts load before the page is usable.
//
// The drag handles are found by the data hooks that zone_canvas_markup.js
// builds in renderZoneBox and renderTripwireOverlay (data-point-index,
// data-add-point,
// data-tripwire-end, .zone-label, ...). tests/test_zone_canvas_selectors
// .test.js pins that contract, because a rename on either side silently
// stops dragging instead of throwing.

// Page state for the draft polygon and the in-flight drag: the imports of
// the pointer code moved with it. web/zone_page_events.js still clears
// draftPolygon on Escape, so it stays a page global (WEB_SHARED_GLOBALS).
let draftPolygon = null;
let zoneDrag = null;

function pointFromEvent(event) {
  const rect = liveEls.zoneOverlay.getBoundingClientRect();
  return { x: clamp((event.clientX - rect.left) / rect.width), y: clamp((event.clientY - rect.top) / rect.height) };
}

function pointDistancePx(first, second, rect) {
  const dx = (first.x - second.x) * rect.width;
  const dy = (first.y - second.y) * rect.height;
  return Math.sqrt((dx * dx) + (dy * dy));
}

function updateDraggedZone(event) {
  if (!zoneDrag) return;
  const point = pointFromEvent(event);
  const zone = cameraDetection().zones[zoneDrag.index];
  if (!zone) return;
  const dx = point.x - zoneDrag.startPoint.x;
  const dy = point.y - zoneDrag.startPoint.y;
  if (!zoneDrag.moved && dx === 0 && dy === 0) return;
  if (zoneDrag.mode === 'move') {
    const xs = zoneDrag.startPoints.map((startPoint) => startPoint.x);
    const ys = zoneDrag.startPoints.map((startPoint) => startPoint.y);
    const safeDx = clamp(dx, -Math.min(...xs), 1 - Math.max(...xs));
    const safeDy = clamp(dy, -Math.min(...ys), 1 - Math.max(...ys));
    zone.points = zoneDrag.startPoints.map((startPoint) => ({ x: roundCoord(startPoint.x + safeDx), y: roundCoord(startPoint.y + safeDy) }));
  } else if (zoneDrag.mode === 'point') {
    zone.points[zoneDrag.pointIndex] = normalizePoint(point);
  } else if (zoneDrag.mode === 'tripwire') {
    const wire = tripwireOf(zone);
    if (!wire) return;
    wire[zoneDrag.end] = normalizePoint(point);
  }
  zoneDrag.moved = true;
  normalizeZone(zone);
  updateZoneOverlayGeometry(zone, zoneDrag.index);
  markZoneUnsaved();
}

function draftPolygonMarkup() {
  if (!draftPolygon?.points.length) return '';
  const points = [...draftPolygon.points, draftPolygon.preview].filter(Boolean);
  const pointList = points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const completedPointList = draftPolygon.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const handles = draftPolygon.points.map((point, index) => {
    const closesShape = index === 0 && draftPolygon.points.length >= 3;
    return `<i class="zone-handle zone-point-handle draft-point${closesShape ? ' close-draft-point' : ''}" ${closesShape ? 'data-close-draft="true" title="Close area"' : ''} style="left:${point.x * 100}%;top:${point.y * 100}%"></i>`;
  }).join('');
  return `
    <svg class="monitor-zone-polygon draft" viewBox="0 0 100 100" preserveAspectRatio="none">
      ${draftPolygon.points.length >= 3 ? `<polygon class="draft-fill" points="${completedPointList}"></polygon>` : ''}
      <polyline points="${pointList}"></polyline>
    </svg>
    ${handles}
  `;
}

function renderDraftPolygon() {
  liveEls.zoneOverlay.querySelectorAll('.draft, .draft-point').forEach((element) => element.remove());
  liveEls.zoneOverlay.insertAdjacentHTML('beforeend', draftPolygonMarkup());
}

function finishDraftPolygon() {
  if (!draftPolygon || draftPolygon.points.length < 3) return;
  const zones = cameraDetection().zones;
  zones.push({
    id: `zone-${Date.now()}`,
    name: `Zone ${zones.length + 1}`,
    points: draftPolygon.points.map(normalizePoint),
    enabled: true,
    object_labels: [],
    object_rules: [],
  });
  selectedZoneIndex = zones.length - 1;
  normalizeZone(zones[selectedZoneIndex]);
  draftPolygon = null;
  drawingMode = false;
  setAddZoneLabel('Draw Polygon');
  renderZones();
  refreshFrame();
  markZoneUnsaved();
}

function addFullFrameZone() {
  if (!selectedCamera) return;
  const zones = cameraDetection().zones;
  zones.push({
    id: `zone-${Date.now()}`,
    name: `Zone ${zones.length + 1}`,
    points: [
      { x: 0, y: 0 },
      { x: 1, y: 0 },
      { x: 1, y: 1 },
      { x: 0, y: 1 },
    ],
    enabled: true,
    object_labels: [],
    object_rules: [],
  });
  selectedZoneIndex = zones.length - 1;
  draftPolygon = null;
  drawingMode = false;
  zoneDrag = null;
  setAddZoneLabel('Draw Polygon');
  normalizeZone(zones[selectedZoneIndex]);
  renderZones();
  refreshFrame();
  markZoneUnsaved();
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for earlier scripts (live.js hooks)
function bindZoneDrawing() {
  if (!liveEls.zoneOverlay) return;
  liveEls.zoneOverlay.addEventListener('pointerdown', (event) => {
    if (!selectedCamera) return;
    if (drawingMode) {
      event.preventDefault();
      const point = pointFromEvent(event);
      const firstPoint = draftPolygon?.points[0];
      const overlayRect = liveEls.zoneOverlay.getBoundingClientRect();
      const closeToFirstPoint = firstPoint && draftPolygon.points.length >= 3 && pointDistancePx(point, firstPoint, overlayRect) <= CLOSE_DRAFT_DISTANCE_PX;
      if (event.target.closest('[data-close-draft]') || closeToFirstPoint) {
        finishDraftPolygon();
        return;
      }
      draftPolygon ||= { points: [], preview: point };
      draftPolygon.points.push(point);
      draftPolygon.preview = point;
      setAddZoneLabel(draftPolygon.points.length >= 3 ? 'Finish Area' : 'Cancel Drawing');
      renderDraftPolygon();
      liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      return;
    }
    const addPointHandle = event.target.closest('[data-add-point]');
    if (addPointHandle) {
      event.preventDefault();
      const [zoneIndex, edgeIndex] = addPointHandle.dataset.addPoint.split(':').map(Number);
      const zone = cameraDetection().zones[zoneIndex];
      const current = zone?.points?.[edgeIndex];
      const next = zone?.points?.[(edgeIndex + 1) % zone.points.length];
      if (current && next) {
        zone.points.splice(edgeIndex + 1, 0, {
          x: (current.x + next.x) / 2,
          y: (current.y + next.y) / 2,
        });
        normalizeZone(zone);
        selectedZoneIndex = zoneIndex;
        renderZones();
        markZoneUnsaved();
      }
      return;
    }
    const tripwireHandle = event.target.closest('[data-tripwire-end]');
    if (tripwireHandle) {
      event.preventDefault();
      const index = Number(tripwireHandle.dataset.tripwireIndex);
      const zone = cameraDetection().zones[index];
      if (zone && tripwireOf(zone)) {
        selectedZoneIndex = index;
        zoneDrag = {
          index,
          mode: 'tripwire',
          end: tripwireHandle.dataset.tripwireEnd,
          startPoint: pointFromEvent(event),
        };
        liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      }
      return;
    }
    const pointHandle = event.target.closest('[data-point-index]');
    const zoneBox = event.target.closest('.monitor-zone-polygon[data-zone-index], .zone-label[data-zone-index], polygon[data-zone-index]');
    if (pointHandle || zoneBox) {
      event.preventDefault();
      const index = Number((pointHandle || zoneBox).dataset.zoneIndex);
      const zone = cameraDetection().zones[index];
      const selectionChanged = selectedZoneIndex !== index;
      selectedZoneIndex = index;
      zoneDrag = {
        index,
        mode: pointHandle ? 'point' : 'move',
        pointIndex: pointHandle ? Number(pointHandle.dataset.pointIndex) : null,
        startPoint: pointFromEvent(event),
        startPoints: zone.points.map((zonePoint) => ({ ...zonePoint })),
        selectionChanged,
        moved: false,
      };
      liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      updateSelectionStyles();
    }
  });
  liveEls.zoneOverlay.addEventListener('pointermove', (event) => {
    if (zoneDrag) {
      updateDraggedZone(event);
      return;
    }
    if (!draftPolygon) return;
    draftPolygon.preview = pointFromEvent(event);
    renderDraftPolygon();
  });
  liveEls.zoneOverlay.addEventListener('pointerup', (event) => {
    if (zoneDrag) {
      updateDraggedZone(event);
      const refreshHandles = zoneDrag.selectionChanged || zoneDrag.moved;
      zoneDrag = null;
      if (refreshHandles) renderZones();
    }
  });
  liveEls.zoneOverlay.addEventListener('pointercancel', () => {
    zoneDrag = null;
    renderZones();
    if (draftPolygon) renderDraftPolygon();
  });
  liveEls.zoneOverlay.addEventListener('dblclick', (event) => {
    if (drawingMode) return;
    const pointHandle = event.target.closest('[data-point-index]');
    if (!pointHandle) return;
    event.preventDefault();
    const zoneIndex = Number(pointHandle.dataset.zoneIndex);
    const pointIndex = Number(pointHandle.dataset.pointIndex);
    const zone = cameraDetection().zones[zoneIndex];
    // A polygon needs at least 3 vertices; dropping below that would collapse
    // the zone into a line and make the even-odd hit test meaningless.
    if (!zone || zone.points.length <= 3) return;
    zone.points.splice(pointIndex, 1);
    normalizeZone(zone);
    renderZones();
    markZoneUnsaved();
  });
}

function toggleDrawingMode() {
  if (drawingMode && draftPolygon?.points.length >= 3) {
    finishDraftPolygon();
    return;
  }
  drawingMode = !drawingMode;
  draftPolygon = null;
  zoneDrag = null;
  setAddZoneLabel(drawingMode ? 'Cancel Drawing' : 'Draw Polygon');
  renderZones();
}

liveEls.addZoneBtn?.addEventListener('click', toggleDrawingMode);

liveEls.fullFrameZoneBtn?.addEventListener('click', () => {
  addFullFrameZone();
  liveEls.status.textContent = 'Full-frame zone added - click Save Zones to apply.';
});

// ---- web/zone_canvas_markup.js ----
// Canvas markup for the Zones page, split out of web/zones.js: everything
// that turns one zone into the elements on the frame overlay - its polygon
// and label, its corner and mid-edge handles, its ignore-area boxes, and the
// tripwire line with its direction arrow and endpoint handles.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_shapes.js and web/zone_canvas.js, and before web/zone_page_events.js
// (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly
// as before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// The hooks this markup builds (data-point-index, data-add-point,
// data-tripwire-end, data-zone-index, .zone-label, .monitor-zone-polygon) are
// the other half of the drag contract in web/zone_canvas.js. web/zone_list.js
// calls
// renderZoneBox and renderIgnoreAreaList when it renders the overlay and the
// zone list. A rename on either side silently stops dragging or drops the
// ignore-area chips instead of throwing, so
// tests/test_zone_canvas_selectors.test.js and
// tests/test_zone_ignore_areas_js.test.js pin both sides.
//
// Calls into web/zone_geometry.js (isFullFrameZone) and the page state in
// web/zone_editor_state.js (selectedZoneIndex, drawingMode) happen at render
// time, after both have loaded, so the load order above is enough.
// SVG arrow(s) drawn from the tripwire midpoint indicating the counting
// direction: one along the forward (right-hand) normal for 'forward', the
// reverse for 'backward', both for 'both'. Coordinates are in the 0..100
// viewBox space shared with the zone polygons.
function tripwireArrowMarkup(a, b, direction) {
  const normal = tripwireForwardNormal(a, b);
  if (!normal) return '';
  const mid = tripwireMidpoint(a, b);
  const mx = mid.x * 100;
  const my = mid.y * 100;
  const STEM = 9;
  const HEAD = 3.4;
  const round = (value) => Math.round(value * 100) / 100;
  const oneArrow = (sign) => {
    const dx = normal.x * sign;
    const dy = normal.y * sign;
    const tipX = mx + dx * STEM;
    const tipY = my + dy * STEM;
    // Splay the two head strokes along the arrow's perpendicular (the line
    // tangent), backed off from the tip along -direction.
    const px = -dy;
    const py = dx;
    const h1x = tipX - dx * HEAD + px * HEAD * 0.7;
    const h1y = tipY - dy * HEAD + py * HEAD * 0.7;
    const h2x = tipX - dx * HEAD - px * HEAD * 0.7;
    const h2y = tipY - dy * HEAD - py * HEAD * 0.7;
    return `<polyline points="${round(mx)},${round(my)} ${round(tipX)},${round(tipY)}"></polyline>`
      + `<polyline points="${round(h1x)},${round(h1y)} ${round(tipX)},${round(tipY)} ${round(h2x)},${round(h2y)}"></polyline>`;
  };
  if (direction === 'forward') return oneArrow(1);
  if (direction === 'backward') return oneArrow(-1);
  return oneArrow(1) + oneArrow(-1);
}

// The tripwire line, its direction arrow, and (when the zone is selected)
// draggable endpoint handles, layered over the zone polygon.
function renderTripwireOverlay(zone, index) {
  const wire = tripwireOf(zone);
  if (!wire || wire.enabled === false) return '';
  const a = tripwirePoint(wire.a);
  const b = tripwirePoint(wire.b);
  if (!a || !b) return '';
  const selected = index === selectedZoneIndex;
  const ax = a.x * 100;
  const ay = a.y * 100;
  const bx = b.x * 100;
  const by = b.y * 100;
  const handles = selected && !drawingMode ? (
    `<i class="zone-handle tripwire-handle" data-tripwire-index="${index}" data-tripwire-end="a" title="Drag to move the line start" style="left:${ax}%;top:${ay}%"></i>`
    + `<i class="zone-handle tripwire-handle" data-tripwire-index="${index}" data-tripwire-end="b" title="Drag to move the line end" style="left:${bx}%;top:${by}%"></i>`
  ) : '';
  return `
    <svg class="monitor-tripwire${selected ? ' selected' : ''}" data-zone-index="${index}" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
      <line x1="${ax}" y1="${ay}" x2="${bx}" y2="${by}"></line>
      ${tripwireArrowMarkup(a, b, wire.direction || 'both')}
    </svg>
    ${handles}
  `;
}

// Ignore areas (added from AI Insights, app/ai_insights.py): inside one, the
// zone does not match its label. The server keeps them on every save; here
// they are drawn on the selected zone and can be removed. An area whose
// centre fell outside the zone after the zone was redrawn has no effect.
function zoneIgnoreAreas(zone) {
  return Array.isArray(zone.ignore_areas) ? zone.ignore_areas : [];
}

function pointInZone(zone, x, y) {
  const points = zone.points || [];
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i, i += 1) {
    const a = points[i];
    const b = points[j];
    if ((a.y > y) !== (b.y > y) && x < ((b.x - a.x) * (y - a.y)) / (b.y - a.y) + a.x) inside = !inside;
  }
  return inside;
}

function ignoreAreaInZone(zone, area) {
  return pointInZone(zone, Number(area.x) + Number(area.width) / 2, Number(area.y) + Number(area.height) / 2);
}

function ignoreAreaName(area) {
  return titleCase(String(area.label || '').replace(/_/g, ' '));
}

// Drawn for every zone, shown only for the selected one (updateSelectionStyles).
function renderIgnoreAreaBoxes(zone, index) {
  const selected = index === selectedZoneIndex ? ' selected' : '';
  return zoneIgnoreAreas(zone).map((area) => {
    const stale = !ignoreAreaInZone(zone, area);
    const box = `left:${area.x * 100}%;top:${area.y * 100}%;width:${area.width * 100}%;height:${area.height * 100}%`;
    return `<span class="zone-ignore-area${stale ? ' is-stale' : ''}${selected}" data-zone-index="${index}" style="${box}" title="${escapeHtml(`${ignoreAreaName(area)} ignored here${stale ? ' (outside this area: no effect)' : ''}`)}"><span>${escapeHtml(ignoreAreaName(area))}</span></span>`;
  }).join('');
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderIgnoreAreaList(zone, index) {
  const areas = zoneIgnoreAreas(zone);
  if (!areas.length) return '';
  const chips = areas.map((area, areaIndex) => {
    const stale = !ignoreAreaInZone(zone, area);
    const name = escapeHtml(ignoreAreaName(area));
    return `<span class="chip zone-ignore-chip${stale ? ' is-stale' : ''}" title="${stale ? 'This spot is now outside the area, so it has no effect' : `${name} is not detected inside this spot`}">${name}${stale ? ' · outside area' : ''}<button type="button" data-remove-ignore-area="${index}:${areaIndex}" aria-label="Stop ignoring ${name} in this spot" title="Stop ignoring">×</button></span>`;
  }).join('');
  return `<div class="zone-ignore-areas"><span class="zone-ignore-title">Ignored Spots</span>${chips}</div>`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderZoneBox(zone, index) {
  const selected = index === selectedZoneIndex ? ' selected' : '';
  const points = zone.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const labelPoint = { x: zone.x, y: zone.y };
  // Compact shape badge on the canvas label (hover shows the full name).
  // The third entry is the CSS suffix (.zone-shape-badge--<suffix>).
  const shapeBadge = isFullFrameZone(zone)
    ? ['Full', 'Full frame', 'full']
    : ['Poly', 'Polygon', 'poly'];
  const handles = zone.points.map((point, pointIndex) => (
    `<i class="zone-handle zone-point-handle" data-zone-index="${index}" data-point-index="${pointIndex}" style="left:${point.x * 100}%;top:${point.y * 100}%"></i>`
  )).join('');
  // Mid-edge '+' handles let an existing zone gain extra vertices (e.g. turn a
  // full-frame rectangle into a custom polygon). Only the selected zone shows
  // them so the canvas isn't littered with handles for every area.
  const addPointHandles = index === selectedZoneIndex && !drawingMode
    ? zone.points.map((point, pointIndex) => {
        const next = zone.points[(pointIndex + 1) % zone.points.length];
        const midX = (point.x + next.x) / 2;
        const midY = (point.y + next.y) / 2;
        return `<i class="zone-handle zone-add-point-handle" data-zone-index="${index}" data-add-point="${index}:${pointIndex}" title="Add a point" style="left:${midX * 100}%;top:${midY * 100}%"></i>`;
      }).join('')
    : '';
  return `
    <svg class="monitor-zone-polygon${selected}" data-zone-index="${index}" viewBox="0 0 100 100" preserveAspectRatio="none">
      <polygon data-zone-index="${index}" points="${points}"></polygon>
    </svg>
    <span class="zone-label${selected}" data-zone-index="${index}" style="left:${labelPoint.x * 100}%;top:${labelPoint.y * 100}%">
      <span class="zone-label-name">${escapeHtml(zone.name || `Zone ${index + 1}`)}</span>
      <i class="zone-shape-badge zone-shape-badge--${shapeBadge[2]}" title="${shapeBadge[1]} shape">${shapeBadge[0]}</i>
    </span>
    ${handles}
    ${addPointHandles}
    ${renderIgnoreAreaBoxes(zone, index)}
    ${renderTripwireOverlay(zone, index)}
  `;
}

// Update one area's overlay elements in place while it is dragged. Rebuilding
// the whole zone list, rule cards and every handle on each pointermove made
// dragging expensive on cameras with several areas. renderZones() still runs
// once on pointerup to reconcile the page.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_canvas.js
function updateZoneOverlayGeometry(zone, index) {
  const overlay = liveEls.zoneOverlay;
  if (!overlay) return;
  const points = zone.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const polygon = overlay.querySelector(`.monitor-zone-polygon[data-zone-index="${index}"] polygon`);
  if (polygon) polygon.setAttribute('points', points);
  const label = overlay.querySelector(`.zone-label[data-zone-index="${index}"]`);
  if (label) {
    label.style.left = `${zone.x * 100}%`;
    label.style.top = `${zone.y * 100}%`;
    const fullFrame = isFullFrameZone(zone);
    const badge = label.querySelector('.zone-shape-badge');
    if (badge) {
      badge.className = `zone-shape-badge zone-shape-badge--${fullFrame ? 'full' : 'poly'}`;
      badge.title = `${fullFrame ? 'Full frame' : 'Polygon'} shape`;
      badge.textContent = fullFrame ? 'Full' : 'Poly';
    }
  }
  zone.points.forEach((point, pointIndex) => {
    const handle = overlay.querySelector(`.zone-point-handle[data-zone-index="${index}"][data-point-index="${pointIndex}"]`);
    if (handle) {
      handle.style.left = `${point.x * 100}%`;
      handle.style.top = `${point.y * 100}%`;
    }
    const addHandle = overlay.querySelector(`[data-add-point="${index}:${pointIndex}"]`);
    if (addHandle) {
      const next = zone.points[(pointIndex + 1) % zone.points.length];
      addHandle.style.left = `${((point.x + next.x) / 2) * 100}%`;
      addHandle.style.top = `${((point.y + next.y) / 2) * 100}%`;
    }
  });
  const ignoreBoxes = overlay.querySelectorAll(`.zone-ignore-area[data-zone-index="${index}"]`);
  zoneIgnoreAreas(zone).forEach((area, areaIndex) => {
    const box = ignoreBoxes[areaIndex];
    if (!box) return;
    box.style.left = `${area.x * 100}%`;
    box.style.top = `${area.y * 100}%`;
    box.style.width = `${area.width * 100}%`;
    box.style.height = `${area.height * 100}%`;
    box.classList.toggle('is-stale', !ignoreAreaInZone(zone, area));
  });
  const wire = tripwireOf(zone);
  const wireSvg = overlay.querySelector(`.monitor-tripwire[data-zone-index="${index}"]`);
  let a = null;
  let b = null;
  if (!wire) {
    // Dragging the endpoints onto each other normalizes the tripwire away;
    // clear the stale line now instead of leaving it until pointerup.
    if (wireSvg) wireSvg.innerHTML = '';
  } else {
    a = tripwirePoint(wire.a);
    b = tripwirePoint(wire.b);
    if (wireSvg && a && b) {
      wireSvg.innerHTML = `<line x1="${a.x * 100}" y1="${a.y * 100}" x2="${b.x * 100}" y2="${b.y * 100}"></line>`
        + tripwireArrowMarkup(a, b, wire.direction || 'both');
    }
  }
  [['a', a], ['b', b]].forEach(([end, point]) => {
    const handle = overlay.querySelector(`.tripwire-handle[data-tripwire-index="${index}"][data-tripwire-end="${end}"]`);
    if (handle && point) {
      handle.style.left = `${point.x * 100}%`;
      handle.style.top = `${point.y * 100}%`;
    }
  });
}

// ---- web/zone_detect_window.js ----
// The detect window controls for a zone rule, split out of web/zones.js: the
// Detect From and Detect Until selects, in 15 minute steps, with "Any Time"
// for no window.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/utils.js and
// before web/zone_detection_cards.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs).
// It shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// Outside the window the rule neither records nor alerts. The two selects
// are built by renderObjectRules for the object cards and by the motion,
// face and tripwire cards, so a wrong value here shows up on every card.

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

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function detectWindowFields(rule, key, lower) {
  const title = `Only record and alert on ${lower} between these times. Any time = always.`;
  return `
    <label class="zone-detect-field" title="${escapeHtml(title)}"><span class="zone-detect-field-label">Detect From</span>${detectWindowSelect(rule?.active_start, key, 'active_start')}</label>
    <label class="zone-detect-field" title="${escapeHtml(title)}"><span class="zone-detect-field-label">Detect Until</span>${detectWindowSelect(rule?.active_end, key, 'active_end')}</label>`;
}

// ---- web/zone_detection_cards.js ----
// The detection cards for one zone, split out of web/zones.js: the
// object-class cards (size and shape limits included), the Motion card with
// its trigger presets and "must last" checks, and the Face card.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after live.js and
// web/zone_rule_cards.js, and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It
// shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// renderObjectDetectionRules in web/zone_rules_panel.js calls all three of these
// on every render, and the binders in web/zone_rule_bindings.js find the
// controls by the data attributes built here (data-zone-card-label, data-zone-object-for,
// data-zone-motion-for, data-zone-face-for, data-zone-rule-*,
// data-zone-motion-*, data-zone-face-*). A rename on either side drops the
// handler or the card colour instead of throwing, so the page looks fine
// but the control stops working.
// Object-class cards for a zone's detection panel, rendered in the same card
// shape as Motion/Face/Line Crossing (renderMotionCard etc.).
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderObjectRules(zone, zoneIndex) {
  zone.object_rules = normalizeObjectRules(zone);
  const rules = zone.object_rules
    .map((rule, ruleIndex) => ({ rule, ruleIndex }))
    .filter(({ rule }) => {
      const label = String(rule.label || '').trim().toLowerCase();
      return label !== 'motion' && label !== 'face';
    });
  if (!rules.length) {
    return '<p class="muted empty-message zone-object-empty">No object classes in this area yet. Add one from the picker above - or use Motion, Face or Line Crossing below.</p>';
  }
  return rules.map(({ rule, ruleIndex }) => {
    const key = `${zoneIndex}:${ruleIndex}`;
    const label = escapeHtml(titleCase(rule.label));
    const lower = label.toLowerCase();
    const enabled = rule.enabled !== false;
    const panelKey = `${zoneIndex}:${rule.id || ruleIndex}`;
    const limitsOpen = openObjectLimitPanels.has(panelKey);
    const limitCount = objectBoxLimitCount(rule);
    return `
      <div class="zone-detect-card zone-card--overlay${enabled ? ' is-enabled' : ''}" data-zone-card-label="${escapeHtml(rule.label)}" data-zone-object-for="${key}">
        <div class="zone-detect-card-name">
          <span class="zone-rule-icon" aria-hidden="true">🔍</span>
          <strong>${label}</strong>
        </div>
        <div class="zone-detect-card-fields">
          <div class="zone-detect-field">
            <span class="zone-detect-field-label">Detect</span>
            ${ruleToggleCell(`data-zone-rule-enabled="${key}"`, enabled, `Enable or disable ${lower} detection in this area`, false)}
          </div>
          <div class="zone-detect-field">
            <span class="zone-detect-field-label">Record</span>
            ${ruleToggleCell(`data-zone-rule-record="${key}"`, rule.record_on_detect !== false, `Record a clip when ${lower} is detected in this area`, false)}
          </div>
          ${detectWindowFields(rule, key, lower)}
          <label class="zone-detect-field zone-detect-field--num">
            <span class="zone-detect-field-label">Min Confidence</span>
            <input class="zone-rule-conf" type="number" data-zone-rule-confidence-value="${key}" min="0.01" max="1" step="0.01" value="${escapeHtml(rule.min_confidence)}" title="Minimum confidence (0.01-1). Overrides the global ONNX slider for this object in this zone." />
          </label>
          <button class="secondary activity-item-action activity-item-action-icon zone-rule-limits-toggle${limitsOpen ? ' is-open' : ''}" type="button" data-zone-rule-limits-toggle="${key}" data-limits-panel="${escapeHtml(panelKey)}" aria-expanded="${limitsOpen}" title="Size &amp; Shape: ignore ${lower} boxes that are too small, too big or the wrong shape" aria-label="Size &amp; Shape limits for ${label}">${ICONS.ruler}<span class="zone-rule-limits-count" title="Limits set"${limitCount ? '' : ' hidden'}>${limitCount}</span></button>
          <button class="secondary activity-item-action activity-item-action-icon activity-item-action-delete zone-rule-remove" type="button" data-delete-zone-rule="${key}" title="Remove ${label} from this area" aria-label="Remove ${label} from this area"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg></button>
        </div>
        <div class="zone-rule-advanced zone-object-limits" data-zone-rule-limits-for="${key}"${limitsOpen ? '' : ' hidden'}>
          ${boxLimitField('Min Size (% of Frame)', 'zone-rule-min-area', key, percentValue(rule.min_box_area), `Ignore a ${lower} whose box covers less of the picture than this. Blank = no limit.`, 0.01, 100, 0.1)}
          ${boxLimitField('Max Size (% of Frame)', 'zone-rule-max-area', key, percentValue(rule.max_box_area), `Ignore a ${lower} whose box covers more of the picture than this - usually a misread up close. Blank = no limit.`, 0.01, 100, 1)}
          ${boxLimitField('Min Width ÷ Height', 'zone-rule-min-aspect', key, rule.min_aspect_ratio, `Ignore a ${lower} box narrower than this. A standing person is about 0.3-0.6, a car side-on 1.5-3. Blank = no limit.`, BOX_ASPECT_MIN, BOX_ASPECT_MAX, 0.05)}
          ${boxLimitField('Max Width ÷ Height', 'zone-rule-max-aspect', key, rule.max_aspect_ratio, `Ignore a ${lower} box wider than this, such as a "person" lying flat across the frame. Blank = no limit.`, BOX_ASPECT_MIN, BOX_ASPECT_MAX, 0.05)}
          <p class="muted zone-object-limits-hint">Boxes outside these limits still show on the live view but never alert or record for this rule.</p>
        </div>
      </div>`;
  }).join('');
}

function percentValue(fraction) {
  return fraction == null ? '' : Number((fraction * 100).toFixed(4));
}

function boxLimitField(label, attr, key, value, title, min, max, step) {
  return `<label class="sound-rule-field" title="${escapeHtml(title)}">
            <span>${escapeHtml(label)}</span>
            <input type="number" data-${attr}="${key}" min="${min}" max="${max}" step="${step}" value="${escapeHtml(value ?? '')}" placeholder="No limit" />
          </label>`;
}

// Motion card for a zone, rendered under the detection table like the
// behavioural cards (tripwire, loitering, ...). The head carries the Detect
// toggle; the enabled body holds the "Trigger when X% of this area moves"
// preset, the Record toggle, and an expandable "Custom trigger" row with the
// exact percentage and "Must last" checks. Live movement is shown by the
// per-zone meters on the Live page, not here.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderMotionCard(zone, zoneIndex) {
  const rule = motionRuleOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  const trigger = effectiveMotionTrigger(rule);
  const preset = motionTriggerPreset(trigger);
  const presetOptions = MOTION_TRIGGER_PRESETS.map((item) => (
    `<option value="${item.value}"${preset?.value === item.value ? ' selected' : ''}>${escapeHtml(item.label)} · ${formatMotionShare(item.value)}</option>`
  )).join('');
  const customLabel = preset ? 'Custom…' : `Custom · ${formatMotionShare(trigger)}`;
  const cycles = motionConfirmCycles(rule);
  const cycleOptions = [1, 2, 3].map((count) => (
    `<option value="${count}"${cycles === count ? ' selected' : ''}>${count} ${count === 1 ? 'Check' : 'Checks'}</option>`
  )).join('') + (cycles > 3 ? `<option value="${cycles}" selected>${cycles} Checks</option>` : '');
  const body = enabled ? `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Trigger At</span>
          <select class="zone-motion-trigger" data-zone-motion-trigger="${zoneIndex}" title="Trigger when this much of the area moves. Smaller = more sensitive." aria-label="Motion trigger for this area">${presetOptions}<option value="custom"${preset ? '' : ' selected'}>${escapeHtml(customLabel)}</option></select>
        </label>
        ${tripwireToggleField('Record', `data-zone-motion-record="${zoneIndex}"`, (rule?.record_on_detect) !== false, 'Record a clip when motion is detected in this area')}
        ${detectWindowFields(rule, `${zoneIndex}:${zone.object_rules.indexOf(rule)}`, 'motion')}
      </div>
      <button class="zone-rule-advanced-toggle" type="button" data-zone-motion-advanced-toggle="${zoneIndex}" title="Custom trigger and how long motion must last" aria-label="Custom trigger and how long motion must last" aria-expanded="false">${ICONS.cog}<span>Custom Trigger</span></button>
      <div class="zone-rule-advanced" data-zone-motion-advanced-for="${zoneIndex}" hidden>
        <label class="sound-rule-field" title="The share of this area's pixels that must change for motion to count. Use the zone meter's ten-minute peak on the Live page as a guide: set the trigger just above it.">
          <span>Trigger At (% of Area)</span>
          <input type="number" data-zone-motion-trigger-custom="${zoneIndex}" value="${escapeHtml(Number((trigger * 100).toFixed(3)))}" min="${MOTION_TRIGGER_MIN * 100}" max="${MOTION_TRIGGER_MAX * 100}" step="0.1" />
        </label>
        <label class="sound-rule-field" title="How many motion checks in a row must see movement above the trigger before it counts. More checks ignore brief flickers (headlights, a bug on the lens) but react a moment later.">
          <span>Must Last</span>
          <select data-zone-motion-cycles="${zoneIndex}">${cycleOptions}</select>
        </label>
      </div>
    </div>` : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to trigger when this area of the footage moves.</p>';
  return `
    <div class="zone-tripwire-card zone-card--overlay${enabled ? ' is-enabled' : ''}" data-zone-card-label="motion" data-zone-motion-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">⟳</span><strong>Motion</strong><span class="muted zone-tripwire-sub">Trigger when this area moves</span></div>
        ${ruleToggleCell(`data-zone-motion-toggle="${zoneIndex}"`, enabled, 'Enable or disable motion detection in this area', false)}
      </div>
      ${body}
    </div>`;
}

// Face card for a zone, rendered under the detection table like the motion
// card. A camera with at least one enabled Face rule scopes ALL face
// processing to those zones -- faces detected elsewhere are dropped before
// recognition runs.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderFaceCard(zone, zoneIndex) {
  const rule = faceRuleOf(zone);
  const enabled = Boolean(rule && rule.enabled !== false);
  const conf = rule?.min_confidence ?? 0.45;
  const body = enabled ? `
    <div class="zone-tripwire-body">
      <div class="zone-rule-grid">
        <label class="sound-rule-field">
          <span>Face Confidence</span>
          <input type="number" data-zone-face-confidence="${zoneIndex}" min="0" max="1" step="0.05" value="${escapeHtml(conf)}" title="Only faces with at least this confidence are processed in this area (0-1). Faces detected outside Face-enabled areas are ignored entirely." />
        </label>
        ${tripwireToggleField('Record', `data-zone-face-record="${zoneIndex}"`, (rule?.record_on_detect) !== false, 'Record a clip when a face is detected in this area')}
        ${detectWindowFields(rule, `${zoneIndex}:${zone.object_rules.indexOf(rule)}`, 'faces')}
      </div>
    </div>` : '<p class="muted tripwire-hint tripwire-hint-off">Turn this on to detect and recognize faces in this area.</p>';
  return `
    <div class="zone-tripwire-card zone-card--overlay${enabled ? ' is-enabled' : ''}" data-zone-card-label="face" data-zone-face-for="${zoneIndex}">
      <div class="zone-tripwire-head">
        <div class="zone-tripwire-title"><span class="zone-rule-icon" aria-hidden="true">👤</span><strong>Face</strong><span class="muted zone-tripwire-sub">Detect and recognize faces in this area</span></div>
        ${ruleToggleCell(`data-zone-face-toggle="${zoneIndex}"`, enabled, 'Enable or disable face detection in this area', false)}
      </div>
      ${body}
    </div>`;
}

// ---- web/zone_rule_bindings.js ----
// The card binders for the Zones page, split out of web/zones.js: the event
// wiring for every per-area rule card - object classes, motion, face, line
// crossing, co-presence, loitering, AI tag alerts, unusual time and the
// activity spike - plus bindObjectRuleControls, which the renderer calls.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_detection_cards.js and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs).
// It shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// Each binder finds its card by the data attributes that
// web/zone_detection_cards.js (object, motion, face) and
// web/zone_rule_cards.js (line crossing, co-presence, loitering, AI tags,
// time, activity) build. A rename on either side drops the handler instead
// of throwing, so the card looks fine but does nothing. Every change marks
// the page unsaved and re-renders through renderZones or
// renderObjectDetectionRules in web/zone_rules_panel.js.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindObjectRuleControls() {
  document.querySelectorAll('[data-add-zone-rule]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = select.value;
      if (!label) return;
      const zones = cameraDetection().zones;
      const zone = zones[Number(select.dataset.addZoneRule)];
      zone.object_rules = normalizeObjectRules(zone);
      zone.object_rules.push({ ...defaultObjectRule(label), id: `${label}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}` });
      zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((rule) => rule.label);
      renderZones();
      markZoneUnsaved();
    });
  });
  bindMotionControls();
  bindFaceControls();
  bindTripwireControls();
  bindCoPresenceControls();
  bindLoiterControls();
  bindTimeControls();
  bindActivityControls();
  bindAiTagsControls();
  document.querySelectorAll('[data-delete-zone-rule]').forEach((button) => {
    button.addEventListener('click', () => {
      const zones = cameraDetection().zones;
      const { zoneIndex, ruleIndex } = parseZoneRuleKey(button.dataset.deleteZoneRule);
      const removedRule = zones[zoneIndex]?.object_rules?.[ruleIndex];
      if (!removedRule) return;
      const displayLabel = titleCase(removedRule.label || '');
      const enabledFlip = [];
      if (removedRule.enabled !== false) enabledFlip.push('detection');
      if (removedRule.record_on_detect !== false) enabledFlip.push('recording');
      if (removedRule.email_enabled === true) enabledFlip.push('email alerts');
      if (removedRule.push_enabled === true) enabledFlip.push('push notifications');
      const activeHint = enabledFlip.length
        ? ` This rule currently has ${enabledFlip.join(' and ')} enabled.`
        : '';
      if (!window.confirm(`Delete the ${displayLabel} rule from this zone?${activeHint}`)) return;
      expandedZoneRules.delete(button.dataset.deleteZoneRule);
      const removedLabel = String(removedRule.label || '').trim().toLowerCase();
      zones[zoneIndex].object_rules.splice(ruleIndex, 1);
      if (removedLabel === 'motion') {
        // Keep the derived flag consistent before the next renderZones().
        zones[zoneIndex].monitor_motion = false;
      }
      zones[zoneIndex].object_labels = zones[zoneIndex].object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((r) => r.label);
      renderZones();
      markZoneUnsaved();
    });
  });
  bindRuleFields();
}

// Motion card controls are limited to the trigger (preset or custom %), how
// long motion must last, and the Record toggle. Alert delivery,
// schedules, and cooldowns are edited on Alerts. Data attributes carry the
// bare zone index; the motion rule itself is looked up by label so reordering
// object rules never breaks these bindings.
function bindMotionControls() {
  document.querySelectorAll('[data-zone-motion-toggle]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = cameraDetection().zones[Number(cb.dataset.zoneMotionToggle)];
      if (!zone) return;
      const rule = motionRuleOf(zone);
      if (cb.checked) ensureMotionRule(zone).enabled = true;
      else if (rule) rule.enabled = false;
      // Keep the derived flag in sync immediately; normalizeZone() also
      // derives it from the enabled motion rule on every render/save.
      zone.monitor_motion = cb.checked;
      zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((r) => r.label);
      // Re-render so the sensitivity/gate body appears or collapses with the toggle.
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = motionRuleOf(cameraDetection().zones[Number(cb.dataset.zoneMotionRecord)]);
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      markZoneUnsaved();
    });
  });
  // Trigger preset: picking one stores it; "Custom" opens the Advanced row
  // so the percentage can be typed.
  document.querySelectorAll('[data-zone-motion-trigger]').forEach((select) => {
    select.addEventListener('change', () => {
      const zoneIndex = Number(select.dataset.zoneMotionTrigger);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      if (select.value === 'custom') {
        setMotionTrigger(rule, effectiveMotionTrigger(rule));
        const row = document.querySelector(`[data-zone-motion-advanced-for="${zoneIndex}"]`);
        row?.removeAttribute('hidden');
        document.querySelector(`[data-zone-motion-advanced-toggle="${zoneIndex}"]`)?.setAttribute('aria-expanded', 'true');
        document.querySelector(`[data-zone-motion-trigger-custom="${zoneIndex}"]`)?.focus();
      } else {
        setMotionTrigger(rule, Number(select.value));
        const custom = document.querySelector(`[data-zone-motion-trigger-custom="${zoneIndex}"]`);
        if (custom) custom.value = Number((rule.trigger_fraction * 100).toFixed(3));
      }
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-trigger-custom]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const zoneIndex = Number(inp.dataset.zoneMotionTriggerCustom);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      const percent = Number(inp.value);
      setMotionTrigger(rule, Number.isFinite(percent) ? percent / 100 : DEFAULT_MOTION_TRIGGER);
      inp.value = Number((rule.trigger_fraction * 100).toFixed(3));
      const select = document.querySelector(`[data-zone-motion-trigger="${zoneIndex}"]`);
      if (select) {
        const preset = motionTriggerPreset(rule.trigger_fraction);
        select.value = preset ? String(preset.value) : 'custom';
        const customOption = select.querySelector('option[value="custom"]');
        if (customOption) customOption.textContent = preset ? 'Custom...' : `Custom · ${formatMotionShare(rule.trigger_fraction)}`;
      }
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-cycles]').forEach((select) => {
    select.addEventListener('change', () => {
      const zoneIndex = Number(select.dataset.zoneMotionCycles);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      rule.confirm_cycles = motionConfirmCycles({ confirm_cycles: select.value });
      markZoneUnsaved();
    });
  });
  // "Advanced" expander per motion row: toggles the hidden gate/scale row.
  document.querySelectorAll('[data-zone-motion-advanced-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const row = document.querySelector(`[data-zone-motion-advanced-for="${btn.dataset.zoneMotionAdvancedToggle}"]`);
      if (!row) return;
      const show = row.hasAttribute('hidden');
      if (show) row.removeAttribute('hidden'); else row.setAttribute('hidden', '');
      btn.setAttribute('aria-expanded', String(show));
      btn.classList.toggle('is-open', show);
    });
  });
}


// Face-card bindings edit face detection scope, sensitivity, and the Record
// toggle. Alert delivery, schedules, and cooldowns are edited on Alerts.
function bindFaceControls() {
  document.querySelectorAll('[data-zone-face-toggle]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = cameraDetection().zones[Number(cb.dataset.zoneFaceToggle)];
      if (!zone) return;
      if (cb.checked) ensureFaceRule(zone).enabled = true;
      else {
        const rule = faceRuleOf(zone);
        if (rule) rule.enabled = false;
      }
      // Re-render so the confidence body appears or collapses with the toggle.
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-face-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = faceRuleOf(cameraDetection().zones[Number(cb.dataset.zoneFaceRecord)]);
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-face-confidence]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = faceRuleOf(cameraDetection().zones[Number(inp.dataset.zoneFaceConfidence)]);
      if (!rule) return;
      rule.min_confidence = clamp(Number(inp.value || 0.45), 0, 1);
      inp.value = rule.min_confidence;
      markZoneUnsaved();
    });
  });
}

// Line-crossing (tripwire) card bindings. The enable toggle, direction, and
// label edits re-render (so the canvas line/arrow and the card body update
// together); the text/number inputs mutate in place without a re-render so an
// open field keeps focus while typing. The tripwire itself is looked up by
// zone, mirroring the motion/face card pattern.
function bindTripwireControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-tripwire-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.tripwireEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.tripwireEnabled);
      if (cb.checked) {
        ensureTripwire(zone);
        liveEls.status.textContent = 'Line added - drag its two dots on the footage to position it, then Save Zones.';
      } else if (tripwireOf(zone)) {
        zone.tripwire.enabled = false;
      }
      renderZones();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-direction-set]').forEach((button) => {
    button.addEventListener('click', () => {
      const group = button.closest('[data-tripwire-direction-for]');
      const zone = group ? zoneAt(group.dataset.tripwireDirectionFor) : null;
      const wire = zone && tripwireOf(zone);
      if (!wire) return;
      wire.direction = button.dataset.tripwireDirectionSet;
      selectedZoneIndex = Number(group.dataset.tripwireDirectionFor);
      renderZones();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const wire = tripwireOf(zoneAt(select.dataset.tripwireLabelAdd));
      if (!wire) return;
      wire.labels = Array.isArray(wire.labels) ? wire.labels : [];
      if (!wire.labels.includes(label)) wire.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.tripwireLabelRemove).split(':').map(Number);
      const wire = tripwireOf(zoneAt(zoneIndex));
      if (!wire || !Array.isArray(wire.labels)) return;
      wire.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const wire = tripwireOf(zoneAt(inp.dataset.tripwireName));
      if (!wire) return;
      wire.name = inp.value;
      markZoneUnsaved();
    });
  });

  // Record is the only delivery-adjacent toggle kept on the Zones card
  // (recording is a detection concern, like the object/sound rows); email,
  // push, recipients and quiet-hours are configured on the Alerts page.
  document.querySelectorAll('[data-tripwire-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const wire = tripwireOf(zoneAt(cb.dataset.tripwireRecord));
      if (!wire) return;
      wire.record_on_detect = cb.checked;
      // Flip the pill's On/Off label live without a full re-render.
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Co-presence card bindings. Enable and label edits re-render (so both lists
// and their pickers update) while text/number inputs mutate in place to keep
// focus; delivery lives on the Alerts page.
function bindCoPresenceControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-co-presence-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.coPresenceEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.coPresenceEnabled);
      if (cb.checked) {
        ensureCoPresence(zone);
        liveEls.status.textContent = 'Co-presence enabled - pick the objects that must be seen together, then Save Zones and set email / push on the Alerts page.';
      } else if (coPresenceOf(zone)) {
        zone.co_presence.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const [zoneIndex, field] = String(select.dataset.coPresenceAdd).split(':');
      const rule = coPresenceOf(zoneAt(zoneIndex));
      if (!rule || (field !== 'all_of' && field !== 'any_of')) return;
      rule[field] = Array.isArray(rule[field]) ? rule[field] : [];
      if (!rule[field].includes(label)) rule[field].push(label);
      // A label is either required or an alternative, never both.
      const other = field === 'all_of' ? 'any_of' : 'all_of';
      rule[other] = (Array.isArray(rule[other]) ? rule[other] : []).filter((entry) => entry !== label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, field, labelIndex] = String(button.dataset.coPresenceRemove).split(':');
      const rule = coPresenceOf(zoneAt(zoneIndex));
      if (!rule || (field !== 'all_of' && field !== 'any_of') || !Array.isArray(rule[field])) return;
      rule[field].splice(Number(labelIndex), 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = coPresenceOf(zoneAt(inp.dataset.coPresenceName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-window]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = coPresenceOf(zoneAt(inp.dataset.coPresenceWindow));
      if (!rule) return;
      const value = Math.max(1, Math.min(300, Number.parseInt(inp.value, 10) || 15));
      rule.window_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = coPresenceOf(zoneAt(cb.dataset.coPresenceRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Loitering card bindings. Like the tripwire card, the enable toggle and label
// edits re-render (so the card body updates) while the text/number inputs
// mutate in place to keep focus; delivery lives on the Alerts page.
// AI tag alert card bindings, mirroring the loiter card: enable and tag
// edits re-render; name/match/cooldown mutate in place; delivery on Alerts.
function bindAiTagsControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-ai-tags-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.aiTagsEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.aiTagsEnabled);
      if (cb.checked) {
        ensureAiTags(zone);
        liveEls.status.textContent = 'AI Tag Alert enabled - add what to watch for, then Save Zones and set email / push on the Alerts page.';
      } else if (aiTagsOf(zone)) {
        zone.ai_tags.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-add]').forEach((inp) => {
    const add = () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsAdd));
      if (!rule) return;
      rule.tags = Array.isArray(rule.tags) ? rule.tags : [];
      let added = false;
      inp.value.split(',').map(normalizeAiTagInput).forEach((tag) => {
        if (tag && tag.length <= 30 && tag.split(' ').length <= 3 && /^[a-z][a-z0-9\- ]+$/.test(tag) && !rule.tags.includes(tag)) {
          rule.tags.push(tag);
          added = true;
        }
      });
      if (!added) return;
      renderObjectDetectionRules();
      markZoneUnsaved();
    };
    inp.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        add();
      }
    });
    inp.addEventListener('change', add);
  });

  document.querySelectorAll('[data-ai-tags-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, tagIndex] = String(button.dataset.aiTagsRemove).split(':').map(Number);
      const rule = aiTagsOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.tags)) return;
      rule.tags.splice(tagIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-match]').forEach((select) => {
    select.addEventListener('change', () => {
      const rule = aiTagsOf(zoneAt(select.dataset.aiTagsMatch));
      if (!rule) return;
      rule.match = select.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-cooldown]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsCooldown));
      if (!rule) return;
      const value = Math.max(0, Math.min(86400, Number.parseInt(inp.value, 10) || 0));
      rule.cooldown_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });
}

function bindLoiterControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-loiter-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.loiterEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.loiterEnabled);
      if (cb.checked) {
        ensureLoiter(zone);
        liveEls.status.textContent = 'Loitering enabled - it will learn this area\'s normal dwell, then Save Zones.';
      } else if (loiterOf(zone)) {
        zone.loiter.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = loiterOf(zoneAt(select.dataset.loiterLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.loiterLabelRemove).split(':').map(Number);
      const rule = loiterOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-min-dwell]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterMinDwell));
      if (!rule) return;
      const value = Math.max(1, Number.parseInt(inp.value, 10) || 1);
      rule.min_dwell_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-sensitivity]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterSensitivity));
      if (!rule) return;
      const raw = Number(inp.value);
      const value = Number.isFinite(raw) ? Math.max(0, Math.min(10, raw)) : 3;
      rule.sensitivity = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(cb.dataset.loiterRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Unusual time-of-day card bindings, mirroring the loiter card: enable + label
// edits re-render; text/number inputs mutate in place; delivery on Alerts.
function bindTimeControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-time-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.timeEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.timeEnabled);
      if (cb.checked) {
        ensureTime(zone);
        liveEls.status.textContent = 'Unusual Time enabled - it will learn this area\'s normal hours (about a week), then Save Zones.';
      } else if (timeOf(zone)) {
        zone.time_of_day.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = timeOf(zoneAt(select.dataset.timeLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.timeLabelRemove).split(':').map(Number);
      const rule = timeOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = timeOf(zoneAt(inp.dataset.timeName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-threshold]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = timeOf(zoneAt(inp.dataset.timeThreshold));
      if (!rule) return;
      // Shown as a percentage; stored as a 0..1 fraction.
      const percent = Number(inp.value);
      const clamped = Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 15;
      rule.threshold = Math.round(clamped) / 100;
      inp.value = Math.round(clamped);
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = timeOf(zoneAt(cb.dataset.timeRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Activity-spike card bindings, mirroring the loiter card.
function bindActivityControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-activity-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.activityEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.activityEnabled);
      if (cb.checked) {
        ensureActivity(zone);
        liveEls.status.textContent = 'Activity Spike enabled - it will learn how busy this area normally is (about a week), then Save Zones.';
      } else if (activityOf(zone)) {
        zone.activity_spike.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = activityOf(zoneAt(select.dataset.activityLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.activityLabelRemove).split(':').map(Number);
      const rule = activityOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = activityOf(zoneAt(inp.dataset.activityName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-min-count]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = activityOf(zoneAt(inp.dataset.activityMinCount));
      if (!rule) return;
      const value = Math.max(1, Number.parseInt(inp.value, 10) || 1);
      rule.min_count = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-sensitivity]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = activityOf(zoneAt(inp.dataset.activitySensitivity));
      if (!rule) return;
      const raw = Number(inp.value);
      const value = Number.isFinite(raw) ? Math.max(0, Math.min(10, raw)) : 3;
      rule.sensitivity = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = activityOf(zoneAt(cb.dataset.activityRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// ---- web/zone_geometry.js ----
// The zone polygon shape helpers for the Zones page, split out of
// web/zones.js: the full-frame test and its four corner points, the
// in-session undo of a shape conversion (remember, restore, Ctrl+Z), the
// rectangle-to-points fallback and the stored x/y/width/height bounds.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_cards.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// isFullFrameZone, convertZoneToFullFrame, restorePreviousZoneShape,
// undoLastShapeConversion and updateZoneBounds are called from
// web/zone_row_bindings.js (the zone rows and Shape toggle), from
// web/zone_page_events.js (the Ctrl+Z handler) and from web/zone_list.js and
// web/zone_canvas_markup.js when they render. The
// undo state never reaches the saved JSON: it lives on non-enumerable
// properties, and the backend rebuilds zones from a fixed key set.

// A "full frame" zone is just a polygon whose points are the four corners of
// the camera frame. Detected by shape rather than a stored flag so a rectangle
// reshaped back to the frame corners reads as full frame again, and any drag of
// a corner or an added vertex naturally flips it back to a polygon.
const FULL_FRAME_POINTS = [
  { x: 0, y: 0 },
  { x: 1, y: 0 },
  { x: 1, y: 1 },
  { x: 0, y: 1 },
];

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function isFullFrameZone(zone) {
  const points = zone?.points;
  if (!Array.isArray(points) || points.length !== FULL_FRAME_POINTS.length) return false;
  return points.every((point, index) => {
    const corner = FULL_FRAME_POINTS[index];
    return Math.abs(point.x - corner.x) < 0.001 && Math.abs(point.y - corner.y) < 0.001;
  });
}

// Remember the shape a zone had before it was converted to full frame so the
// conversion can be undone in-session. Stored as non-enumerable properties so
// they never leak into the saved JSON payload (the backend rebuilds zones with
// a fixed key set anyway, so they can never persist). `_convertedSeq` is a
// monotonic sequence used by Ctrl+Z to undo the most recent conversion when
// several zones have one pending.
let shapeUndoSeq = 0;

function rememberZoneShape(zone, points) {
  Object.defineProperty(zone, '_previousPoints', {
    value: points.map((point) => ({ ...point })),
    enumerable: false,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(zone, '_convertedSeq', {
    value: ++shapeUndoSeq,
    enumerable: false,
    configurable: true,
    writable: true,
  });
}

function clearRememberedShape(zone) {
  delete zone._previousPoints;
  delete zone._convertedSeq;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function convertZoneToFullFrame(zone) {
  rememberZoneShape(zone, zone.points);
  zone.points = FULL_FRAME_POINTS.map((point) => ({ ...point }));
  normalizeZone(zone);
}

// Restore the shape a zone had before its most recent shape-replacing
// conversion. Returns true when a previous shape existed and was restored.
function undoZoneShape(zone) {
  const points = zone?._previousPoints;
  if (!Array.isArray(points) || points.length < 3) return false;
  zone.points = points.map((point) => ({ ...point }));
  clearRememberedShape(zone);
  normalizeZone(zone);
  return true;
}

// Shared by the Shape toggle's "Polygon" option and the per-zone Undo button:
// bring back the pre-conversion shape, or select the zone for reshaping when
// there was none (every zone already has editable corner points - it only
// changes shape once a corner is dragged or a vertex added).
function restorePreviousZoneShape(index) {
  const zones = cameraDetection().zones;
  const zone = zones[index];
  if (!zone || !undoZoneShape(zone)) return false;
  selectedZoneIndex = index;
  renderZones();
  refreshFrame();
  markZoneUnsaved();
  liveEls.status.textContent = 'Previous shape restored - click Save Zones to apply.';
  return true;
}

// Ctrl+Z support: undo the most recent shape-replacing conversion across all
// zones, in reverse conversion order. Returns true when something was undone.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function undoLastShapeConversion() {
  const zones = cameraDetection().zones;
  let targetIndex = -1;
  let latestSeq = 0;
  zones.forEach((zone, index) => {
    const seq = Number(zone?._convertedSeq) || 0;
    if (seq > latestSeq) {
      latestSeq = seq;
      targetIndex = index;
    }
  });
  if (targetIndex < 0) return false;
  return restorePreviousZoneShape(targetIndex);
}

function rectanglePoints(zone) {
  const x = clamp(Number(zone.x) || 0);
  const y = clamp(Number(zone.y) || 0);
  const width = clamp(Number(zone.width) || 0.01, 0.01, 1 - x);
  const height = clamp(Number(zone.height) || 0.01, 0.01, 1 - y);
  return [
    { x, y },
    { x: x + width, y },
    { x: x + width, y: y + height },
    { x, y: y + height },
  ];
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateZoneBounds(zone) {
  const points = zone.points || rectanglePoints(zone);
  const xs = points.map((point) => point.x);
  const ys = points.map((point) => point.y);
  const left = Math.min(...xs);
  const top = Math.min(...ys);
  const right = Math.max(...xs);
  const bottom = Math.max(...ys);
  zone.x = roundCoord(left);
  zone.y = roundCoord(top);
  zone.width = roundCoord(Math.max(0.01, right - left));
  zone.height = roundCoord(Math.max(0.01, bottom - top));
}

// ---- web/zone_normalize.js ----
// Zone normalization for the Zones page, split out of web/zones.js: one
// zone in, the same zone with its points, rule list, derived motion and face
// flags, optional tripwire, co-presence, loiter, time and activity rules and
// its bounds brought to the shape the backend stores.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_helpers.js and web/zone_geometry.js, and before
// web/zone_list.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its
// names through the page globals, exactly as before the split. Those names
// are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// normalizeZone runs before every save and after every shape edit, from the
// canvas script, the shape helpers and the zone list. An optional rule that
// normalizes away is deleted, not set to null, so a zone without one keeps
// its canonical shape.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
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

// ---- web/zone_frame_view.js ----
// The camera-frame and overlay view helpers for the Zones page, split out of
// web/zones.js: the visible image rectangle inside the frame (letterboxing
// included), the overlay position and size, the area counter beside the zone
// list, and the selected-row and selected-shape classes.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_geometry.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// syncZoneOverlayToImage and updateZonesStats run on every render (from
// web/zone_list.js), on window resize and after a camera refresh in web/live.js.
// updateSelectionStyles runs from the zone row bindings in
// web/zone_row_bindings.js. The helpers read liveEls at call time only, so the
// load order does not matter for them.

function visibleImageRect() {
  const frameRect = liveEls.frame.getBoundingClientRect();
  const naturalWidth = liveEls.frame.naturalWidth || selectedCamera?.width || 16;
  const naturalHeight = liveEls.frame.naturalHeight || selectedCamera?.height || 9;
  const imageRatio = naturalWidth / naturalHeight;
  const frameRatio = frameRect.width / frameRect.height;
  let width = frameRect.width;
  let height = frameRect.height;
  let left = frameRect.left;
  let top = frameRect.top;
  if (frameRatio > imageRatio) {
    width = height * imageRatio;
    left += (frameRect.width - width) / 2;
  } else {
    height = width / imageRatio;
    top += (frameRect.height - height) / 2;
  }
  return { left, top, width, height };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function syncZoneOverlayToImage() {
  if (!liveEls.zoneOverlay || !liveEls.frameWrap || !liveEls.frame) return;
  const wrapRect = liveEls.frameWrap.getBoundingClientRect();
  const imageRect = visibleImageRect();
  liveEls.zoneOverlay.style.left = `${imageRect.left - wrapRect.left}px`;
  liveEls.zoneOverlay.style.top = `${imageRect.top - wrapRect.top}px`;
  liveEls.zoneOverlay.style.width = `${imageRect.width}px`;
  liveEls.zoneOverlay.style.height = `${imageRect.height}px`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateZonesStats() {
  if (!selectedCamera) return;
  const detection = cameraDetection();
  const zones = detection.zones || [];
  // The "N areas" label beside the zone list is the only counter the page has;
  // the old stat cards (zone count, rule count, camera name) are gone from
  // zones.html, so their lookups were dead hooks writing nowhere.
  const zonesListCount = document.getElementById('zonesListCount');
  if (zonesListCount) {
    zonesListCount.textContent = `${zones.length} area${zones.length === 1 ? '' : 's'}`;
  }
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateSelectionStyles() {
  liveEls.zoneOverlay?.querySelectorAll('.monitor-zone-polygon, .zone-label, .zone-ignore-area').forEach((element) => {
    element.classList.toggle('selected', Number(element.dataset.zoneIndex) === selectedZoneIndex);
  });
  liveEls.zoneList?.querySelectorAll('[data-select-zone]').forEach((row) => {
    row.classList.toggle('selected', Number(row.dataset.selectZone) === selectedZoneIndex);
  });
}

// ---- web/zone_rules_panel.js ----
// The per-area rules panel for the Zones page, split out of web/zones.js:
// for every area, the header with its name and Add Object picker, and the
// card list built by the card renderers.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_detection_cards.js and web/zone_rule_bindings.js, and before
// web/zone_list.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its
// names through the page globals, exactly as before the split. Those names
// are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// The panel is rebuilt on every change: web/zone_list.js calls it after the
// zone rows, and the card binders in web/zone_rule_bindings.js call it when
// a card is added, removed or toggled. It ends by colouring the cards and
// wiring the new nodes, so a rename of the data hooks it builds breaks the
// binders instead of throwing.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderObjectDetectionRules() {
  const container = document.getElementById('objectDetectionRules');
  if (!container) return;
  if (!selectedCamera) { container.innerHTML = ''; return; }
  const zones = cameraDetection().zones;
  if (!zones.length) {
    container.innerHTML = '<p class="muted empty-message">No Zone Areas configured. Draw an area above first.</p>';
    return;
  }
  container.innerHTML = zones.map((zone, zoneIndex) => {
    zone.object_rules = normalizeObjectRules(zone);
    const zoneName = escapeHtml(zone.name || `Zone ${zoneIndex + 1}`);
    const addOptions = objectRuleOptions('');
    // One card list per area: object classes first (each with its own colour),
    // then Motion, Face, Line Crossing and the behavioural cards - all sharing
    // the same card shape.
    return `
      <div class="zone-object-rules" data-zone-rules-for="${zoneIndex}">
        <div class="zone-rules-header">
          <div class="zone-name-card"><span class="zone-name-kicker">Area</span><strong>${zoneName}</strong></div>
          <label class="zone-rule-add">
            <span class="zone-rule-add-label">Add Object</span>
            <select data-add-zone-rule="${zoneIndex}" class="rule-add-select" aria-label="Add an object to ${zoneName}">${addOptions}</select>
          </label>
        </div>
        ${renderObjectRules(zone, zoneIndex)}
        ${renderMotionCard(zone, zoneIndex)}
        ${renderFaceCard(zone, zoneIndex)}
        ${renderTripwireCard(zone, zoneIndex)}
        ${renderCoPresenceCard(zone, zoneIndex)}
        ${renderLoiterCard(zone, zoneIndex)}
        ${renderTimeCard(zone, zoneIndex)}
        ${renderActivityCard(zone, zoneIndex)}
        ${renderAiTagsCard(zone, zoneIndex)}
      </div>`;
  }).join('');
  applyZoneCardColors(container);
  bindObjectRuleControls();
}

// ---- web/zone_row_bindings.js ----
// The event wiring for the zone rows on the Zones page, split out of
// web/zones.js: the name field, the enabled checkbox, the ignore area
// remove buttons, the per-area Save button, the full frame and polygon
// shape switch, Undo, Delete, and the row click that selects an area.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rules_panel.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// bindZoneControls runs after every render of the zone rows: web/zone_list.js
// calls it right after it writes the rows into the page. It only wires nodes it
// finds, so calling it twice on one render is safe, and the handlers read the
// zone array at click time.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindZoneControls(zones) {
  document.querySelectorAll('[data-zone-name]').forEach((input) => {
    input.addEventListener('focus', () => { selectedZoneIndex = Number(input.dataset.zoneName); updateSelectionStyles(); });
    input.addEventListener('input', () => {
      const index = Number(input.dataset.zoneName);
      zones[index].name = input.value;
      const label = liveEls.zoneOverlay.querySelector(`.zone-label[data-zone-index="${index}"]`);
      const nameSpan = label?.querySelector('.zone-label-name');
      if (nameSpan) nameSpan.textContent = input.value || `Zone ${index + 1}`;
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-enabled]').forEach((checkbox) => {
    checkbox.addEventListener('change', () => {
      const index = Number(checkbox.dataset.zoneEnabled);
      selectedZoneIndex = index;
      zones[index].enabled = checkbox.checked;
      renderZones();
      refreshFrame();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-remove-ignore-area]').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      const [zoneIndex, areaIndex] = button.dataset.removeIgnoreArea.split(':').map(Number);
      const areas = zoneIgnoreAreas(zones[zoneIndex]);
      areas.splice(areaIndex, 1);
      if (!areas.length) delete zones[zoneIndex].ignore_areas;
      selectedZoneIndex = zoneIndex;
      renderZones();
      markZoneUnsaved();
    });
  });
  // Per-area Save: same operation as the footer/header Save buttons - the whole
  // camera's zone config is persisted at once.
  document.querySelectorAll('[data-save-zone]').forEach((button) => {
    button.addEventListener('click', () => saveZones());
  });
  // Switch an existing zone between the full frame and a custom polygon shape.
  // Converting to full frame applies immediately with NO confirm dialog: the
  // previous shape is remembered first, so the Undo button and the Polygon
  // option can always bring it back. "Softer" selections just ready the zone
  // for reshaping, which every zone supports via its corner dots and mid-edge
  // + handles.
  document.querySelectorAll('[data-zone-shape]').forEach((button) => {
    button.addEventListener('click', () => {
      const index = Number(button.dataset.zoneShape);
      const zone = zones[index];
      if (!zone) return;
      const mode = button.dataset.zoneShapeMode;
      if (mode === 'full' && !isFullFrameZone(zone)) {
        convertZoneToFullFrame(zone);
        selectedZoneIndex = index;
        renderZones();
        refreshFrame();
        markZoneUnsaved();
        liveEls.status.textContent = 'Zone converted to full frame - click Save Zones to apply.';
      } else if (mode === 'polygon' && isFullFrameZone(zone)) {
        // Restore the pre-conversion shape when one is remembered, otherwise
        // just select the zone so its reshape handles appear.
        if (!restorePreviousZoneShape(index)) {
          selectedZoneIndex = index;
          renderZones();
          liveEls.status.textContent = 'Drag a corner dot or click a mid-edge "+" to reshape this zone.';
        }
      }
    });
  });
  document.querySelectorAll('[data-undo-zone-shape]').forEach((button) => {
    button.addEventListener('click', () => {
      restorePreviousZoneShape(Number(button.dataset.undoZoneShape));
    });
  });
  document.querySelectorAll('[data-delete-zone]').forEach((button) => {
    button.addEventListener('click', () => {
      const index = Number(button.dataset.deleteZone);
      const zone = zones[index];
      const ruleCount = Array.isArray(zone?.object_rules) ? zone.object_rules.length : 0;
      const label = escapeHtml(zone?.name || `Zone ${index + 1}`);
      const ruleHint = ruleCount
        ? ` This zone has ${ruleCount} object rule${ruleCount === 1 ? '' : 's'} that will also be deleted.`
        : '';
      if (!window.confirm(`Delete the ${label} area?${ruleHint}`)) return;
      zones.splice(index, 1);
      selectedZoneIndex = null;
      renderZones();
      refreshFrame();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-select-zone]').forEach((row) => {
    row.addEventListener('click', (event) => {
      if (event.target.closest('input, select, button')) return;
      selectedZoneIndex = Number(row.dataset.selectZone);
      renderZones();
    });
  });
}

// ---- web/zone_rule_field_bindings.js ----
// The field bindings for the rule controls on the Zones page, split out of
// web/zones.js: the rule On and Record checkboxes, the Detect From and
// Detect Until selects, the min-confidence input, the Size and Shape number
// inputs, and the Size and Shape panel toggle.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_row_bindings.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// bindRuleFields runs after the rules panel is rendered, from the card
// binders in web/zone_rule_bindings.js. Every handler finds its rule through
// parseZoneRuleKey at change time, so a re-render never leaves it bound to a
// stale rule.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindRuleFields() {
  const checkboxBindings = [
    ['zoneRuleEnabled', 'enabled'],
    ['zoneRuleRecord', 'record_on_detect'],
  ];
  checkboxBindings.forEach(([datasetKey, ruleKey]) => {
    document.querySelectorAll(`input[type="checkbox"][data-${datasetKey.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`)}]`).forEach((cb) => {
      cb.addEventListener('change', () => {
        const { zoneIndex, rule } = parseZoneRuleKey(cb.dataset[datasetKey]);
        if (!rule) return;
        rule[ruleKey] = cb.checked;
        cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
        // Re-render so the row's On/Off pill and enabled styling update live.
        renderObjectDetectionRules();
        markZoneUnsaved();
      });
    });
  });
  document.querySelectorAll('select[data-zone-detect-window]').forEach((select) => {
    select.addEventListener('change', () => {
      const { rule } = parseZoneRuleKey(select.dataset.zoneDetectWindow);
      if (!rule) return;
      rule[select.dataset.windowField] = select.value || null;
      markZoneUnsaved();
    });
  });
  // Min-confidence control: number input with clamping (0.01-1).
  const MIN_CONF = 0.01;
  document.querySelectorAll('input[data-zone-rule-confidence-value]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const key = inp.dataset.zoneRuleConfidenceValue;
      const { zoneIndex, rule } = parseZoneRuleKey(key);
      if (!rule) return;
      const value = clamp(Number(inp.value) || MIN_CONF, MIN_CONF, 1);
      rule.min_confidence = value;
      inp.value = value;
      cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
      markZoneUnsaved();
    });
  });
  // Size & Shape limits: blank clears a limit; areas are typed as a percentage
  // of the frame and stored as a fraction.
  const percentToFraction = (value) => {
    const percent = optionalFraction(value, BOX_AREA_MIN * 100, BOX_AREA_MAX * 100);
    return percent == null ? null : Math.round(percent * 1e4) / 1e6;
  };
  const aspectValue = (value) => optionalFraction(value, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  const numberBindings = [
    ['zoneRuleMinArea', 'min_box_area', percentToFraction],
    ['zoneRuleMaxArea', 'max_box_area', percentToFraction],
    ['zoneRuleMinAspect', 'min_aspect_ratio', aspectValue],
    ['zoneRuleMaxAspect', 'max_aspect_ratio', aspectValue],
  ];
  // Note: ``max_confidence`` is intentionally not exposed in the GUI -- the
  // frontend always writes the 1.0 (no upper limit) default so rules keep
  // their legacy behavior. The backend still normalizes and honors the field
  // (and the AlertEngine gates on it) for any config that sets it via API.
  numberBindings.forEach(([datasetKey, ruleKey, transform]) => {
    document.querySelectorAll(`input[type="number"][data-${datasetKey.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`)}]`).forEach((inp) => {
      inp.addEventListener('change', () => {
        const { zoneIndex, rule } = parseZoneRuleKey(inp.dataset[datasetKey]);
        if (!rule) return;
        rule[ruleKey] = transform(inp.value);
        Object.assign(rule, objectBoxLimits(rule));
        cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
        // Show the clamped value and refresh the toggle's limit count in place
        // (a full re-render would steal focus while tabbing between fields).
        const shown = rule[ruleKey];
        inp.value = shown == null ? '' : (ruleKey.endsWith('_box_area') ? percentValue(shown) : shown);
        const badge = document.querySelector(`[data-zone-rule-limits-toggle="${inp.dataset[datasetKey]}"] .zone-rule-limits-count`);
        const count = objectBoxLimitCount(rule);
        if (badge) {
          badge.textContent = count;
          badge.hidden = !count;
        }
        markZoneUnsaved();
      });
    });
  });
  document.querySelectorAll('[data-zone-rule-limits-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const panel = document.querySelector(`[data-zone-rule-limits-for="${btn.dataset.zoneRuleLimitsToggle}"]`);
      if (!panel) return;
      const show = panel.hasAttribute('hidden');
      if (show) panel.removeAttribute('hidden'); else panel.setAttribute('hidden', '');
      btn.setAttribute('aria-expanded', String(show));
      btn.classList.toggle('is-open', show);
      if (show) openObjectLimitPanels.add(btn.dataset.limitsPanel); else openObjectLimitPanels.delete(btn.dataset.limitsPanel);
    });
  });
}

// ---- web/zone_save_state.js ----
// The save and unsaved state for the Zones page, split out of web/zones.js:
// the dirty flag, the unsaved banner, the per-area Save reveal, and the
// busy state that disables every Save control while a save is in flight.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_field_bindings.js and before web/zone_list.js and
// web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page
// globals, exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// markZoneUnsaved runs from every editing script on the page, and only does
// the DOM work on the first call, so a burst of edits costs one status
// write. web/zone_page_events.js reads the flag for the beforeunload guard
// and for Ctrl/Cmd+S, and saveZones calls markZoneSaved and setZoneSaving
// around its request.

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

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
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
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function setZoneSaving(saving) {
  document.querySelectorAll('#saveZonesBtnHeader, #saveZonesBtn, [data-save-zone]').forEach((btn) => {
    btn.disabled = saving;
  });
}

// ---- web/zone_save_path.js ----
// The save path for the Zones page, split out of web/zones.js: the rule key
// lookup every rule binder uses, and the save request itself.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_save_state.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// parseZoneRuleKey reads "zone:rule" and returns the live rule, so a binder
// never holds a stale copy. saveZones normalizes every zone, PUTs the camera,
// reloads the list and reports the result in the status line; a 401 redirect
// skips the UI updates. web/zone_page_events.js wires the Save buttons and
// web/zone_row_bindings.js the per-area one; both call it.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function parseZoneRuleKey(value) {
  const [zoneIndex, ruleIndex] = String(value).split(':').map((part) => Number.parseInt(part, 10));
  return { zoneIndex, ruleIndex, rule: cameraDetection().zones[zoneIndex]?.object_rules?.[ruleIndex] };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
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

// ---- web/zone_list.js ----
// The zone list on the Zones page, split out of web/zones.js: for every
// area, the row with its name field, the Full frame/Polygon shape switch,
// the visibility toggle, the Remove and Save buttons, and its ignored-spot
// chips.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_canvas_markup.js and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It
// shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// The row markup is the other half of the wiring in web/zone_row_bindings.js:
// bindZoneControls finds the rows by data-select-zone, data-zone-name,
// data-zone-shape, data-undo-zone-shape, data-zone-enabled,
// data-delete-zone, data-save-zone and data-remove-ignore-area. A rename on
// either side drops the handler instead of throwing, so the page looks fine
// but the control stops working. live.js and zone_canvas.js call
// renderZones() after every change, so they too depend on this file loading
// on zones.html.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and live.js
function renderZones() {
  if (!selectedCamera) return;
  syncZoneOverlayToImage();
  const zones = cameraDetection().zones;
  zones.forEach(normalizeZone);
  liveEls.zoneOverlay.innerHTML = zones.map((zone, index) => (zone.enabled === false ? '' : renderZoneBox(zone, index))).join('');
  updateZonesStats();
  if (!zones.length) {
    liveEls.zoneList.innerHTML = '<div class="empty">No Zone Areas yet. Click "Draw polygon", place corner dots on the footage, then click the first dot to close the area - or add the whole frame at once.</div>';
    renderObjectDetectionRules();
    return;
  }
  liveEls.zoneList.innerHTML = zones.map((zone, index) => {
    const fullFrame = isFullFrameZone(zone);
    const zoneLabel = escapeHtml(zone.name || `Zone ${index + 1}`);
    const hasUndo = Boolean(zone._previousPoints);
    const polygonTitle = hasUndo
      ? 'Restore the shape from before the last conversion'
      : 'Custom shape - drag corner dots or click a mid-edge dot to add a point';
    const shapeOption = (mode, label, active, title) => `
      <button type="button" class="zone-shape-option${active ? ' is-active' : ''}" data-zone-shape="${index}" data-zone-shape-mode="${mode}" aria-pressed="${active}" title="${title}">${label}</button>`;
    return `
    <div class="item zone-row ${index === selectedZoneIndex ? 'selected' : ''}${zone.enabled === false ? ' disabled' : ''}" data-select-zone="${index}">
      <div class="zone-row-main">
        <div class="zone-name-field">
          ${ICONS.edit}
          <input data-zone-name="${index}" value="${zoneLabel}" placeholder="Zone name…" aria-label="Name for ${zoneLabel}" />
        </div>
        <div class="zone-shape-field">
          <div class="zone-shape-head">
            <span>Shape</span>
            ${hasUndo ? `<button type="button" class="zone-shape-undo" data-undo-zone-shape="${index}" title="Restore the shape this area had before its last conversion">${ICONS.undo}Undo</button>` : ''}
          </div>
          <div class="zone-shape-toggle" role="group" aria-label="Shape for ${zoneLabel}">
            ${shapeOption('full', 'Full frame', fullFrame, 'Cover the whole camera frame')}
            ${shapeOption('polygon', 'Polygon', !fullFrame, polygonTitle)}
          </div>
        </div>
        <div class="zone-visibility-field">
          <span>Visibility</span>
          <label class="toggle-control zone-visibility-toggle ${zone.enabled !== false ? 'is-shown' : 'is-hidden'}" title="${zone.enabled !== false ? 'Hide this area on the preview' : 'Show this area on the preview'}">
            <input type="checkbox" data-zone-enabled="${index}" ${zone.enabled !== false ? 'checked' : ''} aria-label="${zone.enabled !== false ? 'Hide' : 'Show'} ${zoneLabel} area" />
            <span>${zone.enabled !== false ? 'Shown' : 'Hidden'}</span>
          </label>
        </div>
        <div class="zone-row-actions">
          <button class="btn-danger zone-action-btn" type="button" data-delete-zone="${index}">${ICONS.remove}Remove</button>
          <button class="primary zone-action-save" type="button" data-save-zone="${index}" title="Save all zone changes">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8"/><path d="M7 3v5h8"/></svg>
            Save
          </button>
        </div>
      </div>
      ${renderIgnoreAreaList(zone, index)}
    </div>
  `;
  }).join('');
  bindZoneControls(zones);
  renderObjectDetectionRules();
}

// ---- web/zone_page_events.js ----
// The page-level wiring for the Zones page, split out of web/zones.js: the
// two Save buttons, the overlay sync on resize, the Escape, Ctrl/Cmd+S and
// Ctrl/Cmd+Z shortcuts, and the guard that warns about unsaved changes.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads last on the page, after
// every other zone script (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs), and only registers listeners. It shares
// its names through the page globals, exactly as before the split, and adds
// no new ones.
//
// Every listener reads the page globals at event time: saveZones (the save
// path) sends the request, syncZoneOverlayToImage and renderDraftPolygon
// redraw the overlay, hasUnsavedZoneChanges gates Ctrl/Cmd+S and the unload
// prompt, and undoLastShapeConversion backs Ctrl/Cmd+Z. Escape only leaves
// drawing mode, so a half-drawn polygon is dropped without a save.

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
