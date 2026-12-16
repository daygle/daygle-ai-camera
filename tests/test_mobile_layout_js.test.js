// Mobile-layout regression tests for the four pages that were not usable on a
// small screen: cameras, alerts, camera-models and users.
//
// Two failure modes are pinned here:
//
//  1. Page-level horizontal overflow. A wide table inside a scroll box still
//     stretches the WHOLE page when its card is a grid item, because a grid
//     item's automatic minimum size is its min-content. Every card that holds
//     a wide table therefore needs an explicit `min-width: 0` reset.
//  2. Unusable columns. Where a table is the page's main content it stacks into
//     cards on phones, driven by `data-label` on the cells.
//
// The layout rules are page CSS and stay text checks; what the page scripts
// render (cell labels, columns, the scroll hint, the live box shape) is driven
// through the real pages.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { loadPage } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8');
const shared = read('styles.css');

const pages = {
  cameras: { html: read('cameras.html'), js: read('cameras.js') },
  alerts: { html: read('alerts.html'), js: read('alerts.js') },
  'camera-models': { html: read('camera-models.html'), js: read('camera-models.js') },
  users: { html: read('users.html'), js: read('users.js') },
};

// ── 1. No page-level horizontal overflow ─────────────────────────────────────

test('every page that holds a wide table resets its grid-item minimum size', () => {
  // A scrollable wrapper alone is not enough: the card around it is a
  // page-stack grid item and would otherwise pass the table's min-content up,
  // scrolling the header, stats and filters sideways too.
  const resets = [
    ['users.html', /\.users-list-card \{[^}]*min-width: 0/],
    ['users.html', /\.users-table-wrap \{ min-width: 0; \}/],
    ['alerts.html', /\.alerts-editor-card \{[^}]*min-width: 0/],
    ['alerts.html', /#alertsList \.cameras-table-wrap,\s*#alertsList \.alerts-policy-table-wrap \{ min-width: 0; \}/],
    ['camera-models.html', /\.camera-models-card \{[^}]*min-width: 0/],
    ['camera-models.html', /\.camera-models-card \.audit-table-wrap \{ min-width: 0; \}/],
    // The cameras card already had this in the shared sheet.
  ];
  for (const [file, pattern] of resets) {
    assert.match(pages[file.replace('.html', '')].html, pattern, `${file}: ${pattern}`);
  }
  assert.match(shared, /\.cameras-list-card \{ min-width: 0; grid-template-columns: minmax\(0, 1fr\); \}/);
  assert.match(pages.cameras.html, /<section class="card cameras-list-card">/);
});

test('the camera-models assignment table is marked up for the card grid', () => {
  // The default model now sits in the same card as the table.
  assert.match(pages['camera-models'].html, /<section class="card camera-models-card">/);
  assert.match(pages['camera-models'].html, /<div class="audit-table-wrap">/);
});

// Enough data for each page to render its main table.
const ZONE = { name: 'Drive', points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }], object_rules: [{ label: 'person' }] };
const CAMERAS = [{ id: 'c1', name: 'Front', enabled: true, stream_url: 'rtsp://front', detection: { zones: [ZONE] } }];
const PAGE_DATA = {
  users: { 'GET /api/users': [{ id: 2, username: 'amy', role: 'viewer', is_active: 1, email: 'a@example.com' }] },
  'camera-models': { 'GET /api/camera-models': { cameras: [{ id: 'c1', name: 'Front' }], models: [] } },
  alerts: {
    'GET /api/cameras': { cameras: CAMERAS },
    'GET /api/sound/classes': { classes: [] },
    'GET /api/persons': { persons: [] },
    'GET /api/settings/face-detection-rules': { rules: [] },
    'GET /api/users': [],
    'GET /api/settings/ai-verification/status': { configured: true, state: 'ok' },
  },
  cameras: { 'GET /api/config': { cameras: CAMERAS }, 'GET /api/cameras/health': { cameras: [] }, 'GET /api/status': {} },
};

// ── 2. Stacked tables ────────────────────────────────────────────────────────

const stacked = [
  { page: 'users', table: '.users-table', labels: ['Account', 'Role', 'Status', 'Last Login', 'Actions'] },
  { page: 'camera-models', table: '#cameraModelsTable', labels: ['Camera', 'Model', 'Status'] },
  { page: 'alerts', table: '.alerts-policy-table', labels: ['Policy', 'Scope', 'Enabled', 'Email', 'Push', 'Actions'] },
];

for (const { page, table, labels } of stacked) {
  test(`${page}: every data cell carries the column name for the stacked layout`, async () => {
    const loaded = await loadPage(`${page}.html`, { url: `http://camera.test/${page}`, api: PAGE_DATA[page] });
    try {
      const found = loaded.$$(`${table} td[data-label]`).map((cell) => cell.dataset.label);
      for (const label of labels) {
        assert.ok(found.includes(label), `${page}: no data-label="${label}" (found ${found.join(' | ')})`);
      }
    } finally {
      loaded.close();
    }
  });

  test(`${page}: the table stacks into cards on a phone`, () => {
    const { html } = pages[page];
    const block = new RegExp(`@media \\(max-width: 700px\\)[\\s\\S]*${table.replace('.', '\\.')}`);
    assert.match(html, block, `${page}: no phone breakpoint for ${table}`);
    // The header row is dropped and the labels are rendered from data-label.
    assert.match(html, /thead \{ display: none; \}/);
    assert.match(html, /::before \{\s*content: attr\(data-label\)/);
    assert.match(html, /tbody \{ display: grid;/);
    // Full-width cells (empty state, inline editors, expanded panels) have no
    // column name, so they opt out of the label/value grid.
    assert.match(html, /td\[colspan\] \{\s*display: block/);
  });
}

test('users: the account cell heads its card and the actions get full-width targets', () => {
  const { html } = pages.users;
  assert.match(html, /td\.user-account-cell \{ grid-column: 1 \/ -1; min-width: 0;/);
  assert.match(html, /td\.user-account-cell::before \{ display: none; \}/);
  assert.match(html, /td\.user-actions-cell \{/);
  assert.match(html, /\.user-actions button \{ flex: 1 1 0; min-height: 40px;/);
  // The last-login cell's desktop min-width/nowrap would fight the stack.
  assert.match(html, /td\.user-last-login \{ min-width: 0; white-space: normal; \}/);
});

test('camera-models: each camera stacks into name + status over a full-width picker', () => {
  const { html } = pages['camera-models'];
  assert.match(html, /grid-template-areas: "camera status" "model model";/);
  assert.match(html, /\.camera-model-select \{ max-width: none; min-height: 40px; \}/);
});

test('alerts: the toolbar becomes one column and the toggles keep a label', () => {
  const { html } = pages.alerts;
  assert.match(html, /\.alerts-toolbar \{ display: grid; grid-template-columns: 1fr;/);
  assert.match(html, /\.alerts-toolbar button \{ width: 100%; \}/);
  assert.match(html, /\.alerts-table-actions button \{ width: 40px; height: 40px; \}/);
  assert.match(html, /#alertsList \.alerts-policy-grid \{ grid-template-columns: 1fr; \}/);
});

test('alerts: stacked cells reclaim the row width from the table column rules', () => {
  // The alerts table reuses `.cameras-table-wrap .rule-table`, whose mobile
  // rules and column percentages keep applying once the table is un-tabled:
  //  - the shared <=760px rule floors thead/tbody/tr at `min-width: 820px`, and
  //    since the tbody becomes a grid container every stacked row inherited
  //    that width - leaving ~485px of blank sideways scroll inside the card;
  //  - the desktop column widths (24/20/10/16%) still land on the cells, so
  //    each one shrank to a fraction of the row and its label/value grid
  //    collapsed to zero width.
  const { html } = pages.alerts;
  assert.match(
    html,
    /#alertsList \.alerts-policy-table tbody \{ display: grid; gap: 12px; min-width: 0; \}/,
  );
  assert.match(html, /tbody td:not\(\[colspan\]\) \{[\s\S]*?width: auto;/);
  assert.match(
    html,
    /td\.alerts-policy-name \{ grid-column: 1 \/ -1; grid-template-columns: minmax\(0, 1fr\); \}/,
  );
  // The first cell draws the status bar as a 3px inset shadow, so the stacked
  // cells carry left padding to keep their text off it.
  assert.match(html, /padding: 8px 0 8px 12px;/);
});

// ── 3. The trap: an author `display` rule beats the UA `[hidden]` rule ───────

test('alerts: the collapsible settings row stays collapsed on a phone', () => {
  // The stacked layout sets `display` on rows, which outranks the user-agent
  // `[hidden] { display: none }` rule. Without an explicit guard the expanded
  // policy editor would be permanently open.
  const { html, js } = pages.alerts;
  assert.match(html, /tbody tr\[hidden\] \{ display: none; \}/);
  // The card chrome is scoped to visible rows for the same reason.
  assert.match(html, /tbody tr:not\(\[hidden\]\) \{/);
  assert.match(html, /tr\.alerts-policy-details-row:not\(\[hidden\]\)/);
  // And the shared sheet's own guard is still there for wider screens.
  assert.match(shared, /\.alerts-policy-table \.alerts-policy-details-row\[hidden\] \{ display: none; \}/);
  assert.match(js, /class="alerts-policy-details-row" id="alert-policy-settings-\$\{index\}"[^>]*hidden/);
});

test('the cameras scroll hint is only shown when the table really overflows', () => {
  const { html } = pages.cameras;
  assert.match(html, /<p class="cameras-scroll-hint" hidden>/);
  assert.match(html, /\.cameras-scroll-hint\[hidden\] \{ display: none; \}/);
});

test('the cameras scroll hint follows whether the table really overflows', async () => {
  const page = await loadPage('cameras.html', {
    url: 'http://camera.test/cameras',
    api: PAGE_DATA.cameras,
    beforeScripts(window) {
      window.tableWidth = 400;
      Object.defineProperty(window.HTMLElement.prototype, 'scrollWidth', { configurable: true, get() { return this.classList.contains('cameras-table-wrap') ? window.tableWidth : 0; } });
      Object.defineProperty(window.HTMLElement.prototype, 'clientWidth', { configurable: true, get() { return this.classList.contains('cameras-table-wrap') ? 400 : 0; } });
      window.frames = [];
      window.requestAnimationFrame = (fn) => window.frames.push(fn);
    },
  });
  try {
    const hint = page.$('.cameras-scroll-hint');
    assert.equal(hint.hidden, true, 'a table that fits promises no scroll');
    // Re-measured on rotate / breakpoint changes.
    const resize = () => {
      page.window.dispatchEvent(new page.window.Event('resize'));
      page.window.dispatchEvent(new page.window.Event('resize'));
      assert.equal(page.window.frames.length, 1, 'a burst of resizes measures once, on the next frame');
      page.window.frames.shift()();
    };
    page.window.tableWidth = 520;
    resize();
    assert.equal(hint.hidden, false);
    page.window.tableWidth = 401;
    resize();
    assert.equal(hint.hidden, true, 'a one-pixel rounding difference is not an overflow');
  } finally {
    page.close();
  }
});

// ── 4. The cameras page keeps its columns (sorting) but sheds the fat ───────

test('cameras: the widest secondary column is dropped on phones, the sort keys stay', () => {
  const { html } = pages.cameras;
  // Profiles is the widest cell and is fully visible in the camera's own edit
  // panel; Camera / Connection / Video / Status / PTZ are all sort controls and
  // must survive, otherwise sorting is lost on the smallest screens.
  assert.match(html, /#cameraGrid \.cameras-table th:nth-child\(5\),\s*#cameraGrid \.cameras-table td\.cell-profiles \{ display: none; \}/);
});

test('cameras: every sort key survives, and row actions have their own last column', async () => {
  const page = await loadPage('cameras.html', { url: 'http://camera.test/cameras', api: PAGE_DATA.cameras });
  try {
    const headers = page.$$('#cameraGrid .cameras-table th');
    const sortKeys = headers.map((th) => th.querySelector('[data-sort-key]')).filter(Boolean)
      .map((control) => control.dataset.sortKey);
    assert.deepEqual(sortKeys, ['camera', 'connection', 'video', 'status', 'ptz']);
    // Edit / power / remove used to sit absolutely positioned in the name
    // cell's right gutter; like Recordings they now have their own column.
    assert.equal(headers.at(-1).textContent.trim(), 'Actions');
    const row = page.$('#cameraGrid .cameras-table tbody tr');
    assert.ok(row.lastElementChild.matches('td.cell-row-actions.stack-actions'));
  } finally {
    page.close();
  }
});

test('cameras: row actions become phone-sized', () => {
  const { html } = pages.cameras;
  assert.match(html, /\.cell-camera \{ min-width: 160px; \}/);
  assert.match(html, /\.cell-actions button \{ min-width: 40px; min-height: 40px; padding: 8px; \}/);
  assert.match(html, /#cameraGrid \.cameras-table \{ min-width: 520px; \}/);
});

test('cameras: the filter row stays one column and Reset fills it', () => {
  const { html } = pages.cameras;
  assert.match(html, /\.cameras-filter-actions \.button-row \{ width: 100%; \}/);
  assert.match(html, /\.cameras-filter-actions \.button-row button \{ width: 100%; justify-content: center; \}/);
});

test('the live video box takes the stream shape, not the screen height', () => {
  // A height in vh made a tall black box around a wide picture on phones;
  // the box now follows the stream's aspect ratio, capped to stay on screen.
  const css = readFileSync(path.resolve(here, '../web/styles.css'), 'utf8');
  assert.match(css, /\.live-frame-card:not\(\.zones-frame-card\) \.live-frame \{[^}]*aspect-ratio: var\(--live-aspect, 16 \/ 9\);/);
  assert.match(css, /@media \(max-width: 1100px\) \{\s*\.live-frame-ptz-layout \{\s*grid-template-columns: 1fr;/);
});

test('the live frame sets its box to the stream shape once a frame loads', async () => {
  const page = await loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    api: { 'GET /api/config': { cameras: CAMERAS }, 'GET /api/cameras': { cameras: CAMERAS }, 'GET /api/live/detection-status': {}, 'GET /api/live/snapshot': {} },
  });
  try {
    const frame = page.$('#liveFrame');
    Object.defineProperty(frame, 'naturalWidth', { value: 2560 });
    Object.defineProperty(frame, 'naturalHeight', { value: 1080 });
    frame.dispatchEvent(new page.window.Event('load'));
    assert.equal(frame.style.getPropertyValue('--live-aspect'), '2560 / 1080');
  } finally {
    page.close();
  }
});
