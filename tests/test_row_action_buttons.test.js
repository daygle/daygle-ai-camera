// Row action buttons look the same on every list page: icon-only squares
// (the name in title / aria-label) with one corner radius whether the action
// is a <button> or an <a> link. Driven through the real pages; the shared
// styles are checked as text, since jsdom does no layout.
//
// Run with:
//   node --test tests/test_row_action_buttons.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const css = readFileSync(path.join(WEB_DIR, 'styles.css'), 'utf8');

// What a row action shows: its kind (the activity-item-action-<kind> class),
// visible text and accessible names. Every icon action must have no text.
function iconActions(root, selector = '.activity-item-action') {
  return [...root.querySelectorAll(selector)].map((el) => {
    assert.ok(el.classList.contains('activity-item-action-icon'), `${el.className} is icon-only`);
    assert.ok(el.querySelector('svg'), `${el.className} has an icon`);
    assert.equal(el.textContent.trim(), '', `${el.className} carries no visible label`);
    assert.ok(el.title, `${el.className} has a title`);
    assert.ok(el.getAttribute('aria-label'), `${el.className} has an aria-label`);
    const kind = [...el.classList].find((name) => /^activity-item-action-(?!icon$)/.test(name));
    return { tag: el.tagName.toLowerCase(), kind: kind ? kind.replace('activity-item-action-', '') : null, title: el.title };
  });
}

const CAMERAS = [{
  id: 'c1', name: 'Front', enabled: true, backend: 'rtsp', stream_url: 'rtsp://cam/1',
  detection: {
    zones: [{ name: 'Drive', points: [[0, 0], [1, 0], [1, 1]], object_rules: [{ label: 'person' }, { label: 'car' }] }],
    sound: { enabled: true, rules: [{ class: 'dog_bark' }] },
  },
}];

test('a snapshot plays the recording it came from, once that is ready', async () => {
  const snapshot = (id, recordingId, mediaReady) => ({
    id, created_at: '2026-01-01T10:00:00Z', has_snapshot: true, source: 'camera', metadata: { camera_name: 'Front' },
    detections: [{ label: 'cat', confidence: 0.9 }], recording_id: recordingId,
    recordings: recordingId == null ? [] : [{ id: recordingId, media_ready: mediaReady }],
  });
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    api: {
      'GET /api/snapshots': { items: [snapshot(1, 11, true), snapshot(2, 12, false), snapshot(3, null)], next_cursor: null },
      'GET /api/library/facets': {},
    },
  });
  try {
    const row = (id) => page.$(`[data-snapshot-row="${id}"]`);
    const play = row(1).querySelector('.activity-item-action-play');
    assert.equal(play.getAttribute('href'), '/recordings/11');
    assert.equal(play.title, 'Play');
    assert.equal(row(2).querySelector('.activity-item-action-play'), null);
    assert.equal(row(2).querySelector('[aria-label="Preparing recording"]').disabled, true);
    assert.equal(row(3).querySelector('.activity-item-action-play, [aria-label="Preparing recording"]'), null);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('snapshot row actions are icon-only, like Recordings', async () => {
  const event = {
    id: 7, created_at: '2026-01-01T10:00:00Z', has_snapshot: true, source: 'camera',
    metadata: { camera_id: 'c1', camera_name: 'Front' }, detections: [{ label: 'person', confidence: 0.9 }],
  };
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    api: { 'GET /api/snapshots': { items: [event], next_cursor: null }, 'GET /api/library/facets': {} },
  });
  try {
    const actions = iconActions(page.$('.snapshot-row'));
    assert.deepEqual(actions.map(({ tag, kind, title }) => [tag, kind, title]), [
      ['button', 'false-positive', 'False Positive: nothing real was detected here'],
      ['button', 'delete', 'Delete'],
      ['a', 'snapshot', 'Open'],
    ]);
    const open = page.$('.snapshot-row a.activity-item-action-snapshot');
    assert.equal(open.getAttribute('href'), '/api/events/7/snapshot');
    assert.equal(open.target, '_blank');
    assert.equal(open.rel, 'noopener');
    assert.equal(page.$('.snapshot-row .activity-action-label'), null);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('camera row actions are power, remove, then edit', async () => {
  const page = await loadPage('cameras.html', {
    api: {
      'GET /api/config': { cameras: CAMERAS, profile_presets: [] },
      'GET /api/cameras/health': { cameras: {} },
      'GET /api/status': { detection: {} },
      'GET /api/settings/label_groups': { groups: [] },
    },
  });
  try {
    const actions = iconActions(page.$('tr[data-camera-index="0"] .cell-actions'));
    assert.deepEqual(actions.map(({ kind }) => kind), ['power', 'delete', 'edit']);
    const buttons = page.$$('tr[data-camera-index="0"] .cell-actions .activity-item-action');
    assert.ok(buttons[0].classList.contains('cam-toggle-btn'));
    assert.ok(buttons[1].classList.contains('cam-remove-btn'));
    assert.ok(buttons[2].classList.contains('cam-edit-btn'));
    assert.ok(buttons.every((button) => button.classList.contains('secondary')));
  } finally {
    page.close();
  }
});

test('alert policy actions are remove, then edit, under an Actions heading', async () => {
  const page = await loadPage('alerts.html', {
    url: 'http://camera.test/alerts',
    api: {
      'GET /api/cameras': { cameras: CAMERAS },
      'GET /api/sound/classes': { classes: [] },
      'GET /api/persons': { persons: [] },
      'GET /api/settings/face-detection-rules': { rules: [] },
      'GET /api/users': [],
      'GET /api/settings/ai-verification/status': { configured: true, state: 'ok' },
    },
  });
  try {
    const row = page.$('.alerts-policy-table tbody tr');
    assert.ok(row, 'a policy row is rendered');
    const actions = iconActions(row.querySelector('.alerts-table-actions'));
    assert.deepEqual(actions.map(({ kind, title }) => [kind, title]), [
      ['delete', 'Remove alert policy'],
      ['edit', 'Edit alert policy'],
    ]);
    const header = page.$$('.alerts-policy-table thead th').at(-1);
    assert.equal(header.textContent, 'Actions');
    assert.ok(header.classList.contains('cell-center'));
  } finally {
    page.close();
  }
});

test('AI Insights suggestion actions are icon-only, as is the tag-alert link', async () => {
  const area = { x: 0, y: 0, width: 0.5, height: 0.5 };
  const insights = {
    tuning: [{ camera_id: 'c1', camera_name: 'Front', label: 'person', min_confidence: 0.6, current_min_confidence: 0.4, rejected_below: 5, judged_below: 10 }],
    frequent_tags: [{ camera_id: 'c1', camera_name: 'Front', tags: [{ tag: 'delivery', count: 4 }] }],
    ignore_areas: [{ camera_id: 'c1', camera_name: 'Front', label: 'car', zones: ['Drive'], area, rejected: 6 }],
    ignored_areas: [{ camera_id: 'c1', camera_name: 'Front', label: 'car', zone_name: 'Drive', zone_id: 'z1', index: 0, ...area }],
  };
  const page = await loadPage('ai.html', {
    url: 'http://camera.test/ai',
    api: { 'GET /api/settings/ai-insights': insights },
  });
  try {
    const actions = iconActions(page.document, '[data-ai-apply], [data-ai-dismiss], [data-ai-dismiss-tuning], [data-ai-dismiss-tags], [data-ai-ignore], [data-ai-unignore]');
    assert.equal(actions.length, 6, 'every kind of suggestion action rendered');
    assert.deepEqual(page.$$('.ai-insight-row button').filter((button) => button.textContent.trim()), [], 'no labelled buttons');
    const link = page.$('a.activity-item-action-icon[href="/zones"]');
    assert.ok(link, 'the tag-alert call to action is an icon link');
    assert.equal(link.title, 'Set up an AI tag alert');
    assert.match(link.getAttribute('aria-label'), /^Set up an AI tag alert/);
    assert.equal(link.textContent.trim(), '');
  } finally {
    page.close();
  }
});

test('zone and sound rule remove buttons use the shared delete button', async () => {
  for (const [html, api, title] of [
    ['zones.html', { 'GET /api/config': { cameras: CAMERAS }, 'GET /api/cameras': { cameras: CAMERAS } }, 'Remove Person from this area'],
    ['sounds.html', {
      'GET /api/config': { cameras: CAMERAS },
      'GET /api/sound/classes': { classes: [{ id: 'dog_bark', label: 'Dog Bark', name: 'dog_bark' }] },
      'GET /api/sound/status': {},
    }, 'Remove Dog Bark from this camera'],
  ]) {
    const page = await loadPage(html, { url: 'http://camera.test/', api });
    try {
      const removes = page.$$('.zone-rule-remove');
      assert.ok(removes.length > 0, `${html} renders a rule`);
      const [first] = iconActions(page.document, '.zone-rule-remove');
      assert.deepEqual([first.kind, first.title], ['delete', title], html);
      assert.ok(removes.every((button) => !button.classList.contains('delete-btn')), html);
    } finally {
      page.close();
    }
  }
});

test('object groups use icon-only Remove then Edit, and colour resets are icon-only', async () => {
  const page = await loadPage('objects.html', {
    url: 'http://camera.test/objects',
    api: {
      'GET /api/settings/objects': { default_mode: 'moving', labels: {}, box_colors: { person: '#ff0000' }, group_box_colors: { pets: '#00ff00' } },
      'GET /api/settings/ai': { available_labels: ['person', 'cat', 'dog'] },
      'GET /api/settings/label_groups': { groups: { pets: ['cat', 'dog'] } },
    },
  });
  try {
    const groupRow = page.$('[data-group-remove="pets"]').closest('tr');
    const groupActions = iconActions(groupRow, '[data-group-remove], [data-group-edit]');
    assert.deepEqual(groupActions.map(({ kind }) => kind), ['delete', 'edit']);
    assert.equal(page.$('[data-group-remove="pets"]').title, 'Remove group');

    const resets = page.$$('button.box-color-reset');
    assert.ok(resets.length >= 2, 'object and group colour resets render');
    for (const reset of resets) {
      assert.ok(reset.classList.contains('activity-item-action-icon'));
      assert.equal(reset.textContent.trim(), '');
      assert.match(reset.getAttribute('aria-label'), /^Reset (motion )?box colour/);
    }
    assert.equal(page.$('#motionBoxColorReset').getAttribute('aria-label'), 'Reset motion box colour');
    assert.equal(page.$('#motionBoxColorReset').textContent.trim(), '');
    const groupHeader = page.$('th.group-actions-cell');
    assert.equal(groupHeader.textContent, 'Actions');
    assert.ok(groupHeader.classList.contains('cell-center'));
    assert.ok(!page.$$('button').some((button) => ['Edit', 'Remove', 'Reset'].includes(button.textContent.trim())));
  } finally {
    page.close();
  }
});

test('shared action styles (CSS, checked as text)', () => {
  // Links and buttons share one corner radius.
  const rule = css.match(/a\.activity-item-action\.activity-item-action-icon,\s*button\.activity-item-action\.activity-item-action-icon,[^{]*\{([^}]*)\}/);
  assert.ok(rule, 'element-qualified icon rule exists');
  assert.match(rule[1], /border-radius: 8px;/);
  assert.match(css, /:root\.light button\.activity-item-action\.activity-item-action-edit \{\s*background:/);
  // Cameras: the actions sit in one right-aligned row, no generic cell rule.
  assert.doesNotMatch(css, /\.cameras-table \.cell-actions button,\s*\.cameras-table \.cell-actions a \{/);
  assert.match(css, /\.cameras-table \.cell-actions \{\s*display: flex;\s*align-items: center;\s*justify-content: flex-end;\s*gap: 4px;/);
  // Alerts: spacing between the two buttons, no generic inline-flex rule.
  assert.match(css, /\.alerts-policy-table \.alerts-table-actions button \+ button \{ margin-left: 4px; \}/);
  assert.doesNotMatch(css, /\.alerts-policy-table \.alerts-table-actions button \{\s*display: inline-flex;/);
  // The sound table's generic 32px cell button rule must not shrink it.
  assert.match(css, /\.cameras-table-wrap \.rule-table \.cell-actions \.activity-item-action-icon,/);
});
