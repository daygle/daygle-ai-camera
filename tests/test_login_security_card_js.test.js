// The Login Security card on the Settings page (Settings → Network & Access →
// Login Security), driven through the real page.
//
// The card is <form id="authSettingsForm">: Session Timeout (hours), Max
// Login Attempts and Lockout Minutes, loaded from GET /api/settings/system
// (settings.auth) and saved with PUT /api/settings/system/auth. The HTML
// bounds mirror the backend validator in app/payload_validators.py
// (0.25-720 hours, 1-100 attempts, 1-1440 minutes), so the browser rejects
// out-of-range input first.
//
// Run with:
//   node --test tests/test_login_security_card_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const AUTH_FIELDS = [
  { name: 'session_timeout_hours', min: '0.25', max: '720', step: '0.25', default: '12' },
  { name: 'max_login_attempts', min: '1', max: '100', default: '5' },
  { name: 'lockout_minutes', min: '1', max: '1440', default: '15' },
];

function settingsPage({ auth = {}, api = {} } = {}) {
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      'PUT /api/settings/system/auth': (req) => req.body,
      ...api,
    },
  });
}

test('the card carries exactly the three fields, as numbers with the backend bounds', async () => {
  const page = await settingsPage();
  try {
    const form = page.$('#authSettingsForm');
    const named = [...form.elements].filter((el) => el.name);
    assert.deepEqual(named.map((el) => el.name).sort(), AUTH_FIELDS.map((field) => field.name).sort());
    for (const field of AUTH_FIELDS) {
      const input = form.elements[field.name];
      assert.equal(input.type, 'number', field.name);
      assert.equal(input.min, field.min, `${field.name} min`);
      assert.equal(input.max, field.max, `${field.name} max`);
      if (field.step) assert.equal(input.step, field.step, `${field.name} step`);
    }
  } finally {
    page.close();
  }
});

test('missing values show the documented defaults; saved ones are shown as saved', async () => {
  const empty = await settingsPage();
  try {
    for (const field of AUTH_FIELDS) {
      assert.equal(empty.$('#authSettingsForm').elements[field.name].value, field.default, field.name);
    }
  } finally {
    empty.close();
  }
  const saved = await settingsPage({ auth: { session_timeout_hours: 1.5, max_login_attempts: 3, lockout_minutes: 60 } });
  try {
    const form = saved.$('#authSettingsForm');
    assert.deepEqual(AUTH_FIELDS.map((field) => form.elements[field.name].value), ['1.5', '3', '60']);
  } finally {
    saved.close();
  }
});

test('Save, outside the form, sends typed values and leaves a cleared field out', async () => {
  const page = await settingsPage();
  try {
    const form = page.$('#authSettingsForm');
    const save = page.$('button[type="submit"][form="authSettingsForm"]');
    assert.ok(save, 'Save Login Security must reference the form id');
    assert.ok(!form.contains(save));
    assert.equal(save.form, form);

    page.input(form.elements.session_timeout_hours, '1.5');
    page.input(form.elements.max_login_attempts, '7');
    // A cleared field is sent blank ("leave unchanged"), never as 0, which
    // is below every minimum.
    page.input(form.elements.lockout_minutes, '');
    page.click(save);
    await page.settle();

    const [put] = page.requestsTo('PUT', '/api/settings/system/auth');
    assert.deepEqual({ ...put.body }, { session_timeout_hours: 1.5, max_login_attempts: 7, lockout_minutes: '' });
    assert.equal(page.text('#systemMessage'), 'Login security settings saved.');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('the attempt and lockout counts are sent as integers', async () => {
  const page = await settingsPage();
  try {
    const form = page.$('#authSettingsForm');
    page.input(form.elements.max_login_attempts, '7.9');
    page.input(form.elements.lockout_minutes, '30.5');
    // Submitted directly: a click would stop at the browser's step check.
    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    const { body } = page.requestsTo('PUT', '/api/settings/system/auth')[0];
    assert.equal(body.max_login_attempts, 7);
    assert.equal(body.lockout_minutes, 30);
    assert.equal(body.session_timeout_hours, 12);
    page.input(form.elements.session_timeout_hours, '0.75');
    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    assert.equal(page.requestsTo('PUT', '/api/settings/system/auth')[1].body.session_timeout_hours, 0.75);
  } finally {
    page.close();
  }
});
