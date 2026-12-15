// A fresh install has no camera. /api/recordings/timeline answers that with
// 404 and the detail "No cameras configured" (pinned on the server side by
// test_recordings_timeline_without_cameras_returns_404 in
// tests/test_api_recordings_events.py), and this page turns that one reply
// into its "No Cameras" empty state - not into an error.
//
// The match is exact: web/timeline.js compares err.message with the detail
// text, so a reworded detail would silently swap the empty state for an
// error chip. This test fails if either side of that pair drifts.
//
// timeline.js touches the DOM at load, so it runs in a vm context behind the
// same lightweight stubs as test_timeline_filters.test.js. The page bootstrap
// is parked (daygleAuthReady never resolves) and the test drives loadTimeline()
// itself with an api() that rejects like the real one does on a 404.
//
// Run with:
//   node --test tests/test_timeline_no_cameras.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
// Normalise line endings so the sources also load on Windows CRLF checkouts.
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

// The detail text the server sends on 404; see
// tests/test_api_recordings_events.py::test_recordings_timeline_without_cameras_returns_404.
const NO_CAMERAS_DETAIL = 'No cameras configured';
const NO_CAMERAS_MESSAGE = 'No cameras configured. Add a camera on the Cameras page to use the timeline.';

function element() {
  return {
    innerHTML: '', textContent: '', value: '', checked: false, className: '',
    dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
    addEventListener() {}, removeEventListener() {}, appendChild() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}

// One stub root per [data-timeline-card="<kind>"], so the test can read what
// loadTimeline() wrote into each card's status line and chip.
const cards = new Map();

function cardRoot(kind) {
  const root = element();
  const parts = {
    '[data-timeline-card-hours]': element(),
    '[data-timeline-card-grid]': element(),
    '[data-timeline-card-rows]': element(),
    '[data-timeline-card-status]': element(),
    '[data-timeline-card-status-chip]': element(),
    '[data-timeline-card-key]': element(),
  };
  root.querySelector = (selector) => parts[selector] || null;
  cards.set(kind, parts);
  return root;
}

function createSandbox() {
  const sandbox = {
    window: {
      addEventListener() {}, removeEventListener() {},
      location: { search: '', pathname: '/recordings/timeline' },
      // Never resolves: the page bootstrap (and its own API calls) stays parked.
      daygleAuthReady: new Promise(() => {}),
      history: null,
    },
    document: {
      getElementById: () => element(),
      querySelector(selector) {
        const m = typeof selector === 'string' && /data-timeline-card="(\w+)"/.exec(selector);
        return m ? cardRoot(m[1]) : null;
      },
      querySelectorAll: () => [],
      createElement: () => element(),
      addEventListener() {}, removeEventListener() {},
    },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    BroadcastChannel: undefined,
    URLSearchParams,
    console,
  };
  sandbox.window.history = { replaceState() {} };
  sandbox.window.daygleUi = null;
  vm.createContext(sandbox);
  vm.runInContext(read('utils.js'), sandbox);
  vm.runInContext(read('library_filters.js'), sandbox);
  vm.runInContext(read('clip_timeline.js'), sandbox);
  vm.runInContext(read('timeline.js'), sandbox);
  return sandbox;
}

// Replace the shared api() with one that fails like apiOnce() does on a 404:
// it throws an Error whose message is the response's detail text.
function failTimelineRequests(sandbox, detail) {
  const calls = [];
  sandbox.api = async (url) => {
    calls.push(String(url));
    throw new Error(detail);
  };
  sandbox.window.api = sandbox.api;
  return calls;
}

test('a 404 "No cameras configured" becomes the No Cameras empty state', async () => {
  const sandbox = createSandbox();
  const calls = failTimelineRequests(sandbox, NO_CAMERAS_DETAIL);

  // Resolves, does not reject: the page handles this reply inline.
  await vm.runInContext('loadTimeline({ preserveSelection: false })', sandbox);

  assert.equal(calls.length, 1, 'exactly one timeline request');
  assert.ok(calls[0].startsWith('/api/recordings/timeline?'), `unexpected request ${calls[0]}`);
  assert.equal(cards.size, 4, 'Object, Motion, Sound and Continuous cards are all wired');

  for (const [kind, parts] of cards) {
    assert.equal(parts['[data-timeline-card-status]'].textContent, NO_CAMERAS_MESSAGE,
      `${kind} card: status line tells the user to add a camera`);
    const chip = parts['[data-timeline-card-status-chip]'];
    assert.equal(chip.textContent, 'No Cameras', `${kind} card: chip reads No Cameras`);
    assert.ok(chip.className.includes('chip-warn'),
      `${kind} card: chip is a warning, not an error (got "${chip.className}")`);
    assert.ok(!chip.className.includes('chip-dim'),
      `${kind} card: the chip left its Loading state`);
  }
});

test('only that exact message takes the empty-state path', async () => {
  const sandbox = createSandbox();
  failTimelineRequests(sandbox, 'Request failed: 500');

  await assert.rejects(
    vm.runInContext('loadTimeline({ preserveSelection: false })', sandbox),
    /Request failed: 500/,
    'any other failure still reaches the page-level error handler',
  );
  for (const [kind, parts] of cards) {
    const chip = parts['[data-timeline-card-status-chip]'];
    assert.notEqual(chip.textContent, 'No Cameras', `${kind} card: a real error is not an empty state`);
  }
});
