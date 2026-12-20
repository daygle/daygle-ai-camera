// The Sounds page has the same empty-camera rule as the timeline and Alerts
// pages, but it reads GET /api/config and takes `settings.cameras` (or the
// single `settings.camera`). On a fresh install the list is empty, and the
// page must tell the user to add a camera instead of leaving blank areas.
//
// The same page has two separate class empty states that are easy to mix up:
//   - the picker reads "No Sound Classes Available" when the sound class
//     catalogue itself is empty (renderClassPicker);
//   - the editor reads "No sound classes assigned yet." when a camera exists
//     but has no sound rules (renderClassEditor).
// Nothing ran sounds.js before: the existing sounds tests only read its source
// text with regexes.
//
// sounds.js touches the DOM at load, so it runs in a vm context behind small
// stubs (same pattern as test_alerts_no_cameras.test.js). api() is replaced
// before the page script loads, because the page calls loadSounds() at the end
// of the file and that function awaits window.daygleAuthReady first.
//
// Run with:
//   node --test tests/test_sounds_no_cameras.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
// Normalise line endings so the sources also load on Windows CRLF checkouts.
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

const NO_CAMERAS_HTML = '<p class="muted empty-message">No cameras configured. Add one on the <a href="/cameras">Cameras</a> page.</p>';
const NO_CLASSES_HTML = '<option value="">No Sound Classes Available</option>';
const NO_RULES_HTML = '<p class="muted empty-message">No sound classes assigned yet. Add one above so this camera starts listening for it.</p>';

function element() {
  return {
    innerHTML: '', textContent: '', value: '', checked: false, className: '', hidden: false, disabled: false,
    dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
    addEventListener() {}, removeEventListener() {}, appendChild() {},
    scrollIntoView() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}

// The endpoints loadSounds() awaits. A reply that is an Error is thrown, like
// apiOnce() does when the server answers with a non-OK status.
const BASE_REPLIES = {
  '/api/config': { cameras: [], camera: null },
  '/api/sound/classes': { classes: [] },
  '/api/sound/status': { running: false, backend: 'none', last_confidences: {} },
  '/api/settings/objects': { box_colors: {} },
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
      location: { search: '', pathname: '/sounds' },
      daygleUi: null,
      daygleAuth: null,
      // loadSounds() awaits this before its first request; resolve it at once.
      daygleAuthReady: Promise.resolve(),
    },
    document: {
      getElementById: getElement,
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => element(),
      // showToast() appends its container to document.body when setMessage()
      // reports an error.
      body: element(),
      addEventListener() {}, removeEventListener() {},
    },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    URLSearchParams,
    // The toast timers never need to fire in this test.
    setTimeout: () => 0,
    clearTimeout() {},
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
  vm.runInContext(read('sounds.js'), sandbox);
  return { els, calls, getElement };
}

// loadSounds() is kicked off at load: flush its awaits (config, classes,
// status, table) and the continuation after them.
async function settle() {
  await new Promise((resolve) => setTimeout(resolve, 0));
}

test('an empty cameras list becomes the No cameras configured empty state', async () => {
  const { els, calls, getElement } = createSandbox();
  await settle();

  assert.deepEqual([...calls].sort(), ['/api/config', '/api/settings/objects', '/api/sound/classes'],
    'loadSounds() asks for the runtime config, sound classes and sound colours');
  assert.equal(els.get('soundCameraStatusList').innerHTML, NO_CAMERAS_HTML,
    'camera table tells the user to add a camera');
  assert.equal(els.get('soundClassSelect').innerHTML, NO_CLASSES_HTML,
    'class picker reads No Sound Classes Available');
  assert.equal(els.get('soundClassEditor').innerHTML, '',
    'no camera means no class editor message');
  assert.equal(getElement('soundMessage').textContent, '',
    'an empty install is not an error');
});

test('one camera with no classes shows both class empty messages, not No cameras configured', async () => {
  const { els } = createSandbox({
    '/api/config': { cameras: [{ id: 'front', name: 'Front Door' }], camera: null },
  });
  await settle();

  const camerasHtml = els.get('soundCameraStatusList').innerHTML;
  assert.ok(!camerasHtml.includes('No cameras configured'),
    'a configured camera must not read as No cameras configured');
  assert.match(camerasHtml, /Front Door/);
  assert.equal(els.get('soundClassSelect').innerHTML, NO_CLASSES_HTML,
    'an empty catalogue reads No Sound Classes Available');
  assert.equal(els.get('soundClassEditor').innerHTML, NO_RULES_HTML,
    'a camera with no rules reads No sound classes assigned yet.');
});

test('available classes are offered while the camera still has none assigned', async () => {
  const { els } = createSandbox({
    '/api/config': { cameras: [{ id: 'front', name: 'Front Door' }], camera: null },
    '/api/sound/classes': {
      classes: [{ id: 'dog_bark', label: 'Dog Bark', default_threshold: 0.4, default_cooldown: 15 }],
    },
  });
  await settle();

  const picker = els.get('soundClassSelect');
  assert.match(picker.innerHTML, /Dog Bark/,
    'an existing sound class is offered in the picker');
  assert.ok(!picker.innerHTML.includes('No Sound Classes Available'),
    'the picker empty option is only for an empty catalogue');
  assert.equal(els.get('soundClassEditor').innerHTML, NO_RULES_HTML,
    'the camera itself still has no assigned sound classes');
});

test('a failed /api/config request is an error, not the empty state', async () => {
  const { els } = createSandbox({ '/api/config': new Error('Server exploded') });
  await settle();

  assert.equal(els.get('soundMessage').textContent, 'Server exploded',
    'the server message is shown in the page status line');
  assert.equal(els.get('soundMessage').className, 'error',
    'the status line is an error');
  assert.ok(!els.get('soundCameraStatusList').innerHTML.includes('No cameras configured'),
    'a failed request must not claim there are no cameras');
});
