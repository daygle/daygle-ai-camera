// The Connector Version card on the Settings page (Settings → Network &
// Access), driven through the real page.
//
// The card's Check and Update buttons call endpoints a reverse proxy can refuse
// before the app ever sees the request - a 403 when the proxy rewrites Host
// without X-Forwarded-Host, or a dropped connection / 5xx. No status comes
// back, so the page itself must render the failure; without that the card
// keeps its old text and the click looks like it did nothing.
//
// Run with:
//   node --test tests/test_settings_connector_card_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CONNECTOR = '/api/settings/system/cloudflare-tunnel/connector';
const KNOWN = { installed_version: '2025.1.0', latest_version: '2025.2.0', update_available: true, can_update: true };
const refused = (detail) => ({ status: 403, body: { detail } });

// The update handler polls every 2 s for up to 10 minutes: run the poll delay
// at once and give the test a clock it can move forward.
function fastPolling(window) {
  const realSetTimeout = window.setTimeout.bind(window);
  window.setTimeout = (fn, delay, ...args) => realSetTimeout(fn, delay === 2000 ? 0 : delay, ...args);
  const realNow = window.Date.now.bind(window.Date);
  window.testClock = { offset: 0 };
  window.Date.now = () => realNow() + window.testClock.offset;
}

async function settingsPage(api, tab = '') {
  const page = await loadPage('settings.html', {
    url: `http://camera.test/settings${tab}`,
    beforeScripts: fastPolling,
    api: { [`GET ${CONNECTOR}`]: KNOWN, ...api },
  });
  page.card = () => ({
    state: page.text('#cloudflareConnectorState'),
    detail: page.text('#cloudflareConnectorDetail'),
    version: page.text('#cloudflareConnectorVersion'),
  });
  return page;
}

test('a known status renders the update offer', async () => {
  const page = await settingsPage();
  try {
    assert.deepEqual(page.card(), {
      state: 'Connector Update Available',
      detail: 'Installed 2025.1.0 → 2025.2.0.',
      version: 'Version: 2025.1.0 (latest 2025.2.0)',
    });
    assert.equal(page.$('#updateCloudflareConnectorBtn').style.display, '');
  } finally {
    page.close();
  }
});

const DUE = {
  installed_version: '2025.2.0', latest_version: null, update_available: null, can_update: false,
  unavailable_reason: 'Check for updates first.', check_due: true,
};
const NEWEST = { ...DUE, latest_version: '2025.2.0', update_available: false, can_update: true, unavailable_reason: null, check_due: false };

test('opening the Network tab checks for a newer release once, and other tabs do not', async () => {
  const page = await settingsPage({ [`GET ${CONNECTOR}`]: DUE, [`POST ${CONNECTOR}/check`]: NEWEST });
  try {
    assert.equal(page.requestsTo('POST', `${CONNECTOR}/check`).length, 0, 'nothing is asked while the tab is closed');
    page.click('#tab-network');
    assert.equal(page.card().state, 'Checking For Updates…');
    assert.equal(page.$('#checkCloudflareConnectorBtn').disabled, true);
    await page.settle();
    assert.deepEqual(page.card(), {
      state: 'Connector Up To Date',
      detail: 'Cloudflared 2025.2.0 is the newest release.',
      version: 'Version: 2025.2.0',
    });
    assert.equal(page.$('#checkCloudflareConnectorBtn').disabled, false);
    page.click('#tab-detection');
    page.click('#tab-network');
    await page.settle();
    assert.equal(page.requestsTo('POST', `${CONNECTOR}/check`).length, 1);
  } finally {
    page.close();
  }
});

test('a page loaded straight on the Network tab checks too, and a refused check is not repeated', async () => {
  const page = await settingsPage({ [`GET ${CONNECTOR}`]: DUE, [`POST ${CONNECTOR}/check`]: refused('Forbidden.') }, '#network');
  try {
    assert.deepEqual(page.card(), {
      state: 'Connector Check Failed',
      detail: 'The check did not run: Forbidden.',
      version: 'Version: 2025.2.0',
    });
    page.click('#tab-detection');
    page.click('#tab-network');
    await page.settle();
    assert.equal(page.requestsTo('POST', `${CONNECTOR}/check`).length, 1);
  } finally {
    page.close();
  }
});

test('a failed check gives its reason once', async () => {
  const error = 'Could not check GitHub for a newer cloudflared.';
  const page = await settingsPage({ [`GET ${CONNECTOR}`]: { ...DUE, check_due: false, error, unavailable_reason: error } });
  try {
    assert.equal(page.card().detail, error);
  } finally {
    page.close();
  }
});

test('a release newer than the one just installed is offered', async () => {
  const update = { ok: true, finished_at: 1, version: '2025.1.0' };
  const page = await settingsPage({ [`GET ${CONNECTOR}`]: { ...KNOWN, update } });
  try {
    assert.equal(page.card().state, 'Connector Update Available');
  } finally {
    page.close();
  }
});

test('a failed first read reports unknown status, not a failed check', async () => {
  const page = await settingsPage({ [`GET ${CONNECTOR}`]: refused('Forbidden by proxy.') });
  try {
    assert.deepEqual(page.card(), {
      state: 'Connector Status Unknown',
      detail: 'Could not read the connector version: Forbidden by proxy. Use Check Connector Updates to try again.',
      version: 'Version: unknown',
    });
    assert.ok(page.$('#cloudflareConnectorStatus').classList.contains('status-warning'));
  } finally {
    page.close();
  }
});

test('a refused Check is rendered on the card and keeps the known version', async () => {
  const page = await settingsPage({ [`POST ${CONNECTOR}/check`]: refused('Host header was rewritten') });
  try {
    page.click('#checkCloudflareConnectorBtn');
    await page.settle();
    assert.deepEqual(page.card(), {
      state: 'Connector Check Failed',
      detail: 'The check did not run: Host header was rewritten.',
      version: 'Version: 2025.1.0',
    });
    assert.ok(page.$('#cloudflareConnectorStatus').classList.contains('status-error'));
    // The release this check could not confirm is no longer offered.
    assert.equal(page.$('#updateCloudflareConnectorBtn').style.display, 'none');
    assert.equal(page.$('#checkCloudflareConnectorBtn').disabled, false);
  } finally {
    page.close();
  }
});

test('a refused Update is reported as an update that did not start', async () => {
  const page = await settingsPage({ [`POST ${CONNECTOR}/update`]: refused('Forbidden.') });
  try {
    page.click('#updateCloudflareConnectorBtn');
    await page.settle();
    assert.deepEqual(page.card(), {
      state: 'Connector Update Failed',
      detail: 'The update did not start: Forbidden.',
      version: 'Version: 2025.1.0 (latest 2025.2.0)',
    });
    assert.equal(page.$('#checkCloudflareConnectorBtn').disabled, false);
    // No poll follows a refused start.
    assert.equal(page.requestsTo('GET', CONNECTOR).length, 1);
  } finally {
    page.close();
  }
});

const running = { ...KNOWN, update: { running: true, version: '2025.2.0', log: ['downloading'] } };

test('a lost poll reports lost contact, not a failed update', async () => {
  let reads = 0;
  const page = await settingsPage({
    [`GET ${CONNECTOR}`]: () => (++reads === 1 ? KNOWN : { status: 502, body: { detail: 'Bad gateway' } }),
    [`POST ${CONNECTOR}/update`]: running,
  });
  try {
    page.click('#updateCloudflareConnectorBtn');
    await page.settle();
    const card = page.card();
    assert.equal(card.state, 'Connector Status Unknown');
    assert.equal(card.detail, 'Lost contact with Daygle while the connector was updating: Bad gateway. '
      + 'The update may still be running; use Check Connector Updates to see where it got to.');
    assert.equal(card.version, 'Version: 2025.1.0 (latest 2025.2.0)');
    assert.equal(page.$('#checkCloudflareConnectorBtn').disabled, false, 'the card must not stay busy');
  } finally {
    page.close();
  }
});

test('the update is polled until it finishes, then reported', async () => {
  let reads = 0;
  const page = await settingsPage({
    [`GET ${CONNECTOR}`]: () => {
      reads += 1;
      if (reads === 1) return KNOWN;
      if (reads < 4) return running;
      return { ...KNOWN, installed_version: '2025.2.0', update_available: false, update: { ok: true, finished_at: 1, version: '2025.2.0', restarted_tunnel: true } };
    },
    [`POST ${CONNECTOR}/update`]: running,
  });
  try {
    page.click('#updateCloudflareConnectorBtn');
    await page.settle();
    assert.equal(reads, 4);
    assert.deepEqual(page.card(), {
      state: 'Connector Updated',
      detail: 'Cloudflared 2025.2.0 is installed. The tunnel was restarted to use it.',
      version: 'Version: 2025.2.0',
    });
    assert.match(page.document.body.textContent, /Cloudflare connector updated\./);
  } finally {
    page.close();
  }
});

test('an expired polling window reports lost contact instead of polling forever', async () => {
  let reads = 0;
  const page = await settingsPage({
    [`GET ${CONNECTOR}`]: () => {
      reads += 1;
      if (reads === 3) page.window.testClock.offset = 11 * 60 * 1000;
      return reads === 1 ? KNOWN : running;
    },
    [`POST ${CONNECTOR}/update`]: running,
  });
  try {
    page.click('#updateCloudflareConnectorBtn');
    await page.settle();
    assert.equal(reads, 3, 'polling stops once the window has closed');
    assert.equal(page.card().state, 'Connector Status Unknown');
    assert.match(page.card().detail, /^Stopped waiting for the update after 10 minutes\. The update may still be running/);
  } finally {
    page.close();
  }
});

test('a poll that lands on a finished update after the deadline still reports success', async () => {
  let reads = 0;
  const page = await settingsPage({
    [`GET ${CONNECTOR}`]: () => {
      reads += 1;
      if (reads === 1) return KNOWN;
      page.window.testClock.offset = 11 * 60 * 1000;
      return { ...KNOWN, update: { ok: true, finished_at: 1, version: '2025.2.0' } };
    },
    [`POST ${CONNECTOR}/update`]: running,
  });
  try {
    page.click('#updateCloudflareConnectorBtn');
    await page.settle();
    assert.equal(page.card().state, 'Connector Updated');
  } finally {
    page.close();
  }
});

test('the shared failure message carries the reason as one sentence', async () => {
  const page = await settingsPage();
  try {
    const message = (error) => page.window.connectorFailureMessage('The check did not run', error);
    assert.equal(message(new Error('Forbidden.')), 'The check did not run: Forbidden.');
    assert.equal(message(new Error('Really?!')), 'The check did not run: Really.');
    assert.equal(message(new Error('')), 'The check did not run; the server sent no reason.');
    assert.equal(message(null), 'The check did not run; the server sent no reason.');
  } finally {
    page.close();
  }
});
