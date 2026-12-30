// The Live page's frame-blob lifecycle and the stale-response guards on the
// camera-scoped polls, driven through the real page with its poll timers held
// and object URLs recorded.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CAMERAS = [
  { id: 'c1', name: 'Front', enabled: true, detection: { zones: [] } },
  { id: 'c2', name: 'Back', enabled: true, detection: { zones: [] } },
];

function setup(window) {
  const held = [];
  window.heldIntervals = held;
  window.setInterval = (fn) => { held.push(fn); return held.length; };
  window.clearInterval = () => {};
  let next = 0;
  window.blobUrls = { created: [], revoked: [] };
  window.URL.createObjectURL = () => {
    next += 1;
    window.blobUrls.created.push(`blob:${next}`);
    return `blob:${next}`;
  };
  window.URL.revokeObjectURL = (url) => { window.blobUrls.revoked.push(url); };
}

// A route that holds its answer for camera c1 until the test releases it.
function holdable(answerFor) {
  const route = (req) => {
    const camera = new URL(req.url, 'http://x').searchParams.get('camera_id');
    if (camera === 'c1' && route.holding) {
      return new Promise((resolve) => { route.release = () => resolve(answerFor(camera)); });
    }
    return answerFor(camera);
  };
  route.holding = false;
  return route;
}

async function livePage(api = {}) {
  const page = await loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    beforeScripts: setup,
    api: {
      'GET /api/config': { cameras: CAMERAS },
      'GET /api/cameras': { cameras: CAMERAS },
      'GET /api/live/detection-status': { detections: [] },
      'GET /api/live/snapshot': {},
      ...api,
    },
  });
  page.tick = async () => {
    for (const fire of [...page.window.heldIntervals]) fire();
    await page.settle();
  };
  page.frame = page.$('#liveFrame, img.live-frame');
  page.fire = (name) => page.frame.dispatchEvent(new page.window.Event(name));
  return page;
}

test('the previous frame blob is released on load AND on decode error', async () => {
  const page = await livePage();
  try {
    const { blobUrls } = page.window;
    assert.equal(page.frame.getAttribute('src'), 'blob:1');
    page.fire('load');
    await page.tick();
    assert.equal(page.frame.getAttribute('src'), 'blob:2');
    // A frame that fails to decode never fires 'load'; releasing only there
    // leaked one JPEG blob per failed refresh.
    page.fire('error');
    assert.deepEqual([...blobUrls.revoked], ['blob:1']);
    await page.tick();
    page.fire('load');
    assert.deepEqual([...blobUrls.revoked], ['blob:1', 'blob:2']);
    assert.ok(!blobUrls.revoked.includes(page.frame.getAttribute('src')), 'the frame on screen is kept');
  } finally {
    page.close();
  }
});

test('a frame fetched for a camera that is no longer selected is dropped', async () => {
  const snapshot = holdable(() => ({}));
  snapshot.holding = true;
  const page = await livePage({ 'GET /api/live/snapshot': snapshot });
  try {
    const { blobUrls } = page.window;
    page.input('#cameraSelect', 'c2', 'change');
    await page.settle();
    snapshot.release();
    await page.settle();
    // Dropped before a new object URL is minted, so nothing leaks either.
    assert.deepEqual([...blobUrls.created], []);
    assert.equal(page.frame.getAttribute('src') || '', '');
    snapshot.holding = false;
    await page.tick();
    assert.match(page.requestsTo('GET', '/api/live/snapshot').at(-1).url, /camera_id=c2/, 'the next tick fetches the new camera');
    assert.deepEqual([...blobUrls.created], ['blob:1']);
  } finally {
    page.close();
  }
});

test('a detection status for a previously selected camera is ignored', async () => {
  const status = holdable((camera) => (camera === 'c1'
    ? { detections: [], inference_wait_ms: 5, inference_ms: 7 }
    : { detections: [], inference_wait_ms: 1500, inference_ms: 40 }));
  const page = await livePage({ 'GET /api/live/detection-status': status });
  try {
    assert.equal(page.text('#streamDetailQueue'), 'Wait 5ms / Run 7ms', 'c1 status renders while c1 is selected');
    status.holding = true;
    await page.tick();
    page.input('#cameraSelect', 'c2', 'change');
    await page.settle();
    assert.equal(page.text('#streamDetailQueue'), 'Wait 1.5s / Run 40ms');
    status.release();
    await page.settle();
    assert.equal(page.text('#streamDetailQueue'), 'Wait 1.5s / Run 40ms', 'the late c1 answer is not drawn on c2');
  } finally {
    page.close();
  }
});

test('a timeline load superseded by a newer one is discarded', async () => {
  let release;
  const timeline = (req) => {
    const day = new URL(req.url, 'http://x').searchParams.get('day');
    const payload = { day, camera: { id: 'c1' }, cameras: [{ id: 'c1', name: 'Front' }], recordings: [] };
    if (day === '2026-01-01') return new Promise((resolve) => { release = () => resolve(payload); });
    return payload;
  };
  const page = await loadPage('timeline.html', {
    url: 'http://camera.test/timeline',
    api: { 'GET /api/overlay/box_colors': {}, 'GET /api/config': { cameras: CAMERAS }, 'GET /api/recordings/timeline': timeline },
  });
  try {
    page.input('#timelineDate', '2026-01-01', 'change');
    await page.settle();
    page.input('#timelineDate', '2026-01-02', 'change');
    await page.settle();
    assert.equal(page.$('#timelineDate').value, '2026-01-02');
    release();
    await page.settle();
    assert.equal(page.$('#timelineDate').value, '2026-01-02', 'the older day does not replace the newer one');
  } finally {
    page.close();
  }
});

test('a camera that is switched off is shown as off and never asked for a picture', async () => {
  const cameras = [CAMERAS[0], { ...CAMERAS[1], enabled: false }];
  const page = await livePage({ 'GET /api/cameras': { cameras } });
  try {
    const asked = () => page.requestsTo('GET', '/api/live/snapshot').filter((req) => /camera_id=c2/.test(req.url)).length;
    page.window.eval("viewMode = 'all'; syncViewMode()");
    await page.tick();
    const tiles = page.$$('.live-camera-tile');
    assert.equal(tiles[1].querySelector('img').getAttribute('src'), null);
    assert.equal(tiles[1].querySelector('img').hidden, true);
    assert.match(tiles[0].querySelector('img').getAttribute('src'), /camera_id=c1/);
    assert.equal(tiles[1].querySelector('.live-status').textContent, 'OFF');
    assert.equal(tiles[1].querySelector('.live-camera-tile-meta').textContent, 'Switched off');

    page.window.eval("viewMode = 'single'; setSelectedCamera('c2')");
    await page.tick();
    assert.equal(asked(), 0);
    assert.equal(page.window.eval('liveEls.status.textContent'), 'Camera is switched off');
  } finally {
    page.close();
  }
});
