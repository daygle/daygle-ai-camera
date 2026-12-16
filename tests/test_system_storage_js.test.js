// The Storage card on the System page (web/system.js + web/system.html),
// driven through the real page: the byte formatting, the meter levels, the
// summary sentence, the rendered card and its once-a-minute poll.
//
// Run with:
//   node --test tests/test_system_storage_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const GIB = 1024 ** 3;

const STORAGE = {
  volumes: [{ total_bytes: 100 * GIB, used_bytes: 90 * GIB, free_bytes: 10 * GIB, percent: 90, holds: ['recordings', 'database'] }],
  usage: { recordings_bytes: 80 * GIB, snapshots_bytes: 2 * GIB, events_bytes: 0, database_bytes: 50 * 1024 ** 2 },
  retention: { max_storage_bytes: 100 * GIB, retention_days: 30, auto_purge_enabled: true },
};

function holdIntervals(window) {
  window.intervals = [];
  window.setInterval = (fn, ms) => { window.intervals.push({ fn, ms }); return window.intervals.length; };
  window.clearInterval = () => {};
}

function systemPage(storage = STORAGE) {
  return loadPage('system.html', {
    url: 'http://camera.test/system',
    beforeScripts: holdIntervals,
    api: { 'GET /api/system/resources': {}, 'GET /api/system/storage': storage },
  });
}

test('bytes read in binary units like the RAM card', async () => {
  const page = await systemPage();
  try {
    const { formatBytes } = page.window;
    assert.equal(formatBytes(512), '512 B');
    assert.equal(formatBytes(1.5 * 1024 ** 2), '1.5 MB');
    assert.equal(formatBytes(250 * GIB), '250 GB');
    assert.equal(formatBytes(2 * 1024 ** 4), '2.0 TB');
    assert.equal(formatBytes(undefined), '-');
  } finally {
    page.close();
  }
});

test('the summary compares recordings with the retention cap', async () => {
  const page = await systemPage({
    ...STORAGE,
    usage: { recordings_bytes: 1024 },
    retention: { max_storage_bytes: null, retention_days: 1, auto_purge_enabled: false },
  });
  try {
    assert.match(page.text('#storageCard'), /Recordings use 1\.0 KB, kept for 1 day, auto-purge is off\./);
    assert.equal(
      page.window.storageSummaryText({ usage: { recordings_bytes: 12 * GIB }, retention: { max_storage_bytes: 20 * GIB, retention_days: 14, auto_purge_enabled: true } }),
      'Recordings use 12 GB of the 20 GB limit, kept for 14 days.',
    );
  } finally {
    page.close();
  }
});

test('the card lists each disk once with what it holds, then per-kind usage', async () => {
  const page = await systemPage();
  try {
    const volume = page.$('#storageVolumes');
    assert.match(volume.textContent, /Recordings · Database/);
    assert.match(volume.textContent, /90 GB of 100 GB used · 10 GB free/);
    const fill = volume.querySelector('.storage-meter-fill');
    assert.equal(fill.className, 'storage-meter-fill is-warn', 'a disk meter warns at 85%');
    assert.equal(fill.style.width, '90%');
    const usage = [...page.$$('#storageUsage span')].map((span) => span.textContent);
    for (const label of ['Recordings', 'Snapshots', 'Events', 'Database']) assert.ok(usage.includes(label), label);
    assert.ok(page.$$('#storageUsage strong').some((value) => value.textContent === '50 MB'));
    assert.match(page.text('#storageCard'), /Recordings use 80 GB of the 100 GB limit, kept for 30 days\./);
  } finally {
    page.close();
  }
});

test('a disk meter warns from 85%, turns red at 95% and is plain below', async () => {
  for (const [percent, className] of [[95, 'storage-meter-fill is-danger'], [85, 'storage-meter-fill is-warn'], [50, 'storage-meter-fill']]) {
    const page = await systemPage({ ...STORAGE, volumes: [{ ...STORAGE.volumes[0], percent }] });
    try {
      assert.equal(page.$('#storageVolumes .storage-meter-fill').className.trim(), className);
    } finally {
      page.close();
    }
  }
});

test('storage is polled once a minute', async () => {
  const page = await systemPage();
  try {
    const storagePoll = page.window.intervals.find(({ ms }) => ms === 60000);
    assert.ok(storagePoll, 'a once-a-minute poll is started');
    const before = page.requestsTo('GET', '/api/system/storage').length;
    storagePoll.fn();
    await page.settle();
    assert.equal(page.requestsTo('GET', '/api/system/storage').length, before + 1);
  } finally {
    page.close();
  }
});
