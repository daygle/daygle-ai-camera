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
