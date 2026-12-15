// The central inference scheduler records queue wait separately from cycle
// run time (app/inference_scheduler.py) and publishes both on the live
// detection status payload as inference_wait_ms / inference_ms. The Live page
// shows them in the stream details card, so an oversubscribed detector (long
// wait) is distinguishable from a slow model (long run). Driven through the
// real page.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const CAMERAS = [{ id: 'c1', name: 'Front', enabled: true, detection: { zones: [] } }];

function livePage(status) {
  return loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    api: {
      'GET /api/config': { cameras: CAMERAS },
      'GET /api/cameras': { cameras: CAMERAS },
      'GET /api/live/detection-status': { detections: [], ...status },
    },
  });
}

for (const [status, shown] of [
  [{ inference_wait_ms: 2.4, inference_ms: 323.4 }, 'Wait 2ms / Run 323ms'],
  [{ inference_wait_ms: 1500, inference_ms: 1523 }, 'Wait 1.5s / Run 1.5s'],
  [{ inference_ms: 40 }, '-'],
  [{}, '-'],
]) {
  test(`the Detection Queue reads "${shown}" for ${JSON.stringify(status)}`, async () => {
    const page = await livePage(status);
    try {
      assert.equal(page.text('#streamDetailQueue'), shown);
      assert.deepEqual(page.errors, []);
    } finally {
      page.close();
    }
  });
}

test('the readout is labelled Detection Queue, with help, and Stream Source is gone', async () => {
  const page = await livePage({ inference_wait_ms: 1, inference_ms: 2 });
  try {
    const field = page.$('#streamDetailQueue').parentElement;
    assert.match(field.textContent, /Detection Queue/);
    assert.ok(field.querySelector('.info-tip'), 'the field explains wait vs run');
    // Only one stream exists per camera, so the field carried a constant.
    assert.doesNotMatch(page.document.body.textContent, /Stream Source/);
  } finally {
    page.close();
  }
});

test('the info-tip in the stream details card stays inline (CSS, checked as text)', () => {
  // .status-panel span sets display:block at (0,1,1) and would stack the help
  // circle onto its own line; the card needs the (0,2,0) scoped override.
  const css = readFileSync(path.join(WEB_DIR, 'styles.css'), 'utf8');
  assert.match(css, /\.status-panel \.info-tip \{[^}]*display: inline-flex;/);
});
