// Shared behavioural checks for the two paged log pages, the Camera Log
// (/camera-log) and the AI Log (/ai-log): they load pages of entries from
// their own API, filter on the server (camera, event type, severity, dates and
// a free-text `q`) and render each entry as words.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './page.mjs';

export const CAMERAS = [
  { id: 'cam-2', name: 'Porch' },
  { id: 'cam-1', name: 'Garden' },
  { id: 'cam-10', name: 'Garden 10' },
];

export function logPageHelpers({ page: pageName, api }) {
  async function open({ entries = [], total = entries.length, routes = {} } = {}) {
    return loadPage(`${pageName}.html`, {
      api: {
        'GET /api/cameras': { cameras: CAMERAS },
        [`GET ${api}`]: { entries, total },
        ...routes,
      },
    });
  }
  const rows = (page) => page.$$('#logBody tr');
  const cell = (row, label) => row.querySelector(`td[data-label="${label}"]`);
  const lastQuery = (page) => new URL(page.requestsTo('GET', api).at(-1).url, 'http://x').searchParams;
  return { open, rows, cell, lastQuery };
}

export function sharedLogPageTests({ page: pageName, api, eventType }) {
  const { open, rows, cell, lastQuery } = logPageHelpers({ page: pageName, api });

  test(`${pageName}: every event type in the filter reads as words, with the raw code as its tooltip`, async () => {
    const page = await open();
    try {
      const options = page.$$('#filterEventType option').filter((option) => option.value);
      assert.ok(options.length > 0);
      page.route(`GET ${api}`, {
        entries: [...options.map((option) => ({ event_type: option.value, severity: 'info', created_at: '2026-12-15T08:00:00Z' })),
          { event_type: 'brand_new_thing', severity: 'info' }, { event_type: '', severity: 'info' }],
        total: options.length + 2,
      });
      page.click('#applyFiltersBtn');
      await page.settle();
      const events = rows(page).map((row) => cell(row, 'Event'));
      options.forEach((option, index) => {
        assert.equal(events[index].querySelector('code').textContent, option.textContent, `${option.value} reads like its filter option`);
        assert.equal(events[index].title, option.value);
        for (const word of option.textContent.split(/[\s-]+/)) {
          assert.match(word, /^[A-Z0-9]/, `"${option.textContent}" is not Title Case`);
        }
        assert.doesNotMatch(option.textContent, /&|\bVerify\b/, `"${option.textContent}" uses an abbreviation`);
      });
      // An event type with no label yet is title-cased; none at all reads "-".
      assert.equal(events.at(-2).querySelector('code').textContent, 'Brand New Thing');
      assert.equal(events.at(-1).querySelector('code').textContent, '-');
      assert.equal(events.at(-1).hasAttribute('title'), false);
    } finally {
      page.close();
    }
  });

  test(`${pageName}: info is neutral so warning and error rows stand out`, async () => {
    const page = await open({
      entries: ['info', 'warning', 'error', undefined].map((severity) => ({ event_type: eventType, severity })),
    });
    try {
      const badges = rows(page).map((row) => cell(row, 'Severity').querySelector('.status-badge'));
      assert.deepEqual(badges.map((badge) => badge.textContent), ['info', 'warning', 'error', 'info']);
      assert.deepEqual(badges.map((badge) => badge.className),
        ['status-badge status-muted', 'status-badge status-pending', 'status-badge status-failed', 'status-badge status-muted']);
    } finally {
      page.close();
    }
  });

  test(`${pageName}: details are labelled in words, values kept as they are`, async () => {
    const page = await open({
      entries: [{ event_type: eventType, details: { camera_id: 'cam-1', gpu_fallback: true, sha256: 'abc', retries: 0, ok: false } }],
    });
    try {
      assert.equal(cell(rows(page)[0], 'Details').textContent,
        'Camera ID: cam-1 · GPU Fallback: Yes · SHA-256: abc · Retries: 0 · Ok: No');
    } finally {
      page.close();
    }
  });

  test(`${pageName}: cameras are picked by name, and the search box and filters reach the server`, async () => {
    const page = await open();
    try {
      const camera = page.$('#filterCamera');
      assert.equal(camera.getAttribute('aria-label'), 'Camera');
      assert.deepEqual([...camera.options].map((option) => [option.value, option.textContent]),
        [['', 'All Cameras'], ['cam-1', 'Garden'], ['cam-10', 'Garden 10'], ['cam-2', 'Porch']]);
      const search = page.$('#filterSearch');
      assert.equal(search.type, 'search');
      assert.equal(search.getAttribute('aria-label'), 'Search messages and details');

      page.input(camera, 'cam-2', 'change');
      await page.settle();
      assert.equal(lastQuery(page).get('camera_id'), 'cam-2', 'a camera filters at once');

      search.value = '  front gate ';
      search.dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
      await page.settle();
      assert.equal(lastQuery(page).get('q'), 'front gate', 'Enter searches on the server');

      page.$('#filterSeverity').value = 'warning';
      page.$('#filterEventType').value = eventType;
      page.click('#applyFiltersBtn');
      await page.settle();
      const applied = lastQuery(page);
      assert.deepEqual([applied.get('severity'), applied.get('event_type'), applied.get('offset')], ['warning', eventType, '0']);

      page.click('#clearFiltersBtn');
      await page.settle();
      assert.equal(search.value, '');
      assert.equal(camera.value, '');
      assert.deepEqual([...lastQuery(page).keys()].sort(), ['limit', 'offset']);
      assert.deepEqual(page.$$('.audit-filters button').map((button) => button.textContent.trim()).slice(0, 2),
        ['Apply Filters', 'Reset Filters']);
    } finally {
      page.close();
    }
  });

  test(`${pageName}: pages through the entries and refuses a reversed date range`, async () => {
    const page = await open({ entries: [{ event_type: eventType }], total: 120 });
    try {
      assert.equal(page.text('#pageInfo'), 'Page 1 of 3 (120 total)');
      assert.equal(page.$('#prevBtn').disabled, true);
      page.click('#nextBtn');
      await page.settle();
      assert.equal(lastQuery(page).get('offset'), '50');
      assert.equal(page.text('#pageInfo'), 'Page 2 of 3 (120 total)');

      const before = page.requestsTo('GET', api).length;
      page.$('#filterDateFrom').value = '2026-12-10';
      page.$('#filterDateTo').value = '2026-12-01';
      page.click('#applyFiltersBtn');
      await page.settle();
      assert.equal(page.requestsTo('GET', api).length, before);
      assert.deepEqual(page.toasts().at(-1), { text: 'From date must not be after To date.', error: true });
    } finally {
      page.close();
    }
  });

  test(`${pageName}: shows entries as text, never as markup`, async () => {
    const evil = '<img src=x onerror="window.pwned=1">';
    const page = await open({ entries: [{ event_type: evil, camera_name: evil, message: evil, details: { [evil]: evil } }] });
    try {
      assert.equal(page.$$('#logBody img').length, 0);
      assert.equal(cell(rows(page)[0], 'Message').textContent, evil);
      assert.equal(cell(rows(page)[0], 'Camera').textContent, evil);
    } finally {
      page.close();
    }
  });
}
