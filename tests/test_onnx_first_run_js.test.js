// The Object Models page's first-run state (/models), driven through the real
// page. Nothing is downloaded on a clean install, so the page tells the
// operator that detection is off and points them at a model.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPage } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));

const CATALOG = [
  { id: 'yolo26s', label: 'YOLO26 <Small>', family: 'object', description: 'Balanced.', approx_mb: 20, recommended: true, installed: false },
  { id: 'yolo11n', label: 'YOLO11 Nano', family: 'object', description: 'Fast.', approx_mb: 6, installed: false },
];

async function modelsPage({ ai = {}, models = CATALOG } = {}) {
  return loadPage('models.html', {
    url: 'http://camera.test/models',
    api: {
      'GET /api/settings/ai': { enabled: true, model_exists: false, mode: 'model missing', ...ai },
      'GET /api/settings/ai/models': models,
    },
  });
}

test('with no model installed the status card says detection is off and how to fix it', async () => {
  const page = await modelsPage();
  try {
    const notice = page.$('#firstRunNotice');
    assert.equal(notice.hidden, false);
    assert.match(notice.textContent, /Object detection is off/);
    assert.match(notice.textContent, /Nothing is downloaded automatically/);
    assert.equal(page.$('#firstRunChooseModelBtn').textContent, 'Choose a Model');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('Choose a Model scrolls to the object catalog on the same page', async () => {
  const page = await modelsPage();
  try {
    const scrolled = [];
    page.$('#objectModelsCard').scrollIntoView = (options) => scrolled.push({ ...options });
    page.click('#firstRunChooseModelBtn');
    assert.deepEqual(scrolled, [{ behavior: 'smooth', block: 'start' }]);
  } finally {
    page.close();
  }
});

for (const [name, ai] of [
  ['a running model', { model_exists: true, mode: 'onnx active' }],
  ['detection switched off on purpose', { enabled: false, mode: 'ai disabled' }],
  ['detection switched off, sent as text', { enabled: 'false', model_exists: false }],
]) {
  test(`the first-run notice stays hidden with ${name}`, async () => {
    const page = await modelsPage({ ai });
    try {
      assert.equal(page.$('#firstRunNotice').hidden, true);
    } finally {
      page.close();
    }
  });
}

test('the notice also shows when only the mode says the model is missing', async () => {
  const page = await modelsPage({ ai: { model_exists: undefined, mode: 'Model Missing' } });
  try {
    assert.equal(page.$('#firstRunNotice').hidden, false);
  } finally {
    page.close();
  }
});

test('the catalog names the server\'s recommended model, as text, and badges it', async () => {
  const page = await modelsPage();
  try {
    assert.match(page.text('#objectModelsFirstRunHint'), /press Download to install a model/);
    assert.equal(page.$('#recommendedModelName').textContent, 'YOLO26 <Small>');
    assert.equal(page.$('#recommendedModelName').children.length, 0);
    const recommended = page.$('#model-card-yolo26s');
    assert.ok(recommended.classList.contains('is-recommended'));
    assert.equal(recommended.querySelector('.model-status-recommended').textContent, 'Recommended');
    assert.equal(page.$('#model-card-yolo11n .model-status-recommended'), null);
  } finally {
    page.close();
  }
});

test('an installed recommended model is badged next to its install state', async () => {
  const page = await modelsPage({
    ai: { model_exists: true, mode: 'onnx active' },
    models: [
      { ...CATALOG[0], installed: false },
      { ...CATALOG[0], label: 'YOLO26 <Small> · 640×640', installed: true, variant_id: 'yolo26s-640', exported_imgsz: 640, active: true, path: '/m/yolo26s.onnx' },
    ],
  });
  try {
    const meta = [...page.$('#model-card-yolo26s .model-card-meta').children].map((badge) => badge.textContent);
    assert.deepEqual(meta, ['● Active', 'Recommended']);
  } finally {
    page.close();
  }
});

test('the page never claims a model is fetched for the operator', async () => {
  const page = await modelsPage();
  try {
    const text = page.document.body.textContent;
    assert.doesNotMatch(text, /auto.?download/i);
    assert.doesNotMatch(text, /automatically (?:downloads?|installs?|fetches?)/i);
  } finally {
    page.close();
  }
});

test('the first-run notice is styled page-locally with theme tokens', () => {
  // CSS cannot be exercised without a layout engine, so this stays a text check.
  const html = readFileSync(path.resolve(here, '../web/models.html'), 'utf8');
  assert.match(html, /\.first-run-notice\[hidden\] \{ display: none; \}/);
  assert.match(html, /border-left: 3px solid var\(--warning\)/);
  assert.match(html, /background: var\(--muted-bg\)/);
});
