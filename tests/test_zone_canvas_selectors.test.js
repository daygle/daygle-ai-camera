// The Zones canvas code (web/zone_canvas.js) finds its drag handles by data
// attributes and classes that web/zone_canvas_markup.js builds when it renders
// a zone and its tripwire overlay. The files are coupled by those strings alone.
//
// A rename on either side does not throw: no handle matches, so dragging simply
// stops working and the page looks fine. Nothing else in the suite would notice,
// so this test pins the contract: every hook the canvas script looks up is in
// the table below, and the file named for it still builds that hook.
//
// The order the zone scripts load in is checked, for every page, by
// tests/test_page_script_load_order.test.js.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { runInNewContext } from 'node:vm';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

const canvas = read('zone_canvas.js');
const markup = read('zone_canvas_markup.js');
const html = read('zones.html');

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

// The last three globals moved out of zones.js into web/zone_editor_state.js,
// which left web/zones.js empty. The file and its script tag are gone.
test('web/zones.js is gone and its script tag is gone too', () => {
  assert.equal(existsSync(path.resolve(here, '../web/zones.js')), false, 'web/zones.js is empty and must be deleted');
  assert.ok(!html.includes('/static/zones.js'), 'zones.html must not load the deleted zones.js');
});


test('clicking a different zone moves its add-point handles without editing geometry', () => {
  const handlers = {};
  const shape = {
    points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 0, y: 1 }],
    x: 0,
    y: 0,
  };
  const overlay = {
    addEventListener(type, handler) { handlers[type] = handler; },
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 100, height: 100 }),
    setPointerCapture() {},
  };
  const sandbox = {
    liveEls: { zoneOverlay: overlay },
    selectedCamera: {},
    selectedZoneIndex: 0,
    drawingMode: false,
    zones: [structuredClone(shape), structuredClone(shape)],
    clamp: (value) => value,
    escapeHtml: (value) => value,
    isFullFrameZone: () => false,
    tripwireOf: () => null,
    updateSelectionStyles() {},
    markZoneUnsaved() { assert.fail('clicking a zone must not edit it'); },
  };
  sandbox.cameraDetection = () => ({ zones: sandbox.zones });
  runInNewContext(`${canvas}
${markup}
    function renderZones() {
      liveEls.zoneOverlay.innerHTML = zones.map(renderZoneBox).join('');
    }
    bindZoneDrawing();
    renderZones();`, sandbox);
  assert.match(overlay.innerHTML, /data-add-point="0:0"/);

  const event = {
    clientX: 40,
    clientY: 40,
    preventDefault() {},
    target: {
      closest(selector) {
        return selector.startsWith('.monitor-zone-polygon') ? { dataset: { zoneIndex: '1' } } : null;
      },
    },
  };
  handlers.pointerdown(event);
  handlers.pointerup(event);

  assert.equal(sandbox.selectedZoneIndex, 1);
  assert.match(overlay.innerHTML, /data-add-point="1:0"/);
  assert.doesNotMatch(overlay.innerHTML, /data-add-point="0:/);
  assert.deepEqual(sandbox.zones, [shape, shape]);
});
