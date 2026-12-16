// AI alert verification in the UI: the Events verdict badge (web/events.js)
// and the Alerts page warning when AI Verify is on but the model is failing
// (web/alerts.js).
//
// Run with:
//   node --test tests/test_ai_verification_ui.test.js

import { test, after } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { loadPage, WEB_DIR } from './helpers/page.mjs';

// The badge helpers are pure functions of the event, so one loaded Events
// page serves every badge test.
const eventsPage = await loadPage('events.html', {
  url: 'http://camera.test/events',
  api: { 'GET /api/cameras': { cameras: [] }, 'GET /api/library/facets': {}, 'GET /api/events': { items: [] } },
});
after(() => eventsPage.close());
const verdictBadge = (event) => eventsPage.window.aiVerificationBadge(event);
const badge = (record) => verdictBadge({ metadata: { ai_verification: record } });

test('verified, filtered and unverified verdicts each get a badge with a tappable reason', () => {
  const verified = badge({ status: 'confirmed', labels: { person: { present: true, reason: 'man at door' } } });
  assert.match(verified, /detection-ai-verified">🤖 Verified/);
  assert.match(verified, /class="info-tip ai-verdict-tip"[^>]*tabindex="0"/);
  assert.match(verified, /person: confirmed - man at door/);

  const filtered = badge({ status: 'filtered', delivered: false,
    labels: { person: { present: false, reason: 'a shadow', instead: 'owl' } } });
  assert.match(filtered, /🤖 Filtered/);
  assert.match(filtered, /Notification not sent/);
  assert.match(filtered, /looks like an owl/);

  for (const record of [
    { status: 'unsure', labels: { person: { present: null, unsure: true, reason: 'too dark' } } },
    { status: 'error', labels: { person: { present: null, error: 'model did not answer within 20s' } } },
    { status: 'skipped', reason: 'Verification queue backlog; delivered unverified.' },
  ]) {
    const html = badge(record);
    assert.match(html, /detection-ai-unverified">🤖 Unverified/, record.status);
  }
  assert.match(badge({ status: 'unsure', labels: { person: { unsure: true, reason: 'too dark' } } }), /person: unsure - too dark/);
  assert.equal(badge(undefined), '');
  assert.equal(badge({ status: 'something-new' }), '');
});

test('a plain Verified badge is left out when every object already shows the AI tick', () => {
  const record = { status: 'confirmed', labels: { person: { present: true } } };
  const html = (detections) => verdictBadge({ detections, metadata: { ai_verification: record } });
  assert.equal(html([{ label: 'person', ai_status: 'confirmed' }, { label: 'motion' }]), '');
  assert.equal(html([{ label: 'cat', ai_status: 'reclassified' }]), '');
  // An object without a verdict (an older event) keeps the badge.
  assert.match(html([{ label: 'person', ai_status: 'confirmed' }, { label: 'car' }]), /🤖 Verified/);
  assert.match(html([]), /🤖 Verified/);
  // Filtered always shows: it explains the notification.
  const filtered = verdictBadge({
    detections: [{ label: 'person', ai_status: 'rejected' }],
    metadata: { ai_verification: { status: 'filtered', delivered: false } },
  });
  assert.match(filtered, /🤖 Filtered/);
});

test('the unverified badge has a style in both themes', () => {
  // Theme styles: CSS, kept as text.
  const css = readFileSync(path.join(WEB_DIR, 'styles.css'), 'utf8');
  assert.match(css, /:root\.light \.detection\.detection-ai-unverified/);
  assert.match(css, /\n\.detection\.detection-ai-unverified/);
  // The light verified style is scoped to the light theme so it is not
  // overridden by (or overriding) the dark one.
  assert.match(css, /:root\.light \.detection\.detection-ai-verified/);
});

const zone = (name, rules) => ({ name, points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }], object_rules: rules });

function alertsPage(zones, aiStatus = { configured: true, state: 'ok' }) {
  const cameras = [{ id: 'c1', name: 'Front', enabled: true, detection: { zones } }];
  return loadPage('alerts.html', {
    url: 'http://camera.test/alerts',
    api: {
      'GET /api/cameras': { cameras },
      'PUT /api/cameras': (req) => ({ cameras: req.body.cameras }),
      'GET /api/sound/classes': { classes: [] },
      'GET /api/persons': { persons: [] },
      'GET /api/settings/face-detection-rules': { rules: [] },
      'PUT /api/settings/face-detection-rules': { rules: [] },
      'GET /api/users': [],
      'GET /api/settings/ai-verification/status': aiStatus,
    },
  });
}

test('Alerts warns when AI Verify is on but the model is failing or not set up', async () => {
  const warning = async (rules, status) => {
    const page = await alertsPage([zone('Drive', rules)], status);
    try {
      const el = page.$('[data-ai-warning]');
      return el.hidden ? '' : el.textContent;
    } finally {
      page.close();
    }
  };
  const on = [{ label: 'person', ai_verify: true }];
  assert.match(await warning(on, { configured: true, state: 'error', last_error: 'model server unreachable' }), /failing \(model server unreachable\)/);
  assert.match(await warning(on, { configured: false, state: 'unknown' }), /no AI model is set up/);
  assert.equal(await warning(on, { configured: true, state: 'ok' }), '');
  assert.equal(await warning(on, { configured: true, state: 'unknown' }), '');
  assert.equal(await warning([{ label: 'person', ai_verify: false }], { configured: true, state: 'error' }), '');
  assert.equal(await warning([{ label: 'motion', ai_verify: true }], { configured: true, state: 'error' }), '');
});

test('Apply AI Verify to All Zones copies the setting to the same object in the other zones', async () => {
  const page = await alertsPage([
    // A second person policy in the source zone is not another zone's.
    zone('Drive', [{ label: 'person', ai_verify: true, ai_verify_skip_above: 0.85 }, { label: 'car', ai_verify: false }, { label: 'person', ai_verify: false }]),
    zone('Gate', [{ label: 'Person', ai_verify: false, ai_verify_skip_above: 1 }, { label: 'car', ai_verify: false }]),
    zone('Yard', [{ label: 'dog', ai_verify: false }]),
    zone('Path', [{ label: 'person', ai_verify: false }]),
  ]);
  try {
    page.click('[data-apply-ai-verify="0"]');
    assert.deepEqual(page.toasts().at(-1), {
      text: 'AI Verify (On, skip above 0.85) applied to Person in 2 other zones. Click Save to keep it.', error: false,
    });
    page.click('#saveAlertsBtn');
    await page.settle();
    assert.equal(page.toasts().at(-1).text, 'Alert policies saved.');
    const zones = page.requestsTo('PUT', '/api/cameras').at(-1).body.cameras[0].detection.zones;
    assert.equal(zones[1].object_rules[0].ai_verify, true);
    assert.equal(zones[1].object_rules[0].ai_verify_skip_above, 0.85);
    assert.equal(zones[3].object_rules[0].ai_verify, true);
    assert.equal(zones[1].object_rules[1].ai_verify, false, 'other objects are untouched');
    assert.equal(zones[2].object_rules.length, 1, 'a zone without the object gets no new policy');
    assert.equal(zones[0].object_rules[2].ai_verify, false, 'the source zone is left alone');

    page.click('[data-apply-ai-verify="1"]');
    assert.equal(page.toasts().at(-1).text, 'AI Verify (Off) applied to Car in 1 other zone. Click Save to keep it.');
  } finally {
    page.close();
  }
});

// Save rebuilds every rule object and may replace the cameras before a later
// request fails. The policy list must be redrawn either way, or its controls
// keep editing rule objects that the next Save never sends.
for (const failing of ['PUT /api/cameras', 'PUT /api/settings/face-detection-rules']) {
  test(`an edit after a failed save (${failing}) is kept by the next one`, async () => {
    const page = await alertsPage([
      zone('Drive', [{ label: 'person', ai_verify: true }, { label: 'car' }]),
      zone('Gate', [{ label: 'car' }]),
    ]);
    try {
      page.route(failing, { status: 500, body: { detail: 'Save failed' } });
      page.click('#saveAlertsBtn');
      await page.settle();
      assert.deepEqual(page.toasts().at(-1), { text: 'Save failed', error: true });

      page.input('#alert-policy-settings-0 [data-field="ai_verify_skip_above"]', '0.5', 'change');
      page.click('[data-apply-ai-verify="1"]');
      assert.equal(page.toasts().at(-1).text, 'AI Verify (Off) applied to Car in 1 other zone. Click Save to keep it.',
        'the source zone is not counted as another zone');

      page.route(failing, failing === 'PUT /api/cameras' ? (req) => ({ cameras: req.body.cameras }) : { rules: [] });
      page.click('#saveAlertsBtn');
      await page.settle();
      assert.equal(page.toasts().at(-1).text, 'Alert policies saved.');
      const [drive] = page.requestsTo('PUT', '/api/cameras').at(-1).body.cameras[0].detection.zones;
      assert.equal(Number(drive.object_rules[0].ai_verify_skip_above), 0.5, 'the edit made after the failure is saved');
    } finally {
      page.close();
    }
  });
}
