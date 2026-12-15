// The Alerts page has its own "No cameras configured" empty state. On a fresh
// install GET /api/cameras answers {"cameras": []}, and the page must say so
// in the policy list and in the camera/zone pickers - not show raw error text.
//
// This is the same user-facing rule as the timeline page
// (tests/test_timeline_no_cameras.test.js), but reached through a longer chain
// in web/alerts.js: five parallel API calls in init(), then
// `cameras = cameraPayload.cameras || []`, then renderSelectors() and
// renderPolicies(). A renamed field or a changed early return would silently
// claim there are no cameras. No other test runs alerts.js: the existing
// alerts tests only read its source text with regexes.
//
// alerts.js touches the DOM at load, so it runs in a vm context behind small
// stubs (same pattern as test_timeline_no_cameras.test.js). api() is replaced
// before the page script loads, because the page calls it from an init()
// IIFE at the end of the file.
//
// Run with:
//   node --test tests/test_alerts_no_cameras.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
// Normalise line endings so the sources also load on Windows CRLF checkouts.
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

const NO_CAMERAS_HTML = '<div class="empty">No cameras configured. Add one on the <a href="/cameras">Cameras</a> page, then create alert policies here.</div>';

function element() {
  return {
    innerHTML: '', textContent: '', value: '', checked: false, className: '', hidden: false,
    dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
    addEventListener() {}, removeEventListener() {}, appendChild() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}

// The five endpoints init() awaits. A reply that is an Error is thrown, like
// apiOnce() does when the server answers with a non-OK status.
const BASE_REPLIES = {
  '/api/cameras': { cameras: [] },
  '/api/sound/classes': { classes: [] },
  '/api/persons': { persons: [] },
  '/api/settings/face-detection-rules': { rules: [] },
  '/api/users': { users: [] },
};

function createSandbox(overrides = {}) {
  const replies = { ...BASE_REPLIES, ...overrides };
  const els = new Map();
  const getElement = (id) => {
    if (!els.has(id)) els.set(id, element());
    return els.get(id);
  };
  const calls = [];
  const sandbox = {
    window: {
      addEventListener() {}, removeEventListener() {},
      location: { search: '', pathname: '/alerts' },
      daygleUi: null,
    },
    document: {
      getElementById: getElement,
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => element(),
      addEventListener() {}, removeEventListener() {},
    },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    URLSearchParams,
    // startPageInterval() arms two pollers at load; the test does not need them.
    setInterval: () => 0,
    clearInterval() {},
    console,
  };
  vm.createContext(sandbox);
  vm.runInContext(read('utils.js'), sandbox);
  sandbox.api = async (url) => {
    const pathname = String(url).split('?')[0];
    calls.push(pathname);
    if (!Object.prototype.hasOwnProperty.call(replies, pathname)) {
      throw new Error(`unexpected request ${pathname}`);
    }
    const reply = replies[pathname];
    if (reply instanceof Error) throw reply;
    return reply;
  };
  sandbox.window.api = sandbox.api;
  vm.runInContext(read('alerts.js'), sandbox);
  return { els, calls };
}

// init() is an async IIFE: flush its Promise.all and the continuation after it.
async function settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

test('an empty /api/cameras reply becomes the No cameras configured empty state', async () => {
  const { els, calls } = createSandbox();
  await settle();

  assert.deepEqual([...calls].sort(), Object.keys(BASE_REPLIES).sort(),
    'init() asks for cameras, sound classes, people, face rules and users');
  assert.equal(els.get('alertsList').innerHTML, NO_CAMERAS_HTML,
    'policy list tells the user to add a camera');
  assert.match(els.get('cameraSelect').innerHTML, /No Cameras/,
    'camera picker reads No Cameras');
  assert.match(els.get('zoneSelect').innerHTML, /No Zones/,
    'zone picker reads No Zones');
});

test('one camera with no rules shows the policy empty state, not No cameras configured', async () => {
  const { els } = createSandbox({
    '/api/cameras': {
      cameras: [{
        id: 'front',
        name: 'Front Door',
        detection: { zones: [{ id: 'porch', name: 'Porch', object_rules: [] }], sound: { rules: [] } },
      }],
    },
  });
  await settle();

  const html = els.get('alertsList').innerHTML;
  assert.match(html, /No objects are assigned to this area yet\./,
    'object tab says the area has no objects yet');
  assert.ok(!html.includes('No cameras configured'),
    'a configured camera must not read as No cameras configured');
  assert.match(els.get('cameraSelect').innerHTML, /Front Door/);
  assert.match(els.get('zoneSelect').innerHTML, /Porch/);
});

test('a failed /api/cameras request is an error, not the empty state', async () => {
  const { els } = createSandbox({ '/api/cameras': new Error('Server exploded') });
  await settle();

  assert.equal(els.get('alertsList').innerHTML, '<div class="empty">Server exploded</div>',
    'the server message is shown in the policy area');
  assert.ok(!els.get('alertsList').innerHTML.includes('No cameras configured'),
    'a failed request must not claim there are no cameras');
});
