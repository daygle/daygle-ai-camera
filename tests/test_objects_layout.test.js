// The Detection > Objects tab (/detection), driven through the real page.
//
// Groups were two cards (list + behaviour) and the 80-class override table
// made the page ~7000px tall with Save only at the bottom. Now: one Groups
// table, a searchable override table defaulting to "Changed only", and a
// sticky save bar. Filtering HIDES rows - Save reads every row's input.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const LABELS = ['person', 'car', 'cat', 'dog', 'bicycle'];

function objectsPage({ objects = {}, groups = { pets: ['cat', 'dog'] } } = {}) {
  return loadPage('objects.html', {
    url: 'http://camera.test/detection',
    api: {
      'GET /api/settings/objects': { default_mode: 'moving', labels: { car: 'still' }, still_alerts: { cat: 5 }, ...objects },
      'GET /api/settings/ai': { available_labels: LABELS },
      'GET /api/settings/label_groups': { groups },
      'PUT /api/settings/objects': (req) => req.body,
      'PUT /api/settings/label_groups': (req) => ({ groups: req.body.groups }),
    },
  });
}

const visibleRows = (page) => page.$$('#objectsTableBody tr[data-object-label]')
  .filter((row) => !row.hidden).map((row) => row.dataset.objectLabel);

test('groups are one card: members, mode, colour and edit/remove in one table', async () => {
  const page = await objectsPage();
  try {
    const headings = page.$$('h2').map((h2) => h2.textContent.trim());
    assert.equal(headings.filter((text) => text === 'Groups').length, 1);
    assert.ok(!headings.includes('Group Behavior'));
    assert.equal(page.$('#groupsList'), null);
    const card = page.$('#groupsCard');
    for (const id of ['groupModesBody', 'groupForm', 'groupAddBtn']) assert.ok(card.querySelector(`#${id}`), id);
    const row = card.querySelector('[data-group-edit="pets"]').closest('tr');
    assert.match(row.textContent, /Cat, Dog/);
    assert.ok(row.querySelector('[data-group-remove="pets"]'));
    assert.match(card.textContent, /Adding, editing or removing a group saves straight away\./);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('removing a group asks first, since it saves immediately', async () => {
  const page = await objectsPage();
  try {
    const asked = [];
    page.window.confirm = (text) => { asked.push(text); return false; };
    page.click('[data-group-remove="pets"]');
    await page.settle();
    assert.deepEqual(asked, ['Remove the Pets group? This saves straight away.']);
    assert.equal(page.requestsTo('PUT', '/api/settings/label_groups').length, 0);

    page.window.confirm = () => true;
    page.click('[data-group-remove="pets"]');
    await page.settle();
    const [put] = page.requestsTo('PUT', '/api/settings/label_groups');
    assert.deepEqual({ ...put.body.groups }, {});
  } finally {
    page.close();
  }
});

test('the override table defaults to changed-only and is searchable', async () => {
  const page = await objectsPage();
  try {
    assert.equal(page.$('#objectsFilter').type, 'search');
    assert.equal(page.$('#objectsChangedOnly').checked, true);
    // car has its own mode, cat a still alert.
    assert.deepEqual(visibleRows(page), ['car', 'cat']);
    assert.match(page.text('#objectsCount'), /^2 of 5 changed · showing 2$/);

    page.input('#objectsFilter', 'bic');
    assert.deepEqual(visibleRows(page), ['bicycle'], 'a search covers every object');
    page.input('#objectsFilter', 'zebra');
    assert.deepEqual(visibleRows(page), []);
    assert.equal(page.text('#objectsFilterEmpty'), 'No object matches "zebra".');

    page.input('#objectsFilter', '');
    page.$('#objectsChangedOnly').checked = false;
    page.$('#objectsChangedOnly').dispatchEvent(new page.window.Event('change'));
    assert.equal(visibleRows(page).length, LABELS.length);
  } finally {
    page.close();
  }
});

test('with nothing changed, the empty table explains how to see every object', async () => {
  const page = await objectsPage({ objects: { labels: {}, still_alerts: {} } });
  try {
    assert.deepEqual(visibleRows(page), []);
    assert.equal(page.text('#objectsFilterEmpty'), 'Every object uses its defaults. Turn off "Changed only" to see and change all of them.');
  } finally {
    page.close();
  }
});

test('an edited row stays visible and Save reads the hidden rows too', async () => {
  const page = await objectsPage();
  try {
    const saveBar = page.$('#objectsSaveBar');
    assert.equal(saveBar.hidden, true);

    // Find dog, give it a still alert, then clear the search.
    page.input('#objectsFilter', 'dog');
    page.input('input[data-still-alert="dog"]', '3', 'change');
    assert.equal(saveBar.hidden, false, 'unsaved changes show the save bar');
    page.input('#objectsFilter', '');
    assert.deepEqual(visibleRows(page), ['car', 'cat', 'dog'], 'a row edited this session stays under "Changed only"');

    page.click('#saveObjectsBtn');
    await page.settle();
    const [put] = page.requestsTo('PUT', '/api/settings/objects');
    assert.deepEqual({ ...put.body.still_alerts }, { cat: 5, dog: 3 }, 'hidden rows are saved too');
    assert.deepEqual({ ...put.body.labels }, { car: 'still' });
    assert.equal(saveBar.hidden, true, 'a save hides the bar');
  } finally {
    page.close();
  }
});

test('a row set back to its defaults this session stays visible until saved', async () => {
  const page = await objectsPage();
  try {
    page.input('select[data-object-mode="car"]', 'inherit', 'change');
    page.input('input[data-still-alert="cat"]', '0', 'change');
    // Re-run the filter, as a search and clear does.
    page.input('#objectsFilter', 'x');
    page.input('#objectsFilter', '');
    assert.deepEqual(visibleRows(page), ['car', 'cat'], 'the operator can still see what they just changed');
  } finally {
    page.close();
  }
});

test('the defaults form and the sticky save bar (layout, checked as text)', () => {
  const html = readFileSync(path.join(WEB_DIR, 'objects.html'), 'utf8');
  assert.match(html, /<form id="objectsForm" class="objects-defaults">/);
  assert.match(html, /\.objects-defaults \{ display: grid; grid-template-columns: minmax\(0, 320px\) auto;[^}]*align-items: start;/);
  assert.match(html, /\.objects-save-bar \{\s*position: sticky; bottom: 12px;/);
});
