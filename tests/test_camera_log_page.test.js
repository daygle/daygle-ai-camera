// The Camera Log page (/camera-log), driven through the real page. The checks
// it shares with the AI Log live in tests/helpers/log_page_checks.mjs.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';
import { logPageHelpers, sharedLogPageTests } from './helpers/log_page_checks.mjs';

const options = { page: 'camera-log', api: '/api/camera-log', eventType: 'camera_offline' };
const { open } = logPageHelpers(options);

sharedLogPageTests(options);

test('the PTZ auto-track events are filterable and named in the page copy', async () => {
  const page = await open();
  try {
    const values = page.$$('#filterEventType option').map((option) => option.value);
    for (const value of ['ptz_track_acquired', 'ptz_track_switched', 'ptz_track_lost', 'ptz_move_failed', 'ptz_no_home_preset']) {
      assert.ok(values.includes(value), `${value} missing from the filter`);
    }
    assert.match(page.text('main'), /PTZ auto-track following/);
    assert.equal(page.$('.page-tab.active').getAttribute('href'), '/camera-log');
  } finally {
    page.close();
  }
});

test('log labels are Title Case with acronyms kept', async () => {
  const page = await loadPage('camera-log.html', { api: { 'GET /api/cameras': { cameras: [] }, 'GET /api/camera-log': { entries: [] } } });
  try {
    const { logLabel } = page.window;
    assert.equal(logLabel('stderr_tail'), 'Stderr Tail');
    assert.equal(logLabel('gpu_fallback'), 'GPU Fallback');
    assert.equal(logLabel('camera_id'), 'Camera ID');
    assert.equal(logLabel('sha256'), 'SHA-256');
    assert.equal(logLabel('update_check'), 'Update Check');
    assert.equal(logLabel(''), '');
  } finally {
    page.close();
  }
});
