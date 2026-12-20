import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

test('recording details show the original trigger and clip labels separately', async () => {
  const page = await loadPage('recordings.html');
  try {
    page.window.renderRecordingDetails({
      id: 59299,
      event_id: 108654,
      trigger_type: 'object',
      trigger_label: 'dog',
      labels: ['cat', 'person'],
      started_at: '2026-12-16T08:58:00Z',
    });

    const details = Object.fromEntries(
      [...page.window.document.querySelectorAll('#recordingDetails > div')].map((row) => [
        row.querySelector('span').textContent,
        row.querySelector('strong').textContent,
      ]),
    );
    assert.equal(details.Trigger, 'Dog');
    assert.equal(details['Objects in Clip'], 'Cat · Person');
    assert.equal(page.window.recordingDisplayTrigger({
      event_id: 108654, trigger_type: 'continuous', trigger_label: 'motion',
    }), 'Motion');
    assert.equal(page.window.recordingDisplayTrigger({
      trigger_type: 'continuous', trigger_label: null, labels: ['person'],
    }), 'Continuous');
  } finally {
    page.close();
  }
});

const libraryApi = {
  'GET /api/cameras': { cameras: [] },
  'GET /api/config': { cameras: [] },
  'GET /api/library/facets': { labels: [] },
};

test('the recording list can save and unsave a clip', async () => {
  const recording = { id: 7, started_at: new Date().toISOString(), media_ready: true, is_saved: false };
  const page = await loadPage('recordings.html', {
    api: {
      ...libraryApi,
      'GET /api/recordings': { items: [recording] },
      'PUT /api/recordings/7/saved': ({ body }) => ({ is_saved: body.saved }),
    },
  });
  try {
    assert.equal(page.$('[data-save-recording="7"]').dataset.saved, 'false');
    assert.equal(page.$('[data-save-recording="7"]').getAttribute('aria-label'), 'Save recording #7');
    assert.ok(page.$('[data-delete-recording="7"]'));
    page.click('[data-save-recording="7"]');
    await page.settle();
    assert.deepEqual(page.requestsTo('PUT', '/api/recordings/7/saved')[0].body, { saved: true });
    assert.equal(page.$('[data-save-recording="7"]').dataset.saved, 'true');
    assert.equal(page.$('[data-save-recording="7"]').getAttribute('aria-label'), 'Unsave recording #7');
    assert.equal(page.$('[data-delete-recording="7"]'), null);
    page.click('[data-save-recording="7"]');
    await page.settle();
    assert.deepEqual(page.requestsTo('PUT', '/api/recordings/7/saved')[1].body, { saved: false });
    assert.ok(page.$('[data-delete-recording="7"]'));
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('Saved Videos lists protected clips from all dates and refreshes after unsaving', async () => {
  const recording = { id: 7, started_at: '2026-01-01T00:00:00Z', media_ready: true, is_saved: true };
  const page = await loadPage('recordings.html', {
    url: 'http://camera.test/recordings/saved',
    api: {
      ...libraryApi,
      'GET /api/recordings': () => ({ items: recording.is_saved ? [recording] : [] }),
      'PUT /api/recordings/7/saved': ({ body }) => {
        recording.is_saved = body.saved;
        return { is_saved: recording.is_saved };
      },
    },
  });
  try {
    assert.equal(page.text('h1'), 'Saved Videos');
    assert.equal(page.$('#deleteAllRecordingsBtn').hidden, true);
    assert.equal(page.$('[data-save-recording="7"]').dataset.saved, 'true');
    assert.equal(page.$('[data-save-recording="7"]').getAttribute('aria-label'), 'Unsave recording #7');
    assert.ok(page.$('[data-play-recording="7"]'));
    assert.ok(page.$('a[href="/recordings/saved"][aria-current="page"]'));
    const [request] = page.requestsTo('GET', '/api/recordings');
    const params = new URL(request.url, 'http://camera.test').searchParams;
    assert.equal(params.get('saved_only'), 'true');
    assert.equal(params.has('since'), false);
    page.click('[data-save-recording="7"]');
    await page.settle();
    assert.equal(page.$('[data-recording-row="7"]'), null);
    assert.match(page.text('#recordings'), /No Saved Videos/);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});
