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
