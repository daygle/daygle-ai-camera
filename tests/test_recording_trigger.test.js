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
