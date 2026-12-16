// The Detection > Faces tab layout (/detection/faces).
//
// Settings are two titled sections on one fixed grid; "recognition is off"
// is explained once (the status banner) instead of three times; the People
// add form is one row. Field names are unchanged, so what Save posts is too.
//
// Behaviour runs through the real page; the grid and control-height rules are
// page CSS and stay text checks.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const html = readFileSync(path.join(WEB_DIR, 'face-recognition.html'), 'utf8');

function facesPage(recognition = { enabled: false }) {
  return loadPage('face-recognition.html', {
    url: 'http://camera.test/detection/faces',
    api: {
      'GET /api/settings/face-recognition': recognition,
      'GET /api/settings/ai': {},
      'GET /api/settings/objects': { labels: {} },
      'GET /api/persons': { persons: [] },
      'GET /api/unknown-faces': { faces: [], total: 0 },
    },
  });
}

const fieldNames = (section) => [...section.querySelectorAll('[name]')].map((field) => field.name);

test('settings are split into Recognition and Face detection sections', async () => {
  const page = await facesPage();
  try {
    const sections = ['frRecognitionTitle', 'frDetectionTitle'].map((id) => page.$(`#${id}`).closest('section, fieldset, .settings-group, div'));
    const [recognition, detection] = sections.map(fieldNames);
    for (const name of ['enabled', 'match_threshold', 'retention_days', 'auto_enrich_enabled']) assert.ok(recognition.includes(name), name);
    for (const name of ['face_mode', 'face_confidence', 'min_face_pixels', 'face_require_person']) assert.ok(detection.includes(name), name);
    assert.ok(!recognition.includes('face_mode') && !detection.includes('enabled'));
    // Short label so it no longer wraps and strands its info icon.
    assert.equal(page.$('[name="face_require_person"]').closest('label').querySelector('span').firstChild.textContent.trim(), 'Require A Person');
    assert.equal(page.text('#frReloadBtn'), 'Reload Recognition Model');
  } finally {
    page.close();
  }
});

test('"recognition is off" is explained once, by the status banner', async () => {
  const page = await facesPage({ enabled: false });
  try {
    assert.match(page.text('#frRuntime'), /Recognition is off/);
    assert.equal(page.text('#reviewEmpty'), 'Nothing is being captured - face recognition is off. See the status at the top of this page.');
    assert.doesNotMatch(page.$('main').textContent, /Requires an embedding model and recognition enabled|Turn it on in Settings above/);
  } finally {
    page.close();
  }
});

test('a loaded-but-not-running model is pointed at the banner too', async () => {
  const page = await facesPage({ enabled: true, model_loaded: false, unavailable_reason: 'no model file' });
  try {
    assert.match(page.text('#frRuntime'), /recognition is enabled but not running: no model file/);
    assert.match(page.text('#reviewEmpty'), /not running\. See the status at the top of this page\./);
  } finally {
    page.close();
  }
});

test('the People add form is one row with the button beside the fields', async () => {
  const page = await facesPage();
  try {
    const form = page.$('#addPersonForm');
    assert.ok(form.classList.contains('form-grid'));
    assert.ok(form.querySelector('button'), 'the add button is inside the row');
  } finally {
    page.close();
  }
  // Layout rules: page CSS, kept as text.
  assert.match(html, /#addPersonForm\.form-grid \{ grid-template-columns: minmax\(0, 1fr\) minmax\(0, 2fr\) auto;/);
  assert.match(html, /#frForm \.form-grid, #addPersonForm\.form-grid \{ grid-template-columns: repeat\(4, minmax\(0, 1fr\)\);/);
  assert.match(html, /#frForm \.form-grid select,\s*#addPersonForm input \{ height: 46px;/);
});
