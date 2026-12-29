// The Cameras page profile controls, driven through the real page: each camera
// links a Day and a Night profile managed on Settings, shows which one is
// active, and saves only the profile ids.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { loadPage } from './helpers/page.mjs';

const PRESETS = [
  { id: 'p-day', mode: 'day', name: 'Bright Garden' },
  { id: 'p-night-b', mode: 'night', name: 'B Night' },
  { id: 'p-night-a', mode: 'night', name: 'A Night' },
  { id: 'builtin-night', mode: 'night', name: 'Built-in Night', builtin: true },
];

function cameras() {
  return [
    {
      id: 'garden', name: 'Garden', enabled: true, backend: 'rtsp', stream_url: 'rtsp://cam/1',
      detection: { zones: [{ name: 'Lawn', points: [] }], ptz_motion_detection: 'on' },
      detection_profiles: {
        active: 'night', source: 'solar', day_preset_id: 'p-day', night_preset_id: 'global-default-night',
      },
    },
    // Predates linked profiles: keeps its own values, shown as Custom.
    { id: 'porch', name: 'Porch', enabled: true, backend: 'rtsp', stream_url: 'rtsp://cam/2', detection: {} },
  ];
}

async function camerasPage() {
  return loadPage('cameras.html', {
    api: {
      'GET /api/config': { cameras: cameras(), profile_presets: PRESETS },
      'GET /api/cameras/health': { cameras: {} },
      'GET /api/status': { detection: {} },
      'GET /api/settings/label_groups': { groups: [] },
      'PUT /api/cameras': (request) => ({ cameras: request.body.cameras }),
    },
  });
}

async function openEditor(page, index) {
  page.click(`.cam-edit-btn[data-index="${index}"]`);
  await page.settle();
  const form = page.$(`#edit-form-${index}`);
  assert.ok(form, `the editor for camera ${index} opened`);
  return form;
}

const optionLabels = (select) => [...select.options].map((option) => option.textContent);

test('the camera table shows each camera\'s active profile, its source and the linked profiles', async () => {
  const page = await camerasPage();
  try {
    const headers = page.$$('.cameras-table thead th').map((th) => th.textContent.replace(/[⇅▲▼]/g, '').trim());
    assert.deepEqual(headers, ['Camera', 'Connection', 'Video', 'Status', 'Profiles', 'PTZ', 'Actions']);
    const garden = page.$('tr[data-camera-index="0"]');
    const pills = [...garden.querySelectorAll('.camera-profile-pill')];
    assert.deepEqual(pills.map((pill) => [pill.textContent, pill.classList.contains('is-active')]), [['Day', false], ['Night', true]]);
    assert.equal(garden.querySelector('.camera-profile-source').textContent, 'Night · Solar');
    assert.deepEqual([...garden.querySelectorAll('.camera-profile-preset')].map((el) => el.textContent), ['Day: Bright Garden']);
    assert.equal(page.$('tr[data-camera-index="1"] .camera-profile-source').textContent, 'Day · Manual');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('each linked profile name sits on its own line, styled like the source caption', () => {
  // jsdom does no layout, so the rule is checked as text. Without it the two
  // adjacent spans ran together as "Day: Cat (Day)Night: Cat (Night)".
  const css = readFileSync(new URL('../web/styles.css', import.meta.url), 'utf8');
  const rule = css.match(/\.camera-profile-source,\s*\.camera-profile-preset \{([^}]*)\}/);
  assert.ok(rule, 'the source caption and the profile names share one rule');
  assert.match(rule[1], /display: block;/);
  assert.match(rule[1], /color: var\(--muted\);/);
  assert.match(rule[1], /font-size: 11px;/);
});

test('each mode picks a shared profile, managed on Settings, with Global Default and Custom', async () => {
  const page = await camerasPage();
  try {
    const form = await openEditor(page, 0);
    const day = form.querySelector('select[name="profile_day_preset"][data-profile-select="day"]');
    const night = form.querySelector('select[name="profile_night_preset"][data-profile-select="night"]');
    assert.equal(day.value, 'p-day');
    assert.equal(night.value, 'global-default-night');
    assert.deepEqual(optionLabels(day), ['Global Default', 'Bright Garden']);
    // Your profiles sorted by name, then the built-in ones.
    assert.deepEqual(optionLabels(night), ['Global Default', 'A Night', 'B Night', 'Built-in Night']);
    assert.deepEqual([...night.querySelectorAll('optgroup')].map((group) => group.label), ['Your Profiles', 'Built-in']);
    assert.equal(form.closest('.camera-edit-panel').querySelector('a[href="/settings#profiles"]').textContent, 'Manage Profiles');

    const porch = await openEditor(page, 1);
    const porchDay = porch.querySelector('select[name="profile_day_preset"]');
    assert.equal(porchDay.selectedOptions[0].textContent, 'Custom (This Camera Only)');
    assert.equal(porchDay.value, '');
  } finally {
    page.close();
  }
});

test('profiles are not edited on the camera page', async () => {
  const page = await camerasPage();
  try {
    const panel = (await openEditor(page, 0)).closest('.camera-edit-panel');
    const text = panel.textContent;
    for (const gone of ['Suggest Cat Profiles', 'Use the global values', 'Check IR State Now', 'Global default']) {
      assert.ok(!text.includes(gone), `the editor no longer shows "${gone}"`);
    }
    for (const gone of ['.cat-profile-suggest-btn', '.profile-apply-day-btn', '.profile-save-day-preset-btn',
      '.profile-update-day-preset-btn', '.profile-delete-day-preset-btn', '[data-legacy-motion-override]', '.ir-check-btn',
      '[name="profile_object_detection_motion_mode"]']) {
      assert.equal(panel.querySelector(gone), null, `the editor has no ${gone}`);
    }
    // Only the two profile selects: no per-mode value fields.
    assert.deepEqual(
      [...panel.querySelectorAll('[name^="profile_"]')].map((field) => field.name).sort(),
      ['profile_day_preset', 'profile_day_start', 'profile_night_preset', 'profile_night_start', 'profile_source'],
    );
    assert.deepEqual(page.requests.filter((request) => /camera-profile-presets|ir-state/.test(request.path)), []);
  } finally {
    page.close();
  }
});

test('the profile source offers solar and ONVIF switching and explains the active one', async () => {
  const page = await camerasPage();
  try {
    const panel = (await openEditor(page, 0)).closest('.camera-edit-panel');
    const source = panel.querySelector('select[name="profile_source"]');
    assert.equal(source.value, 'solar');
    assert.ok(optionLabels(source).includes('Solar (Daily Sunrise/Sunset)'));
    assert.ok(optionLabels(source).includes('ONVIF IR State (Fallback Schedule)'));
    assert.match(panel.textContent, /Solar sunrise and sunset times update daily/);
  } finally {
    page.close();
  }
});

test('saving sends only the linked profile ids and keeps the camera\'s zones', async () => {
  const page = await camerasPage();
  try {
    const form = await openEditor(page, 0);
    page.input(form.querySelector('select[name="profile_night_preset"]'), 'builtin-night', 'change');
    page.input(form.querySelector('select[name="ptz_motion_detection"]'), 'off', 'change');
    form.dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
    await page.settle();

    const [save] = page.requestsTo('PUT', '/api/cameras');
    assert.ok(save, 'Save Camera sent PUT /api/cameras');
    const [garden, porch] = save.body.cameras;
    assert.deepEqual(garden.detection_profiles, {
      active: 'night', source: 'solar', day_preset_id: 'p-day', night_preset_id: 'builtin-night',
      day_start: '07:00', night_start: '19:00',
    });
    assert.deepEqual(garden.detection, { zones: [{ name: 'Lawn', points: [] }], ptz_motion_detection: 'off' });
    assert.equal(porch.id, 'porch', 'the other cameras are sent unchanged');
    assert.equal(page.$('.camera-edit-row'), null, 'the editor closes once saved');
  } finally {
    page.close();
  }
});

test('a camera without linked profiles saves null profile ids', async () => {
  const page = await camerasPage();
  try {
    const form = await openEditor(page, 1);
    form.dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
    await page.settle();
    const [save] = page.requestsTo('PUT', '/api/cameras');
    const profiles = save.body.cameras[1].detection_profiles;
    assert.equal(profiles.day_preset_id, null);
    assert.equal(profiles.night_preset_id, null);
  } finally {
    page.close();
  }
});

test('PTZ Motion Detection is an Automatic / On / Off camera setting', async () => {
  const page = await camerasPage();
  try {
    const select = (await openEditor(page, 0)).querySelector('select[name="ptz_motion_detection"]');
    assert.deepEqual(optionLabels(select), ['Automatic (Follow PTZ)', 'On', 'Off']);
    assert.equal(select.value, 'on');
    // It lives on the PTZ tab, with an explanation.
    assert.equal(select.closest('[data-panel]').dataset.panel, 'ptz');
    const label = select.closest('label').querySelector('span');
    assert.equal(label.firstChild.textContent.trim(), 'PTZ Motion Detection');
    assert.match(label.querySelector('.info-tip').dataset.tip, /camera movement this app did not make/);
    const porch = (await openEditor(page, 1)).querySelector('select[name="ptz_motion_detection"]');
    assert.equal(porch.value, 'auto');
  } finally {
    page.close();
  }
});

test('one editor is open at a time, under its camera, and the collapse button closes it', async () => {
  const page = await camerasPage();
  try {
    await openEditor(page, 0);
    await openEditor(page, 1);
    assert.equal(page.$$('.camera-edit-row').length, 1, 'opening another camera closes the first editor');
    assert.equal(page.$('.camera-edit-row').previousElementSibling.dataset.cameraIndex, '1', 'the editor sits under its camera');

    const collapse = page.$('.cam-edit-collapse-btn');
    assert.equal(collapse.getAttribute('aria-label'), 'Collapse camera settings');
    assert.ok(collapse.querySelector('svg'), 'an icon button');
    assert.equal(collapse.textContent.trim(), '');
    page.click(collapse);
    await page.settle();
    assert.equal(page.$('.camera-edit-row'), null);

    await openEditor(page, 0);
    page.document.dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    await page.settle();
    assert.equal(page.$('.camera-edit-row'), null, 'Escape closes the editor too');
  } finally {
    page.close();
  }
});
