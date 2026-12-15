// The "Reset Defaults" buttons on the Settings page (Live Performance,
// Recording Clips, Retention), driven through the real page.
//
// Each button refills its form from FORM_DEFAULTS in web/settings.js - the
// same map loadSettings() falls back to when the API omits a key - behind a
// confirm, and nothing is persisted until the user presses Save.
//
// Run with:
//   node --test tests/test_settings_reset_defaults_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

// Settings the server returns; empty sections make every form show defaults.
const SYSTEM = { live: {}, recording: {}, storage: {}, auth: {}, cloudflare_tunnel: {} };

function settingsPage(api = {}) {
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': SYSTEM,
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      ...api,
    },
  });
}

const values = (form) => [...form.elements].filter((el) => el.name).map((el) => [el.name, el.value]);

// Move every named field of a form off the value it shows now.
function scramble(page, form) {
  for (const el of [...form.elements].filter((field) => field.name)) {
    if (el.tagName === 'SELECT') {
      const other = [...el.options].find((option) => option.value !== el.value);
      if (other) el.value = other.value;
    } else {
      el.value = el.value === '7' ? '8' : '7';
    }
  }
  form.dispatchEvent(new page.window.Event('change'));
}

test('every Live Performance field has a default and every default has a field', async () => {
  const page = await settingsPage();
  try {
    assert.equal(page.$('#liveSettingsForm [name="snapshot_refresh_ms"]').value, '500', 'the page loaded its settings');
    const fieldNames = new Set(values(page.$('#liveSettingsForm')).map(([name]) => name));
    const defaults = Object.keys(page.window.eval('FORM_DEFAULTS.live'));
    assert.ok(defaults.length > 0);
    assert.deepEqual([...fieldNames].sort(), [...new Set(defaults)].sort());
  } finally {
    page.close();
  }
});

for (const [button, formId, message] of [
  ['#resetLiveDefaultsBtn', '#liveSettingsForm', 'Live Performance fields reset to defaults. Save to apply.'],
  ['#resetRecordingDefaultsBtn', '#recordingSettingsForm', 'Recording Clips fields reset to defaults. Save to apply.'],
  ['#resetRetentionDefaultsBtn', '#retentionSettingsForm', 'Retention fields reset to defaults. Save to apply.'],
]) {
  test(`${button} restores every field of ${formId} without saving`, async () => {
    const page = await settingsPage();
    try {
      const form = page.$(formId);
      const defaults = values(form);
      scramble(page, form);
      assert.notDeepEqual(values(form), defaults);
      const requestsBefore = page.requests.length;

      page.click(button);
      await page.settle();
      assert.deepEqual(values(form), defaults);
      assert.equal(page.text('#systemMessage'), message);
      assert.equal(page.requests.length, requestsBefore, 'a reset must not persist anything itself');
      assert.deepEqual(page.errors, []);
    } finally {
      page.close();
    }
  });

  test(`${button} is a plain button behind a confirm`, async () => {
    const page = await settingsPage();
    try {
      const btn = page.$(button);
      assert.equal(btn.type, 'button', 'it must never submit the form');
      assert.ok(btn.classList.contains('secondary'));
      const form = page.$(formId);
      scramble(page, form);
      const scrambled = values(form);
      const asked = [];
      page.window.confirm = (text) => { asked.push(text); return false; };
      page.click(button);
      await page.settle();
      assert.equal(asked.length, 1);
      assert.match(asked[0], /Nothing changes until you save\./);
      assert.deepEqual(values(form), scrambled, 'a cancelled confirm leaves the form alone');
    } finally {
      page.close();
    }
  });
}

test('the reset buttons carry the reset icon', async () => {
  const page = await settingsPage();
  try {
    const icon = page.document.createElement('div');
    icon.innerHTML = page.window.eval('DAYGLE_BUTTON_ICONS.reset');
    for (const id of ['resetLiveDefaultsBtn', 'resetRecordingDefaultsBtn', 'resetRetentionDefaultsBtn']) {
      const btn = page.$(`#${id}`);
      assert.ok(btn.classList.contains('daygle-icon-button'), id);
      assert.equal(btn.firstElementChild.outerHTML, icon.firstElementChild.outerHTML, id);
      assert.equal(btn.textContent.trim(), 'Reset Defaults');
    }
  } finally {
    page.close();
  }
});

test('a tunnel status refresh keeps an edited autostart, and an untouched token is not sent', async () => {
  const tunnel = { configured: true, source: 'database', running: true, autostart: true };
  const page = await settingsPage({
    'GET /api/settings/system/cloudflare-tunnel': tunnel,
    'PUT /api/settings/system/cloudflare-tunnel': (req) => ({ ...tunnel, ...req.body }),
  });
  try {
    const form = page.$('#cloudflareTunnelForm');
    await page.window.refreshCloudflareTunnel();
    assert.equal(form.elements.autostart.value, 'true');
    page.input(form.elements.autostart, 'false', 'change');
    await page.window.refreshCloudflareTunnel();
    assert.equal(form.elements.autostart.value, 'false', 'the refresh must not overwrite the draft');

    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    const saved = page.requestsTo('PUT', '/api/settings/system/cloudflare-tunnel')[0].body;
    assert.equal(saved.autostart, false);
    assert.ok(!('token' in saved), 'an untouched token field must keep the saved token');

    // Once the draft is saved, the server's value applies again.
    await page.window.refreshCloudflareTunnel();
    assert.equal(form.elements.autostart.value, 'true');

    page.input(form.elements.token, 'new-token');
    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    assert.equal(page.requestsTo('PUT', '/api/settings/system/cloudflare-tunnel')[1].body.token, 'new-token');
    assert.match(page.document.body.textContent, /Leave the token field untouched to keep the saved token/);
  } finally {
    page.close();
  }
});
