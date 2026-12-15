// The Object/Face Models page's completion feedback, driven through the real
// page (/models).
//
// A download or update runs for minutes and then rebuilds the whole card
// list. Two things went wrong with that sequence, and both left the operator
// refreshing the page to find out whether anything had happened:
//   1. the success message was written BEFORE the rebuild, so the rebuild
//      wiped it the instant it appeared;
//   2. "Update Available" was cleared with the card's variant id
//      (yolo26n-640) while the badge is keyed on the catalog id (yolo26n),
//      so the badge stayed up until a refresh.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const AI = {
  enabled: true, model_exists: true, mode: 'onnx active',
  model_name: 'YOLO26 Nano', model_path: '/models/yolo26n-640.onnx', active_device: 'CPU',
};

const catalogRow = (id, label, extra = {}) => ({
  id, label, family: 'object', description: `${label}.`, approx_mb: 10, installed: false, ...extra,
});
const installedRow = (id, label, imgsz, extra = {}) => ({
  id, variant_id: `${id}-${imgsz}`, label: `${label} · ${imgsz}×${imgsz}`, family: 'object',
  description: `${label}.`, approx_mb: 10, installed: true, exported_imgsz: imgsz,
  path: `/models/${id}-${imgsz}.onnx`, ...extra,
});

// yolo26n is installed at 640 and active; yolo26s is in the catalog only.
const BEFORE = [
  catalogRow('yolo26n', 'YOLO26 Nano', { variant_id: 'yolo26n-new' }),
  installedRow('yolo26n', 'YOLO26 Nano', 640, { active: true }),
  catalogRow('yolo26s', 'YOLO26 Small'),
];
const AFTER_INSTALL = [
  ...BEFORE.slice(0, 2),
  catalogRow('yolo26s', 'YOLO26 Small', { variant_id: 'yolo26s-new' }),
  installedRow('yolo26s', 'YOLO26 Small', 640),
];

// The models list the page sees, switchable mid-test.
function modelsPage({ api = {}, models = BEFORE, beforeScripts } = {}) {
  const state = { models };
  return loadPage('models.html', {
    url: 'http://camera.test/models',
    beforeScripts,
    api: {
      'GET /api/settings/ai': AI,
      'GET /api/settings/ai/models': () => state.models,
      'GET /api/settings/ai/check-model-updates': { models: [] },
      ...api,
    },
  }).then((page) => Object.assign(page, { state }));
}

const message = (page, cardId) => page.$(`#model-card-${cardId} .model-card-message`);

async function download(page, cardId, models) {
  page.state.models = models;
  page.click(`#model-card-${cardId} [data-action="download"]`);
  await page.settle();
}

test('a finished download confirms on the card after the list is rebuilt', async () => {
  const page = await modelsPage({ api: { 'POST /api/settings/ai/download-model': { ok: true, status: AI } } });
  try {
    await download(page, 'yolo26s', AFTER_INSTALL);
    assert.deepEqual(page.requestsTo('POST', '/api/settings/ai/download-model')[0].body, { model: 'yolo26s', imgsz: 640 });
    // The catalog row became an installed card, and the confirmation is on it.
    const card = page.$('#model-card-yolo26s');
    assert.ok(card.classList.contains('model-card-installed'));
    const msg = message(page, 'yolo26s');
    assert.equal(msg.textContent, 'yolo26s installed. It is not the default model - press Use to switch to it.');
    assert.ok(msg.classList.contains('model-card-message-success'));
    assert.deepEqual(page.toasts(), [{ text: msg.textContent, error: false }]);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('the confirmation survives later rebuilds and is not cleared on a timer', async () => {
  // Hold back long timers so the test can fire them on demand.
  const longTimers = [];
  const page = await modelsPage({
    api: { 'POST /api/settings/ai/download-model': { ok: true, message: 'Installed.', status: AI } },
    beforeScripts(window) {
      const realSetTimeout = window.setTimeout.bind(window);
      window.setTimeout = (fn, delay, ...args) => {
        if (delay >= 1000) { longTimers.push(() => fn(...args)); return 0; }
        return realSetTimeout(fn, delay, ...args);
      };
    },
  });
  try {
    await download(page, 'yolo26s', AFTER_INSTALL);
    longTimers.splice(0).forEach((fire) => fire());
    // Check for Updates rebuilds every card again.
    page.click('#checkObjectModelUpdatesBtn');
    await page.settle();
    assert.ok(page.requestsTo('GET', '/api/settings/ai/models').length >= 3);
    longTimers.splice(0).forEach((fire) => fire());
    assert.equal(message(page, 'yolo26s').textContent, 'Installed.');
  } finally {
    page.close();
  }
});

test('a finished update clears the Update Available badge and settles the banner', async () => {
  const page = await modelsPage({
    api: {
      'GET /api/settings/ai/check-model-updates': { models: [{ id: 'yolo26n', update_available: true }] },
      'POST /api/settings/ai/update-model': { ok: true, status: AI },
    },
  });
  try {
    page.click('#checkObjectModelUpdatesBtn');
    await page.settle();
    assert.equal(page.text('#model-card-yolo26n .model-badge-update'), 'Update Available');
    assert.equal(page.text('#objectModelUpdatesMessage'), '1 object model ready to update.');
    const before = page.toasts().length;

    page.click('#model-card-yolo26n [data-action="update"]');
    await page.settle();
    assert.deepEqual(
      page.requestsTo('POST', '/api/settings/ai/update-model')[0].body,
      { model: 'yolo26n', imgsz: 640, is_face_model: false },
    );
    assert.equal(page.$('#model-card-yolo26n .model-badge-update'), null);
    assert.equal(page.$('#model-card-yolo26n [data-action="update"]'), null);
    assert.equal(message(page, 'yolo26n').textContent, 'yolo26n-640 updated successfully.');
    // The settled banner is the one popup for the action.
    assert.equal(page.text('#objectModelUpdatesMessage'), 'All installed object models are up to date.');
    assert.deepEqual(page.toasts().slice(before), [{ text: 'All installed object models are up to date.', error: false }]);
  } finally {
    page.close();
  }
});

test('an action that leaves the banner unchanged pops its own message instead', async () => {
  const page = await modelsPage({
    models: [...BEFORE.slice(0, 2), installedRow('yolo26n', 'YOLO26 Nano', 1024), BEFORE[2]],
    api: { 'PUT /api/settings/ai': (req) => ({ ...AI, ...req.body }) },
  });
  try {
    page.click('#checkObjectModelUpdatesBtn');
    await page.settle();
    const before = page.toasts().length;
    page.click('#model-card-yolo26n [data-action="use"]');
    await page.settle();
    const put = page.requestsTo('PUT', '/api/settings/ai')[0].body;
    assert.equal(put.model_path, '/models/yolo26n-1024.onnx');
    assert.equal(put.input_size, 1024);
    assert.equal(message(page, 'yolo26n').textContent, 'Switched to yolo26n-1024.');
    assert.deepEqual(page.toasts().slice(before), [{ text: 'Switched to yolo26n-1024.', error: false }]);
  } finally {
    page.close();
  }
});

test('a failed detector reload is reported as an error, not success', async () => {
  const page = await modelsPage({
    api: { 'POST /api/settings/ai/download-model': { ok: true, reload_succeeded: false, reload_error: 'CUDA OOM', status: AI } },
  });
  try {
    // With the banner showing, an error still pops its own toast.
    page.click('#checkObjectModelUpdatesBtn');
    await page.settle();
    const before = page.toasts().length;
    await download(page, 'yolo26s', AFTER_INSTALL);
    const msg = message(page, 'yolo26s');
    assert.match(msg.textContent, /installed\..* Detector reload failed: CUDA OOM$/);
    assert.ok(msg.classList.contains('model-card-message-error'));
    assert.deepEqual(page.toasts().slice(before), [{ text: msg.textContent, error: true }]);
  } finally {
    page.close();
  }
});

test('reload_succeeded false on its own is not a fault', async () => {
  // reload_succeeded is false whenever the model simply was not active.
  const page = await modelsPage({
    api: { 'POST /api/settings/ai/download-model': { ok: true, reload_succeeded: false, status: AI } },
  });
  try {
    await download(page, 'yolo26s', AFTER_INSTALL);
    assert.ok(message(page, 'yolo26s').classList.contains('model-card-message-success'));
  } finally {
    page.close();
  }
});

test('a delete re-fetches the status instead of painting its empty payload', async () => {
  // DELETE returns {ok, message, deleted_path} with no detector status;
  // rendering that used to show "Model: Not Set / Device: N/A".
  const page = await modelsPage({
    models: AFTER_INSTALL,
    api: { 'DELETE /api/settings/ai/models/yolo26s?imgsz=640': { ok: true, message: 'Deleted.', deleted_path: '/models/yolo26s-640.onnx' } },
  });
  try {
    const statusFetches = page.requestsTo('GET', '/api/settings/ai').length;
    page.state.models = BEFORE;
    page.click('#model-card-yolo26s [data-action="delete"]');
    await page.settle();
    assert.deepEqual(page.requestsTo('DELETE', '/api/settings/ai/models/yolo26s').map((r) => r.url), ['/api/settings/ai/models/yolo26s?imgsz=640']);
    assert.equal(page.requestsTo('GET', '/api/settings/ai').length, statusFetches + 1);
    assert.match(page.text('#objectStatusPanel'), /YOLO26 Nano/);
    assert.doesNotMatch(page.text('#objectStatusPanel'), /Not Set/);
    assert.equal(message(page, 'yolo26s').textContent, 'Deleted.');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('installed sizes show how the model file was exported; catalog rows do not', async () => {
  const page = await modelsPage({
    models: [
      ...BEFORE.slice(0, 1),
      installedRow('yolo26n', 'YOLO26 Nano', 640, {
        active: true,
        export_info: { precision: 'fp16', simplified: true, opset: 13, ultralytics_version: '<b>8.4.1</b>' },
      }),
      catalogRow('yolo26s', 'YOLO26 Small', { export_info: { precision: 'fp32' } }),
    ],
  });
  try {
    const info = page.$$('#model-card-yolo26n .model-export-info');
    assert.equal(info.length, 1);
    assert.equal(info[0].textContent, 'Exported: FP16 · Simplified · Opset 13 · Ultralytics <b>8.4.1</b>');
    assert.equal(page.$('#model-card-yolo26n .model-export-info b'), null);
    assert.equal(page.$('#model-card-yolo26s .model-export-info'), null);
  } finally {
    page.close();
  }
});
