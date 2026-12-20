// Object detection pills take their colour from the Objects page box colours
// (/api/overlay/box_colors). Check the pills on Snapshots, Saved Videos and
// Timeline details against the configured map, with the default tint as the
// fallback when the colour request fails.
//
// Run with:
//   node --test tests/test_detection_pill_colors.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const now = new Date().toISOString();
const detections = [{ label: 'person', confidence: 0.91 }, { label: 'car', confidence: 0.8 }];
const event = (extra = {}) => ({
  id: 576,
  recording_id: 21425,
  created_at: now,
  source: 'camera',
  trigger_type: 'object',
  trigger_label: 'person',
  metadata: { camera_name: 'Front Door' },
  detections,
  has_snapshot: true,
  recordings: [{ id: 21425, media_ready: true }],
  ...extra,
});
const recording = {
  id: 21425,
  camera_id: 'front',
  started_at: now,
  duration_seconds: 44,
  media_ready: true,
  is_saved: true,
  trigger_type: 'object',
  trigger_label: 'person',
  labels: ['person', 'car'],
  detections,
  event: { id: 576, metadata: { camera_name: 'Front Door' } },
};
const boxColors = { box_colors: { motion: '#49e6a3', person: '#ff0055', car: '#47d6ff', dog_bark: '#ff0055' } };

function pillColor(pill) {
  if (!pill) return null;
  return {
    colored: pill.classList.contains('has-detection-color'),
    color: pill.style.getPropertyValue('--detection-color'),
  };
}

function assertColored(page, pill, expected) {
  const state = pillColor(pill);
  assert.equal(state?.colored, true, 'the pill has the coloured class');
  assert.equal(state?.color, expected, 'the pill uses the configured colour');
}

test('Snapshot pills use the box colour set on the Objects page', async () => {
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    api: {
      'GET /api/cameras': { cameras: [] },
      'GET /api/library/facets': {},
      'GET /api/snapshots': { items: [event()] },
      ...{ 'GET /api/overlay/box_colors': boxColors },
    },
  });
  try {
    const person = page.$('.detection-object[data-detection-label="person"]');
    const car = page.$('.detection-object[data-detection-label="car"]');
    assertColored(page, person, '#ff0055');
    assertColored(page, car, '#47d6ff');
    assert.equal(page.requestsTo('GET', '/api/overlay/box_colors').length, 1, 'colour map fetched once');
  } finally {
    page.close();
  }
});

test('Saved Videos pills use the box colour, and sound pills stay uncoloured', async () => {
  const savedSound = {
    ...recording,
    id: 21426,
    is_saved: true,
    trigger_label: 'dog_bark',
    labels: ['dog_bark'],
    detections: [{ label: 'dog_bark', confidence: 0.7 }],
    event: { id: 577, metadata: { camera_name: 'Front Door', source: 'sound-detection', class_label: 'dog_bark' } },
  };
  const page = await loadPage('recordings.html', {
    url: 'http://camera.test/recordings/saved',
    api: {
      'GET /api/cameras': { cameras: [] },
      'GET /api/library/facets': {},
      'GET /api/recordings': { items: [recording, savedSound], next_cursor: null },
      'GET /api/overlay/box_colors': boxColors,
    },
  });
  try {
    assert.equal(page.$('#recordingsPageTitle').textContent, 'Saved Videos');
    const row = page.$('[data-recording-row="21425"]');
    assertColored(page, row.querySelector('.detection-object[data-detection-label="person"]'), '#ff0055');
    assertColored(page, row.querySelector('.detection-object[data-detection-label="car"]'), '#47d6ff');
    // The Objects page colour map may carry a sound class key; sound pills
    // must never take it.
    const soundPill = page.$('[data-recording-row="21426"] .detection-sound');
    assert.ok(soundPill, 'the sound event renders a sound pill');
    assert.equal(soundPill.classList.contains('has-detection-color'), false);
    assert.equal(soundPill.style.getPropertyValue('--detection-color'), '');
  } finally {
    page.close();
  }
});

test('Timeline clip details pills use the box colour', async () => {
  const timelineRecording = {
    ...recording,
    timeline_start_seconds: 60,
    timeline_duration_seconds: 44,
    rowIndex: 0,
    event: { id: 576, metadata: { camera_name: 'Front Door' } },
  };
  const page = await loadPage('timeline.html', {
    url: 'http://camera.test/timeline',
    api: {
      'GET /api/cameras': { cameras: [{ id: 'front', name: 'Front Door' }] },
      'GET /api/config': { cameras: [{ id: 'front', name: 'Front Door' }] },
      'GET /api/library/facets': {},
      'GET /api/recordings/timeline': {
        day: now.slice(0, 10),
        camera: { id: 'front', name: 'Front Door' },
        cameras: [{ id: 'front', name: 'Front Door' }],
        recordings: [timelineRecording],
      },
      'GET /api/recordings/21425': recording,
      'GET /api/overlay/box_colors': boxColors,
    },
  });
  try {
    const segment = page.$('[data-recording-id="21425"]');
    assert.ok(segment, 'the timeline draws the clip segment');
    page.click(segment);
    await page.settle();
    const details = page.$('#recordingDetails');
    assertColored(page, details.querySelector('.detection-object[data-detection-label="person"]'), '#ff0055');
    assertColored(page, details.querySelector('.detection-object[data-detection-label="car"]'), '#47d6ff');
    assert.equal(page.requestsTo('GET', '/api/overlay/box_colors').length, 1, 'colour map fetched once');
  } finally {
    page.close();
  }
});

test('pills keep the default tint when the colour request fails', async () => {
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    api: {
      'GET /api/cameras': { cameras: [] },
      'GET /api/library/facets': {},
      'GET /api/snapshots': { items: [event()] },
      'GET /api/overlay/box_colors': { status: 500, body: { detail: 'boom' } },
    },
  });
  try {
    const person = page.$('.detection-object[data-detection-label="person"]');
    assert.ok(person, 'the object pill still renders');
    assert.equal(person.classList.contains('has-detection-color'), false);
    assert.equal(person.style.getPropertyValue('--detection-color'), '');
  } finally {
    page.close();
  }
});
