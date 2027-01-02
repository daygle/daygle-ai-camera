// The AI page's settings form (web/ai.js), driven through the real page.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const SETTINGS = {
  server_url: 'http://localhost:11434/v1', model: 'gemma3:4b', timeout_seconds: 20,
  describe_alerts: 'off', describe_other_events: 'off', focus_crop: true, camera_ids: [],
};

function aiPage(url = 'http://camera.test/ai') {
  return loadPage('ai.html', {
    url,
    api: {
      'GET /api/settings/ai-verification': SETTINGS,
      'PUT /api/settings/ai-verification': (req) => ({ ...SETTINGS, ...req.body }),
      'GET /api/cameras': { cameras: [] },
      'GET /api/settings/ollama': {},
      'GET /api/settings/false-positives': {},
      'GET /api/settings/ai-insights': {},
    },
  });
}

async function save(page) {
  page.$('#aiSettingsForm').dispatchEvent(new page.window.Event('submit', { cancelable: true }));
  await page.settle();
  return page.requestsTo('PUT', '/api/settings/ai-verification').at(-1).body;
}

test('the AI page wires the shared tab strip', async () => {
  const page = await aiPage('http://camera.test/ai#insights');
  try {
    // The hash opens its tab, and clicking another tab switches panels.
    assert.equal(page.$('#tab-insights').getAttribute('aria-selected'), 'true');
    assert.equal(page.$('#panel-insights').hidden, false);
    assert.equal(page.$('#panel-server').hidden, true);
    page.click('#tab-false-positives');
    assert.equal(page.$('#panel-false-positives').hidden, false);
    assert.equal(page.$('#panel-insights').hidden, true);
  } finally {
    page.close();
  }
});

test('AI settings submits an empty API key to clear stored credentials', async () => {
  const page = await aiPage();
  try {
    page.input('#aiSettingsForm [name="api_key"]', '');
    const payload = await save(page);
    assert.equal(payload.api_key, '');
    assert.equal(payload.model, 'gemma3:4b');
    assert.equal(payload.timeout_seconds, 20);
    assert.equal('focus_crop' in payload, false, 'focus_crop left the form; the stored value must not be overwritten');
    assert.deepEqual(page.toasts().at(-1), { text: 'AI settings saved.', error: false });
  } finally {
    page.close();
  }
});

test('AI settings sends alert, other and sound event description choices separately', async () => {
  const page = await aiPage();
  try {
    page.input('#aiSettingsForm [name="describe_alerts"]', 'both', 'change');
    page.input('#aiSettingsForm [name="describe_other_events"]', 'tags', 'change');
    page.input('#aiSettingsForm [name="describe_sounds"]', 'description', 'change');
    const payload = await save(page);
    assert.equal(payload.describe_alerts, 'both');
    assert.equal(payload.describe_other_events, 'tags');
    assert.equal(payload.describe_sounds, 'description');
    assert.equal('describe_events' in payload, false);
  } finally {
    page.close();
  }
});
