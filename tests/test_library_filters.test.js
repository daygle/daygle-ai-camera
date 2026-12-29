// Regression guards for the filter bar shared by the Events, Recordings and
// Snapshots pages (web/library_filters.js).
//
// The pure helpers (time window, URL <-> state) run in a vm context after
// utils.js, the same pattern as test_since_range_helpers.test.js. The wiring
// that keeps the three pages unified (each mounts the shared bar and maps its
// state onto its list API) is driven through the real pages.
//
// Run with:
//   node --test tests/test_library_filters.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { loadPage } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8');

function stubElement() {
  return {
    dataset: {},
    style: {},
    hidden: false,
    innerHTML: '',
    value: '',
    textContent: '',
    options: [],
    classList: { add() {}, toggle() {}, remove() {} },
    querySelector() { return stubElement(); },
    querySelectorAll() { return []; },
    addEventListener() {},
    insertAdjacentHTML() {},
    appendChild() {},
    setAttribute() {},
    remove() {},
  };
}

function createSandbox(pageScript) {
  const sandbox = {
    window: { addEventListener() {}, removeEventListener() {}, location: { search: '' } },
    document: {
      getElementById: () => stubElement(),
      addEventListener() {},
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => stubElement(),
      body: { appendChild() {} },
    },
    BroadcastChannel: undefined,
    URLSearchParams,
    setTimeout,
    clearTimeout,
    console,
  };
  sandbox.window.daygleUi = null; // utils.js overwrites this on load
  vm.createContext(sandbox);
  vm.runInContext(read('utils.js'), sandbox);
  vm.runInContext(read('library_filters.js'), sandbox);
  if (pageScript) vm.runInContext(read(pageScript), sandbox);
  return sandbox;
}

const run = (sandbox, code) => vm.runInContext(code, sandbox);

function localMidnightMs(daysFromNow) {
  const d = new Date();
  d.setDate(d.getDate() + daysFromNow);
  d.setHours(0, 0, 0, 0);
  return d.getTime();
}

// The three library pages, loaded for real with empty lists.
const LIBRARY_PAGES = {
  events: { html: 'events.html', mount: 'eventFilters', list: '/api/events' },
  recordings: { html: 'recordings.html', mount: 'recordingFilters', list: '/api/recordings' },
  snapshots: { html: 'snapshots.html', mount: 'snapshotFilters', list: '/api/snapshots' },
};

function libraryPage(name, search = '', api = {}) {
  const { html, list } = LIBRARY_PAGES[name];
  return loadPage(html, {
    url: `http://camera.test/${name}${search}`,
    api: {
      'GET /api/cameras': { cameras: [] },
      'GET /api/config': { cameras: [] },
      'GET /api/overlay/box_colors': {},
      'GET /api/library/facets': {},
      [`GET ${list}`]: { items: [] },
      ...api,
    },
  });
}

const lastListQuery = (page, name) => new URL(page.requestsTo('GET', LIBRARY_PAGES[name].list).at(-1).url, 'http://x').searchParams;

test('every library page mounts the shared bar in place of its old form', async () => {
  for (const name of Object.keys(LIBRARY_PAGES)) {
    const page = await libraryPage(name);
    try {
      const mount = page.$(`#${LIBRARY_PAGES[name].mount}`);
      assert.ok(mount.querySelector('[data-library-more]'), `${name} mounts the shared bar`);
      assert.ok(mount.querySelector('[aria-label="Time range"]'));
      // The old per-page forms (and their Apply buttons) are gone.
      assert.ok(!page.$$('button').some((button) => /Apply Filters/.test(button.textContent)), name);
      assert.deepEqual(page.errors, [], name);
    } finally {
      page.close();
    }
  }
});
test('Delete All Recordings stays in the library header', async () => {
  const page = await libraryPage('recordings');
  try {
    const button = page.$('#deleteAllRecordingsBtn');
    const bar = page.$('#recordingFilters');
    const heading = page.$$('h2').find((h2) => h2.textContent === 'Recordings Library');
    const FOLLOWING = page.window.Node.DOCUMENT_POSITION_FOLLOWING;
    assert.ok(heading.compareDocumentPosition(button) & FOLLOWING, 'after the heading');
    assert.ok(button.compareDocumentPosition(bar) & FOLLOWING, 'before the filter bar');
  } finally {
    page.close();
  }
});
test('the default window starts at local midnight today', () => {
  const sandbox = createSandbox();
  const query = run(sandbox, 'libraryDefaultQuery()');
  assert.equal(Date.parse(query.since), localMidnightMs(0));
  assert.equal(query.until, '');
  assert.equal(query.sort, 'newest');
  assert.equal(query.type, 'all');
});

test('preset ranges resolve to the expected since bound', () => {
  const sandbox = createSandbox();
  const windowFor = (range) => run(sandbox, `libraryFilterWindow({ ...libraryDefaultState(), range: ${JSON.stringify(range)} })`);
  assert.equal(Date.parse(windowFor('7d').since), localMidnightMs(-7));
  assert.equal(Date.parse(windowFor('30d').since), localMidnightMs(-30));
  assert.equal(windowFor('all').since, '', 'All time sends no lower bound');
  const dayAgo = Date.parse(windowFor('24h').since);
  assert.ok(Math.abs(Date.now() - 24 * 3600 * 1000 - dayAgo) < 5000, '24h is a rolling window');
});

test('a custom range covers both chosen minutes in local time', () => {
  const sandbox = createSandbox();
  const result = run(sandbox, `libraryFilterWindow({ ...libraryDefaultState(), range: 'custom',
    dateFrom: '2026-03-04', timeFrom: '08:15', dateTo: '2026-03-05', timeTo: '17:30' })`);
  assert.equal(Date.parse(result.since), new Date(2026, 2, 4, 8, 15, 0, 0).getTime());
  assert.equal(Date.parse(result.until), new Date(2026, 2, 5, 17, 30, 59, 999).getTime());
  const open = run(sandbox, `libraryFilterWindow({ ...libraryDefaultState(), range: 'custom', dateFrom: '', dateTo: '2026-03-05' })`);
  assert.equal(open.since, '', 'an open-ended From sends no lower bound');
});

test('historical deep links (?label=, ?camera_id=, ?face=) still filter', () => {
  const sandbox = createSandbox();
  const state = run(sandbox, `libraryStateFromSearch('?label=Person&camera_id=driveway&face=id:7', ['all', 'object'])`);
  assert.equal(state.label, 'person');
  assert.equal(state.camera, 'driveway');
  assert.equal(state.face, 'id:7');
  assert.equal(state.range, 'today');
});

test('the URL round-trips the state and keeps unrelated parameters', () => {
  const sandbox = createSandbox();
  const search = run(sandbox, `librarySearchFromState({ ...libraryDefaultState(), q: 'red car', range: 'custom',
    dateFrom: '2026-03-04', timeFrom: '08:15', dateTo: '', type: 'motion', alerted: true, sort: 'oldest' },
    '?recording_id=42&label=dog')`);
  const params = new URLSearchParams(search);
  assert.equal(params.get('recording_id'), '42', 'unrelated parameters survive');
  assert.equal(params.get('label'), null, 'a cleared filter leaves the URL');
  assert.equal(params.get('q'), 'red car');
  assert.equal(params.get('from'), '2026-03-04T08:15');
  const state = run(sandbox, `libraryStateFromSearch(${JSON.stringify(search)}, ['all', 'object', 'motion'])`);
  assert.equal(state.range, 'custom');
  assert.equal(state.dateFrom, '2026-03-04');
  assert.equal(state.timeFrom, '08:15');
  assert.equal(state.type, 'motion');
  assert.equal(state.alerted, true);
  assert.equal(state.sort, 'oldest');
  assert.equal(run(sandbox, 'librarySearchFromState(libraryDefaultState(), "")'), '', 'defaults keep the URL clean');
});

test('snapshots open on today without a filter bar and stream one page', async () => {
  const sandbox = createSandbox('snapshots.js');
  run(sandbox, `var captured = [];
    createCursorPager = (p) => { captured.push(p); return { done: true, loadPage: async () => ({ items: [], done: true }) }; };`);
  await run(sandbox, 'loadSnapshots()');
  const captured = run(sandbox, 'captured');
  assert.equal(captured.length, 1);
  const since = new URLSearchParams(captured[0].split('?')[1]).get('since');
  assert.equal(Date.parse(since), localMidnightMs(0), 'the first load must stay bounded to today');
});

test('events and snapshots send every bar filter to the server', () => {
  const query = `({ since: 'S', until: 'U', q: 'red car', camera_id: 'cam1', label: 'person',
    face: 'unknown', alerted_only: true, sort: 'oldest', type: 'motion' })`;
  for (const [script, fn] of [['events.js', 'eventsQueryString'], ['snapshots.js', 'snapshotsQueryString']]) {
    const sandbox = createSandbox(script);
    const params = new URLSearchParams(run(sandbox, `${fn}(${query})`));
    assert.deepEqual(Object.fromEntries(params), {
      since: 'S', until: 'U', q: 'red car', camera_id: 'cam1', label: 'person',
      face: 'unknown', alerted_only: 'true', sort: 'oldest',
    }, `${script} must forward the server-side filters (type stays client-side)`);
  }
});

test('recordings map the window to started_after/before and type to source_type', async () => {
  let page = await libraryPage('recordings');
  try {
    const params = lastListQuery(page, 'recordings');
    assert.equal(Date.parse(params.get('started_after')), localMidnightMs(0), 'the window maps to started_after');
    assert.equal(params.get('since'), null);
  } finally {
    page.close();
  }
  page = await libraryPage('recordings', '?range=custom&from=2026-01-01T08:00&to=2026-01-02T09:30&type=sound&label=person');
  try {
    const params = lastListQuery(page, 'recordings');
    assert.ok(params.get('started_after') && params.get('started_before'), 'a custom range maps both ends');
    assert.equal(params.get('source_type'), 'sound');
    assert.equal(params.get('label'), 'person');
  } finally {
    page.close();
  }
  // Motion filters client-side: the server strips generic labels.
  page = await libraryPage('recordings', '?label=motion');
  try {
    assert.equal(lastListQuery(page, 'recordings').get('label'), null);
  } finally {
    page.close();
  }
});
test('the Detected filter lists object groups first and sends the chosen one on every page', async () => {
  const facets = {
    labels: [{ value: 'cat', count: 2, ai: false }],
    ai_tags: [{ value: 'animal', count: 1 }],
    groups: [{ value: 'animal', count: 3 }],
    faces: { people: [], unknown: 0 },
  };
  for (const name of Object.keys(LIBRARY_PAGES)) {
    const page = await libraryPage(name, '', { 'GET /api/library/facets': facets });
    try {
      const select = page.$(`#${name}-filter-label`);
      const sections = Array.from(select.querySelectorAll('optgroup'));
      assert.deepEqual(sections.map((group) => group.label), ['Groups', 'Detections'], name);
      assert.deepEqual(Array.from(sections[0].children).map((option) => [option.value, option.textContent]), [['group:animal', 'Animal (3)']]);

      page.input(select, 'group:animal', 'change');
      await page.settle();
      assert.equal(lastListQuery(page, name).get('label'), 'group:animal', name);
      assert.equal(page.$('[data-library-chip="label"]').textContent, 'Group: Animal×');
      assert.equal(new URLSearchParams(page.window.location.search).get('label'), 'group:animal');
    } finally {
      page.close();
    }
  }
});

test('detected objects and AI tags are separate filters on every page', async () => {
  const facets = {
    // Recordings also lists tag-only entries in labels, for older apps.
    labels: [{ value: 'cat', count: 2, ai: false }, { value: 'red car', count: 1, ai: true }],
    ai_tags: [{ value: 'cat', count: 3 }, { value: 'red car', count: 1 }],
    groups: [],
    faces: { people: [], unknown: 0 },
  };
  const options = (select) => Array.from(select.options).map((option) => option.textContent);
  for (const name of Object.keys(LIBRARY_PAGES)) {
    const page = await libraryPage(name, '', { 'GET /api/library/facets': facets });
    try {
      const detected = page.$(`#${name}-filter-label`);
      const tag = page.$(`#${name}-filter-ai-tag`);
      assert.equal(options(detected).includes('Cat (2)'), true, name);
      assert.equal(options(detected).some((text) => text.startsWith('Red Car')), false, `${name}: a tag is not a detection`);
      assert.deepEqual(options(tag), ['All AI Tags', 'Cat (3)', 'Red Car (1)'], name);
      assert.equal(tag.closest('label').hidden, false);

      page.input(tag, 'cat', 'change');
      await page.settle();
      assert.equal(lastListQuery(page, name).get('ai_tag'), 'cat', name);
      assert.equal(lastListQuery(page, name).get('label'), null, name);
      page.input(detected, 'cat', 'change');
      await page.settle();
      assert.equal(lastListQuery(page, name).get('ai_tag'), 'cat', `${name}: both can be chosen together`);
      assert.equal(lastListQuery(page, name).get('label'), 'cat', name);
      assert.equal(lastListQuery(page, name).get('label_source'), name === 'recordings' ? 'detected' : null, name);
      assert.equal(page.$('[data-library-chip="label"]').textContent, 'Detected: Cat×');
      assert.equal(new URLSearchParams(page.window.location.search).get('ai_tag'), 'cat');
      page.click('[data-library-chip="aiTag"]');
      await page.settle();
      assert.equal(lastListQuery(page, name).get('ai_tag'), null, name);
      assert.equal(lastListQuery(page, name).get('label'), 'cat', name);
    } finally {
      page.close();
    }
  }
});

test('the AI Tag filter only shows when there is a tag to choose', async () => {
  let page = await libraryPage('events');
  try {
    assert.equal(page.$('#events-filter-ai-tag').closest('label').hidden, true);
  } finally {
    page.close();
  }
  page = await libraryPage('events', '?ai_tag=red+car');
  try {
    assert.equal(lastListQuery(page, 'events').get('ai_tag'), 'red car');
    assert.equal(page.$('#events-filter-ai-tag').closest('label').hidden, false);
    assert.equal(page.$('[data-library-chip="aiTag"]').textContent, 'AI Tag: Red Car×');
  } finally {
    page.close();
  }
});

test('a bookmarked group stays selected when the range holds none of it', async () => {
  const page = await libraryPage('events', '?label=group:pet');
  try {
    assert.equal(lastListQuery(page, 'events').get('label'), 'group:pet');
    const select = page.$('#events-filter-label');
    assert.equal(select.value, 'group:pet');
    assert.equal(select.selectedOptions[0].textContent, 'Pet (None in Range)');
    assert.equal(page.$('[data-library-chip="label"]').textContent, 'Group: Pet×');
    assert.equal(select.querySelector('optgroup'), null, 'no headings when there are no groups to list');
  } finally {
    page.close();
  }
});

test('the collapsed panel counts its active filters and remembers being open', async () => {
  const page = await libraryPage('events');
  try {
    const more = page.$('[data-library-more]');
    const badge = more.querySelector('[data-library-badge]');
    assert.equal(badge.hidden, true, 'no active filters: no count');
    assert.equal(more.classList.contains('is-filtered'), false);

    page.click(more);
    assert.equal(more.getAttribute('aria-expanded'), 'true');
    assert.equal(page.window.localStorage.getItem('daygle.library.filters.open'), '1');
    page.input(page.$$('#eventFilters input[type="checkbox"]')[0], true, 'change');
    await page.settle();
    assert.equal(badge.hidden, false);
    assert.equal(badge.textContent, '1');
    assert.ok(more.classList.contains('is-filtered'));
    assert.equal(more.getAttribute('aria-label'), 'Filters, 1 active');
    page.click(more);
    assert.equal(page.window.localStorage.getItem('daygle.library.filters.open'), '0');
  } finally {
    page.close();
  }
  // The caret flip is CSS, kept as text.
  const css = readFileSync(path.resolve(here, '../web/styles.css'), 'utf8');
  assert.match(css, /\.library-more-toggle\[aria-expanded="true"\] \.library-filter-caret \{ transform: rotate\(180deg\); \}/);
});
test('the Events AI Check filter round-trips through the URL only where shown', () => {
  const sandbox = createSandbox();
  const shown = '{ range: true, camera: true, sort: true, aiCheck: true }';
  const search = run(sandbox, `librarySearchFromState({ ...libraryDefaultState(), aiCheck: 'filtered' }, '', ${shown})`);
  assert.equal(new URLSearchParams(search).get('ai_check'), 'filtered');
  assert.equal(run(sandbox, `libraryStateFromSearch(${JSON.stringify(search)}, ['all'], ${shown}).aiCheck`), 'filtered');
  assert.equal(run(sandbox, `libraryQueryForState({ ...libraryDefaultState(), aiCheck: 'unverified' }).ai_check`), 'unverified');
  // Recordings and Snapshots do not show it, so it is neither read nor written there.
  assert.equal(run(sandbox, `libraryStateFromSearch('?ai_check=filtered', ['all']).aiCheck`), '');
  assert.equal(run(sandbox, `libraryStateFromSearch('?ai_check=bogus', ['all'], ${shown}).aiCheck`), '');
});

test('the Events page shows the AI Check filter and sends it; Recordings ignores it', async () => {
  let page = await libraryPage('events', '?ai_check=filtered');
  try {
    assert.equal(lastListQuery(page, 'events').get('ai_check'), 'filtered');
    const field = page.$$('#eventFilters label').find((label) => label.querySelector('span')?.textContent === 'AI Check');
    assert.equal(field.hidden, false);
  } finally {
    page.close();
  }
  page = await libraryPage('recordings', '?ai_check=filtered');
  try {
    assert.equal(lastListQuery(page, 'recordings').get('ai_check'), null);
  } finally {
    page.close();
  }
});

test('the False Positives filter round-trips the URL only where a page shows it', () => {
  const sandbox = createSandbox();
  const shown = run(sandbox, 'libraryControls({ showFalsePositive: true })');
  const state = run(sandbox, `libraryStateFromSearch('?false_positive=hide', ['all'], ${JSON.stringify(shown)})`);
  assert.equal(state.falsePositive, 'hide');
  assert.equal(run(sandbox, `libraryQueryForState(${JSON.stringify(state)})`).false_positive, 'hide');
  assert.match(run(sandbox, `librarySearchFromState(${JSON.stringify(state)}, '', ${JSON.stringify(shown)})`), /false_positive=hide/);
  const hidden = run(sandbox, `libraryStateFromSearch('?false_positive=only', ['all'])`);
  assert.equal(hidden.falsePositive, '', 'a page without the control ignores the parameter');
  const bogus = run(sandbox, `libraryStateFromSearch('?false_positive=all', ['all'], ${JSON.stringify(shown)})`);
  assert.equal(bogus.falsePositive, '');
});

test('the three library pages offer the False Positives filter and send it to the API', async () => {
  for (const name of Object.keys(LIBRARY_PAGES)) {
    const page = await libraryPage(name, '?false_positive=hide');
    try {
      const field = page.$$(`#${LIBRARY_PAGES[name].mount} label`).find((label) => label.querySelector('span')?.textContent === 'False Positives');
      assert.equal(field.hidden, false, `${name} shows the filter`);
      assert.equal(lastListQuery(page, name).get('false_positive'), 'hide', `${name} sends it`);
    } finally {
      page.close();
    }
  }
});

test('the snapshot and recording rows wire the false-positive mark', async () => {
  const created = new Date().toISOString();
  for (const [name, item, endpoint] of [
    ['snapshots', { id: 9, camera_id: 'c1', label: 'person', detections: [{ label: 'person' }], created_at: created }, '/api/events/9/false-positive'],
    ['recordings', { id: 4, event_id: 30, camera_id: 'c1', camera_name: 'Front', labels: ['person'], source_type: 'object', started_at: created, created_at: created, media_ready: true }, '/api/recordings/4/false-positive'],
  ]) {
    const page = await libraryPage(name, '', {
      [`GET ${LIBRARY_PAGES[name].list}`]: { items: [item] },
      [`POST ${endpoint}`]: { false_positive: true },
    });
    try {
      const button = page.$('[data-false-positive-kind]');
      assert.ok(button, `${name} rows carry the mark button`);
      page.click(button);
      await page.settle();
      assert.equal(page.requestsTo('POST', endpoint).length, 1, `${name} sends the mark`);
    } finally {
      page.close();
    }
  }
});
test('a snapshot row keeps its delete action after the false-positive toggle re-renders it', async () => {
  const created = new Date().toISOString();
  const item = { id: 9, camera_id: 'c1', label: 'person', detections: [{ label: 'person' }], created_at: created };
  const page = await libraryPage('snapshots', '', {
    'GET /api/snapshots': { items: [item] },
    'POST /api/events/9/false-positive': { false_positive: true },
    'DELETE /api/snapshots/9': { ok: true },
  });
  try {
    page.click(page.$('[data-false-positive-kind]'));
    await page.settle();
    const deleteButton = page.$('[data-delete-snapshot="9"]');
    assert.ok(deleteButton, 'the re-rendered row still carries a delete button');
    page.route('GET /api/snapshots', { items: [] });
    page.click(deleteButton);
    await page.settle();
    assert.equal(page.requestsTo('DELETE', '/api/snapshots/9').length, 1);
  } finally {
    page.close();
  }
});

test('false-positive badge and button render for the right users and states', () => {
  const sandbox = createSandbox();
  assert.equal(run(sandbox, 'eventFalsePositive({ false_positive: 0 })'), null);
  assert.equal(run(sandbox, 'eventFalsePositive({ false_positive: null })'), null);
  const marked = run(sandbox, "eventFalsePositive({ false_positive: 1, false_positive_by: 'ai', false_positive_reason: 'person: a coat' })");
  assert.equal(marked.by, 'ai');
  const badge = run(sandbox, `falsePositiveBadge(${JSON.stringify(marked)})`);
  assert.match(badge, /False Positive · AI/);
  assert.match(badge, /person: a coat/);
  assert.equal(run(sandbox, 'falsePositiveBadge(null)'), '');
  // A mark by hand names who made it (escaped); older marks read "User".
  const byViewer = run(sandbox, "eventFalsePositive({ false_positive: 1, false_positive_by: 'user', false_positive_user: 'sam<b>' })");
  assert.match(run(sandbox, `falsePositiveBadge(${JSON.stringify(byViewer)})`), /False Positive · sam&lt;b&gt;/);
  assert.match(run(sandbox, "falsePositiveBadge({ by: 'user', reason: '' })"), /False Positive · User/);
  assert.match(run(sandbox, "falsePositiveBadge({ by: 'mixed', reason: '', users: ['alex'] })"), /False Positive · AI \+ alex/);
  run(sandbox, 'window.daygleAuth = {}');
  assert.equal(run(sandbox, "falsePositiveButton('event', 5, false)"), '', 'no button before sign-in');
  run(sandbox, "window.daygleAuth = { user: { role: 'viewer' } }");
  assert.match(run(sandbox, "falsePositiveButton('event', 5, false)"), /data-false-positive-value="true"/, 'viewers can mark');
  run(sandbox, "window.daygleAuth = { user: { role: 'admin' } }");
  const mark = run(sandbox, "falsePositiveButton('event', 5, false)");
  assert.match(mark, /data-false-positive-value="true"/);
  assert.match(mark, />False Positive</);
  const unmark = run(sandbox, "falsePositiveButton('recording', 9, true)");
  assert.match(unmark, /data-false-positive-kind="recording"/);
  assert.match(unmark, /data-false-positive-value="false"/);
  assert.match(unmark, />Not False Positive</);
  // Icon-only (Events and Recordings tables): no text, the label in the tooltip.
  const iconOnly = run(sandbox, "falsePositiveButton('event', 5, false, { iconOnly: true })");
  assert.doesNotMatch(iconOnly, /activity-action-label/);
  assert.match(iconOnly, /activity-item-action-icon/);
  assert.match(iconOnly, /title="False Positive: nothing real was detected here"/);
  assert.match(iconOnly, /aria-label="False Positive: event 5"/);
});

test('each detection shows the AI verdict, and a clip shows its strongest one per label', () => {
  const sandbox = createSandbox();
  assert.equal(run(sandbox, 'aiDetectionMark({ label: "person" })'), '');
  assert.match(run(sandbox, 'aiDetectionMark({ ai_status: "confirmed", ai_reason: "a person" })'), /✓[\s\S]*|AI confirmed: a person/);
  assert.match(run(sandbox, 'aiDetectionMark({ ai_status: "rejected" })'), /AI says not there/);
  assert.match(run(sandbox, 'aiDetectionMark({ ai_status: "reclassified", original_label: "dog" })'), /detected as Dog/);
  const recording = { events: [
    { detections: [{ label: 'person', ai_status: 'rejected' }] },
    { detections: [{ label: 'person', ai_status: 'confirmed' }, { label: 'car' }] },
  ] };
  assert.equal(run(sandbox, `recordingLabelVerdict(${JSON.stringify(recording)}, 'person')`).ai_status, 'confirmed');
  assert.equal(run(sandbox, `recordingLabelVerdict(${JSON.stringify(recording)}, 'car')`), null);
  assert.match(run(sandbox, 'JSON.stringify(LIBRARY_AI_CHECKS)'), /object_confirmed/);
});

test('Ask AI keeps the question in the box and the address, without reloading the list', async () => {
  const page = await loadPage('events.html', { api: {
    'GET /api/events': { items: [] }, 'GET /api/event-search': { items: [] },
    'GET /api/library/facets': { labels: [] }, 'GET /api/cameras': { cameras: [] },
  } });
  try {
    const box = page.$('input[type="search"]');
    const lists = page.requestsTo('GET', '/api/events').length;
    box.value = 'red car yesterday';
    box.dispatchEvent(new page.window.Event('input', { bubbles: true }));
    page.click('[data-library-ai]');
    await page.settle();
    page.window.eval('filters.refreshTimePickers()'); // any control sync
    assert.equal(box.value, 'red car yesterday');
    assert.equal(new URLSearchParams(page.window.location.search).get('q'), 'red car yesterday');
    assert.equal(page.requestsTo('GET', '/api/event-search').length, 1);
    assert.equal(page.requestsTo('GET', '/api/events').length, lists);
  } finally {
    page.close();
  }
});

// Two loads with different filters, the older one answering last.
async function supersededRecordings(lateAnswer) {
  const recording = (id) => ({
    id, event_id: null, camera_id: 'c1', started_at: '2026-12-29T01:00:00Z', ended_at: '2026-12-29T01:00:10Z',
    duration_seconds: 10, labels: ['person'], detections: [], trigger_label: 'person', media_ready: true,
  });
  let release;
  const held = new Promise((resolve) => { release = resolve; });
  let hold = false;
  const page = await loadPage('recordings.html', { api: {
    'GET /api/recordings': async () => {
      if (hold) {
        hold = false;
        await held;
        return lateAnswer(recording);
      }
      return { items: Array.from({ length: 200 }, (_, i) => recording(i + 10)), next_cursor: 'NEXT' };
    },
    'GET /api/cameras': { cameras: [{ id: 'c1', name: 'Cam' }] },
    'GET /api/settings/live': {}, 'GET /api/library/facets': { labels: [] },
  } });
  hold = true;
  page.click('[data-library-range="7d"]');
  await new Promise((resolve) => setTimeout(resolve, 5));
  assert.equal(hold, false, 'the older load is waiting');
  page.click('[data-library-range="all"]');
  await new Promise((resolve) => setTimeout(resolve, 100));
  const before = page.requestsTo('GET', '/api/recordings').length;
  release();
  await page.settle();
  return { page, late: page.requestsTo('GET', '/api/recordings').length - before };
}

test('a superseded recordings load that fails says nothing over the new list', async () => {
  const { page } = await supersededRecordings(() => ({ status: 500, body: { detail: 'old request failed' } }));
  try {
    assert.ok(page.$$('[data-recording-row]').length > 0);
    assert.equal(page.text('[data-library-note]'), '');
  } finally {
    page.close();
  }
});

test('a superseded recordings load takes no pages out of the new list', async () => {
  const { page, late } = await supersededRecordings((recording) => ({ items: [recording(1)], next_cursor: 'OLD' }));
  try {
    assert.equal(late, 0);
    assert.equal(page.$('[data-recording-row="1"]'), null);
  } finally {
    page.close();
  }
});
