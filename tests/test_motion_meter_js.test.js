// The live motion meter (web/live.js) and the zone editor's motion trigger
// (web/zone_rule_helpers.js), driven through the real pages.
//
// Each motion zone is reported as the share of ITS OWN pixels that changed,
// next to the trigger it was set to, so the bar and the setting use the same
// units. The editor sets one "trigger when X% of this area moves" value per
// zone, defaulting to Normal (2%) like the backend.
//
// Run with:
//   node --test tests/test_motion_meter_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CAMERAS = [{
  id: 'c1', name: 'Front', enabled: true,
  detection: { zones: [{ name: 'Driveway', points: [[0, 0], [1, 0], [1, 1]], object_rules: [{ label: 'motion', trigger_fraction: 0.02 }] }] },
}];

function livePage(status) {
  return loadPage('live.html', {
    url: 'http://camera.test/live?camera=c1',
    api: {
      'GET /api/config': { cameras: CAMERAS },
      'GET /api/cameras': { cameras: CAMERAS },
      'GET /api/live/detection-status': { detections: [], ...status },
    },
  });
}

function zonesPage() {
  return loadPage('zones.html', {
    url: 'http://camera.test/zones',
    api: { 'GET /api/config': { cameras: CAMERAS }, 'GET /api/cameras': { cameras: CAMERAS } },
  });
}

test('each motion zone gets a meter in its trigger\'s units, with the trigger mid-bar', async () => {
  const page = await livePage({
    motion_fraction: 0.01,
    motion_zones: [
      { zone_name: 'Driveway', fraction: 0.004, trigger: 0.02, state: 'moving', peak_fraction: 0.012, peak_window_seconds: 600 },
      { zone_name: 'Path', fraction: 0.03, trigger: 0.02, state: 'moving', above_trigger: true, checks_seen: 1, checks_needed: 2 },
    ],
  });
  try {
    const zones = page.$('#liveMotionZones');
    assert.equal(zones.hidden, false);
    assert.equal(page.$('#liveMotionFrame').hidden, true, 'the whole-frame bar gives way to the zone meters');
    const [driveway, path] = [...zones.children];
    assert.match(driveway.textContent, /Driveway/);
    assert.match(driveway.textContent, /0\.4% Moving · Triggers at 2%/);
    assert.match(driveway.textContent, /Highest in the Last 10 Minutes: 1\.2%/);
    // 0.4% of a 4% full scale (twice the trigger) is a 10% bar.
    assert.equal(driveway.querySelector('.motion-bar').style.width, '10%');
    assert.equal(driveway.querySelector('.motion-trigger-tick').style.left, '50%');
    // Above its trigger but still confirming: says which check it is on.
    assert.match(path.textContent, /Check 1 of 2/);
    assert.equal(path.querySelector('.motion-bar').style.width, '75%');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('a triggered zone caps its bar and the lane reads the loudest zone', async () => {
  const page = await livePage({
    motion_zones: [
      { zone_name: 'Driveway', fraction: 0.001, trigger: 0.02, state: 'quiet' },
      { zone_name: 'Path', fraction: 0.05, trigger: 0.02, state: 'triggered' },
    ],
  });
  try {
    const path = page.$('#liveMotionZones').children[1];
    assert.match(path.textContent, /Triggered/);
    assert.equal(path.querySelector('.motion-bar').style.width, '100%');
    assert.match(page.text('#liveMotionState'), /Triggered/);
  } finally {
    page.close();
  }
});

test('a lone zone leaves its state to the lane badge; several zones each show theirs', async () => {
  const zone = (zone_name, state) => ({ zone_name, fraction: 0, trigger: 0.02, state });
  const badges = async (motion_zones) => {
    const page = await livePage({ motion_zones });
    try {
      assert.deepEqual(page.errors, []);
      return [page.text('#liveMotionState'), ...page.$$('#liveMotionZones .sense-badge').map((badge) => badge.textContent)];
    } finally {
      page.close();
    }
  };
  assert.deepEqual(await badges([zone('Driveway', 'quiet')]), ['Quiet']);
  assert.deepEqual(await badges([zone('Driveway', 'triggered')]), ['Triggered']);
  assert.deepEqual(await badges([zone('Driveway', 'quiet'), zone('Path', 'moving')]), ['Moving', 'Quiet', 'Moving']);
});

test('without motion zones the lane shows the whole-frame share', async () => {
  const page = await livePage({ motion_fraction: 0.0135 });
  try {
    assert.equal(page.$('#liveMotionZones').hidden, true);
    assert.equal(page.$('#liveMotionFrame').hidden, false);
    assert.equal(page.text('#liveMotionValue'), '1.4%');
    // The old frame-wide trigger tick compared mismatched units.
    assert.equal(page.$('#liveMotionTriggerTick'), null);
  } finally {
    page.close();
  }
});

test('shares read as plain percentages', async () => {
  const page = await livePage({});
  try {
    const format = page.window.formatMotionShare;
    assert.deepEqual([0, 0.0004, 0.004, 0.02, 0.0135, 0.125].map((share) => format(share)),
      ['0%', '<0.1%', '0.4%', '2%', '1.4%', '13%']);
    const overall = (states) => page.window.overallMotionZoneState(states.map((state) => ({ state })));
    assert.equal(overall(['quiet', 'moving']), 'moving');
    assert.equal(overall(['moving', 'triggered']), 'triggered');
    assert.equal(overall(['quiet']), 'quiet');
  } finally {
    page.close();
  }
});

test('a zone uses its stored trigger, else the Normal default; setting one opens the confidence window', async () => {
  const page = await zonesPage();
  try {
    const w = page.window;
    assert.equal(w.effectiveMotionTrigger({ label: 'motion', trigger_fraction: 0.04 }), 0.04);
    assert.equal(w.effectiveMotionTrigger({ label: 'motion', min_confidence: 0.45 }), 0.02);
    assert.equal(w.effectiveMotionTrigger(null), 0.02);
    assert.equal(w.motionTriggerPreset(0.02).label, 'Normal');

    const rule = { label: 'motion', min_confidence: 0.6, max_confidence: 0.9, confirm_cycles: 3 };
    w.setMotionTrigger(rule, 0.04);
    assert.deepEqual({ ...rule }, { label: 'motion', min_confidence: 0, max_confidence: 1, confirm_cycles: 3, trigger_fraction: 0.04 });
    w.setMotionTrigger(rule, 9);
    assert.equal(rule.trigger_fraction, 0.5, 'clamped to the backend maximum');

    // Must-last checks clamp to 1-5 and default to 2.
    assert.deepEqual([{}, { confirm_cycles: 0 }, { confirm_cycles: 12 }].map((r) => w.motionConfirmCycles(r)), [2, 1, 5]);
  } finally {
    page.close();
  }
});

test('the zones editor leaves live movement to the Live page', async () => {
  const page = await zonesPage();
  try {
    await page.settle();
    assert.ok(page.$$('#zoneList input').some((input) => input.value === 'Driveway'), 'the editor rendered the motion zone');
    assert.equal(page.$('.zone-motion-meter-row, .motion-zone-meter'), null, 'no per-zone meter in the editor');
    assert.equal(typeof page.window.updateZoneMotionMeters, 'undefined', 'no status-poll meter hook in the editor');
  } finally {
    page.close();
  }
});

test('the motion engine settings use plain names', async () => {
  const page = await loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
    },
  });
  try {
    const engine = page.$$('#liveSettingsForm summary').find((summary) => summary.textContent.trim() === 'Advanced Motion Engine');
    assert.ok(engine, 'the engine settings sit under Advanced Motion Engine');
    const text = page.$('#liveSettingsForm').textContent;
    assert.match(text, /Ignore Small Light Changes/);
    assert.doesNotMatch(text, /Motion Gate Fraction|Motion Scale Fraction|Motion Pixel Threshold/);
    assert.ok(page.$('[data-pixel-threshold-preset="motion_pixel_threshold"]'), 'the pixel threshold has presets');
  } finally {
    page.close();
  }
});

test('Alerts points motion policies at the Zones trigger instead of a confidence window', async () => {
  const cameras = [{
    ...CAMERAS[0],
    detection: { zones: [{ ...CAMERAS[0].detection.zones[0], object_rules: [{ label: 'motion' }, { label: 'person' }] }] },
  }];
  const page = await loadPage('alerts.html', {
    url: 'http://camera.test/alerts',
    api: {
      'GET /api/cameras': { cameras },
      'GET /api/sound/classes': { classes: [] },
      'GET /api/persons': { persons: [] },
      'GET /api/settings/face-detection-rules': { rules: [] },
      'GET /api/users': [],
      'GET /api/settings/ai-verification/status': { configured: true, state: 'ok' },
    },
  });
  try {
    const settings = (index) => page.$(`#alert-policy-settings-${index}`);
    const labels = (index) => [...settings(index).querySelectorAll('label > span')].map((span) => span.textContent.trim());
    assert.ok(settings(0).querySelector('.alerts-motion-trigger-note'), 'motion explains where its trigger is set');
    assert.ok(!labels(0).includes('Maximum Confidence'));
    assert.ok(!labels(0).includes('Minimum Confidence'));
    assert.ok(labels(1).includes('Maximum Confidence'), 'an object policy keeps its maximum');
    assert.ok(!labels(1).includes('Minimum Confidence'), 'the minimum is set per zone on the Zones page');
    assert.equal(settings(1).querySelector('.alerts-motion-trigger-note'), null);
  } finally {
    page.close();
  }
});
