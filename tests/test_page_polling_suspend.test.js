// Regression tests: every polling page must stop polling while its tab is
// hidden, and must refresh the moment the tab is looked at again.
//
// The Live page already had that behaviour inline (see
// tests/test_live_hidden_tab_poll.test.js). The other polling pages - the
// dashboard (stats every 10s, system resources every 5s, activity every 30s),
// the camera list (health + resolutions every 10s), the alert policy statuses
// (30s), the settings tunnel status (15s) and the application-log live tail -
// used to keep hitting the backend after the operator switched tabs, all night
// if the NVR was left open. They now share startPageInterval() from
// web/utils.js.
//
// The helper is exercised in a vm sandbox (utils.js loads fine behind a
// window stub); the page wiring is driven through each real page.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { loadPage } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const readWeb = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8');
const utilsSource = readWeb('utils.js');

// ─── startPageInterval (web/utils.js) ─────────────────────────────────────
function loadUtils() {
  const docListeners = new Map();
  const timers = [];
  const cancelled = [];
  const sandbox = {
    window: {
      addEventListener() {},
      removeEventListener() {},
    },
    document: {
      hidden: false,
      addEventListener(type, handler) {
        if (!docListeners.has(type)) docListeners.set(type, []);
        docListeners.get(type).push(handler);
      },
    },
    setInterval(fn, ms) {
      timers.push({ fn, ms });
      return timers.length;
    },
    clearInterval(handle) { cancelled.push(handle); },
    BroadcastChannel: undefined,
  };
  sandbox.window.daygleUi = null; // utils.js overwrites this on load
  vm.createContext(sandbox);
  vm.runInContext(utilsSource, sandbox);
  return {
    sandbox,
    timers,
    cancelled,
    fireVisibility(visible) {
      sandbox.document.hidden = !visible;
      for (const handler of docListeners.get('visibilitychange') || []) handler();
    },
  };
}

test('a stopped poller clears its single timer and stays stopped on refocus', () => {
  const { sandbox, timers, cancelled, fireVisibility } = loadUtils();
  let calls = 0;
  const poll = () => { calls += 1; };

  const handle = sandbox.startPageInterval(poll, 1000);
  assert.equal(sandbox.startPageInterval(poll, 1000), handle);
  assert.equal(timers.length, 1);
  assert.equal(sandbox.stopPageInterval(poll), true);
  assert.deepEqual(cancelled, [handle]);
  fireVisibility(true);
  assert.equal(calls, 0);
});


test('startPageInterval is a shared global for the polling page scripts', () => {
  const { sandbox } = loadUtils();
  assert.equal(typeof sandbox.startPageInterval, 'function');
});

test('a poller ticks on its interval while the tab is visible', () => {
  const { sandbox, timers } = loadUtils();
  let calls = 0;
  const handle = sandbox.startPageInterval(() => { calls += 1; }, 10000);

  assert.ok(handle, 'returns the timer handle so a page can clear it');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 10000);
  timers[0].fn();
  assert.equal(calls, 1);
});

test('a poller skips its tick while the tab is hidden', () => {
  const { sandbox, timers } = loadUtils();
  let calls = 0;
  sandbox.startPageInterval(() => { calls += 1; }, 5000);

  sandbox.document.hidden = true;
  timers[0].fn();
  assert.equal(calls, 0, 'a backgrounded page must not hit the API');
});

test('every poller refreshes once when the tab becomes visible again', () => {
  const { sandbox, fireVisibility } = loadUtils();
  const calls = { stats: 0, health: 0 };
  sandbox.startPageInterval(() => { calls.stats += 1; }, 10000);
  sandbox.startPageInterval(() => { calls.health += 1; }, 10000);

  fireVisibility(false);
  fireVisibility(true);
  assert.deepEqual(calls, { stats: 1, health: 1 });

  // Only one visibilitychange listener is registered for the whole page.
  fireVisibility(true);
  assert.deepEqual(calls, { stats: 2, health: 2 });
});

test('a rejected poll promise does not surface as an unhandled rejection', () => {
  const { sandbox, timers } = loadUtils();
  sandbox.startPageInterval(() => Promise.reject(new Error('offline')), 5000);
  assert.doesNotThrow(() => timers[0].fn());
});

test('a poll still in flight suppresses the next tick when its promise is returned', async () => {
  const { sandbox, timers } = loadUtils();
  let calls = 0;
  let release;
  sandbox.startPageInterval(() => {
    calls += 1;
    return new Promise((resolve) => { release = resolve; });
  }, 5000);

  timers[0].fn();
  timers[0].fn();
  assert.equal(calls, 1, 'a slow poll must not stack a second request');
  release();
  await new Promise((resolve) => setImmediate(resolve));
  timers[0].fn();
  assert.equal(calls, 2);
});

test('a bad poller registration is ignored instead of throwing', () => {
  const { sandbox, timers } = loadUtils();
  assert.equal(sandbox.startPageInterval(null, 1000), null);
  assert.equal(sandbox.startPageInterval(() => {}, 0), null);
  assert.equal(timers.length, 0);
});

// ─── Page wiring ──────────────────────────────────────────────────────────
// Each polling page, loaded for real with its repeating timers held (the test
// fires them) and document.hidden switchable. A raw setInterval, or a poller
// that bails on document.hidden instead of being suspended, would still make
// requests while hidden.
function heldTimers(window) {
  window.intervals = [];
  window.setInterval = (fn, ms) => { window.intervals.push({ fn, ms }); return window.intervals.length; };
  window.clearInterval = () => {};
  window.tabHidden = false;
  Object.defineProperty(window.document, 'hidden', { configurable: true, get: () => window.tabHidden });
}

async function pollingPage(name, api) {
  const page = await loadPage(name, { url: `http://camera.test/${name.replace('.html', '')}`, beforeScripts: heldTimers, api });
  page.tick = async () => {
    for (const { fn } of [...page.window.intervals]) fn();
    await page.settle();
  };
  page.setHidden = async (hidden) => {
    page.window.tabHidden = hidden;
    page.document.dispatchEvent(new page.window.Event('visibilitychange'));
    await page.settle();
  };
  page.count = (paths) => paths.map((p) => page.requestsTo('GET', p).length);
  return page;
}

// Polls on the visible tab, nothing at all while hidden, every poll again at
// once on refocus.
async function assertSuspends(page, polled, intervals) {
  const cadences = page.window.intervals.map(({ ms }) => ms);
  for (const ms of intervals) {
    assert.ok(cadences.filter((each) => each === ms).length >= intervals.filter((each) => each === ms).length, `a ${ms}ms poller runs`);
  }
  const loaded = page.count(polled);
  await page.tick();
  page.count(polled).forEach((n, i) => assert.ok(n > loaded[i], `${polled[i]} polls while visible`));

  await page.setHidden(true);
  const hidden = page.requests.length;
  await page.tick();
  await page.tick();
  assert.equal(page.requests.length, hidden, 'nothing is fetched while hidden');

  const before = page.count(polled);
  await page.setHidden(false);
  page.count(polled).forEach((n, i) => assert.ok(n > before[i], `${polled[i]} refreshes on refocus`));
  assert.deepEqual(page.errors, []);
}

test('the System page suspends system resource and storage polling', async () => {
  const page = await pollingPage('system.html', { 'GET /api/system/resources': {}, 'GET /api/system/storage': {} });
  try {
    await assertSuspends(page, ['/api/system/resources', '/api/system/storage'], [5000, 60000]);
  } finally {
    page.close();
  }
});

test('the camera list suspends health and resolution polling', async () => {
  const cameras = [{ id: 'c1', name: 'Front', enabled: true }];
  const page = await pollingPage('cameras.html', {
    'GET /api/cameras/health': { cameras: [] },
    'GET /api/config': { cameras },
    'GET /api/status': {},
  });
  try {
    await assertSuspends(page, ['/api/cameras/health', '/api/status'], [10000, 10000]);
  } finally {
    page.close();
  }
});

test('the alerts page suspends its status polling', async () => {
  const page = await pollingPage('alerts.html', {
    'GET /api/cameras': { cameras: [] },
    'GET /api/sound/classes': { classes: [] },
    'GET /api/persons': { persons: [] },
    'GET /api/settings/face-detection-rules': { rules: [] },
    'GET /api/users': [],
    'GET /api/settings/ai-verification/status': { configured: false },
  });
  try {
    await assertSuspends(page, ['/api/settings/ai-verification/status'], [30000, 60000]);
  } finally {
    page.close();
  }
});

test('the settings page suspends tunnel-status polling through the helper', async () => {
  const page = await pollingPage('settings.html', {
    'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
    'GET /api/settings/alert-email': {},
    'GET /api/settings/alert-push': {},
    'GET /api/settings/camera-offline': {},
    'GET /api/settings/system/cloudflare-tunnel': {},
    'GET /api/settings/system/cloudflare-tunnel/connector': {},
    'GET /api/users': [],
    'GET /api/alerts/outbox': { items: [] },
    'GET /api/camera-profile-presets': { presets: [] },
    'GET /api/config': {},
    'GET /api/system/resources': {},
  });
  try {
    await assertSuspends(page, ['/api/settings/system/cloudflare-tunnel'], [15000]);
  } finally {
    page.close();
  }
});

test('the application log drops the live tail while hidden and catches up on return', async () => {
  const page = await pollingPage('application-log.html', { 'GET /api/application-log': { entries: [] } });
  try {
    const status = () => page.text('#liveStatus');
    // The tail goes live on load.
    const [first] = page.eventSources;
    assert.ok(first, 'the live tail connects on load');
    first.open();
    assert.equal(status(), 'Live');

    await page.setHidden(true);
    assert.equal(first.closed, true, 'the stream is dropped while hidden');
    assert.equal(status(), 'Paused (tab hidden)');
    assert.equal(page.text('#liveBtn'), 'Live', 'the button still reads Live: suspending is not pausing');

    const loads = page.requestsTo('GET', '/api/application-log').length;
    await page.setHidden(false);
    assert.equal(page.requestsTo('GET', '/api/application-log').length, loads + 1, 'the tail written while hidden is re-read');
    assert.equal(page.eventSources.length, 2, 'then the stream reopens');
    assert.equal(page.eventSources[1].closed, false);

    // Pausing by hand is not undone by a tab switch, and a paused tail has
    // nothing to suspend: its status is left as the operator left it.
    page.click('#liveBtn');
    assert.equal(status(), 'Paused');
    await page.setHidden(true);
    assert.equal(status(), 'Paused');
    await page.setHidden(false);
    assert.equal(page.eventSources.length, 2);
    assert.equal(page.requestsTo('GET', '/api/application-log').length, loads + 1);
  } finally {
    page.close();
  }
});
