// The Detection > Sounds tab (/sounds), driven through the real page.
//
// The status table and the per-camera editor share ONE health verdict.
// "running" alone only means the listener thread is alive: with the TFLite
// runtime missing the thread runs but nothing is classified, which the page
// used to show as a green "Detector Running" box.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const listening = (id, extra = {}) => ({
  id, name: id, stream_url: `rtsp://${id}/stream`,
  detection: { sound: { enabled: true, rules: [{ class: 'dog_bark', enabled: true }] } },
  ...extra,
});

function soundsPage(cameras, statuses = {}, api = {}) {
  return loadPage('sounds.html', {
    url: 'http://camera.test/sounds',
    api: {
      'GET /api/config': { cameras },
      'GET /api/sound/classes': { classes: [{ id: 'dog_bark', label: 'Dog Bark' }] },
      'GET /api/sound/status': (req) => statuses[new URL(req.url, 'http://x').searchParams.get('camera_id')] || {},
      ...api,
    },
  });
}

const rowFor = (page, id) => page.$(`tr[data-camera-row="${id}"]`);
const statusCell = (page, id) => rowFor(page, id).querySelector('[data-label="Status"]').textContent;

test('a running thread with an unavailable backend is an error in the table and the banner', async () => {
  const page = await soundsPage([listening('yard')], {
    yard: { running: true, backend: 'unavailable', backend_reason: 'TensorFlow Lite runtime is not installed.' },
  });
  try {
    assert.match(statusCell(page, 'yard'), /Unavailable/);
    assert.match(statusCell(page, 'yard'), /not installed/);
    const banner = page.$('#soundStatusPanel');
    assert.ok(banner.classList.contains('is-error'), 'not green');
    assert.match(banner.textContent, /Not listening - no sound alerts from this camera · Unavailable/);
  } finally {
    page.close();
  }
});

test('green only when running with a usable backend; other states say why', async () => {
  const cameras = [
    listening('ok'),
    listening('loading'),
    listening('off', { detection: { sound: { enabled: false } } }),
    listening('empty', { detection: { sound: { enabled: true, rules: [] } } }),
    listening('nostream', { stream_url: '' }),
  ];
  const page = await soundsPage(cameras, {
    ok: { running: true, backend: 'yamnet_tflite' },
    loading: { running: false, backend: 'loading' },
  });
  try {
    const tone = (id) => rowFor(page, id).querySelector('.sound-health').className;
    assert.equal(tone('ok'), 'sound-health is-ok');
    assert.equal(tone('loading'), 'sound-health is-warn');
    assert.equal(tone('off'), 'sound-health is-off');
    assert.match(statusCell(page, 'empty'), /No Sound Classes/);
    assert.match(statusCell(page, 'nostream'), /No RTSP Stream/);
    assert.ok(page.$('#soundStatusPanel').classList.contains('is-ok'), 'the editor opens on the first camera, which is listening');
  } finally {
    page.close();
  }
});

test('the table has five readable columns and its own refresh', async () => {
  const page = await soundsPage([listening('yard')], { yard: { running: true, backend: 'yamnet_tflite', last_class: 'dog_bark', last_confidence: 0.82 } });
  try {
    assert.deepEqual(page.$$('#soundCameraStatusList th').map((th) => th.textContent), ['Camera', 'Sound', 'Listening For', 'Status', 'Last Heard']);
    assert.equal(rowFor(page, 'yard').querySelector('[data-label="Last Heard"]').textContent, 'Dog Bark · 82%');
    assert.ok(page.$('#reloadSoundsBtn').closest('.sound-detectors-card'), 'Refresh belongs to the table it refreshes');
  } finally {
    page.close();
  }
});

test('rows pick the camera; the camera dropdown is gone', async () => {
  const page = await soundsPage([listening('yard'), listening('gate')]);
  try {
    assert.equal(page.$('#soundCameraSelect'), null);
    page.click(rowFor(page, 'gate').querySelector('td:nth-child(3)'));
    await page.settle();
    assert.equal(page.text('#soundEditorTitle'), 'gate - Sound Settings');
    assert.equal(rowFor(page, 'gate').getAttribute('aria-selected'), 'true');

    // With unsaved edits, switching asks first; saying no stays put.
    const asked = [];
    page.window.confirm = (message) => { asked.push(message); return false; };
    page.input('#soundEnabled', 'false', 'change');
    page.click(rowFor(page, 'yard').querySelector('button'));
    await page.settle();
    assert.deepEqual(asked, ['Discard unsaved sound settings for this camera?']);
    assert.equal(page.text('#soundEditorTitle'), 'gate - Sound Settings');
  } finally {
    page.close();
  }
});

test('switching camera keeps unsaved Sound Colours, which the question does not mention', async () => {
  const page = await soundsPage([listening('yard'), listening('gate')], {}, {
    'GET /api/settings/objects': () => ({ box_colors: {} }),
  });
  try {
    const colour = () => page.$('input[data-sound-box-color="dog_bark"]');
    page.input(colour(), '#123456');
    page.input('#soundEnabled', 'false', 'change');
    page.click(rowFor(page, 'gate').querySelector('button'));
    await page.settle();
    assert.equal(page.text('#soundEditorTitle'), 'gate - Sound Settings');
    assert.equal(colour().value, '#123456');
    assert.match(page.text('#soundColorsMessage'), /Unsaved changes/);

    // Refresh still drops them.
    page.click('#reloadSoundsBtn');
    await page.settle();
    assert.notEqual(colour().value, '#123456');
  } finally {
    page.close();
  }
});

test('a detector that stopped on an error is not shown as listening', async () => {
  const page = await soundsPage([listening('yard')], {
    yard: { running: true, backend: 'yamnet_tflite', detector_status: 'error: no such file' },
  });
  try {
    assert.match(rowFor(page, 'yard').querySelector('[data-label="Status"]').textContent, /^Error.*no such file/);
  } finally {
    page.close();
  }
});


test('a late status answer for the previous camera does not replace the selected one\'s', async () => {
  const page = await soundsPage([listening('yard'), listening('gate')]);
  try {
    page.window.eval(`api = async (url) => {
      const yard = url.includes('yard');
      await new Promise((done) => setTimeout(done, yard ? 60 : 1));
      return { running: true, backend: 'x', backend_reason: yard ? 'yard answer' : 'gate answer', last_confidences: {} };
    }`);
    const late = page.window.eval('selectedCameraId = "yard"; refreshStatus()');
    const current = page.window.eval('selectedCameraId = "gate"; refreshStatus()');
    assert.equal(page.window.eval('selectedStatus'), null, 'the old status is cleared at once');
    await Promise.all([late, current]);
    assert.equal(page.window.eval('selectedStatus.backend_reason'), 'gate answer');
  } finally {
    page.close();
  }
});
