// The Zones canvas code (web/zone_canvas.js) finds its drag handles by data
// attributes and classes that web/zone_canvas_markup.js builds when it renders
// a zone and its tripwire overlay. The files are coupled by those strings alone.
//
// A rename on either side does not throw: no handle matches, so dragging simply
// stops working and the page looks fine. Nothing else in the suite would notice,
// so this test pins the contract:
//
//   1. every hook the canvas script looks up is in the table below, and the file
//      named for it still builds that hook
//   2. zones.html loads the canvas script after live.js (it reads liveEls at
//      load time) and before the page wiring
//
// zones.html loads the zone scripts as one file, web/zones.bundle.js, built
// from ZONE_SCRIPTS in that order (scripts/build_zones_bundle.mjs). The order
// checks below read the effective load order: the page with the bundle tag
// expanded into one tag per zone script, in bundle order.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { BUNDLE_NAME, ZONE_SCRIPTS } from '../scripts/build_zones_bundle.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

const canvas = read('zone_canvas.js');
const markup = read('zone_canvas_markup.js');
const bundleTag = `<script src="/static/${BUNDLE_NAME}"></script>`;
const html = read('zones.html').replace(
  bundleTag,
  ZONE_SCRIPTS.map((name) => `<script src="/static/${name}"></script>`).join('\n'),
);

// Drag hook -> the script that must render it. zone_canvas_markup.js builds
// the zone polygon, label and tripwire overlay handles; zone_canvas.js builds
// the draft polygon it drags into place.
const HOOKS = {
  'data-point-index': markup,
  'data-add-point': markup,
  'data-tripwire-end': markup,
  'data-tripwire-index': markup,
  'data-zone-index': markup,
  'zone-label': markup,
  'monitor-zone-polygon': markup,
  'data-close-draft': canvas,
  'draft-point': canvas,
  'draft': canvas,
};

// Every [data-...] attribute and .class the canvas script selects on.
function lookupTokens(source) {
  const tokens = new Set();
  for (const match of source.matchAll(/(?:closest|querySelector|querySelectorAll)\('([^']+)'\)/g)) {
    for (const part of match[1].split(',')) {
      for (const attr of part.matchAll(/\[(data-[a-z-]+)\]/g)) tokens.add(attr[1]);
      for (const cls of part.matchAll(/\.([a-z][a-z0-9-]*)/g)) tokens.add(cls[1]);
    }
  }
  return tokens;
}

test('every drag hook the canvas script looks up is built by the script that owns it', () => {
  const tokens = lookupTokens(canvas);
  assert.ok(tokens.size > 0, 'no lookups found in web/zone_canvas.js');
  const unlisted = [...tokens].filter((token) => !(token in HOOKS));
  assert.deepEqual(unlisted, [], `add these lookups to HOOKS with the file that builds them: ${unlisted.join(', ')}`);
  const missing = Object.entries(HOOKS)
    .filter(([hook, source]) => !source.includes(hook))
    .map(([hook]) => hook);
  assert.deepEqual(missing, [], `rendered markup no longer builds these drag hooks: ${missing.join(', ')}`);
});

test('the canvas script loads after live.js and before the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const live = index('live.js');
  const canvasTag = index('zone_canvas.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(live >= 0, 'zones.html no longer loads live.js');
  assert.ok(canvasTag >= 0, 'zones.html does not load zone_canvas.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(live < canvasTag, 'zone_canvas.js must load after live.js: it reads liveEls at load time');
  assert.ok(canvasTag < zonePage, 'zone_canvas.js must load before the page wiring');
  const markupTag = index('zone_canvas_markup.js');
  assert.ok(markupTag >= 0, 'zones.html does not load zone_canvas_markup.js');
  assert.ok(markupTag < zonePage, 'zone_canvas_markup.js must load before the page wiring: renderZones calls renderZoneBox');
});

// renderZones moved out of zones.js into web/zone_list.js. live.js and
// zone_canvas.js call it, and the zone row binders render and rewire the cards,
// so every one of them needs zone_list.js on the page.
test('the zone list script loads before the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(listTag < zonePage, 'zone_list.js must load before the page wiring');
});

// The object, motion and face cards moved out of zones.js into
// web/zone_detection_cards.js. renderObjectDetectionRules calls
// them, and the card binders look up the controls they build.
test('the detection card script loads before the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const cardsTag = index('zone_detection_cards.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(cardsTag >= 0, 'zones.html does not load zone_detection_cards.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(cardsTag < zonePage, 'zone_detection_cards.js must load before the page wiring');
});

// The card binders moved out of zones.js into web/zone_rule_bindings.js. The
// rules panel calls bindObjectRuleControls, and every card they wire
// is built by the two markup scripts above.
test('the rule binding script loads before the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const bindingsTag = index('zone_rule_bindings.js');
  const cardsTag = index('zone_detection_cards.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(bindingsTag >= 0, 'zones.html does not load zone_rule_bindings.js');
  assert.ok(cardsTag >= 0, 'zones.html does not load zone_detection_cards.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(cardsTag < bindingsTag, 'zone_rule_bindings.js must load after zone_detection_cards.js');
  assert.ok(bindingsTag < zonePage, 'zone_rule_bindings.js must load before the page wiring');
});

// The polygon shape helpers moved out of zones.js into web/zone_geometry.js.
// The zone rows, the Shape toggle, Ctrl+Z and normalizeZone call them, and
// zone_list.js and zone_canvas_markup.js read isFullFrameZone while they render.
test('the zone geometry script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const geometryTag = index('zone_geometry.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(geometryTag >= 0, 'zones.html does not load zone_geometry.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(geometryTag < listTag, 'zone_geometry.js must load before zone_list.js: it defines isFullFrameZone');
  assert.ok(geometryTag < zonePage, 'zone_geometry.js must load before the page wiring');
});

// The rule state helpers moved out of zones.js into web/zone_rule_helpers.js.
// The card renderers and the binders all call them.
test('the zone rule helpers load before the card renderers and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const helpersTag = index('zone_rule_helpers.js');
  const cardsTag = index('zone_detection_cards.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(helpersTag >= 0, 'zones.html does not load zone_rule_helpers.js');
  assert.ok(cardsTag >= 0, 'zones.html does not load zone_detection_cards.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(helpersTag < cardsTag, 'zone_rule_helpers.js must load before zone_detection_cards.js');
  assert.ok(helpersTag < zonePage, 'zone_rule_helpers.js must load before the page wiring');
});

// The frame and overlay view helpers moved out of zones.js into
// web/zone_frame_view.js. zone_list.js calls them on every render,
// and live.js calls them on resize and after a camera refresh.
test('the frame view script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const viewTag = index('zone_frame_view.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(viewTag >= 0, 'zones.html does not load zone_frame_view.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(viewTag < listTag, 'zone_frame_view.js must load before zone_list.js');
  assert.ok(viewTag < zonePage, 'zone_frame_view.js must load before the page wiring');
});

// The rules panel renderer moved out of zones.js into web/zone_rules_panel.js.
// zone_list.js calls it after the zone rows, and the card binders call it after
// every change, so it must load before both.
test('the rules panel script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const panelTag = index('zone_rules_panel.js');
  const cardsTag = index('zone_detection_cards.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(panelTag >= 0, 'zones.html does not load zone_rules_panel.js');
  assert.ok(cardsTag >= 0, 'zones.html does not load zone_detection_cards.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(cardsTag < panelTag, 'zone_rules_panel.js must load after zone_detection_cards.js');
  assert.ok(panelTag < listTag, 'zone_rules_panel.js must load before zone_list.js');
  assert.ok(panelTag < zonePage, 'zone_rules_panel.js must load before the page wiring');
});

// The zone row bindings moved out of zones.js into web/zone_row_bindings.js.
// zone_list.js wires the rows right after it builds them.
test('the zone row bindings script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const rowsTag = index('zone_row_bindings.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(rowsTag >= 0, 'zones.html does not load zone_row_bindings.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(rowsTag < listTag, 'zone_row_bindings.js must load before zone_list.js');
  assert.ok(rowsTag < zonePage, 'zone_row_bindings.js must load before the page wiring');
});

// The rule field bindings moved out of zones.js into
// web/zone_rule_field_bindings.js. The card binders call them after a render, so
// the script loads after zone_row_bindings.js, before zone_list.js.
test('the rule field bindings script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const fieldsTag = index('zone_rule_field_bindings.js');
  const rowsTag = index('zone_row_bindings.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(fieldsTag >= 0, 'zones.html does not load zone_rule_field_bindings.js');
  assert.ok(rowsTag >= 0, 'zones.html does not load zone_row_bindings.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(rowsTag < fieldsTag, 'zone_rule_field_bindings.js must load after zone_row_bindings.js');
  assert.ok(fieldsTag < listTag, 'zone_rule_field_bindings.js must load before zone_list.js');
  assert.ok(fieldsTag < zonePage, 'zone_rule_field_bindings.js must load before the page wiring');
});

// The save and unsaved state moved out of zones.js into web/zone_save_state.js.
// Every editing script marks the page unsaved, so the script loads before the
// list, which read the flag for beforeunload and Ctrl/Cmd+S.
test('the save state script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const saveTag = index('zone_save_state.js');
  const fieldsTag = index('zone_rule_field_bindings.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(saveTag >= 0, 'zones.html does not load zone_save_state.js');
  assert.ok(fieldsTag >= 0, 'zones.html does not load zone_rule_field_bindings.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(fieldsTag < saveTag, 'zone_save_state.js must load after zone_rule_field_bindings.js');
  assert.ok(saveTag < listTag, 'zone_save_state.js must load before zone_list.js');
  assert.ok(saveTag < zonePage, 'zone_save_state.js must load before the page wiring');
});

// normalizeZone moved out of zones.js into web/zone_normalize.js. The canvas
// script, the shape helpers and the zone list call it, so it loads after the
// geometry helpers, before the list.
test('the zone normalize script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const normalizeTag = index('zone_normalize.js');
  const geometryTag = index('zone_geometry.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(normalizeTag >= 0, 'zones.html does not load zone_normalize.js');
  assert.ok(geometryTag >= 0, 'zones.html does not load zone_geometry.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(geometryTag < normalizeTag, 'zone_normalize.js must load after zone_geometry.js');
  assert.ok(normalizeTag < listTag, 'zone_normalize.js must load before zone_list.js');
  assert.ok(normalizeTag < zonePage, 'zone_normalize.js must load before the page wiring');
});

// The group labels and the Add Object list moved out of zones.js into
// web/zone_rule_options.js. It reads the lists live.js loads, and the rules
// panel calls it, so it loads after live.js and before the panel.
test('the rule options script loads before the rules panel', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const optionsTag = index('zone_rule_options.js');
  const liveTag = index('live.js');
  const panelTag = index('zone_rules_panel.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(optionsTag >= 0, 'zones.html does not load zone_rule_options.js');
  assert.ok(liveTag >= 0, 'zones.html does not load live.js');
  assert.ok(panelTag >= 0, 'zones.html does not load zone_rules_panel.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(liveTag < optionsTag, 'zone_rule_options.js must load after live.js');
  assert.ok(optionsTag < panelTag, 'zone_rule_options.js must load before zone_rules_panel.js');
  assert.ok(optionsTag < zonePage, 'zone_rule_options.js must load before the page wiring');
});

// The detect window selects moved out of zones.js into web/zone_detect_window.js.
// The card renderers build them, so the script loads before the cards.
test('the detect window script loads before the card renderers', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const windowTag = index('zone_detect_window.js');
  const cardsTag = index('zone_detection_cards.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(windowTag >= 0, 'zones.html does not load zone_detect_window.js');
  assert.ok(cardsTag >= 0, 'zones.html does not load zone_detection_cards.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(windowTag < cardsTag, 'zone_detect_window.js must load before zone_detection_cards.js');
  assert.ok(windowTag < zonePage, 'zone_detect_window.js must load before the page wiring');
});

// The card accent colours moved out of zones.js into web/zone_card_colors.js.
// The first paint needs the shared overlay palette and the settings call, and
// the rules panel recolours after every render, so it loads between them.
test('the card colours script loads before the rules panel', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const colorsTag = index('zone_card_colors.js');
  const overlayTag = index('overlay.js');
  const liveTag = index('live.js');
  const panelTag = index('zone_rules_panel.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(colorsTag >= 0, 'zones.html does not load zone_card_colors.js');
  assert.ok(overlayTag >= 0, 'zones.html does not load overlay.js');
  assert.ok(liveTag >= 0, 'zones.html does not load live.js');
  assert.ok(panelTag >= 0, 'zones.html does not load zone_rules_panel.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(overlayTag < colorsTag, 'zone_card_colors.js must load after overlay.js');
  assert.ok(liveTag < colorsTag, 'zone_card_colors.js must load after live.js');
  assert.ok(colorsTag < panelTag, 'zone_card_colors.js must load before zone_rules_panel.js');
  assert.ok(colorsTag < zonePage, 'zone_card_colors.js must load before the page wiring');
});

// The save path moved out of zones.js into web/zone_save_path.js. The zone rows
// and the rule binders call saveZones and parseZoneRuleKey, so the script loads
// before all of them.
test('the save path script loads before the list and the page wiring', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const saveTag = index('zone_save_path.js');
  const stateTag = index('zone_save_state.js');
  const listTag = index('zone_list.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(saveTag >= 0, 'zones.html does not load zone_save_path.js');
  assert.ok(stateTag >= 0, 'zones.html does not load zone_save_state.js');
  assert.ok(listTag >= 0, 'zones.html does not load zone_list.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(stateTag < saveTag, 'zone_save_path.js must load after zone_save_state.js');
  assert.ok(saveTag < listTag, 'zone_save_path.js must load before zone_list.js');
  assert.ok(saveTag < zonePage, 'zone_save_path.js must load before the page wiring');
});

// The page wiring (the Save buttons, the resize sync and the keyboard
// shortcuts) moved out of zones.js into web/zone_page_events.js. It reads the
// globals the other scripts declare, so it loads last on the page.
test('the page wiring script loads last', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const wiringTag = index('zone_page_events.js');
  const stateTag = index('zone_editor_state.js');
  const lastTag = html.lastIndexOf('<script src="/static/');
  assert.ok(wiringTag >= 0, 'zones.html does not load zone_page_events.js');
  assert.ok(stateTag >= 0, 'zones.html does not load zone_editor_state.js');
  assert.ok(stateTag < wiringTag, 'zone_page_events.js must load after zone_editor_state.js');
  assert.equal(wiringTag, lastTag, 'zone_page_events.js must be the last script on the page');
});

// The Add Zone button label helper moved out of zones.js into
// web/zone_add_label.js. zone_canvas.js calls it on every drawing-mode change
// and zone_page_events.js calls it when Escape leaves drawing mode, so the
// script loads after live.js (it reads liveEls) and before zone_canvas.js.
test('the add label script loads after live.js and before the canvas script', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const labelTag = index('zone_add_label.js');
  const liveTag = index('live.js');
  const canvasTag = index('zone_canvas.js');
  const zonePage = index('zone_page_events.js');
  assert.ok(labelTag >= 0, 'zones.html does not load zone_add_label.js');
  assert.ok(liveTag >= 0, 'zones.html does not load live.js');
  assert.ok(canvasTag >= 0, 'zones.html does not load zone_canvas.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zone_page_events.js');
  assert.ok(liveTag < labelTag, 'zone_add_label.js must load after live.js: it reads liveEls');
  assert.ok(labelTag < canvasTag, 'zone_add_label.js must load before zone_canvas.js');
  assert.ok(labelTag < zonePage, 'zone_add_label.js must load before the page wiring');
});

// The last three globals moved out of zones.js into web/zone_editor_state.js,
// which left web/zones.js empty. The file and its script tag are gone, and the
// state script loads after live.js (the page needs its globals at hand) and
// before zone_canvas.js, which reassigns two of them.
test('web/zones.js is gone and its script tag is gone too', () => {
  assert.equal(existsSync(path.resolve(here, '../web/zones.js')), false, 'web/zones.js is empty and must be deleted');
  assert.ok(!html.includes('/static/zones.js'), 'zones.html must not load the deleted zones.js');
});

test('the editor state script loads after live.js and before the canvas script', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const stateTag = index('zone_editor_state.js');
  const liveTag = index('live.js');
  const canvasTag = index('zone_canvas.js');
  const wiringTag = index('zone_page_events.js');
  assert.ok(stateTag >= 0, 'zones.html does not load zone_editor_state.js');
  assert.ok(liveTag >= 0, 'zones.html does not load live.js');
  assert.ok(canvasTag >= 0, 'zones.html does not load zone_canvas.js');
  assert.ok(wiringTag >= 0, 'zones.html does not load zone_page_events.js');
  assert.ok(liveTag < stateTag, 'zone_editor_state.js must load after live.js');
  assert.ok(stateTag < canvasTag, 'zone_editor_state.js must load before zone_canvas.js');
  assert.ok(stateTag < wiringTag, 'zone_editor_state.js must load before zone_page_events.js');
});
