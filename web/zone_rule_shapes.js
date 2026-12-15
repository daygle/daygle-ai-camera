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
