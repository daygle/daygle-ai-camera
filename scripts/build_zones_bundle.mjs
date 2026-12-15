#!/usr/bin/env node
// Builds web/zones.bundle.js, the one script the Zones page loads for its
// editor, from the web/zone_*.js sources.
//
// The sources stay the files to edit and test. They are classic scripts that
// share their names through the page globals, so the bundle is a plain
// concatenation in load order: one script tag instead of one per file, with
// the same global names, the same top-to-bottom execution, and no module
// wrapper or transform. A test (tests/test_zones_bundle.test.js) rebuilds it
// and fails when the committed file is out of date, so after editing a
// web/zone_*.js file run:
//
//   npm run build:zones
//
// ZONE_SCRIPTS is the single list of the zone scripts in load order.
// tests/test_page_script_load_order.test.js reads it from here to check that
// no script uses a name, while it loads, that a later script declares.
import { readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const BUNDLE_NAME = 'zones.bundle.js';

export const ZONE_SCRIPTS = [
  'zone_rule_shapes.js',
  'zone_rule_cards.js',
  'zone_rule_helpers.js',
  'zone_editor_state.js',
  'zone_rule_options.js',
  'zone_card_colors.js',
  'zone_add_label.js',
  'zone_canvas.js',
  'zone_canvas_markup.js',
  'zone_detect_window.js',
  'zone_detection_cards.js',
  'zone_rule_bindings.js',
  'zone_geometry.js',
  'zone_normalize.js',
  'zone_frame_view.js',
  'zone_rules_panel.js',
  'zone_row_bindings.js',
  'zone_rule_field_bindings.js',
  'zone_save_state.js',
  'zone_save_path.js',
  'zone_list.js',
  'zone_page_events.js',
];

const HEADER = `// GENERATED FILE - do not edit. Built by scripts/build_zones_bundle.mjs from
// the web/zone_*.js sources, concatenated in load order. Edit the sources,
// then run: npm run build:zones
`;

export const WEB_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../web');

export function buildZonesBundle(webDir = WEB_DIR) {
  const parts = [HEADER];
  for (const name of ZONE_SCRIPTS) {
    let source = readFileSync(path.join(webDir, name), 'utf8').replace(/\r\n/g, '\n');
    if (!source.endsWith('\n')) source += '\n';
    parts.push(`\n// ---- web/${name} ----\n${source}`);
  }
  return parts.join('');
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  const target = path.join(WEB_DIR, BUNDLE_NAME);
  writeFileSync(target, buildZonesBundle());
  console.log(`wrote ${path.relative(process.cwd(), target)} from ${ZONE_SCRIPTS.length} zone scripts`);
}
