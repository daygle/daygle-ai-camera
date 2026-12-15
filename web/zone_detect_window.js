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
