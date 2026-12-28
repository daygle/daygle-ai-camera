// The live overlay and its Vision chips hide objects the selected camera does
// not watch. The browser used to decide that from the raw zone rule labels, so
// a ``pet``/``animal`` group rule never drew the cat it alerted on, and an
// alert-only rule (Record off, delivery on an alert schedule) never drew its
// object at all. The server now sends ``watched_labels`` resolved with the
// alert engine's own matcher; the rule-derived list is only the fallback.
//
// Driven through the real Live page, with a canvas context that records the
// boxes drawn and a sized frame.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

function setup(window) {
  const held = [];
  window.heldIntervals = held;
  window.setInterval = (fn) => { held.push(fn); return held.length; };
  window.clearInterval = () => {};
  window.requestAnimationFrame = () => 0;
  window.cancelAnimationFrame = () => {};
  window.clock = 1000;
  window.performance.now = () => window.clock;
  for (const [prop, value] of [['clientWidth', 640], ['clientHeight', 360]]) {
    Object.defineProperty(window.HTMLElement.prototype, prop, { configurable: true, get: () => value });
  }
  // A 2D context that records what is drawn.
  window.drawn = [];
  window.HTMLCanvasElement.prototype.getContext = function getContext() {
    if (this.recordingContext) return this.recordingContext;
    const state = {};
    this.recordingContext = new Proxy(state, {
      get(target, prop) {
        if (prop in target) return target[prop];
        if (prop === 'measureText') return (text) => ({ width: String(text).length * 6 });
        return (...args) => { if (prop === 'strokeRect') window.drawn.push(args); };
      },
      set(target, prop, value) { target[prop] = value; return true; },
    });
    return this.recordingContext;
  };
}

const sample = (n, detections, extra = {}) => ({
  state: 'checked', updated_at: `t${n}`, detections, ...extra,
});

async function livePage(camera, statuses, frameHeaders = {}) {
  let call = 0;
  const page = await loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    beforeScripts: setup,
    api: {
      'GET /api/config': { cameras: [camera] },
      'GET /api/cameras': { cameras: [camera] },
      'GET /api/live/detection-status': () => statuses[Math.min(call++, statuses.length - 1)],
      'GET /api/live/snapshot': { status: 200, body: {}, headers: frameHeaders },
    },
  });
  page.tick = async () => {
    for (const fire of [...page.window.heldIntervals]) fire();
    await page.settle();
  };
  page.boxes = () => {
    page.window.drawn.length = 0;
    page.window.drawLiveOverlay();
    return page.window.drawn.map(([x, y, w, h]) => [x, y, w, h].map(Math.round));
  };
  page.vision = () => page.text('#liveVisionBody');
  return page;
}

const camera = (rules) => ({ id: 'c1', name: 'Front', enabled: true, detection: { zones: [{ name: 'Yard', object_rules: rules }] } });
const cat = { label: 'cat', confidence: 0.9, box: { x: 0.25, y: 0.25, width: 0.25, height: 0.5 } };
const plant = { label: 'potted plant', confidence: 0.8, box: { x: 0.6, y: 0.1, width: 0.1, height: 0.1 } };

test('server watched labels decide what the live view shows', async () => {
  // Without the server list the raw "pet" rule label cannot match the cat.
  let page = await livePage(camera([{ label: 'pet', enabled: true }]), [sample(1, [cat, plant])]);
  try {
    assert.deepEqual(page.boxes(), []);
    assert.doesNotMatch(page.vision(), /Cat/);
  } finally {
    page.close();
  }
  page = await livePage(camera([{ label: 'pet', enabled: true }]), [sample(1, [cat, plant], { watched_labels: ['Cat '] })]);
  try {
    assert.deepEqual(page.boxes(), [[160, 90, 160, 180]], 'the cat is boxed, the plant is not');
    assert.match(page.vision(), /Cat\s*90%/);
    assert.doesNotMatch(page.vision(), /Potted plant/i);
  } finally {
    page.close();
  }
});

test('the fallback list counts delivery on alert schedules', async () => {
  const car = { ...plant, label: 'car' };
  const page = await livePage(camera([
    { label: 'cat', enabled: true, record_on_detect: false, alert_schedules: [{ push_enabled: true }] },
    { label: 'car', enabled: true, record_on_detect: false, alert_schedules: [{ push_enabled: false }] },
  ]), [sample(1, [cat, car])]);
  try {
    assert.match(page.vision(), /Cat/, 'an alert-only rule delivering on a schedule is watched');
    assert.doesNotMatch(page.vision(), /Car/, 'a rule that neither records nor delivers is not');
    assert.equal(page.boxes().length, 1);
  } finally {
    page.close();
  }
});

test('live boxes are placed at the displayed frame, not the wall clock', async () => {
  // The picture is a still JPEG refreshed every snapshot interval. Advancing
  // the overlay clock with performance.now() while that frame stays on screen
  // slid moving boxes ahead of the frozen picture.
  const at = (x) => ({ ...cat, track_id: 7, box: { ...cat.box, x } });
  const page = await livePage(camera([{ label: 'cat', enabled: true }]), [
    sample(1, [at(0.1)], { frame_timestamp: 100 }),
    sample(2, [at(0.2)], { frame_timestamp: 100.5 }),
  ], { 'X-Frame-Timestamp': '100.5' });
  try {
    await page.tick();
    page.$('#liveFrame').dispatchEvent(new page.window.Event('load'));
    const shown = page.boxes();
    assert.deepEqual(shown, [[128, 90, 160, 180]], 'the box sits where the cat was in the displayed frame');
    page.window.clock += 400;
    assert.deepEqual(page.boxes(), shown, 'time passing on the same frame does not move it');
  } finally {
    page.close();
  }
});

test('the live boxes follow each new picture, not the slower status card', async () => {
  const at = (x) => ({ ...cat, track_id: 7, box: { ...cat.box, x } });
  const headers = { 'X-Frame-Timestamp': '100' };
  const page = await livePage(camera([{ label: 'cat', enabled: true }]), [
    sample(1, [at(0.1)], { frame_timestamp: 100 }),
    sample(2, [at(0.2)], { frame_timestamp: 101 }),
    // The motion meter moved on, the check is still the same one.
    sample(3, [at(0.2)], { frame_timestamp: 101 }),
    // A slow answer from before.
    sample(4, [at(0.1)], { frame_timestamp: 100 }),
  ], headers);
  const nextPicture = async (timestamp) => {
    page.window.clock += 500;
    page.$('#liveFrame').dataset.frameTimestamp = String(timestamp);
    page.$('#liveFrame').dispatchEvent(new page.window.Event('load'));
    await page.settle();
    return page.boxes().map(([x]) => x);
  };
  try {
    // 0.1 of a 640 px picture per second; the picture is half a second past the check.
    assert.deepEqual(await nextPicture(101.5), [160]);
    assert.deepEqual(await nextPicture(101.5), [160], 'the same check again keeps the speed it measured');
    assert.deepEqual(await nextPicture(101.5), [160], 'a late answer does not move the box back');
  } finally {
    page.close();
  }
});

test('no speed is worked out across two different clocks', async () => {
  const at = (x) => ({ ...cat, track_id: 7, box: { ...cat.box, x } });
  const page = await livePage(camera([{ label: 'cat', enabled: true }]), [
    sample(1, [at(0.1)]),
    sample(2, [at(0.2)], { frame_timestamp: 101 }),
  ]);
  try {
    page.window.clock += 500;
    page.$('#liveFrame').dataset.frameTimestamp = '101.5';
    page.$('#liveFrame').dispatchEvent(new page.window.Event('load'));
    await page.settle();
    assert.equal(page.window.eval('liveAiTrackPrevDetections'), null);
    assert.deepEqual(page.boxes().map(([x]) => x), [128]);
  } finally {
    page.close();
  }
});

test('the events page says a held-back candidate alert was not sent', async () => {
  const page = await loadPage('events.html', {
    url: 'http://camera.test/events',
    api: { 'GET /api/cameras': { cameras: [] }, 'GET /api/library/facets': {}, 'GET /api/events': { items: [] } },
  });
  try {
    const held = page.window.aiVerificationInfo({ status: 'error', delivered: false, labels: {} });
    assert.match(held.summary, /^Notification not sent/);
    const sent = page.window.aiVerificationInfo({ status: 'error', delivered: true, labels: {} });
    assert.match(sent.summary, /sent unverified/);
  } finally {
    page.close();
  }
});
