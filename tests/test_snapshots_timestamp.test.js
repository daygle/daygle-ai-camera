// The snapshots gallery, driven through the real page.
//
// Snapshots match the events/recordings pages by showing a relative value
// (for example, "1h ago") and the full user-formatted date/time below it. A
// gallery load superseded by a newer one is discarded when it lands late.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const snapshot = (id, createdAt) => ({ id, camera_id: 'c1', camera_name: 'Front', label: 'person', created_at: createdAt });

function snapshotsPage(snapshots) {
  return loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    api: {
      'GET /api/cameras': { cameras: [{ id: 'c1', name: 'Front' }] },
      'GET /api/library/facets': {},
      'GET /api/snapshots': snapshots,
    },
  });
}

test('snapshots show relative and absolute event timestamps', async () => {
  const createdAt = new Date(Date.now() - 2 * 60 * 60 * 1000).toISOString();
  const page = await snapshotsPage({ items: [snapshot(7, createdAt)] });
  try {
    const when = page.$('[data-snapshot-row="7"] .snapshot-when');
    assert.ok(when, 'the row has a timestamp');
    assert.equal(when.querySelector('.activity-item-when-relative').textContent.trim(), page.window.timeAgo(createdAt));
    assert.match(when.querySelector('.activity-item-when-relative').textContent.trim(), /2h ago/);
    assert.equal(when.querySelector('.activity-item-when-absolute').textContent.trim(), page.window.formatDate(createdAt));
  } finally {
    page.close();
  }
});

test('a gallery load superseded by a newer one is discarded', async () => {
  let release;
  const late = new Promise((resolve) => { release = resolve; });
  let calls = 0;
  const page = await snapshotsPage(() => {
    calls += 1;
    return calls === 1 ? late : { items: [snapshot(2, new Date().toISOString())] };
  });
  try {
    // A newer query (Oldest First) supersedes the first load before it lands.
    const sort = page.$$('select').find((select) => [...select.options].some((option) => option.value === 'oldest'));
    page.input(sort, 'oldest', 'change');
    await page.settle();
    assert.match(page.requestsTo('GET', '/api/snapshots').at(-1).url, /sort=oldest/);
    assert.ok(page.$('[data-snapshot-row="2"]'));
    release({ items: [snapshot(1, new Date().toISOString())] });
    await page.settle();
    assert.equal(page.$('[data-snapshot-row="1"]'), null, 'the older load does not overwrite the newer one');
    assert.ok(page.$('[data-snapshot-row="2"]'));
  } finally {
    page.close();
  }
});

test('a filter refresh cancels a pending gallery render before showing No Snapshots', async () => {
  const frames = [];
  const initial = Array.from({ length: 100 }, (_, index) => snapshot(
    index + 1,
    new Date(Date.now() - index * 1000).toISOString(),
  ));
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    beforeScripts(window) {
      window.requestAnimationFrame = (callback) => {
        frames.push(callback);
        return frames.length;
      };
      window.cancelAnimationFrame = (id) => {
        if (id > 0) frames[id - 1] = null;
      };
    },
    api: {
      'GET /api/cameras': { cameras: [{ id: 'c1', name: 'Front' }] },
      'GET /api/library/facets': {},
      'GET /api/snapshots': { items: initial },
    },
  });
  try {
    assert.ok(page.$('[data-snapshot-row="1"]'));
    assert.equal(page.$('[data-snapshot-row="100"]'), null, 'later rows wait for the pending frame');
    assert.ok(frames.length > 0, 'a deferred render frame is pending');

    page.route('GET /api/snapshots', { items: [] });
    await page.window.loadSnapshots();
    await page.settle();
    assert.match(page.text('#snapshotGallery'), /No Snapshots Match the Current Filters/);

    for (const frame of frames.splice(0)) frame?.();
    await page.settle();
    assert.equal(page.$$('[data-snapshot-row]').length, 0, 'the stale render must not append cards');
    assert.match(page.text('#snapshotGallery'), /No Snapshots Match the Current Filters/);
  } finally {
    page.close();
  }
});

test('replacing the gallery unobserves the removed snapshot images', async () => {
  const observed = [];
  const unobserved = [];
  let calls = 0;
  const page = await loadPage('snapshots.html', {
    url: 'http://camera.test/snapshots',
    beforeScripts(window) {
      // jsdom does not implement IntersectionObserver; this fake makes the
      // media lifecycle's observe/unobserve calls visible.
      window.IntersectionObserver = class {
        observe(target) { observed.push(target); }
        unobserve(target) { unobserved.push(target); }
        disconnect() {}
      };
    },
    api: {
      'GET /api/cameras': { cameras: [{ id: 'c1', name: 'Front' }] },
      'GET /api/library/facets': {},
      'GET /api/snapshots': () => {
        calls += 1;
        return { items: calls === 1 ? [snapshot(7, new Date().toISOString())] : [] };
      },
    },
  });
  try {
    const img = page.$('#snapshotGallery img.lazy-media');
    assert.ok(img, 'the snapshot image is rendered');
    assert.ok(observed.includes(img), 'the rendered snapshot image is observed');

    // A direct gallery replacement (loading state, then empty result) must
    // release the old image instead of leaving it attached to the observer.
    await page.window.loadSnapshots();
    await page.settle();
    assert.ok(unobserved.includes(img), 'the removed snapshot image is unobserved');
    assert.equal(page.$('#snapshotGallery img.lazy-media'), null);
  } finally {
    page.close();
  }
});

test('reclassified snapshots use current labels and fresh image URLs', async () => {
  const person = { label: 'person', confidence: 0.82, ai_status: 'confirmed' };
  const duplicate = { label: 'person', confidence: 0.77, ai_status: 'reclassified', original_label: 'cat' };
  const page = await snapshotsPage({ items: [{
    ...snapshot(7, new Date().toISOString()),
    detections: [person, duplicate],
    snapshot_detections: [person],
  }] });
  try {
    const preview = page.$('[data-snapshot-row="7"] .snapshot-row-thumb');
    assert.equal(preview.getAttribute('href'), '/api/events/7/snapshot?labels=current');
    assert.equal(preview.querySelector('img').getAttribute('src'), '/api/events/7/snapshot?thumb=1&labels=current');
    assert.equal(page.$('.activity-item-action-snapshot').getAttribute('href'), preview.getAttribute('href'));
    assert.match(page.$('[data-snapshot-row="7"]').textContent, /Person\s*·\s*82%/);
    assert.doesNotMatch(page.$('[data-snapshot-row="7"]').textContent, /77%/);
  } finally {
    page.close();
  }
});
