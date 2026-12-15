// Settings → Maintenance → Log Maintenance, driven through the real page.
//
// The card clears the Camera Log (camera_diagnostics) and the AI Log
// (ai_diagnostics), mirroring the "Clear Log" buttons on /camera-log and
// /ai-log. Both DELETE endpoints are admin-gated server-side.
//
// Run with:
//   node --test tests/test_settings_log_maintenance_js.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

function settingsPage() {
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      'DELETE /api/camera-log': { deleted: 12 },
      'DELETE /api/ai-log': { deleted: 3 },
    },
  });
}

for (const [button, endpoint, question, message] of [
  ['#purgeCameraLogBtn', '/api/camera-log', 'Clear all camera diagnostic events? This cannot be undone.', 'Cleared 12 camera log event(s).'],
  ['#clearAiLogBtn', '/api/ai-log', 'Clear all AI log events? This cannot be undone.', 'Cleared 3 AI log event(s).'],
]) {
  test(`${button} sits in Log Maintenance and clears ${endpoint} after a confirm`, async () => {
    const page = await settingsPage();
    try {
      const card = page.$(button).closest('#panel-maintenance');
      assert.ok(card, 'the button is on the Maintenance panel');
      assert.match(card.textContent, /Log Maintenance/);

      const asked = [];
      page.window.confirm = (text) => { asked.push(text); return false; };
      page.click(button);
      await page.settle();
      assert.deepEqual(asked, [question]);
      assert.equal(page.requestsTo('DELETE', endpoint).length, 0, 'a cancelled confirm deletes nothing');

      page.window.confirm = () => true;
      page.click(button);
      await page.settle();
      assert.equal(page.requestsTo('DELETE', endpoint).length, 1);
      assert.equal(page.text('#systemMessage'), message);
      assert.deepEqual(page.errors, []);
    } finally {
      page.close();
    }
  });
}

test('a refused clear shows the server reason', async () => {
  const page = await settingsPage();
  try {
    page.route('DELETE /api/ai-log', { status: 403, body: { detail: 'Admin access required' } });
    page.click('#clearAiLogBtn');
    await page.settle();
    assert.equal(page.text('#systemMessage'), 'Admin access required');
    assert.deepEqual(page.toasts().at(-1), { text: 'Admin access required', error: true });
  } finally {
    page.close();
  }
});
