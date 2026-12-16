// The Zones editor's ignore areas (web/zone_canvas_markup.js and
// web/zone_row_bindings.js), driven through the real page: which spots still
// fall inside their zone, the boxes drawn on the canvas and the removable
// list under the zone row.
//
// Run with:
//   node --test tests/test_zone_ignore_areas_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const ZONE = {
  name: 'Yard',
  points: [{ x: 0, y: 0 }, { x: 0.5, y: 0 }, { x: 0.5, y: 1 }, { x: 0, y: 1 }],
  object_rules: [],
  ignore_areas: [
    // Straddles the zone's right edge (0.5) with its centre inside.
    { label: 'dog', x: 0.42, y: 0.6, width: 0.12, height: 0.2 },
    { label: 'dog', x: 0.7, y: 0.6, width: 0.1, height: 0.2 },
  ],
};

function zonesPage(zones = [ZONE]) {
  const cameras = [{ id: 'c1', name: 'Front', enabled: true, detection: { zones: JSON.parse(JSON.stringify(zones)) } }];
  return loadPage('zones.html', {
    url: 'http://camera.test/zones',
    api: {
      'GET /api/config': { cameras },
      'GET /api/cameras': { cameras },
      'PUT /api/cameras/c1': (req) => req.body,
    },
  });
}

test('spots are drawn where they sit; one outside its zone (by its centre) is flagged', async () => {
  const page = await zonesPage();
  try {
    const boxes = page.$$('.zone-ignore-area');
    assert.equal(boxes.length, 2);
    assert.deepEqual(boxes.map((box) => box.classList.contains('is-stale')), [false, true]);
    assert.equal(boxes[0].getAttribute('style'), 'left:42%;top:60%;width:12%;height:20%');
    assert.ok(boxes.every((box) => !box.classList.contains('selected')), 'nothing selected yet');
  } finally {
    page.close();
  }
});

test('each spot is listed with a remove button, and removing one saves without it', async () => {
  const page = await zonesPage();
  try {
    const chips = page.$$('.zone-ignore-chip');
    assert.deepEqual(chips.map((chip) => chip.querySelector('[data-remove-ignore-area]').dataset.removeIgnoreArea), ['0:0', '0:1']);
    assert.match(chips[1].textContent, /Dog · outside area/);
    assert.doesNotMatch(chips[0].textContent, /outside area/);

    page.click('[data-remove-ignore-area="0:1"]');
    await page.settle();
    // Removing selects the zone, whose spots are then drawn selected.
    assert.ok(page.$('.zone-ignore-area').classList.contains('selected'));
    assert.equal(page.$$('.zone-ignore-chip').length, 1);
    page.click('[data-save-zone="0"]');
    await page.settle();
    const [saved] = page.requestsTo('PUT', '/api/cameras/c1').at(-1).body.detection.zones;
    assert.deepEqual(saved.ignore_areas.map((area) => area.x), [0.42]);
  } finally {
    page.close();
  }
});

test('removing the last spot drops the list entirely', async () => {
  const page = await zonesPage([{ ...ZONE, ignore_areas: [ZONE.ignore_areas[0]] }]);
  try {
    page.click('[data-remove-ignore-area="0:0"]');
    await page.settle();
    assert.equal(page.$$('.zone-ignore-chip').length, 0);
    page.click('[data-save-zone="0"]');
    await page.settle();
    const [saved] = page.requestsTo('PUT', '/api/cameras/c1').at(-1).body.detection.zones;
    assert.equal('ignore_areas' in saved, false);
  } finally {
    page.close();
  }
});
