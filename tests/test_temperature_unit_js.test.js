// Unit tests for the Celsius/Fahrenheit display preference in web/utils.js.
//
// The per-account choice (users.temp_unit) only changes presentation: the
// backend, nvidia-smi and the GPU Health thresholds all stay in Celsius, so
// formatTemperature() must convert for display and leave the stored value
// alone. nav.js seeds the preference from /api/auth/me on every page; the
// System page renders the GPU card through the helper.
//
// utils.js is a classic browser script that reaches for `window` at load, so
// we load it into a vm context behind a lightweight window stub - the same
// pattern as test_tripwire_geometry_js.test.js.
//
// Run with:
//   node --test tests/test_temperature_unit_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { loadPage, ADMIN } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const utilsSource = readFileSync(path.resolve(here, '../web', 'utils.js'), 'utf8');

const sandbox = {
  window: { addEventListener() {}, removeEventListener() {} },
  BroadcastChannel: undefined,
};
sandbox.window.daygleUi = null;
vm.createContext(sandbox);
vm.runInContext(utilsSource, sandbox);

const ui = sandbox.window.daygleUi;

test('utils.js exposes the temperature unit helpers on window.daygleUi', () => {
  for (const name of [
    'formatTemperature', 'daygleTemperatureSymbol', 'daygleTemperatureInUnit',
    'daygleTemperatureFromUnit', 'setDaygleTempUnit', 'getDaygleTempUnit',
  ]) {
    assert.equal(typeof ui[name], 'function', `window.daygleUi.${name} should be a function`);
  }
});

test('temperatures render in Celsius by default and convert for Fahrenheit', () => {
  ui.setDaygleTempUnit('c');
  assert.equal(ui.getDaygleTempUnit(), 'c');
  assert.equal(ui.formatTemperature(85), '85°C');

  ui.setDaygleTempUnit('f');
  assert.equal(ui.getDaygleTempUnit(), 'f');
  // The GPU card's own readings: 85 C / 90 C warn and critical thresholds.
  assert.equal(ui.formatTemperature(85), '185°F');
  assert.equal(ui.formatTemperature(90), '194°F');
});

test('an unknown or missing unit falls back to Celsius', () => {
  ui.setDaygleTempUnit('kelvin');
  assert.equal(ui.getDaygleTempUnit(), 'c');
  assert.equal(ui.formatTemperature(21.5, { unit: 'F' }), '71°F');
});

test('a missing or non-numeric reading renders the placeholder, not NaN', () => {
  assert.equal(ui.formatTemperature(null), '-');
  assert.equal(ui.formatTemperature(undefined), '-');
  assert.equal(ui.formatTemperature('hot'), '-');
});

test('values typed in the chosen unit convert back to Celsius', () => {
  // Settings > Maintenance edits the Celsius thresholds in the user's unit.
  assert.equal(ui.daygleTemperatureFromUnit(185, 'f'), 85);
  assert.equal(ui.daygleTemperatureFromUnit(194, 'f'), 90);
  assert.equal(ui.daygleTemperatureFromUnit(85, 'c'), 85);
  // The form's own bounds: 30-120 C (warn) and 40-150 C (critical).
  assert.equal(Math.round(ui.daygleTemperatureFromUnit(86, 'f')), 30);
  assert.equal(Math.round(ui.daygleTemperatureFromUnit(248, 'f')), 120);
  assert.equal(Math.round(ui.daygleTemperatureFromUnit(104, 'f')), 40);
  assert.equal(Math.round(ui.daygleTemperatureFromUnit(302, 'f')), 150);
  assert.equal(ui.daygleTemperatureFromUnit('', 'f'), null);
  assert.equal(ui.daygleTemperatureFromUnit(null, 'f'), null);
  assert.equal(ui.daygleTemperatureFromUnit('hot', 'c'), null);
});

// The account's unit comes from /api/auth/me, which nav.js reads on every page.
const asUser = (tempUnit) => ({ 'GET /api/auth/me': { ...ADMIN, user: { ...ADMIN.user, temp_unit: tempUnit } } });

test('the System page GPU card reads in the account\'s unit', async () => {
  const resources = { gpu: { critical_temp_c: 90, primary: { name: 'Tesla P4', temperature_c: 85, thermal_status: 'warn' } } };
  for (const [unit, reading, sub] of [
    ['f', '185°F', 'Approaching 194°F throttle limit - check airflow'],
    [undefined, '85°C', 'Approaching 90°C throttle limit - check airflow'],
  ]) {
    const page = await loadPage('system.html', {
      url: 'http://camera.test/system',
      api: { ...asUser(unit), 'GET /api/system/resources': resources, 'GET /api/system/storage': {} },
    });
    try {
      assert.equal(page.text('#gpuValue'), reading, String(unit));
      assert.equal(page.text('#gpuSub'), sub, String(unit));
    } finally {
      page.close();
    }
  }
});

test('the GPU Health form shows and saves thresholds in the chosen unit, storing Celsius', async () => {
  const page = await loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      ...asUser('f'),
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {}, system: { gpu_temp_warn_c: 80, gpu_temp_critical_c: 90 } },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      'PUT /api/settings/system/gpu': (req) => req.body,
    },
  });
  try {
    const form = page.$('#gpuHealthForm');
    const warn = form.elements.gpu_temp_warn_c;
    const critical = form.elements.gpu_temp_critical_c;
    assert.equal(page.text('#gpuWarnLabel'), 'Warn Temperature (°F)');
    assert.equal(page.text('#gpuCriticalLabel'), 'Critical Temperature (°F)');
    assert.deepEqual([warn.value, warn.min, warn.max, warn.placeholder], ['176', '86', '248', '185']);
    assert.deepEqual([critical.value, critical.min, critical.max], ['194', '104', '302']);
    assert.match(page.text('#gpuHealthHelp'), /~194°F throttle ceiling/);

    page.input(warn, '185');
    form.dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    const [put] = page.requestsTo('PUT', '/api/settings/system/gpu');
    assert.deepEqual({ ...put.body }, { gpu_temp_warn_c: 85, gpu_temp_critical_c: 90 }, 'the API only ever receives Celsius');
    // The saved answer is shown back in the chosen unit.
    assert.equal(warn.value, '185');
    assert.equal(page.text('#systemMessage'), 'GPU health settings saved.');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});
