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
