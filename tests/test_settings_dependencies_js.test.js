// Settings that another setting makes irrelevant are dimmed, not hidden, and
// legacy / duplicate choices are not offered. Driven through the real pages.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

function settingsPage({ live = {}, config = {}, api = {} } = {}) {
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      'GET /api/camera-profile-presets': { presets: [] },
      'GET /api/config': { live: config },
      ...api,
    },
  });
}

// The dimmed state of a field: its note, or null while it applies.
function inactiveNote(field) {
  const label = field.closest('label');
  if (!label.classList.contains('field-inactive')) return null;
  assert.equal(field.disabled, false, `${field.name} must stay enabled so its value is still saved`);
  return label.querySelector('.field-inactive-note').textContent;
}

const CONFIRM_FIELDS = ['detection_confirm_window', 'detection_confirm_iou', 'detection_confirm_skip_confidence'];

test('Periodic Scan and the confirm fields are dimmed while they cannot apply', async () => {
  const page = await settingsPage();
  try {
    const form = page.$('#liveSettingsForm');
    // Defaults: Always Run on, Confirm Frames 1.
    assert.equal(inactiveNote(form.elements.periodic_scan_interval_seconds),
      'Not used while Always Run Object Detection is Enabled: every check already runs object detection.');
    for (const name of CONFIRM_FIELDS) {
      assert.equal(inactiveNote(form.elements[name]), 'Only used when Confirm Frames is above 1.', name);
    }

    page.input(form.elements.always_run_object_detection, 'false', 'change');
    page.input(form.elements.detection_confirm_frames, '3');
    assert.equal(inactiveNote(form.elements.periodic_scan_interval_seconds), null);
    for (const name of CONFIRM_FIELDS) assert.equal(inactiveNote(form.elements[name]), null, name);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('the dimming follows every programmatic fill: load, reset and save', async () => {
  const page = await settingsPage({
    live: { always_run_object_detection: 'false', detection_confirm_frames: 2 },
    api: { 'PUT /api/settings/system/live': { always_run_object_detection: 'true', detection_confirm_frames: 2 } },
  });
  try {
    const form = page.$('#liveSettingsForm');
    const periodic = form.elements.periodic_scan_interval_seconds;
    assert.equal(inactiveNote(periodic), null, 'loaded settings apply at once');
    assert.equal(inactiveNote(form.elements.detection_confirm_window), null);

    // The server's answer to a save is filled back in.
    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    assert.equal(form.elements.always_run_object_detection.value, 'true');
    assert.notEqual(inactiveNote(periodic), null, 'the saved values are re-checked');

    page.input(form.elements.always_run_object_detection, 'false', 'change');
    page.input(form.elements.detection_confirm_frames, '4');
    page.click('#resetLiveDefaultsBtn');
    await page.settle();
    assert.notEqual(inactiveNote(periodic), null, 'the reset values are re-checked');
    assert.notEqual(inactiveNote(form.elements.detection_confirm_window), null);
  } finally {
    page.close();
  }
});

test('the legacy motion model is only offered while it is the saved value', async () => {
  for (const [saved, hidden] of [['mog2', true], ['diff', false]]) {
    const page = await settingsPage({ live: { motion_algorithm: saved } });
    try {
      const legacy = page.$('#liveSettingsForm select[name="motion_algorithm"] option[value="diff"]');
      assert.equal(legacy.hidden, hidden, saved);
    } finally {
      page.close();
    }
  }
});

test('the profile editor dims the same fields from its own or the global value', async () => {
  const page = await settingsPage({ config: { always_run_object_detection: 'false', detection_confirm_frames: 3 } });
  try {
    page.click('[data-profile-new="day"]');
    const form = page.$('.profile-editor-form');
    const periodic = form.elements.profile_periodic_scan_interval_seconds;
    // Left on Global Default, the global values make every field apply.
    assert.equal(inactiveNote(periodic), null);
    assert.equal(inactiveNote(form.elements.profile_detection_confirm_iou), null);

    // The profile's own value wins over the global one.
    page.input(form.elements.profile_always_run_object_detection, 'true', 'change');
    page.input(form.elements.profile_detection_confirm_frames, '1');
    assert.equal(inactiveNote(periodic), 'Not used while Always Run Object Detection is Enabled.');
    for (const name of CONFIRM_FIELDS) {
      assert.equal(inactiveNote(form.elements[`profile_${name}`]), 'Only used when Confirm Frames is above 1.', name);
    }
  } finally {
    page.close();
  }
});

test('face detection mode has a single Moving & Still choice', async () => {
  for (const [override, shown] of [[undefined, 'inherit'], ['any', 'inherit'], ['moving', 'moving']]) {
    const page = await loadPage('face-recognition.html', {
      url: 'http://camera.test/face-recognition',
      api: {
        'GET /api/settings/objects': { labels: override ? { face: override } : {} },
        'GET /api/settings/face-recognition': { enabled: false },
      },
    });
    try {
      const select = page.$('select[name="face_mode"]');
      const options = [...select.options].map((option) => [option.value, option.textContent]);
      assert.ok(!options.some(([value]) => value === 'any'), 'no second "any" choice');
      assert.deepEqual(options.find(([value]) => value === 'inherit'), ['inherit', 'Moving & Still (Default)']);
      assert.equal(select.value, shown, String(override));
    } finally {
      page.close();
    }
  }
});
