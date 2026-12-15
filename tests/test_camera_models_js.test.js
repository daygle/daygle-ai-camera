// The Camera Models page (/models/cameras), driven through the real page: one
// model picker per camera that saves on change.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const MODELS = [
  { path: '/models/yolo-s.onnx', label: 'YOLO Small', assignable: true },
  { path: '/models/yolo-m.onnx', label: 'YOLO Medium', assignable: true },
  { path: '/models/face-pass.onnx', label: 'Face Pass', assignable: false },
];

function payload(overrides = {}) {
  return {
    default_model: { model_path: '/models/yolo-s.onnx' },
    models: MODELS,
    cameras: [
      { id: 'garden', name: 'Garden', source: 'default', model_path: '/models/yolo-s.onnx', model_exists: true },
      { id: 'porch', name: 'Porch', source: 'assigned', model_path: '/models/yolo-m.onnx', model_name: 'YOLO Medium', model_exists: true },
      { id: 'shed', name: 'Shed', source: 'assigned', model_path: '/models/old.onnx', model_name: 'Old Model', model_exists: false },
    ],
    ...overrides,
  };
}

async function modelsPage({ api = {}, data = payload() } = {}) {
  return loadPage('camera-models.html', {
    url: 'http://camera.test/models/cameras',
    api: { 'GET /api/camera-models': data, ...api },
  });
}

const picker = (page, camera) => page.$(`select.camera-model-select[data-camera="${camera}"]`);
const optionLabels = (select) => [...select.options].map((option) => option.textContent);
const status = (page, camera) => page.$(`tr[data-camera-row="${camera}"] .camera-model-status`).textContent;

test('the page names the default model and lists each camera with one picker', async () => {
  const page = await modelsPage();
  try {
    assert.equal(page.text('#defaultModelInfo strong'), 'YOLO Small');
    assert.ok(page.$('#cameraModelsTable a[href="/models"], a[href="/models"]'));
    assert.deepEqual(page.$$('#cameraModelsBody tr').map((row) => row.dataset.cameraRow), ['garden', 'porch', 'shed']);
    // Face-pass models are not offered; the first option is the default by name.
    assert.deepEqual(optionLabels(picker(page, 'garden')), ['Default (YOLO Small)', 'YOLO Small', 'YOLO Medium']);
    assert.equal(picker(page, 'garden').value, '');
    assert.equal(picker(page, 'porch').value, '/models/yolo-m.onnx');
    assert.deepEqual([status(page, 'garden'), status(page, 'porch')], ['Default', 'Dedicated']);
    assert.ok(page.$('a[href="/models/faces"]'), 'face models are pointed to their own page');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('an assignment whose file is missing stays selected, never shown as Default', async () => {
  const page = await modelsPage();
  try {
    const shed = picker(page, 'shed');
    assert.equal(shed.selectedOptions[0].textContent, 'Old Model - file missing');
    assert.equal(shed.value, '/models/old.onnx');
    assert.equal(status(page, 'shed'), '⚠ Missing');
    assert.ok(page.$('tr[data-camera-row="shed"] .camera-model-status').classList.contains('is-missing'));
  } finally {
    page.close();
  }
});

test('choosing a model assigns it, choosing Default unassigns, each on change', async () => {
  const page = await modelsPage({
    api: {
      'PUT /api/camera-models/garden': { ok: true },
      'DELETE /api/camera-models/porch': { ok: true },
    },
  });
  try {
    page.input(picker(page, 'garden'), '/models/yolo-m.onnx', 'change');
    await page.settle();
    page.input(picker(page, 'porch'), '', 'change');
    await page.settle();
    const writes = page.requests.filter((request) => request.method !== 'GET')
      .map((request) => [request.method, request.path, request.body]);
    assert.deepEqual(writes, [
      ['PUT', '/api/camera-models/garden', { model_path: '/models/yolo-m.onnx' }],
      ['DELETE', '/api/camera-models/porch', undefined],
    ]);
    assert.deepEqual(page.toasts().map((toast) => toast.text), [
      'Garden now runs YOLO Medium.',
      'Porch now follows the default model.',
    ]);
    // Each save re-reads the assignments from the server.
    assert.equal(page.requestsTo('GET', '/api/camera-models').length, 3);
    assert.equal(page.$$('#cameraModelsBody button').length, 0, 'no separate Assign / Unassign buttons');
  } finally {
    page.close();
  }
});

test('a failed save says why and snaps the picker back to what the camera runs', async () => {
  const page = await modelsPage({
    api: { 'PUT /api/camera-models/garden': { status: 400, body: { detail: 'Model is not installed' } } },
  });
  try {
    page.input(picker(page, 'garden'), '/models/yolo-m.onnx', 'change');
    await page.settle();
    assert.deepEqual(page.toasts(), [{ text: 'Model is not installed', error: true }]);
    assert.equal(picker(page, 'garden').value, '', 'back on Default, as the server reports');
    assert.equal(status(page, 'garden'), 'Default');
  } finally {
    page.close();
  }
});

test('camera and model names are shown as text, never as markup', async () => {
  const evil = '<img src=x onerror="window.pwned=1">';
  const page = await modelsPage({
    data: payload({
      default_model: { model_path: '/models/x.onnx' },
      models: [{ path: '/models/x.onnx', label: evil, assignable: true }],
      cameras: [
        { id: 'cam<b>', name: evil, source: 'default', model_path: '/models/x.onnx', model_exists: true },
        { id: 'gone', name: 'Gone', source: 'assigned', model_path: '/m/"quoted".onnx', model_name: evil, model_exists: false },
      ],
    }),
  });
  try {
    assert.equal(page.$$('#defaultModelInfo img, #cameraModelsBody img').length, 0);
    assert.equal(page.window.pwned, undefined);
    assert.ok(page.text('#defaultModelInfo').includes(evil));
    assert.ok(page.text('#cameraModelsBody').includes(evil));
    assert.equal(page.$$('#cameraModelsBody b').length, 0);
    assert.equal(picker(page, 'gone').value, '/m/"quoted".onnx');
  } finally {
    page.close();
  }
});

test('model names keep their case', async () => {
  const page = await modelsPage();
  try {
    assert.equal(page.$$('.status-badge').length, 0);
    assert.ok(page.$('.camera-model-status.is-dedicated'));
  } finally {
    page.close();
  }
});

test('with no model installed the page says so', async () => {
  const page = await modelsPage({ data: payload({ default_model: {}, cameras: [] }) });
  try {
    assert.equal(page.text('#defaultModelInfo strong'), 'None Installed');
    assert.match(page.text('#defaultModelInfo'), /install one on Object Models first\.$/);
    assert.equal(page.text('#cameraModelsBody'), 'No cameras configured yet - add one on the Cameras page first.');
  } finally {
    page.close();
  }
});

test('Camera Models is a tab of Intelligence > Models, after Object Models', async () => {
  const page = await modelsPage();
  try {
    const tabs = page.$$('.page-tab').map((tab) => [tab.getAttribute('href'), tab.textContent.replace(/^\W+/u, '')]);
    const objectModels = tabs.findIndex(([href]) => href === '/models');
    const cameraModels = tabs.findIndex(([href]) => href === '/models/cameras');
    assert.deepEqual(tabs[cameraModels], ['/models/cameras', 'Camera Models']);
    assert.ok(objectModels >= 0 && objectModels < cameraModels);
    assert.equal(page.$('.page-tab.active').getAttribute('href'), '/models/cameras');
    assert.equal(page.$('.nav-item.active').textContent.trim(), 'Models');
  } finally {
    page.close();
  }
});
