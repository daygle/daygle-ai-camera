// The Application Log page, driven through the real page: a journalctl tail
// loaded over REST, then followed over SSE, with the Source and search filters
// applied in the browser to loaded and streamed rows alike.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const ENTRIES = [
  // The API returns them oldest first.
  { timestamp: '2026-12-15T08:00:00Z', level: 'INFO', source: 'cameras', message: 'Garden camera Connected' },
  { timestamp: '2026-12-15T08:01:00Z', level: 'WARNING', source: 'storage', message: 'Disk 90% full' },
  { timestamp: '2026-12-15T08:02:00Z', level: 'ERROR', source: 'new_area', message: 'Something new failed' },
];

async function logPage({ entries = ENTRIES } = {}) {
  return loadPage('application-log.html', {
    api: { 'GET /api/application-log': () => ({ entries }) },
  });
}

const rows = (page) => page.$$('#applicationLogBody tr');
const messages = (page, { visibleOnly = true } = {}) => rows(page)
  .filter((row) => !visibleOnly || !row.hidden)
  .map((row) => row.querySelector('td[data-label="Message"]').textContent);
const sources = (page) => rows(page).map((row) => row.querySelector('td[data-label="Source"]').textContent);

test('entries are listed newest first, with a friendly Source', async () => {
  const page = await logPage();
  try {
    assert.deepEqual(messages(page), ['Something new failed', 'Disk 90% full', 'Garden camera Connected']);
    // A source with no label yet is title-cased instead of shown as a raw key.
    assert.deepEqual(sources(page), ['New Area', 'Database and Storage', 'Cameras']);
    assert.deepEqual(page.$$('#applicationLogTable th').map((th) => th.textContent), ['Time', 'Level', 'Source', 'Message']);
    assert.equal(page.text('#entryCount'), '3 entries');
    assert.equal(page.eventSources[0].url, '/api/application-log/stream', 'then it follows the live stream');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('every Source option has a Title Case label of full words', async () => {
  const page = await logPage({ entries: [] });
  try {
    const options = page.$$('#filterSource option').filter((option) => option.value);
    assert.ok(page.$$('#filterSource optgroup').length > 1, 'the sources are grouped');
    const stream = page.eventSources[0];
    stream.open();
    for (const option of options) stream.send({ timestamp: '2026-12-15T09:00:00Z', level: 'INFO', source: option.value, message: option.value });
    const shown = sources(page).reverse();
    options.forEach((option, index) => {
      assert.equal(shown[index], option.textContent, `the ${option.value} rows read like their filter option`);
      for (const word of option.textContent.split(/[\s-]+/)) {
        if (word !== 'and') assert.match(word, /^[A-Z]/, `"${option.textContent}" is not Title Case`);
      }
      assert.doesNotMatch(option.textContent, /\bApp\b|&/, `"${option.textContent}" uses an abbreviation`);
    });
  } finally {
    page.close();
  }
});

test('the search box filters while typing, ignoring case', async () => {
  const page = await logPage();
  try {
    const search = page.$('#filterSearch');
    assert.equal(search.type, 'search');
    assert.equal(search.getAttribute('aria-label'), 'Search messages');
    page.input(search, 'garden CAMERA');
    assert.deepEqual(messages(page), ['Garden camera Connected']);
    assert.equal(page.text('#entryCount'), '1 of 3 entries');
    assert.equal(page.requestsTo('GET', '/api/application-log').length, 1, 'filtered in the browser, without a refetch');
  } finally {
    page.close();
  }
});

test('streamed entries go on top and honour the search and Source filters', async () => {
  const page = await logPage();
  try {
    const stream = page.eventSources[0];
    stream.open();
    assert.equal(page.text('#liveStatus'), 'Live');
    page.input('#filterSearch', 'disk');
    stream.send({ timestamp: '2026-12-15T08:03:00Z', level: 'INFO', source: 'storage', message: 'Disk cleanup done' });
    stream.send({ timestamp: '2026-12-15T08:04:00Z', level: 'INFO', source: 'cameras', message: 'Porch camera Connected' });
    assert.deepEqual(messages(page), ['Disk cleanup done', 'Disk 90% full']);
    assert.deepEqual(messages(page, { visibleOnly: false }).slice(0, 2), ['Porch camera Connected', 'Disk cleanup done']);

    page.input('#filterSearch', '');
    page.input('#filterSource', 'cameras', 'change');
    assert.deepEqual(messages(page), ['Porch camera Connected', 'Garden camera Connected']);
    stream.send({ timestamp: '2026-12-15T08:05:00Z', level: 'INFO', source: 'storage', message: 'Backup written' });
    assert.deepEqual(messages(page), ['Porch camera Connected', 'Garden camera Connected']);
  } finally {
    page.close();
  }
});

test('Apply re-reads every filter and refetches, Enter applies the search, Reset clears them all', async () => {
  const page = await logPage();
  try {
    page.$('#filterSearch').value = 'failed';
    page.$('#filterSearch').dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    assert.deepEqual(messages(page), ['Something new failed']);

    page.$('#filterLevel').value = 'warning';
    page.$('#filterSearch').value = 'DISK';
    page.click('#applyFiltersBtn');
    await page.settle();
    const [, applied] = page.requestsTo('GET', '/api/application-log');
    assert.equal(new URL(applied.url, 'http://x').searchParams.get('level'), 'warning');
    assert.deepEqual(messages(page), ['Disk 90% full']);

    page.click('#clearFiltersBtn');
    await page.settle();
    assert.equal(page.$('#filterSearch').value, '');
    assert.equal(page.$('#filterLevel').value, '');
    assert.equal(messages(page).length, 3);
    assert.equal(new URL(page.requests.at(-1).url, 'http://x').searchParams.get('level'), null);
  } finally {
    page.close();
  }
});

test('Apply and Reset leave a paused live tail paused', async () => {
  const page = await logPage();
  try {
    page.eventSources[0].open();
    page.click('#liveBtn');
    for (const button of ['#applyFiltersBtn', '#clearFiltersBtn']) {
      page.click(button);
      await page.settle();
      assert.equal(page.text('#liveStatus'), 'Paused');
      assert.equal(page.eventSources.length, 1, `${button} opened a stream`);
    }
    page.click('#liveBtn');
    assert.equal(page.eventSources.length, 2, 'Resume still works');
  } finally {
    page.close();
  }
});

test('the live list keeps the newest 500 rows and scrolls to the top', async () => {
  const page = await logPage();
  try {
    const stream = page.eventSources[0];
    stream.open();
    const wrap = page.$('#applicationLogOutputWrap');
    wrap.scrollTop = 120;
    for (let i = 0; i < 500; i += 1) {
      stream.send({ timestamp: '2026-12-15T09:00:00Z', level: 'INFO', source: 'web', message: `request ${i}` });
    }
    assert.equal(rows(page).length, 500);
    assert.equal(messages(page)[0], 'request 499');
    assert.ok(!messages(page).includes('Garden camera Connected'), 'the oldest rows are dropped from the bottom');
    assert.equal(wrap.scrollTop, 0, 'auto-scroll keeps the newest row in view');
  } finally {
    page.close();
  }
});

test('a dropped live stream reconnects instead of stopping', async () => {
  const page = await logPage();
  try {
    const first = page.eventSources[0];
    first.open();
    assert.equal(page.text('#liveStatus'), 'Live');
    first.fail();
    assert.equal(page.text('#liveStatus'), 'Reconnecting…');
    assert.equal(page.eventSources.length, 1, 'the reconnect waits for the backoff timer');
    await new Promise((resolve) => setTimeout(resolve, 1200));
    assert.equal(page.eventSources.length, 2, 'a new stream opens after the backoff');
    assert.equal(page.eventSources[1].url, '/api/application-log/stream');
    page.eventSources[1].open();
    assert.equal(page.text('#liveStatus'), 'Live');
  } finally {
    page.close();
  }
});
