// Settings -> Notifications -> Undelivered Alerts, driven through the real
// page.
//
// The card lists the alert deliveries the mail relay or ntfy server never
// accepted (app.alert_outbox) and offers a per-row retry plus a retry-all.
// Both endpoints are admin-gated server-side; a viewer's read 403s and the
// card stays hidden.
//
// Run with:
//   node --test tests/test_alert_outbox_js.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

const OUTBOX = '/api/alerts/outbox';
const ENTRIES = [
  { id: 4, rule_name: '<b>Front door</b>', channel: 'email', event_id: 12, recipients: ['a@example.test', 'b@example.test'], attempts: 3, next_attempt_at: 0, last_error: 'relay refused' },
  { id: 9, rule_name: 'Gate', channel: 'push', event_id: 15, topics: [], attempts: 1, next_attempt_at: 0 },
];

// The outbox poll runs every 30 s: hold those intervals so the test ticks them.
function heldPolls(window) {
  const realSetInterval = window.setInterval.bind(window);
  const realClearInterval = window.clearInterval.bind(window);
  const held = new Map();
  let next = 1e6;
  window.heldPolls = held;
  window.setInterval = (fn, delay, ...args) => {
    if (delay !== 30000) return realSetInterval(fn, delay, ...args);
    next += 1;
    held.set(next, () => fn(...args));
    return next;
  };
  window.clearInterval = (id) => (held.has(id) ? held.delete(id) : realClearInterval(id));
}

async function settingsPage(outbox) {
  const page = await loadPage('settings.html', {
    url: 'http://camera.test/settings',
    beforeScripts: heldPolls,
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      [`GET ${OUTBOX}`]: outbox,
    },
  });
  page.tick = async () => {
    for (const fire of [...page.window.heldPolls.values()]) fire();
    await page.settle();
  };
  page.reads = () => page.requestsTo('GET', OUTBOX).length;
  return page;
}

test('queued deliveries are listed on the Notifications panel with a tab badge', async () => {
  const page = await settingsPage({ entries: ENTRIES, total: 2 });
  try {
    const section = page.$('#alertOutboxSection');
    assert.equal(section.hidden, false);
    assert.ok(section.closest('#panel-notifications'), 'the card is on the Notifications panel');
    assert.match(section.textContent, /Undelivered Alerts/);
    assert.equal(page.text('#alertOutboxSummary'), '2 queued delivery(ies). The server keeps retrying each one; use Retry to try now.');

    const rows = page.$$('#alertOutboxList .alert-outbox-row');
    assert.equal(rows.length, 2);
    assert.equal(rows[0].querySelector('strong').textContent, '<b>Front door</b>', 'values are shown as text');
    assert.equal(page.$('#alertOutboxList b'), null);
    assert.match(rows[0].textContent, /email · event #12/);
    assert.match(rows[0].textContent, /To: a@example\.test, b@example\.test · attempts 3 · next try now - last error: relay refused/);
    assert.match(rows[1].textContent, /To: shared topic · attempts 1/);

    const badge = page.$('#notificationsOutboxBadge');
    assert.ok(badge.closest('#tab-notifications'), 'the badge lives in the Notifications tab button');
    assert.equal(badge.hidden, false);
    assert.equal(badge.textContent, '2');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('an empty queue says so and hides the badge; a large one caps it', async () => {
  const empty = await settingsPage({ entries: [], total: 0 });
  try {
    assert.equal(empty.text('#alertOutboxSummary'), 'Nothing is queued: every alert was delivered.');
    assert.equal(empty.$('#notificationsOutboxBadge').hidden, true);
  } finally {
    empty.close();
  }
  const full = await settingsPage({ entries: [], total: 140 });
  try {
    assert.equal(full.$('#notificationsOutboxBadge').textContent, '99+');
  } finally {
    full.close();
  }
});

test('Retry posts the row, reports the result and re-reads the queue', async () => {
  const page = await settingsPage({ entries: ENTRIES, total: 2 });
  try {
    page.route(`POST ${OUTBOX}/9/retry`, { status: 'failed', error: 'topic missing' });
    const before = page.reads();
    page.click('#alertOutboxList [data-outbox-retry="9"]');
    await page.settle();
    assert.equal(page.requestsTo('POST', `${OUTBOX}/9/retry`).length, 1);
    assert.equal(page.text('#systemMessage'), 'Still undelivered (failed): topic missing');
    assert.equal(page.reads(), before + 1);

    page.route(`POST ${OUTBOX}/4/retry`, { status: 'delivered' });
    page.click('#alertOutboxList [data-outbox-retry="4"]');
    await page.settle();
    assert.equal(page.text('#systemMessage'), 'Queued alert delivered.');
  } finally {
    page.close();
  }
});

test('Retry All posts the retry-all endpoint and re-reads the queue', async () => {
  const page = await settingsPage({ entries: ENTRIES, total: 2 });
  try {
    page.route(`POST ${OUTBOX}/retry`, { queued: 2 });
    const before = page.reads();
    page.click('#alertOutboxRetryAllBtn');
    await page.settle();
    assert.equal(page.requestsTo('POST', `${OUTBOX}/retry`).length, 1);
    assert.equal(page.text('#systemMessage'), '2 queued delivery(ies) will be retried within the next half minute.');
    assert.equal(page.reads(), before + 1);
  } finally {
    page.close();
  }
});

test('the queue is polled on an open page, and a demoted admin stops the poll', async () => {
  const page = await settingsPage({ entries: [], total: 0 });
  try {
    assert.equal(page.window.heldPolls.size, 1, 'the poll starts after a successful read');
    page.route(`GET ${OUTBOX}`, { entries: [ENTRIES[0]], total: 1 });
    await page.tick();
    assert.equal(page.$('#notificationsOutboxBadge').textContent, '1', 'a stuck relay shows on an open page');

    page.route(`GET ${OUTBOX}`, { status: 403, body: { detail: 'Admin access required' } });
    await page.tick();
    assert.equal(page.$('#alertOutboxSection').hidden, true);
    assert.equal(page.$('#notificationsOutboxBadge').hidden, true);
    assert.equal(page.window.heldPolls.size, 0, 'the poll stops');
    // A refocus must not run it again either.
    const reads = page.reads();
    page.document.dispatchEvent(new page.window.Event('visibilitychange'));
    await page.settle();
    assert.equal(page.reads(), reads);
  } finally {
    page.close();
  }
});

test('a transient poll error keeps the poll running', async () => {
  const page = await settingsPage({ entries: [], total: 0 });
  try {
    page.route(`GET ${OUTBOX}`, { status: 502, body: { detail: 'Bad gateway' } });
    await page.tick();
    assert.equal(page.window.heldPolls.size, 1);
    assert.equal(page.$('#alertOutboxSection').hidden, false);
  } finally {
    page.close();
  }
});

test('a viewer, who may not read the queue, gets no card and no poll', async () => {
  const page = await settingsPage({ status: 403, body: { detail: 'Admin access required' } });
  try {
    assert.equal(page.$('#alertOutboxSection').hidden, true);
    assert.equal(page.$('#notificationsOutboxBadge').hidden, true);
    assert.equal(page.window.heldPolls.size, 0);
  } finally {
    page.close();
  }
});

test('the outbox rows and badge have styles (CSS, checked as text)', () => {
  const styles = readFileSync(path.join(WEB_DIR, 'styles.css'), 'utf8');
  for (const selector of ['.alert-outbox-list', '.alert-outbox-row', '.settings-tab-badge']) {
    assert.ok(styles.includes(selector), `${selector} needs a style rule`);
  }
});
