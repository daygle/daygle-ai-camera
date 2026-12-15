// The AI Log page (/ai-log), driven through the real page. The checks it
// shares with the Camera Log live in tests/helpers/log_page_checks.mjs.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { logPageHelpers, sharedLogPageTests } from './helpers/log_page_checks.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const options = { page: 'ai-log', api: '/api/ai-log', eventType: 'ai_model_install' };
const { open, rows, cell } = logPageHelpers(options);

sharedLogPageTests(options);

test('an engineering step shows as a badge beside the event, not again in Details', async () => {
  const page = await open({
    entries: [
      { event_type: 'ai_model_install', details: { step: 'update_check', model: 'yolo-s.onnx' } },
      { event_type: 'ai_model_install', details: { step: 'download' } },
      { event_type: 'ai_verification_unsure', details: { label: 'cat' } },
    ],
  });
  try {
    const [install, onlyStep, plain] = rows(page);
    assert.equal(cell(install, 'Event').querySelector('code').textContent, 'Model Install');
    assert.equal(cell(install, 'Event').querySelector('.step-badge').textContent, 'Update Check');
    assert.equal(cell(install, 'Details').textContent, 'Model: yolo-s.onnx');
    assert.equal(cell(onlyStep, 'Details').textContent, '-');
    assert.equal(cell(plain, 'Event').querySelector('.step-badge'), null);
  } finally {
    page.close();
  }
});

test('the step badge has styles in the shared stylesheet', () => {
  // CSS cannot be exercised without a layout engine, so this stays a text check.
  const styles = readFileSync(path.resolve(here, '../web/styles.css'), 'utf8');
  assert.match(styles, /\.step-badge \{/);
  assert.match(styles, /:root\.light \.step-badge \{/);
});

test('the page reads the AI log, says what it covers, and sits under System', async () => {
  const page = await open({ entries: [] });
  try {
    assert.deepEqual(page.requests.filter((request) => request.path.includes('log')).map((request) => request.path),
      ['/api/ai-log']);
    assert.match(page.text('.settings-section-subtitle'), /verified, described and matched against rules/);
    assert.equal(page.$('#logEmpty').hidden, false);
    assert.equal(page.$('.page-tab.active').getAttribute('href'), '/ai-log');
    assert.equal(page.$('.nav-item.active').textContent.trim(), 'System');
  } finally {
    page.close();
  }
});
