// The Zones page loads web/live.js BEFORE the zone scripts (see web/zones.html),
// because those scripts read liveEls at load time. The /api/cameras reply can
// come back while they are still arriving, and live.js used to start the zone
// editor then: renderZones() was not defined yet, the throw aborted the rest of
// the camera start, and the page kept an empty zone list with dead Add Zone
// buttons while the status pill read "renderZones is not defined".
//
// This test slices the wait helper out of live.js and runs it against a fake
// document, then pins the two guarded call sites that use it.
//
// Run with:
//   node --test tests/test_live_zone_ready.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
const liveSource = readFileSync(path.resolve(here, '../web/live.js'), 'utf8').replace(/\r\n/g, '\n');

function slice(source, startMarker, endMarker) {
  const start = source.indexOf(startMarker);
  assert.notEqual(start, -1, `missing ${startMarker}`);
  const end = source.indexOf(endMarker, start);
  assert.notEqual(end, -1, `missing ${endMarker}`);
  return source.slice(start, end);
}

// The helper only touches document.addEventListener, document.readyState,
// isZonesPage and typeof renderZones, so a fake document is enough.
function loadHelper({ isZonesPage, readyState, renderZones }) {
  const listeners = {};
  const sandbox = {
    isZonesPage,
    document: {
      readyState,
      addEventListener(type, handler) {
        (listeners[type] ||= []).push(handler);
      },
    },
  };
  if (renderZones) sandbox.renderZones = renderZones;
  vm.createContext(sandbox);
  const helper = slice(
    liveSource,
    '// The zone scripts load AFTER this one on the Zones page',
    '\nasync function init()',
  );
  vm.runInContext(`${helper}\nthis.whenZoneScriptsReady = whenZoneScriptsReady;`, sandbox);
  return {
    ready: () => sandbox.whenZoneScriptsReady(),
    fire(type) {
      for (const handler of listeners[type] || []) handler();
    },
    listenerCount: (type) => (listeners[type] || []).length,
  };
}

test('a camera load that lands before the zone scripts waits for them', async () => {
  const page = loadHelper({ isZonesPage: true, readyState: 'loading', renderZones: undefined });
  let settled = false;
  const waiting = page.ready().then(() => { settled = true; });
  await Promise.resolve();
  assert.equal(settled, false, 'the wait must not finish while the zone scripts are still loading');
  assert.equal(page.listenerCount('DOMContentLoaded'), 1, 'it waits on the load event, which fires after every script');
  page.fire('DOMContentLoaded');
  await waiting;
  assert.equal(settled, true, 'it finishes once the load event fires');
});

test('the wait is skipped when the zone scripts are already parsed', async () => {
  const page = loadHelper({ isZonesPage: true, readyState: 'loading', renderZones: () => {} });
  await page.ready();
  assert.equal(page.listenerCount('DOMContentLoaded'), 0, 'no listener when renderZones already exists');
});

test('a page without the zone editor is not held back', async () => {
  const page = loadHelper({ isZonesPage: false, readyState: 'loading', renderZones: undefined });
  await page.ready();
  assert.equal(page.listenerCount('DOMContentLoaded'), 0, 'the Live page must not wait for zone scripts');
});

test('a document past loading does not wait for an event that already fired', async () => {
  const page = loadHelper({ isZonesPage: true, readyState: 'interactive', renderZones: undefined });
  await page.ready();
  assert.equal(page.listenerCount('DOMContentLoaded'), 0, 'no listener after the load event has fired');
});

test('live.js waits before the first camera render and guards the zone start', () => {
  const init = slice(liveSource, 'async function init()', 'init().catch(');
  assert.match(
    init,
    /await whenZoneScriptsReady\(\);\n\s*renderCameraOptions\(\);/,
    'init must wait for the zone scripts before renderCameraOptions starts the editor',
  );
  assert.match(
    init,
    /if \(isZonesPage && typeof bindZoneDrawing === 'function'\) bindZoneDrawing\(\);/,
    'init must check bindZoneDrawing before it binds the canvas',
  );
  const select = slice(liveSource, 'function setSelectedCamera(', 'function renderCameraOptions(');
  assert.match(
    select,
    /if \(isZonesPage && typeof renderZones === 'function'\)/,
    'the zone start must check renderZones first',
  );
  assert.doesNotMatch(
    select,
    /if \(isZonesPage\) \{/,
    'the bare isZonesPage branch is what threw "renderZones is not defined"',
  );
});
