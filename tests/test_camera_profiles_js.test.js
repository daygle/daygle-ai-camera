// Settings > Camera Profiles (camera-profiles.js) and the shared profile
// field definitions (profile-fields.js), driven through the real Settings page.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const PRESETS = [
  { id: 'builtin-day', name: 'Balanced (Day)', mode: 'day', builtin: true, settings: { detection_interval_seconds: 0.3 }, used_by: [] },
  { id: 'mine', name: 'Driveway', mode: 'day', builtin: false, settings: { ingest_frame_fps: 8 }, used_by: ['Front'] },
  { id: 'spare', name: 'Spare', mode: 'night', builtin: false, settings: {}, used_by: [] },
];

function settingsPage() {
  let presets = PRESETS.map((preset) => ({ ...preset }));
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      'GET /api/config': { live: {} },
      'GET /api/camera-profile-presets': () => ({ presets }),
      'POST /api/camera-profile-presets': (req) => {
        const saved = { id: 'new', builtin: false, used_by: [], ...req.body };
        presets = [...presets, saved];
        return saved;
      },
      'PUT /api/camera-profile-presets/mine': (req) => ({ ...presets[1], ...req.body }),
      'DELETE /api/camera-profile-presets/spare': () => {
        presets = presets.filter((preset) => preset.id !== 'spare');
        return {};
      },
    },
  });
}

const submit = (page, form) => form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));

test('profile fields cover the profile keys and never the legacy motion keys', async () => {
  const page = await settingsPage();
  try {
    const groups = page.window.eval('PROFILE_FIELD_GROUPS');
    const keys = groups.flatMap((group) => group.fields.map((field) => field.key));
    assert.deepEqual(Array.from(groups, (group) => group.title), ['Detection Timing', 'Confirmation', 'Object Detection', 'Motion']);
    assert.equal(new Set(keys).size, keys.length);
    for (const key of ['detection_interval_seconds', 'object_detection_second_look', 'object_detection_low_light',
      'adaptive_detection_enabled', 'motion_shadow_suppression', 'periodic_scan_interval_seconds']) {
      assert.ok(keys.includes(key), key);
    }
    for (const legacy of ['motion_gate_fraction', 'motion_scale_fraction', 'motion_background_alpha', 'motion_algorithm']) {
      assert.ok(!keys.includes(legacy), legacy);
    }
  } finally {
    page.close();
  }
});

test('field parsing and the one-line summary', async () => {
  const page = await settingsPage();
  try {
    const { parseProfileField, profileSummary } = page.window;
    assert.equal(parseProfileField({ kind: 'number' }, '0.3'), 0.3);
    assert.equal(parseProfileField({ kind: 'number' }, ''), null);
    assert.equal(parseProfileField({ kind: 'select' }, 'true'), true);
    assert.equal(parseProfileField({ kind: 'select' }, '2x2'), '2x2');
    assert.equal(profileSummary({}), '');
    assert.equal(
      profileSummary({ detection_interval_seconds: 0.3, ingest_frame_fps: 8, object_detection_tiling: '2x2', object_detection_second_look: true, motion_frame_width: 640 }),
      'Interval 0.3 s · 8 fps · Tiling 2 × 2 · Second Look On · +1 more',
    );
  } finally {
    page.close();
  }
});

test('the library lists your profiles first; built-ins are read-only and in-use ones cannot be deleted', async () => {
  const page = await settingsPage();
  try {
    assert.ok(page.$('[data-tab="profiles"]'), 'Settings has a Profiles tab');
    const dayRows = page.$$('#profileListDay .profile-row');
    assert.deepEqual(dayRows.map((row) => row.dataset.profileId), ['mine', 'builtin-day']);
    const actions = (row) => [...row.querySelectorAll('button')].map((button) => button.textContent);
    assert.deepEqual(actions(dayRows[1]), ['View', 'Duplicate']);
    assert.deepEqual(actions(dayRows[0]), ['Edit', 'Duplicate', 'Delete']);
    assert.equal(dayRows[0].querySelector('[data-profile-delete]').disabled, true, 'used by Front');
    assert.match(dayRows[0].textContent, /Used by Front/);
    assert.equal(page.$('#profileListNight [data-profile-delete="spare"]').disabled, false);

    page.click('[data-profile-view="builtin-day"]');
    const form = page.$('#profileEditor form');
    assert.ok([...form.querySelectorAll('select, input')].every((control) => control.disabled));
    assert.equal(form.querySelector('button[type="submit"]'), null);
  } finally {
    page.close();
  }
});

test('duplicating creates a new profile through POST', async () => {
  const page = await settingsPage();
  try {
    page.click('[data-profile-duplicate="builtin-day"]');
    const form = page.$('#profileEditor form');
    assert.equal(form.querySelector('[name="profile_name"]').value, 'Balanced Copy');
    submit(page, form);
    await page.settle();
    const [post] = page.requestsTo('POST', '/api/camera-profile-presets');
    assert.equal(post.body.name, 'Balanced Copy');
    assert.equal(post.body.mode, 'day');
    assert.equal(post.body.settings.detection_interval_seconds, 0.3);
    assert.equal(page.$('#profileEditor').hidden, true);
    assert.ok(page.$('#profileListDay [data-profile-id="new"]'), 'the list reloads');
  } finally {
    page.close();
  }
});

test('editing saves through PUT and removing goes through the API', async () => {
  const page = await settingsPage();
  try {
    page.click('[data-profile-edit="mine"]');
    assert.match(page.text('#profileEditor'), /Saving updates the camera using this profile: Front\./);
    page.input('#profileEditor [name="profile_name"]', 'Drive');
    submit(page, page.$('#profileEditor form'));
    await page.settle();
    assert.equal(page.requestsTo('PUT', '/api/camera-profile-presets/mine')[0].body.name, 'Drive');
    assert.equal(page.text('#profilesMessage'), 'Drive saved and applied to Front.');

    page.click('[data-profile-delete="spare"]');
    await page.settle();
    assert.equal(page.requestsTo('DELETE', '/api/camera-profile-presets/spare').length, 1);
    assert.equal(page.$('#profileListNight [data-profile-id="spare"]'), null);
  } finally {
    page.close();
  }
});

test('a profile needs a name', async () => {
  const page = await settingsPage();
  try {
    page.click('[data-profile-new="night"]');
    submit(page, page.$('#profileEditor form'));
    await page.settle();
    assert.equal(page.requestsTo('POST', '/api/camera-profile-presets').length, 0);
    assert.equal(page.text('#profilesMessage'), 'Give the profile a name.');
  } finally {
    page.close();
  }
});

test('Live Performance is split into headed groups', async () => {
  const page = await settingsPage();
  try {
    const titles = page.$$('#liveSettingsForm .settings-group-title')
      .filter((title) => !title.closest('details.settings-advanced'))
      .map((title) => title.textContent);
    assert.deepEqual(titles, ['Detection Timing', 'Confirmation', 'Object Detection', 'Events', 'Live View & Display']);
  } finally {
    page.close();
  }
});
