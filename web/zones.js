// zones.js - Zone drawing, editing, and object detection rules.
// The per-zone canvas markup (polygon, handles, ignore boxes, tripwire) lives
// in zone_canvas_markup.js, the pointer code in zone_canvas.js, the zone list
// in zone_list.js, the object/motion/face cards in zone_detection_cards.js,
// their event wiring in zone_rule_bindings.js, the polygon shape helpers in
// zone_geometry.js, the rule state helpers in zone_rule_helpers.js, the
// frame and overlay view helpers in zone_frame_view.js, the rules panel in
// zone_rules_panel.js, the zone rows in zone_row_bindings.js, the rule fields
// in zone_rule_field_bindings.js, the save state in zone_save_state.js, the
// zone normalization in zone_normalize.js, the rule option lists in
// zone_rule_options.js, the detect window controls in zone_detect_window.js,
// the card accent colours in zone_card_colors.js, the save path in
// zone_save_path.js, and the page wiring in zone_page_events.js.
// Loaded after live.js on zones.html only. Accesses live.js globals:
//   isZonesPage, selectedCamera, liveEls, availableLabels,
//   clamp, normalizePoint, roundCoord,
//   api, cameraDetection, refreshFrame, refreshDetectionStatus,
//   CLOSE_DRAFT_DISTANCE_PX.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
let selectedZoneIndex = null;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
let drawingMode = false;
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
let expandedZoneRules = new Set();

// Update only the label text on the Draw polygon button so its icon (a sibling
// <svg>) survives. Setting button.textContent would replace all child nodes,
// wiping the icon.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function setAddZoneLabel(text) {
  const label = liveEls.addZoneBtn?.querySelector('.zone-btn-label');
  if (label) label.textContent = text;
}
