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
