// Settings → Maintenance → Automatic Backups, driven through the real page.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const URL = '/api/settings/system/backup-schedule';
const SETTINGS = { enabled: false, drive: '', contents: 'database', frequency: 'daily', weekday: 6, time: '03:00', keep: 7 };
const DRIVES = [
  { path: '/mnt/usb', free_bytes: 1.5 * 1024 ** 4, total_bytes: 2 * 1024 ** 4, problems: { database: '', full: '' } },
  { path: '/mnt/video', free_bytes: 50 * 1024 ** 3, total_bytes: 1024 ** 4,
    problems: { database: '', full: 'This is the disk your recordings are already on.' } },
];

function backupPage({ settings = {}, status = { running: false }, drives = DRIVES, api = {} } = {}) {
  return loadPage('settings.html', {
    url: 'http://camera.test/settings',
    api: {
      'GET /api/settings/system': { live: {}, recording: {}, storage: {}, auth: {} },
      'GET /api/settings/alert-email': {},
      'GET /api/settings/alert-push': {},
      'GET /api/settings/camera-offline': {},
      [`GET ${URL}`]: { settings: { ...SETTINGS, ...settings }, status, drives },
      [`PUT ${URL}`]: (req) => ({ settings: req.body, status: { running: false } }),
      ...api,
    },
  });
}

const options = (page) => [...page.$('#backupScheduleForm').elements.drive.options];

test('lists the connected drives and sends typed settings', async () => {
  const page = await backupPage();
  try {
    const form = page.$('#backupScheduleForm');
    assert.deepEqual(options(page).map((o) => o.textContent), ['Choose a Drive', '/mnt/usb - 1.5 TB Free', '/mnt/video - 50 GB Free']);
    assert.equal(page.$('#backupNowBtn').disabled, true);
    form.elements.enabled.value = 'true';
    form.elements.drive.value = '/mnt/usb';
    form.dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
    await page.settle();
    const [put] = page.requestsTo('PUT', URL);
    assert.deepEqual({ ...put.body }, { ...SETTINGS, enabled: true, drive: '/mnt/usb' });
    assert.equal(page.$('#backupNowBtn').disabled, false);
  } finally {
    page.close();
  }
});

test('the disk holding the recordings cannot take a full backup', async () => {
  const page = await backupPage();
  try {
    const form = page.$('#backupScheduleForm');
    const video = () => options(page).find((o) => o.value === '/mnt/video');
    assert.equal(video().disabled, false);
    form.elements.contents.value = 'full';
    form.elements.contents.dispatchEvent(new page.window.Event('change', { bubbles: true }));
    assert.equal(video().disabled, true);
    assert.match(page.$('#backupDriveHelp').textContent, /recordings are already on/);
  } finally {
    page.close();
  }
});

test('an unplugged drive stays selected, and the failure is shown as text', async () => {
  const page = await backupPage({
    settings: { enabled: true, drive: '/mnt/gone' },
    status: { running: false, error: 'The backup drive <b>/mnt/gone</b> is not connected.', last_failure: '2026-01-02T03:00:00Z' },
  });
  try {
    assert.equal(page.$('#backupScheduleForm').elements.drive.value, '/mnt/gone');
    assert.match(options(page)[1].textContent, /Not Connected/);
    const panel = page.$('#backupScheduleStatus');
    assert.equal(panel.hidden, false);
    assert.ok(panel.classList.contains('status-error'));
    assert.match(panel.textContent, /<b>\/mnt\/gone<\/b> is not connected/);
  } finally {
    page.close();
  }
});

test('without another drive it says how to add one', async () => {
  const page = await backupPage({ drives: [] });
  try {
    assert.match(page.$('#backupDriveHelp').textContent, /No other drive was found/);
  } finally {
    page.close();
  }
});

test('Back Up Now shows the running backup', async () => {
  const page = await backupPage({
    settings: { drive: '/mnt/usb' },
    api: { [`POST ${URL}/run`]: { status: { running: true } } },
  });
  try {
    page.$('#backupNowBtn').click();
    await page.settle();
    assert.match(page.$('#backupScheduleStatus').textContent, /being made/);
    assert.equal(page.$('#backupNowBtn').disabled, true);
  } finally {
    page.close();
  }
});
