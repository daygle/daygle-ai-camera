// The per-camera sound "Check Interval" control on /sounds. The backend
// (app/sound_detector.py + app/sound_monitor.py) applies it as the hop
// between 1-second analysis windows; these tests pin that the page reads it
// back out and sends it on save, since a field that renders but is never
// submitted would silently keep the old cadence.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const camera = (sound) => ({ id: 'yard', name: 'Yard', stream_url: 'rtsp://yard', detection: { sound } });

function soundsPage(cameras) {
  return loadPage('sounds.html', {
    url: 'http://camera.test/sounds',
    api: {
      'GET /api/config': { cameras },
      'GET /api/sound/classes': { classes: [] },
      'GET /api/sound/status': { running: true, backend: 'yamnet_tflite' },
      'PUT /api/cameras': (req) => ({ cameras: req.body.cameras }),
    },
  });
}

test('the Check Interval only offers hops the backend honours', async () => {
  const page = await soundsPage([camera({ enabled: true, rules: [] })]);
  try {
    const input = page.$('#soundDetectionInterval');
    // 0.1-0.5: the constructor clamps a longer hop to half the 1s window, so
    // the input must not offer a value the backend would silently ignore.
    assert.equal(input.min, '0.1');
    assert.equal(input.max, '0.5');
  } finally {
    page.close();
  }
});

test('the stored interval is loaded back into the form, else 0.5', async () => {
  let page = await soundsPage([camera({ enabled: true, rules: [], detection_interval_seconds: 0.2 })]);
  try {
    assert.equal(page.$('#soundDetectionInterval').value, '0.2');
  } finally {
    page.close();
  }
  page = await soundsPage([camera({ enabled: true, rules: [] })]);
  try {
    assert.equal(page.$('#soundDetectionInterval').value, '0.5');
  } finally {
    page.close();
  }
});

test('saving sends the clamped interval with the sound settings', async () => {
  const page = await soundsPage([camera({ enabled: true, rules: [], detection_interval_seconds: 0.2 })]);
  try {
    const saved = async (typed) => {
      page.input('#soundDetectionInterval', typed);
      page.click('#saveSoundSettingsBtn');
      await page.settle();
      const puts = page.requestsTo('PUT', '/api/cameras');
      return puts.at(-1).body.cameras[0].detection.sound.detection_interval_seconds;
    };
    assert.equal(await saved('0.3'), 0.3);
    // Clamped in the client too, so a typed-in 5 or 0 never round-trips.
    assert.equal(await saved('5'), 0.5);
    assert.equal(await saved('0.01'), 0.1);
    assert.equal(await saved(''), 0.5);
  } finally {
    page.close();
  }
});
