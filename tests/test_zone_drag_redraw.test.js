// Dragging a zone on the Zones page updates only the dragged overlay elements.
// It must not rebuild the zone list or the rule cards on every pointermove.
//
// Run with:
//   node --test tests/test_zone_drag_redraw.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const ZONE = {
  name: 'Yard',
  // Full frame initially; dragging a corner changes the badge to Polygon.
  points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }, { x: 0, y: 1 }],
  object_rules: [],
  ignore_areas: [{ label: 'dog', x: 0.1, y: 0.1, width: 0.2, height: 0.2 }],
  tripwire: {
    enabled: true,
    name: 'Tripwire',
    a: { x: 0.2, y: 0.5 },
    b: { x: 0.8, y: 0.5 },
    direction: 'both',
  },
};

function zonesPage() {
  const cameras = [{
    id: 'c1',
    name: 'Front',
    enabled: true,
    detection: { zones: [JSON.parse(JSON.stringify(ZONE))] },
  }];
  return loadPage('zones.html', {
    url: 'http://camera.test/zones',
    api: {
      'GET /api/config': { cameras },
      'GET /api/cameras': { cameras },
      'PUT /api/cameras/c1': (req) => req.body,
    },
  });
}

function stageOverlay(page) {
  const overlay = page.$('#zoneOverlay');
  overlay.getBoundingClientRect = () => ({ left: 0, top: 0, width: 100, height: 100 });
  overlay.setPointerCapture = () => {};
  return overlay;
}

function sendPointer(page, target, type, clientX, clientY) {
  target.dispatchEvent(new page.window.MouseEvent(type, {
    bubbles: true,
    cancelable: true,
    clientX,
    clientY,
    button: 0,
  }));
}

test('dragging a corner updates the overlay in place without rebuilding the zone list or rules', async () => {
  const page = await zonesPage();
  try {
    stageOverlay(page);
    page.click('[data-select-zone="0"]');
    const row = page.$('.zone-row');
    const rulesCard = page.$('[data-zone-rules-for="0"]');
    const handle = page.$('.zone-point-handle[data-zone-index="0"][data-point-index="0"]');
    const addHandle = page.$('[data-add-point="0:0"]');

    sendPointer(page, handle, 'pointerdown', 0, 0);
    sendPointer(page, handle, 'pointermove', 25, 50);

    assert.equal(page.$('.zone-row'), row, 'pointermove must not rebuild the zone list');
    assert.equal(page.$('[data-zone-rules-for="0"]'), rulesCard, 'pointermove must not rebuild the rule cards');
    assert.equal(handle.isConnected, true, 'the dragged handle must stay in the overlay');
    assert.equal(handle.style.left, '25%');
    assert.equal(handle.style.top, '50%');
    const polygon = page.$('.monitor-zone-polygon[data-zone-index="0"] polygon');
    assert.match(polygon.getAttribute('points'), /^25,50 /);
    assert.equal(addHandle.isConnected, true, 'the add-point handle must stay in the overlay');
    assert.equal(addHandle.style.left, '62.5%');
    assert.equal(addHandle.style.top, '25%');
    const label = page.$('.zone-label[data-zone-index="0"]');
    assert.equal(label.querySelector('.zone-shape-badge').textContent, 'Poly');

    sendPointer(page, handle, 'pointerup', 25, 50);
    await page.settle();
    assert.match(
      page.$('.monitor-zone-polygon[data-zone-index="0"] polygon').getAttribute('points'),
      /^25,50 /,
    );
    assert.ok(page.$('.zone-row').classList.contains('selected'));
    assert.match(page.$('#liveStatus').textContent, /Unsaved changes/);
  } finally {
    page.close();
  }
});

test('dragging tripwire endpoints onto each other clears the old line before pointerup', async () => {
  const page = await zonesPage();
  try {
    stageOverlay(page);
    page.click('[data-select-zone="0"]');
    const handle = page.$('.tripwire-handle[data-tripwire-index="0"][data-tripwire-end="a"]');

    sendPointer(page, handle, 'pointerdown', 20, 50);
    sendPointer(page, handle, 'pointermove', 80, 50);

    const wireSvg = page.$('.monitor-tripwire[data-zone-index="0"]');
    assert.ok(wireSvg, 'the tripwire overlay stays in place during the drag');
    assert.equal(wireSvg.querySelector('line'), null, 'the old line must clear when endpoints overlap');
    assert.equal(wireSvg.querySelectorAll('polyline').length, 0, 'the old arrows must clear too');

    sendPointer(page, handle, 'pointerup', 80, 50);
    await page.settle();
    assert.equal(page.$('.monitor-tripwire[data-zone-index="0"]'), null);
  } finally {
    page.close();
  }
});

test('dragging a tripwire endpoint updates its line in place without rebuilding the zone list', async () => {
  const page = await zonesPage();
  try {
    stageOverlay(page);
    page.click('[data-select-zone="0"]');
    const row = page.$('.zone-row');
    const handle = page.$('.tripwire-handle[data-tripwire-index="0"][data-tripwire-end="a"]');

    sendPointer(page, handle, 'pointerdown', 20, 50);
    sendPointer(page, handle, 'pointermove', 25, 75);

    assert.equal(page.$('.zone-row'), row, 'pointermove must not rebuild the zone list');
    assert.equal(handle.isConnected, true, 'the dragged tripwire handle must stay in the overlay');
    assert.equal(handle.style.left, '25%');
    assert.equal(handle.style.top, '75%');
    const line = page.$('.monitor-tripwire[data-zone-index="0"] line');
    assert.equal(line.getAttribute('x1'), '25');
    assert.equal(line.getAttribute('y1'), '75');

    sendPointer(page, handle, 'pointerup', 25, 75);
    await page.settle();
    assert.equal(
      page.$('.monitor-tripwire[data-zone-index="0"] line').getAttribute('y1'),
      '75',
    );
  } finally {
    page.close();
  }
});
