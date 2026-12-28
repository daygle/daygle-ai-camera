// The nav's account control must never sit at "Sign in" while the session is
// still valid. Returning to a backgrounded, frozen or bfcache-restored tab
// re-verifies auth when the account shows signed out, and a failed page-load
// check keeps retrying with a backoff. Driven through a real page with the
// clock and the retry timers under the test's control.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage, ADMIN } from './helpers/page.mjs';

const VIEWER = { ...ADMIN, user: { ...ADMIN.user, username: 'viewer', role: 'viewer' } };
const SOON = () => new Date(Date.now() + 60 * 60 * 1000).toISOString();

// Hold the nav's auth-retry timers (recognised by what they do) and give the
// test a clock it can move forward.
function controlled(window) {
  const realSetTimeout = window.setTimeout.bind(window);
  window.authRetries = [];
  window.setTimeout = (fn, delay, ...args) => {
    if (String(fn).includes('sessionLossAt')) {
      window.authRetries.push({ delay, fire: () => fn(...args) });
      return 0;
    }
    return realSetTimeout(fn, delay, ...args);
  };
  const realNow = window.Date.now.bind(window.Date);
  window.testClock = { offset: 0 };
  window.Date.now = () => realNow() + window.testClock.offset;
}

// A page whose /api/auth/me answers whatever page.auth holds at the time.
async function appPage({ auth, url = 'http://camera.test/system', slowScript }) {
  const state = { auth };
  const page = await loadPage('system.html', {
    url,
    beforeScripts: controlled,
    slowScript,
    api: {
      'GET /api/auth/me': () => state.auth,
      'GET /api/system/resources': {},
      'GET /api/system/storage': {},
    },
  });
  Object.assign(page, {
    setAuth: (next) => { state.auth = next; },
    authChecks: () => page.requestsTo('GET', '/api/auth/me').length,
    account: () => page.text('#navUser'),
    adminGroupsHidden: () => page.$$('.app-nav [data-admin="true"]').map((el) => el.hidden),
    // Fire the next held retry and let it finish.
    async retry() {
      const next = page.window.authRetries.shift();
      assert.ok(next, 'a retry is scheduled');
      next.fire();
      await page.settle();
      return next.delay;
    },
    async event(target, event) {
      target.dispatchEvent(event);
      await page.settle();
    },
  });
  return page;
}

const signedIn = () => ({ ...ADMIN, expires_at: SOON() });
const down = { status: 502, body: { detail: 'Bad gateway' } };

test('a failed page-load check shows "Sign in", then retries with a backoff until the session answers', async () => {
  const page = await appPage({ auth: down });
  try {
    assert.equal(page.account(), 'Sign in');
    assert.ok(page.adminGroupsHidden().length > 0 && page.adminGroupsHidden().every(Boolean));
    const delays = [];
    for (let i = 0; i < 6; i += 1) delays.push(await page.retry());
    assert.deepEqual(delays, [1000, 2000, 4000, 8000, 15000, 30000]);
    assert.equal(page.account(), 'Sign in');

    page.setAuth(signedIn());
    await page.retry();
    assert.equal(page.account(), 'admin', 'the restored session repaints the nav');
    assert.ok(page.adminGroupsHidden().every((hidden) => !hidden), 'admin groups come back for an admin');
    assert.equal(page.window.authRetries.length, 0, 'retrying stops once signed in');
    // The signed-out "go to Sign in" click is gone.
    const trigger = page.$('.nav-dropdown[data-dropdown="account"] .nav-dropdown-trigger');
    assert.equal(trigger.onclick, null);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

// The menu showed only Live, Events and Recordings until a click: nav.js asks
// who is signed in as it runs, and the answer beat utils.js, which stores it.
test('the menu is complete when the auth answer arrives before utils.js', async () => {
  const page = await appPage({ auth: signedIn(), slowScript: 'utils.js' });
  try {
    assert.equal(page.account(), 'admin');
    assert.ok(page.adminGroupsHidden().length > 0 && page.adminGroupsHidden().every((hidden) => !hidden));
    assert.equal(page.window.daygleAuth.csrfToken, ADMIN.csrf_token);
    assert.equal(page.authChecks(), 1, 'without asking again');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('a check that ends without a user is retried, whatever the reason', async () => {
  const page = await appPage({ auth: { csrf_token: 't' } });
  try {
    assert.equal(page.account(), 'Sign in');
    page.setAuth(signedIn());
    await page.retry();
    assert.equal(page.account(), 'admin');
  } finally {
    page.close();
  }
});

test('auth checks give up on a stalled request, so it cannot block the next one', async () => {
  const signals = [];
  const page = await loadPage('system.html', {
    api: { 'GET /api/system/resources': {}, 'GET /api/system/storage': {} },
    beforeScripts(window) {
      window.AbortSignal.timeout = (ms) => ({ ms });
      const answer = window.fetch;
      window.fetch = (url, options) => {
        if (url === '/api/auth/me') signals.push(options?.signal?.ms);
        return answer(url, options);
      };
    },
  });
  try {
    await page.window.refreshDaygleAuth();
    assert.deepEqual(signals, [15000, 15000], 'the page-load check and the refresh');
  } finally {
    page.close();
  }
});

test('a viewer\'s restored session keeps the admin groups hidden', async () => {
  const page = await appPage({ auth: down });
  try {
    page.setAuth({ ...VIEWER, expires_at: SOON() });
    await page.retry();
    assert.equal(page.account(), 'viewer');
    assert.ok(page.adminGroupsHidden().every(Boolean));
  } finally {
    page.close();
  }
});

test('a payload with no user is stored as signed out, not as an empty user', async () => {
  const page = await appPage({ auth: { csrf_token: 't', expires_at: SOON() } });
  try {
    assert.equal(page.window.daygleAuth.user, null);
    assert.equal(page.account(), 'Sign in');
    // The check finished (date preferences cope with no user) rather than
    // failing part-way and being treated as a dropped request.
    const ready = await page.window.daygleAuthReady;
    assert.equal(ready.user, null);
    assert.equal(ready.csrfToken, 't');
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

for (const [name, fire] of [
  ['refocusing the window', (page) => page.event(page.window, new page.window.Event('focus'))],
  ['the tab becoming visible', (page) => page.event(page.document, new page.window.Event('visibilitychange'))],
  ['a bfcache restore', (page) => page.event(page.window, new page.window.PageTransitionEvent('pageshow', { persisted: true }))],
  ['regaining a connection', (page) => page.event(page.window, new page.window.Event('online'))],
]) {
  test(`${name} re-verifies a "Sign in" nav at once`, async () => {
    const page = await appPage({ auth: { csrf_token: 't' } });
    try {
      page.setAuth(signedIn());
      const before = page.authChecks();
      await fire(page);
      assert.equal(page.authChecks(), before + 1);
      assert.equal(page.account(), 'admin');
    } finally {
      page.close();
    }
  });
}

test('a cached user with no username counts as signed out on return', async () => {
  const page = await appPage({ auth: signedIn() });
  try {
    page.window.daygleAuth.user = {};
    const before = page.authChecks();
    await page.event(page.window, new page.window.Event('focus'));
    assert.equal(page.authChecks(), before + 1, 'an empty user object must not pass for a session');
  } finally {
    page.close();
  }
});

test('a page shown without a bfcache restore does not re-verify', async () => {
  const page = await appPage({ auth: { csrf_token: 't' } });
  try {
    const before = page.authChecks();
    await page.event(page.window, new page.window.PageTransitionEvent('pageshow', { persisted: false }));
    assert.equal(page.authChecks(), before);
  } finally {
    page.close();
  }
});

test('a signed-in tab re-verifies on return only when idle or near expiry', async () => {
  const page = await appPage({ auth: signedIn() });
  try {
    const focus = () => page.event(page.window, new page.window.Event('focus'));
    let checks = page.authChecks();
    await focus();
    assert.equal(page.authChecks(), checks, 'a quick window switch with a fresh session is skipped');

    page.window.testClock.offset += 61 * 1000;
    await focus();
    assert.equal(page.authChecks(), checks + 1, 'a tab away for over a minute re-verifies');

    checks = page.authChecks();
    page.setAuth({ ...ADMIN, expires_at: '' });
    page.window.daygleAuth.expiresAt = '';
    await focus();
    assert.equal(page.authChecks(), checks + 1, 'an unknown expiry is not evidence of freshness');
  } finally {
    page.close();
  }
});

test('public pages and an in-flight sign-out redirect are left alone', async () => {
  const login = await appPage({ auth: down, url: 'http://camera.test/login' });
  try {
    const before = login.authChecks();
    await login.event(login.window, new login.window.Event('focus'));
    assert.equal(login.authChecks(), before, 'no re-verify on a public page');
    assert.equal(login.window.authRetries.length, 0, 'and no retry loop');
  } finally {
    login.close();
  }

  const leaving = await appPage({ auth: down });
  try {
    leaving.window.daygleAuth.redirecting = true;
    const before = leaving.authChecks();
    await leaving.event(leaving.window, new leaving.window.Event('focus'));
    assert.equal(leaving.authChecks(), before, 'a refocus does not race a session-loss redirect');
    await leaving.retry();
    assert.equal(leaving.authChecks(), before, 'nor does the retry loop');
  } finally {
    leaving.close();
  }
});

test('a retry right after a session loss waits instead of repeating the toast', async () => {
  const page = await appPage({ auth: down });
  try {
    page.window.daygleAuth.sessionLossAt = page.window.Date.now();
    const before = page.authChecks();
    await page.retry();
    assert.equal(page.authChecks(), before);
    page.window.testClock.offset += 6000;
    await page.retry();
    assert.equal(page.authChecks(), before + 1);

    // A real 401 sends the page to sign in and records when, so the retry
    // loop holds off while the browser leaves.
    page.setAuth({ status: 401, body: { detail: 'Not authenticated' } });
    await page.retry();
    assert.deepEqual(page.toasts().at(-1), { text: 'Session expired - please sign in again', error: true });
    assert.ok(Math.abs(page.window.daygleAuth.sessionLossAt - page.window.Date.now()) < 1000);
  } finally {
    page.close();
  }
});

test('only one retry loop runs, however often the nav paints "Sign in"', async () => {
  const page = await appPage({ auth: down });
  try {
    assert.equal(page.window.authRetries.length, 1);
    page.window.daygleUi.renderNavAccount(null);
    page.window.daygleUi.renderNavAccount({});
    assert.equal(page.window.authRetries.length, 1);
  } finally {
    page.close();
  }
});
