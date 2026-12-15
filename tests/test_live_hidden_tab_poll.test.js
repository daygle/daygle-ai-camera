// The Live page must not keep polling while its tab is hidden, and must
// resume at once when the tab is refocused. Driven through the real page with
// its poll timers held, so the test fires them itself.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CAMERAS = [{ id: 'c1', name: 'Front', enabled: true, detection: { zones: [] } }];

// Hold every repeating timer and make document.hidden switchable.
function heldTimers(window) {
  const held = [];
  window.heldIntervals = held;
  window.setInterval = (fn) => { held.push(fn); return held.length; };
  window.clearInterval = () => {};
  window.tabHidden = false;
  Object.defineProperty(window.document, 'hidden', { configurable: true, get: () => window.tabHidden });
}

async function livePage() {
  const page = await loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    beforeScripts: heldTimers,
    api: {
      'GET /api/config': { cameras: CAMERAS },
      'GET /api/cameras': { cameras: CAMERAS },
      'GET /api/live/detection-status': { detections: [] },
      'GET /api/live/snapshot': {},
    },
  });
  page.polls = () => ({
    frames: page.requestsTo('GET', '/api/live/snapshot').length,
    status: page.requestsTo('GET', '/api/live/detection-status').length,
  });
  page.tick = async () => {
    for (const fire of [...page.window.heldIntervals]) fire();
    await page.settle();
  };
  return page;
}

test('the polls run while the tab is visible', async () => {
  const page = await livePage();
  try {
    const before = page.polls();
    assert.ok(before.frames > 0 && before.status > 0, 'the page loads a frame and the status');
    await page.tick();
    const after = page.polls();
    assert.ok(after.frames > before.frames, 'the frame poll runs');
    assert.ok(after.status > before.status, 'the status poll runs');
  } finally {
    page.close();
  }
});

test('a hidden tab makes no frame or status requests, and refocus resumes both at once', async () => {
  const page = await livePage();
  try {
    page.window.tabHidden = true;
    page.document.dispatchEvent(new page.window.Event('visibilitychange'));
    const hidden = page.polls();
    await page.tick();
    await page.tick();
    assert.deepEqual(page.polls(), hidden, 'nothing is fetched while hidden');

    page.window.tabHidden = false;
    page.document.dispatchEvent(new page.window.Event('visibilitychange'));
    await page.settle();
    const resumed = page.polls();
    assert.equal(resumed.frames, hidden.frames + 1, 'the frame refreshes on refocus, before the next tick');
    assert.equal(resumed.status, hidden.status + 1, 'the status refreshes on refocus, before the next tick');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});
