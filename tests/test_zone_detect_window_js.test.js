// Zone rule detect window on the Zones page (web/zone_detect_window.js and
// web/zone_rule_shapes.js), driven through the real page.
//
// The detect window (Detect From / Detect Until) belongs to the rule, not to
// an alert schedule: it gates recording and alerts. Normalizing a rule's alert
// schedules must never overwrite it from the first schedule.
//
// Run with:
//   node --test tests/test_zone_detect_window_js.test.js

import assert from 'node:assert/strict';
import test from 'node:test';
import { loadPage } from './helpers/page.mjs';

function zonesPage(rule) {
  const cameras = [{
    id: 'c1', name: 'Front', enabled: true,
    detection: { zones: [{ name: 'Yard', points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }], object_rules: [rule] }] },
  }];
  return loadPage('zones.html', {
    url: 'http://camera.test/zones',
    api: {
      'GET /api/config': { cameras },
      'GET /api/cameras': { cameras },
      'PUT /api/cameras/c1': (req) => req.body,
    },
  });
}

const windowSelect = (page, field) => page.$(`select[data-zone-detect-window="0:0"][data-window-field="${field}"]`);

async function savedRule(page) {
  page.click('[data-save-zone="0"]');
  await page.settle();
  return page.requestsTo('PUT', '/api/cameras/c1').at(-1).body.detection.zones[0].object_rules[0];
}

test('the detect window selects show the rule window, defaulting to any time', async () => {
  const page = await zonesPage({ label: 'cat', enabled: true, active_start: '05:00', active_end: null });
  try {
    const from = windowSelect(page, 'active_start');
    const until = windowSelect(page, 'active_end');
    assert.equal(from.closest('label').textContent.trim().startsWith('Detect From'), true);
    assert.equal(until.closest('label').textContent.trim().startsWith('Detect Until'), true);
    assert.equal(from.value, '05:00');
    assert.equal(until.value, '', 'no end: any time');
    assert.equal(until.selectedOptions.length, 1);
    assert.equal(until.selectedOptions[0].value, '');
  } finally {
    page.close();
  }
});

test('alert schedules do not carry or overwrite the rule detect window', async () => {
  const page = await zonesPage({
    label: 'cat', enabled: true, active_start: '05:00', active_end: '20:00',
    alert_schedules: [{ id: 'a', push_enabled: true, active_start: '09:00', active_end: '10:00', notify_start: '06:00', notify_end: '19:00' }],
  });
  try {
    const rule = await savedRule(page);
    assert.equal(rule.active_start, '05:00');
    assert.equal(rule.active_end, '20:00');
    assert.equal(rule.notify_start, '06:00');
    assert.equal(rule.alert_schedules[0].notify_end, '19:00');
  } finally {
    page.close();
  }
});

test('changing the window saves it on the rule; Any Time clears it', async () => {
  const page = await zonesPage({ label: 'cat', enabled: true, active_start: '05:00' });
  try {
    page.input(windowSelect(page, 'active_end'), '22:00', 'change');
    page.input(windowSelect(page, 'active_start'), '', 'change');
    const rule = await savedRule(page);
    assert.equal(rule.active_end, '22:00');
    assert.equal(rule.active_start ?? null, null);
  } finally {
    page.close();
  }
});
