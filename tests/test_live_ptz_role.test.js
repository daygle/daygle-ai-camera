// The Live page's pan/tilt pad (web/live.js): only admins may move a camera,
// so only they get the buttons.
//
// Run with:
//   node --test tests/test_live_ptz_role.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CAMERAS = [{ id: 'c1', name: 'Front', enabled: true, ptz: { enabled: true }, detection: { zones: [] } }];

for (const [role, hidden] of [['admin', false], ['viewer', true]]) {
  test(`pan/tilt buttons, signed in as ${role}`, async () => {
    const page = await loadPage('live.html', {
      url: 'http://camera.test/live?camera=c1',
      api: {
        'GET /api/auth/me': { user: { id: 1, username: 'someone', role }, csrf_token: 'token' },
        'GET /api/config': { cameras: CAMERAS },
        'GET /api/cameras': { cameras: CAMERAS },
        'GET /api/live/detection-status': { detections: [] },
      },
    });
    try {
      assert.equal(page.$('#livePtzToggleGroup').hidden, hidden);
      assert.equal(page.$('#ptzOverlay').hidden, hidden);
      assert.deepEqual(page.errors, []);
    } finally {
      page.close();
    }
  });
}
