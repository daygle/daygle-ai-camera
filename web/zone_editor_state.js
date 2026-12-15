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
