// The Zones canvas code (web/zone_canvas.js) finds its drag handles by data
// attributes and classes that web/zones.js builds when it renders the zone list
// and the tripwire overlay. The two files are coupled by those strings alone.
//
// A rename on either side does not throw: no handle matches, so dragging simply
// stops working and the page looks fine. Nothing else in the suite would notice,
// so this test pins the contract:
//
//   1. every hook the canvas script looks up is in the table below, and the file
//      named for it still builds that hook
//   2. zones.html loads the canvas script after live.js (it reads liveEls at
//      load time) and before zones.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

const canvas = read('zone_canvas.js');
const zones = read('zones.js');
const html = read('zones.html');

// Drag hook -> the script that must render it. zones.js builds the zone list
// and tripwire overlay handles; zone_canvas.js builds the draft polygon it
// drags into place.
const HOOKS = {
  'data-point-index': zones,
  'data-add-point': zones,
  'data-tripwire-end': zones,
  'data-tripwire-index': zones,
  'data-zone-index': zones,
  'zone-label': zones,
  'monitor-zone-polygon': zones,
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

test('the canvas script loads after live.js and before zones.js', () => {
  const index = (name) => html.indexOf(`<script src="/static/${name}"></script>`);
  const live = index('live.js');
  const canvasTag = index('zone_canvas.js');
  const zonePage = index('zones.js');
  assert.ok(live >= 0, 'zones.html no longer loads live.js');
  assert.ok(canvasTag >= 0, 'zones.html does not load zone_canvas.js');
  assert.ok(zonePage >= 0, 'zones.html no longer loads zones.js');
  assert.ok(live < canvasTag, 'zone_canvas.js must load after live.js: it reads liveEls at load time');
  assert.ok(canvasTag < zonePage, 'zone_canvas.js must load before zones.js');
});
