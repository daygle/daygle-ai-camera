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
