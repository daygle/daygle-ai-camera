// The Events page Play action while a clip is still being written
// (web/events.js), driven through the real page.
//
// /api/events describes the clip each row links to in event.recordings, whose
// media_ready flag is the same one the recordings page disables its Play button
// on. The row must therefore show the recordings page's disabled
// "Preparing..." action instead of a link that lands on an unplayable clip.
// (The 3s auto-refresh that used to re-check the feed was removed, as on the
// recordings page: it rebuilt the whole list and reset streamed pages.)
//
// Run with:
//   node --test tests/test_events_recording_ready.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const event = (recordingId, mediaReady, extra = {}) => ({
  id: 575,
  recording_id: recordingId,
  created_at: new Date().toISOString(),
  source: 'camera',
  metadata: { camera_name: 'Front Door' },
  detections: [{ label: 'person', confidence: 0.91 }],
  has_snapshot: true,
  recordings: recordingId == null ? [] : [{ id: recordingId, media_ready: mediaReady }],
  ...extra,
});

function holdTimers(window) {
  window.timersArmed = [];
  const realSetTimeout = window.setTimeout.bind(window);
  // Zero-delay timers still run (rendering uses them); anything longer is a
  // scheduled re-check and is recorded instead.
  window.setTimeout = (fn, ms = 0, ...args) => {
    if (ms > 0) { window.timersArmed.push(ms); return 0; }
    return realSetTimeout(fn, 0, ...args);
  };
  window.setInterval = (_fn, ms) => { window.timersArmed.push(ms); return 0; };
}

async function eventsPage(events, api = {}, { timers = holdTimers } = {}) {
  const page = await loadPage('events.html', {
    url: 'http://camera.test/events',
    beforeScripts: timers,
    api: {
      'GET /api/cameras': { cameras: [] },
      'GET /api/library/facets': {},
      'GET /api/events': () => ({ items: events }),
      ...api,
    },
  });
  page.row = () => page.$('[data-event-row="575"]');
  page.actions = () => page.row().querySelector('.cell-actions, td:last-child');
  return page;
}

test('an event whose clip is still being written offers no playable link', async () => {
  const page = await eventsPage([event(21425, false)]);
  try {
    const preparing = page.row().querySelector('button[aria-label="Preparing recording"]');
    assert.ok(preparing, 'the Preparing action is shown');
    assert.equal(preparing.disabled, true);
    assert.equal(preparing.title, 'Preparing...');
    assert.equal(page.row().querySelector('a[href="/recordings/21425"]'), null);
    // The snapshot is still there to open.
    assert.ok(page.row().querySelector('a[href="/api/events/575/snapshot"]'));
  } finally {
    page.close();
  }
});

test('a ready clip keeps the ordinary Play link', async () => {
  const page = await eventsPage([event(21425, true)]);
  try {
    const play = page.row().querySelector('a.activity-item-action-play');
    assert.equal(play.getAttribute('href'), '/recordings/21425');
    assert.doesNotMatch(page.row().textContent, /Preparing/);
    assert.equal(page.row().querySelector('[aria-label="Preparing recording"]'), null);
  } finally {
    page.close();
  }
});

test('a clip missing from the payload is not disabled on a guess', async () => {
  const page = await eventsPage([event(21425, false, { recordings: [] })]);
  try {
    assert.ok(page.row().querySelector('a[href="/recordings/21425"]'));
  } finally {
    page.close();
  }
});

test('an event with no recording gets neither action', async () => {
  // A motion event: no object to mark, no snapshot, no clip.
  const page = await eventsPage([event(null, false, { has_snapshot: false, detections: [{ label: 'motion' }] })]);
  try {
    assert.equal(page.row().querySelector('.activity-item-action-play, [aria-label="Preparing recording"]'), null);
    assert.ok([...page.row().querySelectorAll('span.muted')].some((span) => span.textContent === '-'));
  } finally {
    page.close();
  }
});

test('the false-positive button is the first action on an object event, and marks it', async () => {
  const page = await eventsPage([event(21425, true)], {
    'POST /api/events/575/false-positive': { false_positive: true },
  });
  try {
    const actions = [...page.row().querySelectorAll('.activity-item-action')];
    assert.equal(actions[0].dataset.falsePositiveKind, 'event', 'before the snapshot and play actions');
    assert.ok(actions.findIndex((el) => el.matches('a[href$="/snapshot"]')) > 0);
    page.click(actions[0]);
    await page.settle();
    assert.deepEqual({ ...page.requestsTo('POST', '/api/events/575/false-positive')[0].body }, { false_positive: true });
    assert.equal(page.toasts().at(-1).text, 'Marked as a false positive.');
  } finally {
    page.close();
  }
});

test('the feed schedules no re-check timer for a preparing clip', async () => {
  const page = await eventsPage([event(21425, false)]);
  try {
    // Regression guard: the removed 3s preparing-clip auto-refresh rebuilt the
    // whole list and reset streamed pages under the user.
    assert.ok(!page.window.timersArmed.includes(3000), `timers armed: ${page.window.timersArmed}`);
    const loads = page.requestsTo('GET', '/api/events').length;
    await page.settle();
    assert.equal(page.requestsTo('GET', '/api/events').length, loads);
  } finally {
    page.close();
  }
});

test('a failed AI search shows a failure state, not the empty-results copy', async () => {
  const page = await eventsPage([], {
    'GET /api/event-search': { status: 500, body: { detail: 'boom' } },
  });
  try {
    await page.window.runEventSearch('cat');
    await page.settle();
    const text = page.$('#eventFeed').textContent;
    assert.match(text, /Could not search event descriptions/);
    assert.doesNotMatch(text, /No described events matched/);
  } finally {
    page.close();
  }
});

test('a user-driven load repaints the rows with the loading placeholder', async () => {
  let release;
  let calls = 0;
  const page = await eventsPage([], {
    'GET /api/events': () => {
      calls += 1;
      if (calls === 1) return { items: [event(21425, true)] };
      return new Promise((resolve) => { release = () => resolve({ items: [event(21425, true)] }); });
    },
  }, { timers: null });
  try {
    assert.ok(page.row());
    const sort = page.$$('select').find((select) => [...select.options].some((option) => option.value === 'oldest'));
    page.input(sort, 'oldest', 'change');
    await page.settle();
    assert.match(page.text('#eventFeed'), /Loading events/);
    release();
    await page.settle();
    assert.ok(page.row().querySelector('a[href="/recordings/21425"]'));
  } finally {
    page.close();
  }
});
