// The Object/Face Models library layout, driven through the real pages.
//
// The models API returns one row per installed resolution PLUS a "-new"
// download row for every installed model, all sharing the catalog id. The
// page used to render those rows 1:1, so an installed model appeared two or
// three times, scattered through the catalog. The page now groups rows by
// model: one card per installed model (its sizes inside it) and a catalog of
// the models that are not installed.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const row = (id, variantId, extra = {}) => ({
  id, variant_id: variantId, label: `${id} label`, description: `${id} description`, approx_mb: 20,
  installed: false, active: false, family: 'object', ...extra,
});

const MODELS = [
  row('yolo26s', 'yolo26s-new'),
  row('yolo26s', 'yolo26s-768', { installed: true, active: true, exported_imgsz: 768, label: 'yolo26s label · 768×768', path: '/m/yolo26s-768.onnx' }),
  row('yolo26s', 'yolo26s-1024', { installed: true, exported_imgsz: 1024, label: 'yolo26s label · 1024×1024', path: '/m/yolo26s-1024.onnx' }),
  row('yolo26n', 'yolo26n'),
  row('yolo11m', 'yolo11m'),
];

function modelsPage(models = MODELS) {
  return loadPage('models.html', {
    url: 'http://camera.test/models',
    api: { 'GET /api/settings/ai': {}, 'GET /api/settings/ai/models': models },
  });
}

test('an installed model is one card holding its sizes; the rest is a catalog', async () => {
  const page = await modelsPage();
  try {
    const cards = page.$$('#objectModelList .model-card');
    assert.equal(cards.length, 1, 'one card per installed model, not one per row');
    const [card] = cards;
    assert.equal(card.id, 'model-card-yolo26s');
    assert.equal(card.querySelector('h3').textContent, 'yolo26s label');
    assert.equal(card.querySelectorAll('.model-variant-list > *').length, 2);
    assert.match(card.textContent, /● Active/);
    // Adding a size downloads through the model's "-new" row.
    assert.equal(card.querySelector('[data-action="download"]').dataset.modelId, 'yolo26s-new');

    assert.deepEqual(page.$$('#objectModelList .model-catalog-row').map((r) => r.id), ['model-card-yolo26n', 'model-card-yolo11m'],
      'catalog: not-installed models only, newest generation first');
    assert.deepEqual(page.$$('#objectModelList .model-library-section-title').map((h) => h.textContent.replace(/\s+/g, ' ').trim()),
      ['Installed 1', 'More Models 2']);
    // Counts are models, not rendered rows.
    assert.equal(page.text('#objectModelCount'), '1 installed · 3 available');
  } finally {
    page.close();
  }
});

test('"add another size" cannot re-export a size that is already installed', async () => {
  const page = await modelsPage();
  try {
    const select = page.$('#model-card-yolo26s .model-add-size select');
    const disabled = [...select.options].filter((option) => option.disabled).map((option) => option.value);
    assert.deepEqual(disabled.sort(), ['1024', '768']);
    assert.match(select.querySelector('option[value="768"]').textContent, /- Installed$/);
    assert.equal(select.value, '640', 'defaults to the first free size');
    // A catalog model offers every size.
    assert.equal(page.$$('#model-card-yolo26n select option[disabled]').length, 0);
  } finally {
    page.close();
  }
});

test('widescreen sizes are offered, shown and acted on by their full size', async () => {
  const page = await loadPage('models.html', {
    url: 'http://camera.test/models',
    api: {
      'GET /api/settings/ai': { model_path: 'models/yolo26s-640.onnx' },
      'GET /api/settings/ai/models': [
        row('yolo26s', 'yolo26s-new'),
        row('yolo26s', 'yolo26s-640x384', { installed: true, exported_imgsz: 640, export_size: '640x384', can_delete: true, path: 'models/yolo26s-640x384.onnx' }),
        row('yolo26s', 'yolo26s-640', { installed: true, active: true, can_delete: false, exported_imgsz: 640, export_size: 640, path: 'models/yolo26s-640.onnx' }),
      ],
      'POST /api/settings/ai/download-model': { ok: true, message: 'Installed.' },
      'PUT /api/settings/ai': (req) => req.body,
      'DELETE /api/settings/ai/models/yolo26s': { ok: true, message: 'Deleted.' },
    },
  });
  try {
    const card = () => page.$('#model-card-yolo26s');
    assert.deepEqual([...card().querySelectorAll('.model-variant-title strong')].map((el) => el.textContent), ['640×384', '640×640']);
    const select = card().querySelector('select');
    assert.deepEqual([...select.options].filter((o) => o.disabled).map((o) => o.value).sort(), ['640', '640x384']);
    assert.deepEqual([...select.querySelectorAll('optgroup')].map((g) => g.label), ['Square', 'Widescreen (16:9 Cameras)']);

    select.value = '832x480';
    page.click('#model-card-yolo26s [data-action="download"]');
    await page.settle();
    assert.deepEqual(page.requestsTo('POST', '/api/settings/ai/download-model')[0].body, { model: 'yolo26s', imgsz: '832x480' });

    page.click('#model-card-yolo26s [data-action="use"]');
    await page.settle();
    const put = page.requestsTo('PUT', '/api/settings/ai')[0].body;
    assert.equal(put.model_path, 'models/yolo26s-640x384.onnx');
    assert.equal(put.input_size, 640);

    page.window.confirm = () => true;
    page.click('#model-card-yolo26s [data-action="delete"]');
    await page.settle();
    assert.match(page.requests.find((r) => r.method === 'DELETE').url, /imgsz=640x384/);
  } finally {
    page.close();
  }
});

test('a model used for close-ups says so instead of offering Delete', async () => {
  const page = await modelsPage([
    row('yolo26s', 'yolo26s-new'),
    row('yolo26s', 'yolo26s-640x384', { installed: true, active: true, can_delete: false, exported_imgsz: 640, export_size: '640x384', used_for_close_ups: false }),
    row('yolo26s', 'yolo26s-640', { installed: true, can_delete: true, exported_imgsz: 640, export_size: 640, used_for_close_ups: true }),
    row('yolo26s', 'yolo26s-1024', { installed: true, can_delete: true, exported_imgsz: 1024, export_size: 1024, used_for_close_ups: false }),
  ]);
  try {
    const [, square, spare] = page.$$('#model-card-yolo26s .model-variant-row');
    assert.match(square.textContent, /Used for Close-Ups/);
    assert.equal(square.querySelector('[data-action="delete"]'), null);
    assert.ok(square.querySelector('[data-action="use"]'), 'it can still be switched to');
    assert.doesNotMatch(spare.textContent, /Used for Close-Ups/);
    assert.ok(spare.querySelector('[data-action="delete"]'));
  } finally {
    page.close();
  }
});

test('the status card says which model runs the close-ups of a widescreen one', async () => {
  const text = async (square_model_path) => {
    const page = await loadPage('models.html', {
      url: 'http://camera.test/models',
      api: { 'GET /api/settings/ai': { mode: 'ONNX ACTIVE', square_model_path }, 'GET /api/settings/ai/models': MODELS },
    });
    try { return page.text('#objectStatusPanel'); } finally { page.close(); }
  };
  assert.match(await text('models/yolo26s-640.onnx'), /Close-Ups\s*yolo26s-640\.onnx/);
  assert.match(await text(''), /No square size of this model is installed/);
  assert.doesNotMatch(await text(null), /Close-Ups/);
});

test('with nothing installed the catalog is the whole library', async () => {
  const page = await modelsPage([row('yolo26n', 'yolo26n')]);
  try {
    assert.equal(page.$$('#objectModelList .model-card').length, 0);
    assert.equal(page.text('#objectModelList .model-library-section-title').replace(/\s+/g, ' ').trim(), 'Available Models 1');
    assert.equal(page.text('#objectModelCount'), '0 installed · 1 available');
  } finally {
    page.close();
  }
});

test('status and update controls live inside the one library card', async () => {
  const page = await modelsPage();
  try {
    const card = page.$('#objectModelsCard');
    for (const id of ['objectStatusPanel', 'checkObjectModelUpdatesBtn', 'objectModelList', 'firstRunNotice']) {
      assert.ok(card.querySelector(`#${id}`), `${id} is outside the library card`);
    }
    assert.equal(page.$('.model-library-toolbar'), null);
  } finally {
    page.close();
  }
});

function arcfacePage(models, status = { enabled: true, model_path: '/models/w600k_r50.onnx' }) {
  return loadPage('arcface.html', {
    url: 'http://camera.test/models/faces',
    api: {
      'GET /api/settings/face-recognition': status,
      'GET /api/settings/face-recognition/embedding-models': { models },
      'GET /api/settings/ai': {},
      'GET /api/settings/ai/models': [],
    },
  });
}

test('an old success message does not clear the message of the next action', async () => {
  const model = { id: 'buffalo', label: 'Buffalo L', installed: true, active: false };
  const page = await arcfacePage([model]);
  try {
    // Hold the page's 5s clean-up timers so the test decides when they run.
    const timers = new Map();
    const { setTimeout: realSet, clearTimeout: realClear } = page.window;
    page.window.setTimeout = (fn, ms, ...rest) => {
      const id = realSet(ms === 5000 ? () => {} : fn, ms === 5000 ? 0 : ms, ...rest);
      if (ms === 5000) timers.set(id, fn);
      return id;
    };
    page.window.clearTimeout = (id) => { timers.delete(id); realClear(id); };
    page.route('POST /api/settings/face-recognition/embedding-models/buffalo/select', { models: [model] });
    const button = page.$('#arcfaceModelList button[data-action="select"]');
    page.click(button);
    await page.settle();
    assert.equal(timers.size, 1);
    page.window.eval("setModelMessage('buffalo', 'Downloading…', 'loading')");
    for (const fn of timers.values()) fn();
    assert.equal(page.text('#model-card-buffalo .model-card-message'), 'Downloading…');
  } finally {
    page.close();
  }
});

test('face recognition names the active model by its label, else its file', async () => {
  let page = await arcfacePage([{ id: 'buffalo', label: 'Buffalo L', installed: true, active: true }]);
  try {
    assert.equal(page.$$('.model-library-card').length, 2);
    assert.match(page.text('#arcfaceStatusPanel'), /Embedding Model\s*Buffalo L/);
  } finally {
    page.close();
  }
  page = await arcfacePage([]);
  try {
    assert.match(page.text('#arcfaceStatusPanel'), /Embedding Model\s*w600k_r50\.onnx/);
  } finally {
    page.close();
  }
});
