// The Models > Settings tab (/models/settings), driven through the real page.
//
// The form is split into Object Detection / Face Detection / Advanced Tuning
// sections on one fixed grid. What it SAVES must not change: the model and
// labels paths left the page as visible inputs but still post as hidden ones.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const AI = {
  enabled: true, model_exists: true, mode: 'onnx active',
  model_path: '/models/yolo26n-640.onnx', labels_path: '/models/coco.txt',
  face_enabled: false, face_model_path: '/models/face-640.onnx', confidence: 0.5,
};

const MODELS = [
  { id: 'yolo26n', variant_id: 'yolo26n-640', label: 'YOLO26 Nano · 640×640', family: 'object', installed: true, exported_imgsz: 640, path: '/models/yolo26n-640.onnx' },
  { id: 'face', variant_id: 'face-640', label: 'YOLO11n · Face · 640×640', family: 'face', installed: true, exported_imgsz: 640, path: '/models/face-640.onnx' },
  { id: 'face2', variant_id: 'face2-320', label: 'Face Lite', family: 'face', installed: true, exported_imgsz: 320, path: '/models/face2-320.onnx' },
  { id: 'face3', label: 'Face Big', family: 'face', installed: false, path: '/models/face3.onnx' },
];

function settingsPage(ai = {}) {
  return loadPage('models-settings.html', {
    url: 'http://camera.test/models/settings',
    api: {
      'GET /api/settings/ai': { ...AI, ...ai },
      'GET /api/settings/ai/models': MODELS,
      'PUT /api/settings/ai': (req) => ({ ...AI, ...req.body }),
    },
  });
}

test('the form is split into titled sections', async () => {
  const page = await settingsPage();
  try {
    const titles = page.$$('#aiSettingsForm .models-settings-section').map(
      (section) => (section.querySelector('h3, summary')?.firstChild.textContent || '').trim(),
    );
    assert.deepEqual(titles, ['Object Detection', 'Face Detection', 'Advanced Tuning']);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('every section shares one fixed grid and one control height (CSS, checked as text)', () => {
  // jsdom does no layout, so the stylesheet rules are checked as written.
  const html = readFileSync(path.join(WEB_DIR, 'models-settings.html'), 'utf8');
  assert.match(html, /\.models-settings-form \.form-grid \{\s*grid-template-columns: repeat\(3, minmax\(0, 1fr\)\);/);
  assert.match(html, /\.models-settings-form \.form-grid select \{ height: 46px;/);
});

test('model and labels paths post with the form as hidden inputs and are listed as text', async () => {
  const page = await settingsPage({ labels_path: '' });
  try {
    for (const name of ['model_path', 'face_model_path_display', 'labels_path']) {
      assert.equal(page.$(`#aiSettingsForm [name="${name}"]`).type, 'hidden', name);
    }
    assert.deepEqual(
      page.$$('#modelFilesInUse span').map((span) => span.textContent),
      ['Object model: /models/yolo26n-640.onnx', 'Face model: /models/face-640.onnx', 'Labels: Not configured'],
    );
    page.$('#aiSettingsForm').dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    const body = page.requestsTo('PUT', '/api/settings/ai')[0].body;
    assert.equal(body.model_path, '/models/yolo26n-640.onnx');
    assert.equal(body.face_model_path, '/models/face-640.onnx');
    assert.equal(body.labels_path, '');
  } finally {
    page.close();
  }
});

test('file paths are shown as text, not markup', async () => {
  const page = await settingsPage({ model_path: '/models/<img src=x>.onnx' });
  try {
    assert.equal(page.$('#modelFilesInUse img'), null);
    assert.equal(page.$('#modelFilesInUse code').textContent, '/models/<img src=x>.onnx');
  } finally {
    page.close();
  }
});

test('the master toggle is named for what it controls', async () => {
  const page = await settingsPage();
  try {
    const toggle = page.$('#aiSettingsForm [name="enabled"]').closest('label');
    assert.equal(toggle.querySelector('span').firstChild.textContent.trim(), 'Object Detection');
    assert.doesNotMatch(page.document.body.textContent, /AI Enabled/);
  } finally {
    page.close();
  }
});

test('the face model is marked inactive while face detection is off, but still saves', async () => {
  const page = await settingsPage();
  try {
    const field = page.$('#faceModelField');
    assert.ok(field.classList.contains('field-inactive'));
    assert.equal(field.querySelector('.field-inactive-note').textContent, 'Used when Face Detection is enabled.');
    // A disabled select would drop face_model_path out of the saved form.
    assert.equal(page.$('#faceModelSelect').disabled, false);

    page.input('#aiSettingsForm [name="face_enabled"]', 'true', 'change');
    assert.ok(!field.classList.contains('field-inactive'));
    assert.equal(field.querySelector('.field-inactive-note'), null);
  } finally {
    page.close();
  }
});

test('the face model list holds installed face models, without repeating the size', async () => {
  const page = await settingsPage();
  try {
    const options = page.$$('#faceModelSelect option').map((option) => [option.value, option.textContent]);
    assert.deepEqual(options, [
      ['', 'None Installed'],
      ['/models/face-640.onnx', 'YOLO11n · Face · 640×640'],
      ['/models/face2-320.onnx', 'Face Lite · 320×320'],
    ]);
    assert.equal(page.$('#faceModelSelect').value, '/models/face-640.onnx');
  } finally {
    page.close();
  }
});
