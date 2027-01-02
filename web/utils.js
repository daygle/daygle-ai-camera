function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (char) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;' })[char]);
}

// Tagged template literal helper for safe HTML construction. Same shape as
// ``escapeHtml`` but applied automatically to every interpolation, so call
// sites can mix literal HTML markup with interpolated user data without
// having to remember to call ``escapeHtml`` on each value individually. The
// literal parts of the template (the HTML markup between ``${...}``) pass
// through verbatim; only the interpolated values get escaped.
//
//   const row = safeHtml`<div><span>${label}</span><strong>${value}</strong></div>`;
//
// All interpolations are coerced via ``escapeHtml``, which escapes ``&``, ``<``,
// ``>``, ``'``, and ``"`` - enough to defang every XSS payload that doesn't
// require complex character-level tricks. Single source of truth for the
// rule that backs the H2RegressionGuardTests regression guard in
// ``tests/test_xss_static_guards.py``: every ``.innerHTML`` write that
// interpolates server data must route through this helper (or compose with
// it), so a future raw ``.innerHTML = `...${...}...``` write fails the test.
function safeHtml(strings, ...values) {
  let result = strings[0];
  for (let i = 0; i < values.length; i += 1) {
    result += escapeHtml(values[i]);
    result += strings[i + 1];
  }
  return result;
}

// ─── Required-element guard (used by API-shaped admin pages) ─────────────
// Audit / camera-log / settings / sounds run as conventional scripts that
// capture a handful of <div>/<button>/<form> ids at the top of the file and
// then drive the page off those references. Each script is paired with a
// specific HTML file, so today every getElementById() succeeds - but if a
// future HTML refactor renames or removes an id without updating the JS,
// the page would crash with a cryptic TypeError on the first innerHTML
// write a few lines later. requireElements() is a single throw point per
// page that fails loud (console.error + Error) with the offending ids
// spelled out, so future drift surfaces immediately instead of hiding
// behind a stack trace. Pages that legitimately reference elements
// dynamically (live.js, recordings.js, etc.) skip this - those
// scripts tolerate missing elements per page (see users.js header
// comment for the rationale).
function requireElements(ids) {
  if (!Array.isArray(ids) || !ids.length) return;
  const missing = ids.filter((id) => !document.getElementById(id));
  if (!missing.length) return;
  const pageTitle = String(document.title || document.URL || 'current page').trim() || 'current page';
  // pageTitle is derived from document.title (potentially page-controlled), so
  // pass it as an argument rather than interpolating it into the format string.
  console.error('[%s] missing required element ids:', pageTitle, missing);
  throw new Error('This page is missing required DOM elements; check the HTML for matching ids.');
}

// ─── Background-tab polling suspension (every polling page) ────────────────
// A hidden tab renders nothing, yet its pollers keep working: the dashboard
// alone fires /api/stats every 10s, /api/system-resources every 5s and the
// activity feed every 30s, the camera list repeats health + resolution every
// 10s, and the alert/tunnel/log pages each hold an open status connection.
// Browsers throttle those timers but never stop them, so an NVR left open in a
// background tab all night still hammers the backend and keeps mutating DOM
// nobody is looking at.
//
// startPageInterval(fn, ms) is a drop-in replacement for setInterval(fn, ms)
// that skips the tick while `document.hidden` and refreshes immediately when
// the tab becomes visible again, so a page is never left showing stale numbers
// after a long background period. This generalises the rule the Live page
// already applied to its frame and detection-status polls (see
// tests/test_live_hidden_tab_poll.test.js).
//
// Rejected promises are swallowed here exactly like the `.catch(() => {})` the
// call sites used to add by hand; a synchronous throw still surfaces in the
// console instead of being silently swallowed.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function startPageInterval(fn, intervalMs) {
  if (typeof fn !== 'function' || !(intervalMs > 0)) return null;
  if (_dayglePagePollers.has(fn)) return _dayglePagePollers.get(fn);
  _dayglePagePollers.set(fn, setInterval(() => _runDayglePagePoller(fn), intervalMs));
  if (!_daygleVisibilityBound) {
    _daygleVisibilityBound = true;
    // Bound lazily on the first poller so utils.js stays loadable in contexts
    // without a document (the node:test sandboxes).
    document.addEventListener('visibilitychange', _resumeDayglePagePollers);
  }
  return _dayglePagePollers.get(fn);
}

// stopPageInterval(fn) is the counterpart of startPageInterval(fn, ms).
// clearInterval alone stops the timer but leaves `fn` in the shared poller
// set, so the visibilitychange handler still ran it once on the next refocus.
// A page that stops polling on purpose (settings.js after an admin demotion)
// therefore kept issuing one request per refocus forever; removing `fn` from
// the set is what makes the stop stick.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function stopPageInterval(fn) {
  const handle = _dayglePagePollers.get(fn);
  if (handle === undefined) return false;
  clearInterval(handle);
  _dayglePagePollers.delete(fn);
  return true;
}

const _dayglePagePollers = new Map();
let _daygleVisibilityBound = false;

// Tracks pollers whose current tick has not settled yet. A poll that takes
// longer than its own period used to stack: every interval fired a new
// request while the previous one was still awaiting, so a slow /api/stats
// built an unbounded pile of concurrent requests that all raced to write the
// same DOM node, and the last to arrive - not the newest - won. A tick is
// now skipped while its predecessor is in flight, which bounds concurrency
// to one per poller and guarantees the write that lands is the newest one.
const _dayglePollerBusy = new Set();

function _runDayglePagePoller(fn) {
  if (document.hidden) return;
  if (_dayglePollerBusy.has(fn)) return;
  const result = fn();
  if (!result || typeof result.then !== 'function') return;
  _dayglePollerBusy.add(fn);
  // Swallow the rejection (matching the pre-existing `.catch(() => {})` the
  // call sites used to add by hand) but ALWAYS clear the busy flag in a
  // finally, so one failed poll cannot wedge a poller forever. A synchronous
  // throw still surfaces in the console instead of being silently swallowed.
  Promise.resolve(result)
    .catch(() => {})
    .finally(() => _dayglePollerBusy.delete(fn));
}

function _resumeDayglePagePollers() {
  if (document.hidden) return;
  for (const fn of _dayglePagePollers.keys()) _runDayglePagePoller(fn);
}

// ─── Incremental list rendering (Item 15) ──────────────────────────────────
// The dashboard activity feed, the event list, the snapshot gallery and the
// recording list all build one giant innerHTML string and hand it to the DOM
// in a single assignment. That is fine for 30 rows and pathological for 3000:
// the browser must parse and lay out every node before the user sees anything,
// and a filter change or a sort click re-does all of it even though only the
// order changed.
//
// renderIncrementally() paints the first screen synchronously - so the page
// still feels instant - then appends the remainder across animation frames.
// Long lists therefore become visible progressively instead of blocking, and
// a re-render is cancelled by its successor rather than racing it.
//
// This is deliberately NOT full windowing/virtualization. Dropping to
// placeholders is a much larger change: it breaks find-in-page, Ctrl-F, and
// browser accessibility trees, and it has to be re-implemented per page
// because every list here is a different markup shape (table rows, cards,
// absolutely-positioned timeline tracks). Progressive painting captures most
// of the win - the main thread is never blocked for the whole list - without
// those costs. If a page ever genuinely needs thousands of simultaneously live
// nodes, that page should window on its own.

// How many rows to paint in the first synchronous batch. One screenful: enough
// that the user sees a full viewport immediately on a typical row height.
const INCREMENTAL_FIRST_BATCH = 40;
// How many further rows to append per animation frame. Small enough that a
// frame stays well inside the 16 ms budget even with heavy row markup.
const INCREMENTAL_BATCH = 60;

/**
 * Paint `items` into `container` through `renderItem`, progressively.
 *
 * @param {Element} container  target element (its children are replaced)
 * @param {Array} items        the full list
 * @param {Function} renderItem  item -> HTML string for one row
 * @param {Object} [options]
 * @param {Function} [options.onComplete]        called once the last batch lands
 * @param {Boolean} [options.append]            append `items` to the container
 *   instead of replacing its children - used by the paginated lists to add a
 *   freshly streamed page to rows already on screen. Only safe when the
 *   container's previous render has COMPLETED (onComplete fired): a full
 *   re-render always supersedes, and canceling a half-painted full render to
 *   append would drop the rows it had not painted yet.
 *
 * Rows are appended DIRECTLY to `container` - there is deliberately no wrapper
 * element around them. A wrapper defaulted to `tbody` here, which put a nested
 * `<tbody>` inside the existing `<tbody id="...-rows">` of every table page:
 * invalid markup that the browser repairs with anonymous table boxes (columns
 * stop lining up) and that forces a whole-table relayout on every batch append.
 * @returns {Function} a cancel function for the in-flight render
 */
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function renderIncrementally(container, items, renderItem, options = {}) {
  const {
    onComplete = null,
    append = false,
  } = options;

  // A missing container is a caller bug, but pages pass the result of a
  // getElementById() that can be null, and the supersede line below reads the
  // element: answer with a no-op cancel instead of throwing on a null
  // dereference (the guard used to sit after that line).
  if (!container) return () => {};

  // A newer render always supersedes an older one, otherwise two incremental
  // passes interleave into the same container and duplicate rows.
  if (container._daygleRenderCancel) container._daygleRenderCancel();

  const list = Array.isArray(items) ? items : [];
  let cancelled = false;
  let frame = 0;

  const cancel = () => {
    cancelled = true;
    if (frame) {
      if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(frame);
      else clearTimeout(frame);
      frame = 0;
    }
    container._daygleRenderCancel = null;
  };

  if (!list.length) {
    if (!append) {
      releaseMediaLifecycle(container);
      container.innerHTML = '';
    }
    if (onComplete) onComplete();
    return cancel;
  }

  const schedule = typeof requestAnimationFrame === 'function'
    ? requestAnimationFrame
    : (fn) => setTimeout(fn, 16);

  // The container is emptied exactly once (a single reflow) and batches are
  // appended straight into it: rows land exactly where the page put them -
  // the existing <tbody> for the table pages, the gallery for snapshots.
  // In append mode the existing rows are the previous page's and are kept.
  if (!append) {
    releaseMediaLifecycle(container);
    container.innerHTML = '';
  }

  let index = 0;
  const paint = (count) => {
    if (cancelled) return;
    const fragment = document.createDocumentFragment();
    const end = Math.min(list.length, index + count);
    for (; index < end; index += 1) {
      // Every row goes through safeHtml by contract: a row renderer returns
      // markup that must already be escaped (the XSS guard tests enforce this).
      //
      // Rows are parsed through a <template>, NOT a throwaway <div>:
      // `div.innerHTML = '<tr>...</tr>'` silently DROPS the table tags (the
      // fragment parser runs in body mode and discards them), so every table
      // page rendered its rows as loose text inside the <tbody> - the browser
      // repairs that with thousands of anonymous table boxes, which is both
      // the deformed columns and the slow, janky layout. A <template> parses
      // the same markup into real TR/TD nodes whatever the container is, and
      // its content is inert until the nodes are moved into the fragment.
      const host = document.createElement('template');
      host.innerHTML = renderItem(list[index]);
      while (host.content.firstChild) fragment.appendChild(host.content.firstChild);
    }
    container.appendChild(fragment);
    if (index < list.length) {
      frame = schedule(() => paint(INCREMENTAL_BATCH));
    } else {
      frame = 0;
      container._daygleRenderCancel = null;
      if (onComplete) onComplete();
    }
  };

  container._daygleRenderCancel = cancel;
  paint(INCREMENTAL_FIRST_BATCH);
  return cancel;
}

// ─── Media lifecycle (Item 15) ────────────────────────────────────────────
// A list of <video> elements keeps decoding whether or not anyone is looking at
// it: the browser holds the decoded frame, the audio pipeline stays live, and
// a page left open on a wall display quietly pins a decoder per element. With
// virtualization those elements come and go, so the rule has to be visibility
// driven rather than "pause everything on unload".
//
// One shared IntersectionObserver for the whole page, created lazily on first
// use and reused by every list. Offscreen media is paused; on the way back it
// resumes only if it was playing before it scrolled away, so a paused clip the
// user deliberately stopped does not start itself on re-entry.

let _daygleMediaObserver = null;
const _daygleMediaWanted = new WeakMap();

function _daygleMediaVisibilityChanged(entries) {
  for (const entry of entries) {
    const media = entry.target;
    if (media.tagName === 'VIDEO') {
      if (entry.isIntersecting) {
        if (_daygleMediaWanted.get(media)) {
          const resume = media.play();
          // Autoplay can reject (policy, or no user gesture yet); that is not
          // an error worth surfacing, and the poster/frame is still shown.
          if (resume && typeof resume.catch === 'function') resume.catch(() => {});
        }
      } else {
        _daygleMediaWanted.set(media, !media.paused);
        media.pause();
      }
      continue;
    }
    // Images: drop the decoded bitmap when far offscreen and restore it on
    // return. The src is stashed, not removed, so no network refetch happens
    // and the row keeps its intrinsic box (avoids layout shift on return).
    if (entry.isIntersecting) {
      const src = media.dataset.daygleSrc;
      if (src && !media.src) {
        media.src = src;
        delete media.dataset.daygleSrc;
      }
    } else {
      if (media.src && !media.dataset.daygleSrc) media.dataset.daygleSrc = media.src;
      media.removeAttribute('src');
    }
  }
}

// Release media elements before their container is replaced so the shared
// IntersectionObserver never retains detached DOM nodes. A playing video is
// paused first: a detached element is outside the viewport, so the observer
// cannot pause it later and its audio would keep running in the background.
function releaseMediaLifecycle(root) {
  if (!_daygleMediaObserver || !root) return;
  for (const media of root.querySelectorAll('video, img[data-daygle-release], img.lazy-media')) {
    _daygleMediaObserver.unobserve(media);
    if (media.tagName === 'VIDEO') {
      if (media.paused === false) media.pause();
      _daygleMediaWanted.delete(media);
    }
  }
}

/**
 * Register a subtree's media elements for visibility-driven lifecycle.
 * Safe to call repeatedly; repeated calls observe the same media again
 * without creating another observer.
 */
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function observeMediaLifecycle(root) {
  if (!root || typeof IntersectionObserver !== 'function') return null;
  if (!_daygleMediaObserver) {
    _daygleMediaObserver = new IntersectionObserver(_daygleMediaVisibilityChanged, {
      // Start managing an element a little before it scrolls in, so playback
      // and decode are already warm by the time it is visible.
      rootMargin: '200px 0px',
      threshold: 0,
    });
  }
  for (const media of root.querySelectorAll('video, img[data-daygle-release], img.lazy-media')) {
    _daygleMediaObserver.observe(media);
  }
  return _daygleMediaObserver;
}

// ─── Tabbed section navigation (settings + onnx pages) ─────────────────────
// Groups a page's cards into `.settings-panel` blocks switched by a
// `.settings-tab` bar. Implements the ARIA tabs pattern (roving tabindex +
// arrow keys) and mirrors the active tab into the URL hash so a section can
// be deep-linked and survives a refresh. No-ops on pages without a tab bar,
// so it is safe to call unconditionally. Tabs are matched to panels by their
// shared `data-tab` / `data-panel` value.
window.bindDaygleTabs = function bindDaygleTabs(tabList, panelRoot, onChange) {
  const tabs = Array.from(tabList?.querySelectorAll('[role="tab"]') || []);
  if (!tabs.length) return null;
  const panels = new Map(
    Array.from(panelRoot.querySelectorAll('[role="tabpanel"][data-panel]')).map((panel) => [panel.dataset.panel, panel]),
  );

  function activate(name, { focus = false, notify = true } = {}) {
    if (!panels.has(name)) name = tabs[0].dataset.tab;
    tabs.forEach((tab) => {
      const selected = tab.dataset.tab === name;
      tab.setAttribute('aria-selected', selected ? 'true' : 'false');
      tab.classList.toggle('active', selected);
      tab.tabIndex = selected ? 0 : -1;
      if (selected && focus) tab.focus({ preventScroll: true });
      // The tab row scrolls sideways on phones; keep the selected tab
      // visible (horizontal only, so the page itself does not jump).
      const strip = tab.parentElement;
      if (selected && strip && strip.scrollWidth > strip.clientWidth) {
        const offset = tab.getBoundingClientRect().left - strip.getBoundingClientRect().left;
        strip.scrollLeft += offset - (strip.clientWidth - tab.offsetWidth) / 2;
      }
    });
    panels.forEach((panel, key) => { panel.hidden = key !== name; });
    if (notify) onChange?.(name);
    // Lets a section do work only once it is on screen.
    panels.get(name).dispatchEvent(new CustomEvent('daygle:tab-shown'));
  }

  tabs.forEach((tab, index) => {
    tab.addEventListener('click', () => activate(tab.dataset.tab));
    tab.addEventListener('keydown', (event) => {
      let next = index;
      if (event.key === 'ArrowRight') next += 1;
      else if (event.key === 'ArrowLeft') next -= 1;
      else if (event.key === 'Home') next = 0;
      else if (event.key === 'End') next = tabs.length - 1;
      else return;
      event.preventDefault();
      activate(tabs[(next + tabs.length) % tabs.length].dataset.tab, { focus: true });
    });
  });

  return { activate, panels };
};

function initDaygleTabs() {
  const main = document.querySelector('main');
  if (!main) return;
  const tabs = window.bindDaygleTabs(main.querySelector('.settings-tabs'), main, (name) => {
    try { history.replaceState(null, '', `#${name}`); } catch { window.location.hash = name; }
  });
  if (!tabs) return;
  tabs.activate(window.location.hash.slice(1), { notify: false });
  // An in-page link to another tab (e.g. href="#profiles") changes only the hash.
  window.addEventListener('hashchange', () => {
    const name = (window.location.hash || '').replace('#', '');
    if (tabs.panels.has(name)) tabs.activate(name, { notify: false });
  });
}

// ─── Toast notification (shared by every page that fires user feedback) ────
// The visual stack and the live regions have separate lifetimes so removing an
// old toast does not re-announce the rest of the stack.
const toastAnnouncements = new Map();
function announceToast(message, isError) {
  const role = isError ? 'alert' : 'status';
  let announcement = toastAnnouncements.get(role);
  if (!announcement) {
    const region = document.createElement('div');
    region.className = 'toast-announcer';
    region.setAttribute('role', role);
    document.body.appendChild(region);
    announcement = { region, timer: 0 };
    toastAnnouncements.set(role, announcement);
  }
  clearTimeout(announcement.timer);
  announcement.region.textContent = '';
  announcement.timer = setTimeout(() => { announcement.region.textContent = message; }, 50);
}

function showToast(message, isError) {
  if (!message) return;
  const text = String(message);
  let container = document.getElementById('toastContainer');
  if (!container) {
    container = document.createElement('div');
    container.id = 'toastContainer';
    container.className = 'toast-container';
    container.setAttribute('aria-hidden', 'true');
    document.body.appendChild(container);
  }
  const toast = document.createElement('div');
  toast.className = 'toast' + (isError ? ' error' : '');
  toast.textContent = text;
  container.appendChild(toast);
  announceToast(text, isError);
  setTimeout(() => toast.remove(), isError ? 8000 : 3500);
}
window.showToast = showToast;

// ─── Shared API client + auth holder ──────────────────────────────────────
// The same `api(path, options)` helper used to live in every page bundle
// (app.js, recordings.js, timeline.js, live.js). Centralising it here keeps
// auth-header wiring (CSRF) and error semantics consistent, and it gives a
// single home for the `Content-Type` rule used by JSON-bodied POSTs.
//
// Each page still owns its own `loadAuth()` flow that hits /api/auth/me and
// pipes the result through `setApiAuth()` so subsequent api() calls find
// the csrf token in `window.daygleAuth.csrfToken`. 401s trigger a redirect
// to /login - pages that need a different policy can call `api(...)`
// directly with custom handlers.

// CSRF auth state lives on `window.daygleAuth` so any page can read it
// without re-fetching /api/auth/me. Populated by `setApiAuth()`.
window.daygleAuth = window.daygleAuth || { user: null, csrfToken: null };

// Backwards-compatible: third arg is the ISO `expires_at` from
// /api/auth/me, kept on window.daygleAuth so the scheduled refresh can
// defer "re-fetch in (expiresAt - now - 60s)" without an extra round-trip.
function setApiAuth(user, csrfToken, expiresAt = null) {
  window.daygleAuth.user = user || null;
  window.daygleAuth.csrfToken = csrfToken || null;
  window.daygleAuth.expiresAt = expiresAt || '';
  // Single dispatch point for auth-state-change notifications. Every writer
  // (daygleAuthReady IIFE, refreshDaygleAuth, subscribeDaygleAuthCrossTabs,
  // handleSessionLoss via its internal setApiAuth(null, null, null)) routes
  // through here, so listeners get one event per real change regardless of
  // how it was triggered - login, refresh, cross-tab CSRF rotation, or
  // session-loss redirect. The event is a no-op in browsers without
  // CustomEvent (which is essentially no one) and a no-op for any consumer
  // that hasn't registered a listener.
  try { window.dispatchEvent(new CustomEvent('daygle:auth-state-changed')); } catch (_err) { /* ignore */ }
}

function getApiAuth() {
  return window.daygleAuth;
}

// Where to send the user when their session has died. Public pages
// (/login, /setup, /logout) would navigate to themselves in an infinite
// loop if used as returnTo, so they normalise to '/'.
function defaultReturnTo() {
  const path = window.location?.pathname || '/';
  if (path === '/login' || path === '/setup' || path === '/logout') return '/';
  return path + (window.location?.search || '');
}

// Single redirect-on-session-loss path. Used by both 401 (auth gone) and a
// CSRF-mismatch 403 (auth was working, now the cached csrf_token is stale).
// Idempotent: a burst of in-flight requests collapse to a single redirect.
function handleSessionLoss(reason, returnTo) {
  if (!window.daygleAuth) return;
  if (window.daygleAuth.redirecting) return;
  window.daygleAuth.redirecting = true;
  // nav.js waits a few seconds after this before re-verifying a "Sign in"
  // nav, so a normal redirect to /login is not chased by a second one.
  window.daygleAuth.sessionLossAt = Date.now();
  clearTimeout(window.daygleAuth._refreshTimer);
  if (typeof setApiAuth === 'function') setApiAuth(null, null, null);
  // Broadcast session loss to other open tabs so they don't stay stuck with
  // stale auth state. The empty csrf signals "session ended" to the cross-tab
  // listener in subscribeDaygleAuthCrossTabs. Safe to call with null user -
  // the function handles falsy input.
  if (typeof broadcastAuthStateToOtherTabs === 'function') {
    broadcastAuthStateToOtherTabs(null, '', '');
  }
  showToast(reason || 'Session expired - please sign in again', true);
  const target = '/login?returnTo=' + encodeURIComponent(returnTo || defaultReturnTo());
  try { window.location.href = target; } catch (_err) { /* ignore */ }
  clearTimeout(window.daygleAuth._redirectTimer);
  window.daygleAuth._redirectTimer = setTimeout(() => {
    if (!window.daygleAuth) return;
    window.daygleAuth.redirecting = false;
    window.daygleAuth._redirectTimer = null;
  }, 250);
}

// The single uncached request path. Split out from api() so the in-flight
// registry below can wrap it without duplicating the auth/CSRF/retry logic.
async function apiOnce(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  // Attach the CSRF token only for state-changing verbs; GETs don't need it.
  const method = (options.method || 'GET').toUpperCase();
  if (window.daygleAuth.csrfToken && ['POST', 'PUT', 'PATCH', 'DELETE'].includes(method)) {
    headers['X-CSRF-Token'] = window.daygleAuth.csrfToken;
  }
  // Only auto-set Content-Type for non-FormData bodies. FormData requires the
  // browser to inject the multipart boundary itself; an explicit
  // 'application/json' header would strip that boundary and break file uploads
  // (e.g. the database-restore endpoint in settings.js).
  if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  let response = await fetch(path, { ...options, headers });
  if (response.status === 401) {
    handleSessionLoss('Authentication required', defaultReturnTo());
    throw new Error('Authentication required');
  }
  const payload = await response.json().catch(() => {});
  // 403 with CSRF-related detail text usually means a STALE cached token
  // (another tab or an overlapping refresh rotated the session's token) -
  // NOT a dead session, which is why GETs keep working. Self-heal: re-read
  // the session's current token via /api/auth/me and retry ONCE. Only if
  // the retry also fails do we declare the session lost.
  //
  // Admin-role denials surface as ``Admin access required`` and
  // intentionally do NOT match the regex below, so a non-admin hitting an
  // admin endpoint gets the original 403 toast, not a login redirect or a
  // pointless refresh+retry.
  //
  // The ``window.daygleAuth?.user`` guard was REMOVED because a
  // concurrent in-flight request may have already cleared auth state
  // (via a prior 401 → handleSessionLoss → setApiAuth(null, null, null))
  // before this 403 arrives. The server's error message alone is the
  // authoritative signal - if it says CSRF (after one recovery attempt),
  // the session is gone.
  if (response.status === 403) {
    const detail = String((payload && payload.detail) || '');
    if (/csrf|invalid.?token|missing.?cookie|invalid.?x-csr/i.test(detail)) {
      const retried = await retryAfterCsrfRefresh(path, options);
      if (retried && retried.status !== 403) {
        if (retried.status === 401) {
          // The session died between the CSRF refresh and the retry.
          handleSessionLoss('Session expired - please sign in again', defaultReturnTo());
          throw new Error('Session expired');
        }
        const retryPayload = await retried.json().catch(() => {});
        if (retried.ok) return retryPayload || {};
        throw new Error((retryPayload && retryPayload.detail) || `Request failed: ${retried.status}`);
      }
      // Recovery failed (refresh errored / no token / still mismatched):
      // fall through to session-loss handling below.
      handleSessionLoss('Session expired - please sign in again', defaultReturnTo());
      throw new Error('Session expired');
    }
  }
  if (!response.ok) {
    if (!(payload && payload.detail) && (response.status === 502 || response.status === 504)) {
      // A reverse proxy (e.g. Cloudflare) replaces 502/504 bodies with its own
      // page, so the server's reason never arrives. Point at where it is.
      throw new Error(`Request failed: ${response.status}. A proxy replaced the server's error message; check the Application Log for details.`);
    }
    throw new Error((payload && payload.detail) || `Request failed: ${response.status}`);
  }
  return payload || {};
}

// In-flight GETs, keyed by request path. Two components asking for the same
// endpoint at the same time share one response: on the dashboard that is the
// normal case, not an edge case, because each page polls several resources
// that several widgets render.
//
// NOTE the aliasing this implies: every sharer receives the SAME parsed
// object, so a caller that mutates a response in place would be visible to the
// other sharers. Dashboard code treats API payloads as read-only, and cloning
// each response per sharer would reintroduce the parse cost this avoids. A
// caller that needs to mutate should copy first.
const _daygleInFlightGets = new Map();

async function api(path, options = {}) {
  const method = String(options.method || 'GET').toUpperCase();
  // Only bare GETs are shareable. A caller-supplied signal means the caller
  // owns this request's lifetime (it may be aborted individually), and
  // mutating verbs are never idempotent to share.
  if (method !== 'GET' || options.signal) return apiOnce(path, options);
  const inFlight = _daygleInFlightGets.get(path);
  if (inFlight) return inFlight;
  const pending = apiOnce(path, options);
  _daygleInFlightGets.set(path, pending);
  try {
    return await pending;
  } finally {
    // Idempotent: the first settle removes the entry and later settles (from
    // other sharers running this same finally) find nothing to remove.
    if (_daygleInFlightGets.get(path) === pending) _daygleInFlightGets.delete(path);
  }
}
window.api = api;

// Stream a cursor-paginated list one server page at a time. The backend lists
// are keyset-paginated (/api/events, /api/recordings, /api/snapshots return
// { items, next_cursor }), so the client can paint each page the moment it
// lands instead of draining the whole history first - a mature install's
// recording history must not need N round trips before the first row shows.
//
// The pager owns exactly one piece of state: the opaque cursor for the next
// page. Callers accumulate and render; loadPage() coalesces concurrent calls
// into one request so a scroll sentinel and the load-more button can never
// double-fetch or double-append the same page.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function createCursorPager(path, pageSize = 200) {
  const separator = path.includes('?') ? '&' : '?';
  const size = Math.max(1, Number(pageSize) || 200);
  const seenCursors = new Set();
  let cursor = '';
  let done = false;
  let inflight = null;

  async function fetchPage() {
    const query = `${path}${separator}limit=${encodeURIComponent(size)}${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''}`;
    const page = await api(query);
    const items = Array.isArray(page?.items) ? page.items : [];
    cursor = String(page?.next_cursor || '');
    if (cursor && seenCursors.has(cursor)) throw new Error('API returned a repeated pagination cursor.');
    if (cursor) seenCursors.add(cursor);
    else done = true;
    return { items, done };
  }

  return {
    get done() { return done; },
    get loading() { return Boolean(inflight); },
    loadPage() {
      if (inflight) return inflight;
      if (done) return Promise.resolve({ items: [], done });
      inflight = fetchPage().finally(() => { inflight = null; });
      return inflight;
    },
  };
}

// ─── Load-more sentinel ───────────────────────────────────────────────────
// The trigger for "the next streamed page" is twofold: an explicit button, and
// a sentinel element near the bottom of the list that the user scrolls toward.
// One IntersectionObserver is shared per key ('events', 'recordings', ...).
//
// Re-setting the same sentinel re-registers it, and an observer's initial
// callback always fires on observe(): that re-kick is what lets an appended
// page whose list still leaves the sentinel on-screen continue streaming
// without waiting for a scroll that will never come.
const _daygleLoadMoreSentinels = new Map();

// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function setLoadMoreSentinel(key, element, loadMore) {
  if (typeof IntersectionObserver !== 'function') return null;
  let entry = _daygleLoadMoreSentinels.get(key);
  if (entry && entry.element) {
    entry.observer.unobserve(entry.element);
    entry.element = null;
  }
  if (!element) {
    if (entry) _daygleLoadMoreSentinels.delete(key);
    return null;
  }
  if (!entry) {
    const observer = new IntersectionObserver((records) => {
      for (const record of records) {
        if (!record.isIntersecting) continue;
        const kick = record.target._daygleLoadMore;
        if (kick) kick();
      }
    }, {
      // Start fetching a little before the sentinel is reached so the next
      // page is usually in by the time the user hits the bottom.
      rootMargin: '320px 0px',
      threshold: 0,
    });
    entry = { observer, element: null };
    _daygleLoadMoreSentinels.set(key, entry);
  }
  entry.element = element;
  element._daygleLoadMore = loadMore;
  entry.observer.observe(element);
  return entry.observer;
}

// ─── CSRF self-heal ──────────────────────────────────────────────────────
// A CSRF-mismatch 403 on a mutating request usually means this tab's cached
// X-CSRF-Token went stale (another tab or an overlapping refresh rotated the
// session's token). That is NOT a dead session - the cookie is still valid,
// which is exactly why GETs keep working. Re-fetch /api/auth/me to pick up
// the session's current token and retry ONCE before declaring the session
// lost. Returns the retried Response, or null when recovery failed.
async function retryAfterCsrfRefresh(path, options) {
  try {
    await refreshDaygleAuth();
  } catch (_err) {
    return null;
  }
  const freshToken = window.daygleAuth?.csrfToken;
  if (!freshToken) return null;
  const headers = { ...(options.headers || {}) };
  headers['X-CSRF-Token'] = freshToken;
  if (options.body && !(options.body instanceof FormData) && !headers['Content-Type']) {
    headers['Content-Type'] = 'application/json';
  }
  try {
    return await fetch(path, { ...options, headers });
  } catch (_err) {
    return null;
  }
}

// ─── Background auth refresh ──────────────────────────────────────────────
// Single source of truth used by nav.js's daygleAuthReady IIFE *and* by
// visibilitychange / focus-driven refresh. Re-runs the same /api/auth/me
// fetch and pipes the result through setApiAuth (now extended to carry
// expiresAt). After every successful refresh, schedule the next one ~1
// minute before the server-stated expiry so the CSRF token is rotated
// before it goes stale, and never after the user has been logged out.
//
// Transient network failures keep the last-known auth state intact so
// the user doesn't get bounced on a flaky connection; only a real 401
// triggers handleSessionLoss.
let _authRefreshPending = null;
// Every caller shares the pending check, so one that stalls without failing
// would block all later ones, a click's included. Give up on it instead.
const AUTH_REFRESH_TIMEOUT_MS = 15000;
async function refreshDaygleAuth() {
  if (_authRefreshPending) return _authRefreshPending;
  _authRefreshPending = refreshDaygleAuthOnce();
  try {
    return await _authRefreshPending;
  } finally {
    _authRefreshPending = null;
  }
}

async function refreshDaygleAuthOnce() {
  let response;
  try {
    response = await fetch('/api/auth/me', {
      credentials: 'same-origin',
      signal: globalThis.AbortSignal?.timeout?.(AUTH_REFRESH_TIMEOUT_MS),
    });
  } catch (_err) {
    return window.daygleAuth?.user ? { user: window.daygleAuth.user, csrfToken: window.daygleAuth.csrfToken, expiresAt: window.daygleAuth.expiresAt || '' } : null;
  }
  if (response.status === 401) {
    handleSessionLoss('Session expired - please sign in again', defaultReturnTo());
    return null;
  }
  if (!response.ok) {
    return window.daygleAuth?.user ? { user: window.daygleAuth.user, csrfToken: window.daygleAuth.csrfToken, expiresAt: window.daygleAuth.expiresAt || '' } : null;
  }
  let payload;
  try { payload = await response.json(); } catch (_err) { return null; }
  if (window.daygleAuth?.redirecting) return null;
  const user = payload?.user || null;
  const csrfToken = payload?.csrf_token || '';
  const expiresAt = payload?.expires_at || '';
  setApiAuth(user, csrfToken, expiresAt);
  scheduleNextAuthRefresh();
  if (user && csrfToken) {
    broadcastAuthStateToOtherTabs(user, csrfToken, expiresAt);
  }
  return { user, csrfToken, expiresAt };
}

function scheduleNextAuthRefresh() {
  if (!window.daygleAuth) return;
  clearTimeout(window.daygleAuth._refreshTimer);
  const exp = window.daygleAuth.expiresAt;
  if (!exp) return;
  const ms = Date.parse(exp) - Date.now() - 60_000;
  if (!Number.isFinite(ms)) return;
  if (window.daygleAuth.redirecting) return;
  // Near the absolute deadline the server cannot extend expiry. A zero-delay
  // refresh would spin until expiry; very long sessions also overflow the
  // browser's signed 32-bit timer (which then fires almost immediately).
  const delay = Math.max(5000, Math.min(ms, 2_147_000_000));
  window.daygleAuth._refreshTimer = setTimeout(async () => {
    await refreshDaygleAuth();
    if (window.daygleAuth?.user && !window.daygleAuth.redirecting) scheduleNextAuthRefresh();
  }, delay);
}

// localStorage is the cross-tab transport. The ``storage`` event in every
// OTHER open tab fires when one tab writes; the writing tab itself does
// NOT receive the event (so this naturally avoids double-fetching within
// the same tab on every refresh).
const DAYGLE_AUTH_STORAGE_KEY = 'daygle.auth.v1';
function broadcastAuthStateToOtherTabs(user, csrfToken, expiresAt) {
  try {
    localStorage.setItem(
      DAYGLE_AUTH_STORAGE_KEY,
      JSON.stringify({ u: user?.username || '', csrf: csrfToken, exp: expiresAt || '', ts: Date.now() }),
    );
  } catch (_err) { /* storage disabled / quota - silently no-op */ }
}
function subscribeDaygleAuthCrossTabs() {
  window.addEventListener('storage', (event) => {
    if (event.key !== DAYGLE_AUTH_STORAGE_KEY || !event.newValue) return;
    let parsed;
    try { parsed = JSON.parse(event.newValue); } catch (_err) { return; }
    if (!parsed) return;
    // Don't clobber a logged-in user with a logout-shaped event when the
    // payload has no csrf; treat missing csrf as "session ended".
    if (!parsed.csrf) {
      if (typeof handleSessionLoss === 'function') {
        handleSessionLoss('Session expired - please sign in again', defaultReturnTo());
      }
      return;
    }
    // Keep the local CSRF token intact - it belongs to THIS tab's session
    // cookie. Overwriting with the remote tab's token causes 403 CSRF
    // mismatches when the two tabs hold different sessions (e.g. one tab
    // re-logged in after its session expired while the other tab still has
    // its original, still-valid session). Only update the user object and
    // expiry so the UI stays consistent; the CSRF token is refreshed on the
    // next local /api/auth/me fetch.
    const userObj = (window.daygleAuth?.user) || null;
    const existingCsrf = (window.daygleAuth && window.daygleAuth.csrfToken) || null;
    setApiAuth(userObj, existingCsrf, parsed.exp || '');
    if (typeof scheduleNextAuthRefresh === 'function') scheduleNextAuthRefresh();
  });
}
subscribeDaygleAuthCrossTabs();

// ─── Detection pill rendering (shared by dashboard, recordings, timeline) ─
// Sound class identifiers (mirror SOUND_CLASSES in app/sound_detector.py). A
// detection label that matches one of these is a sound, even when it appears
// on an object list, so its pill carries the speaker icon rather than the eye.
const SOUND_CLASS_IDS = new Set([
  'cat_meow', 'dog_bark', 'glass_breaking', 'smoke_alarm',
  'baby_crying', 'doorbell', 'car_alarm', 'loud_bang',
]);

function isSoundLabel(label) {
  return SOUND_CLASS_IDS.has(String(label || '').trim().toLowerCase().replace(/\s+/g, '_'));
}

const DETECTION_EYE_ICON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M2 12s3-7 10-7 10 7 10 7-3 7-10 7-10-7-10-7z"/></svg>';

// Running-man icon (lucide-style "user-running") used for motion-only
// detections, recordings and dashboard items. Sized for inline pills (11px);
// callers that need a larger standalone icon can wrap it in their own svg.
const DETECTION_MOTION_ICON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="13" cy="4" r="2"/><path d="m4 19.5 4-4.5 1.5 4 5.5-3-2-7 4-3"/></svg>';

// Small clock icon (lucide-style "timer") for the still-alert badge. Same
// 11px inline sizing as the eye / running-man pill icons.
const DETECTION_CLOCK_ICON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>';

// Rotating-arrows glyph for the "Continuous" recording pill (always-on
// capture, no triggering detection).
const DETECTION_CONTINUOUS_ICON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="23 4 23 10 17 10"/><polyline points="1 20 1 14 7 14"/><path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/></svg>';

// Generic trigger labels are not concrete object classes - they describe
// the trigger condition that caused the recording/event/alert instead of
// naming a recognised object ('motion', 'alert', 'object', 'human', and
// the recording-mode placeholders 'none', 'off', 'continuous'). Used to
// distinguish "motion-only" frames from frames carrying a real object label,
// so the recordings list, the dashboard activity feed and the timeline
// page all agree on which clips qualify as pure motion.
const GENERIC_TRIGGER_LABELS = new Set(['motion', 'alert', 'human', 'object', 'none', 'off', 'continuous']);
function isGenericTriggerLabel(label) {
  return GENERIC_TRIGGER_LABELS.has(String(label || '').trim().toLowerCase());
}

// Render a single detection pill (eye icon for objects, speaker for sounds).
// Each label decides its own icon independently of `isSound` so a sound class
// that sneaks into an object list still renders with the speaker icon.
// AI tags: objects the local vision model named (app/ai_verification.py),
// shown apart from real detections - marked, uncoloured by confidence - since
// the model can occasionally imagine things.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function aiTagPills(tags) {
  if (!Array.isArray(tags) || !tags.length) return '';
  return tags
    .map((tag) => String(tag || '').trim())
    .filter(Boolean)
    .map((tag) => `<span class="detection detection-ai-tag" title="Tagged by the local AI model - not a detection">🤖 ${escapeHtml(titleCase(tag))}</span>`)
    .join('');
}

// The plain-English write-up the local vision model produced for an event
// (app/ai_verification.py), surfaced as a help bubble so a long sentence does
// not stretch every row. Reuses the settings pages' .info-tip icon, whose
// ::after bubble shows `data-tip` on hover AND keyboard focus -- the
// tabindex/aria-label pair is what makes it reachable without a mouse.
// Returns '' when there is no description, so callers can drop it inline.
function aiDescriptionTip(text) {
  const description = String(text == null ? '' : text).trim();
  if (!description) return '';
  const safe = escapeHtml(description);
  return `<span class="info-tip" role="img" data-tip="${safe}" title="${safe}" tabindex="0" aria-label="AI description: ${safe}"></span>`;
}

// The clip an event or snapshot links to, as the API describes it: the row links
// to event.recording_id, and event.recordings carries that clip's media_ready
// flag - the same flag the recordings page disables its Play button on. A payload
// without the list reads as ready, so a playable clip is never disabled.
function eventRecordingPreparing(event) {
  if (event.recording_id == null || !Array.isArray(event.recordings)) return false;
  const recording = event.recordings.find((item) => item && String(item.id) === String(event.recording_id));
  return Boolean(recording && recording.media_ready === false);
}

// The Play action on an Events or Snapshots row: opens the clip it belongs to.
// A clip still being written cannot play yet, so it gets the disabled
// "Preparing..." action the recordings page uses instead of a link that would
// land on a recording which is not ready. Empty when there is no clip.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts (events/snapshots)
function eventPlayAction(event) {
  if (event.recording_id == null) return '';
  if (eventRecordingPreparing(event)) {
    return '<button class="secondary activity-item-action activity-item-action-icon" disabled title="Preparing..." aria-label="Preparing recording"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg></button>';
  }
  return `<a class="secondary activity-item-action activity-item-action-icon activity-item-action-play" href="/recordings/${encodeURIComponent(event.recording_id)}" title="Play" aria-label="Open recording for event ${escapeHtml(String(event.id))}"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg></a>`;
}

// False positives (app/false_positives.py): a detection the local AI model
// or a user judged not really there. Events and snapshots carry the decision
// as event.false_positive (1 = false positive, 0 = real, null = undecided);
// a recording reports { by, reason } when it counts as one.
function eventFalsePositive(event) {
  if (!event || Number(event.false_positive) !== 1) return null;
  const by = event.false_positive_by || 'user';
  const users = by === 'user' && event.false_positive_user ? [String(event.false_positive_user)] : [];
  return { by, reason: event.false_positive_reason || '', users };
}

function falsePositiveBadge(record) {
  if (!record) return '';
  // Marks by hand name who made them (servers that store it); older marks read "User".
  const users = Array.isArray(record.users) ? record.users.filter(Boolean).map(String) : [];
  const people = users.length ? users.join(', ') : 'User';
  const who = record.by === 'ai' ? 'AI' : record.by === 'mixed' ? `AI + ${users.length ? people : 'user'}` : people;
  const summary = record.by === 'ai'
    ? 'The AI model judged this a false positive.'
    : record.by === 'mixed'
      ? 'The AI model and a user marked these detections as false positives.'
      : `Marked as a false positive by ${users.length ? people : 'a user'}.`;
  const reason = String(record.reason || '').trim();
  const tip = escapeHtml(`${summary}${reason ? ` ${reason}` : ''}`);
  return `<span class="detection detection-false-positive" title="${tip}">🚫 False Positive · ${escapeHtml(who)}</span>`
    + (reason ? `<span class="info-tip" data-tip="${tip}" title="${tip}" tabindex="0" role="note" aria-label="False positive: ${tip}"></span>` : '');
}

// The AI's verdict on one detection (detections.ai_status, written by alert
// verification and the false-positive check), drawn as a small mark after
// its pill: ✓ confirmed, 🔄 reclassified, ✗ rejected, ? unsure.
const AI_DETECTION_MARKS = {
  confirmed: { mark: '✓', text: 'AI confirmed' },
  reclassified: { mark: '🔄', text: 'AI reclassified' },
  rejected: { mark: '✗', text: 'AI says not there' },
  unsure: { mark: '?', text: 'AI could not tell' },
};

function aiDetectionMark(detection) {
  const status = String(detection?.ai_status || '');
  const info = AI_DETECTION_MARKS[status];
  if (!info) return '';
  const original = status === 'reclassified' && detection.original_label
    ? ` (detected as ${titleCase(String(detection.original_label).replace(/_/g, ' '))})` : '';
  const reason = String(detection.ai_reason || '').trim();
  const tip = escapeHtml(`${info.text}${original}${reason ? `: ${reason}` : ''}`);
  return `<span class="detection-ai-mark detection-ai-mark-${status}" title="${tip}" aria-label="${tip}">${info.mark}</span>`;
}

// The strongest verdict for one label across a clip's events: a label the
// AI confirmed anywhere in the clip reads as confirmed.
function recordingLabelVerdict(recording, label) {
  const wanted = String(label || '').trim().toLowerCase();
  const order = ['confirmed', 'reclassified', 'unsure', 'rejected'];
  const events = [...(recording?.events || []), ...(recording?.event ? [recording.event] : [])];
  const found = events.flatMap((event) => event?.detections || [])
    .concat(recording?.detections || [])
    .filter((d) => String(d?.label || '').trim().toLowerCase() === wanted && order.includes(d.ai_status));
  found.sort((a, b) => order.indexOf(a.ai_status) - order.indexOf(b.ai_status));
  return found[0] || null;
}

// The toggle on an event, snapshot or recording row, for any signed-in user. ``marked`` is
// whether it is a false positive now; the button offers the other choice
// ("Not False Positive" records it as real, so the AI leaves it alone).
// ``iconOnly`` drops the text label (the Events and Recordings tables); the
// label then rides in the tooltip and aria-label.
function falsePositiveButton(kind, id, marked, { iconOnly = false } = {}) {
  if (!window.daygleAuth?.user) return '';
  const label = marked ? 'Not False Positive' : 'False Positive';
  const icon = marked
    ? '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>'
    : '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><line x1="4.93" y1="4.93" x2="19.07" y2="19.07"/></svg>';
  const safeId = escapeHtml(String(id));
  const hint = marked ? 'This detection was real' : 'Nothing real was detected here';
  const title = iconOnly ? `${label}: ${hint.charAt(0).toLowerCase()}${hint.slice(1)}` : hint;
  const iconClass = iconOnly ? ' activity-item-action-icon' : '';
  const text = iconOnly ? '' : `<span class="activity-action-label">${label}</span>`;
  return `<button type="button" class="secondary activity-item-action${iconClass} activity-item-action-false-positive" data-false-positive-kind="${escapeHtml(kind)}" data-false-positive-id="${safeId}" data-false-positive-value="${marked ? 'false' : 'true'}" title="${title}" aria-label="${label}: ${escapeHtml(kind)} ${safeId}">${icon}${text}</button>`;
}

// Delegated click handling for falsePositiveButton(). ``onChanged(kind, id,
// value, response)`` lets the page patch its row with the new state.
function bindFalsePositiveButtons(root, onChanged) {
  if (!root || root.dataset.falsePositiveBound) return;
  root.dataset.falsePositiveBound = '1';
  root.addEventListener('click', async (clickEvent) => {
    const button = clickEvent.target.closest('[data-false-positive-kind]');
    if (!button || !root.contains(button)) return;
    clickEvent.preventDefault();
    const kind = button.dataset.falsePositiveKind;
    const id = button.dataset.falsePositiveId;
    const value = button.dataset.falsePositiveValue === 'true';
    const path = kind === 'recording' ? `/api/recordings/${encodeURIComponent(id)}/false-positive`
      : `/api/events/${encodeURIComponent(id)}/false-positive`;
    button.disabled = true;
    try {
      const response = await api(path, { method: 'POST', body: JSON.stringify({ false_positive: value }) });
      showToast(value ? 'Marked as a false positive.' : 'Marked as a real detection.');
      if (typeof onChanged === 'function') onChanged(kind, id, value, response);
    } catch (error) {
      showToast(`Could not update: ${error.message}`, true);
      button.disabled = false;
    }
  });
}

// Operator-chosen per-label colours (Objects page), label -> '#rrggbb'.
// Object, motion and sound pills take their tint from this map so a pill
// matches the colour set on the Objects page ('motion' is the reserved key
// for the Motion Box Colour; sound classes use their sound id, e.g.
// 'dog_bark'). The map comes from /api/overlay/box_colors (the same effective
// map the canvas boxes use, group colours and defaults included). Until it
// loads - or when it fails - pills keep their default tint.
const DETECTION_PILL_HEX_RE = /^#[0-9a-f]{6}$/i;
let detectionPillColors = Object.create(null);

// Tint one object pill from the colour map, or clear it back to the default
// accent when the label has no configured colour.
function applyDetectionPillColor(pill) {
  if (!pill || typeof pill.dataset === 'undefined') return;
  const color = detectionPillColors[String(pill.dataset.detectionLabel || '').trim().toLowerCase()];
  if (color) {
    pill.classList.add('has-detection-color');
    pill.style.setProperty('--detection-color', color);
  } else {
    pill.classList.remove('has-detection-color');
    pill.style.removeProperty('--detection-color');
  }
}

const DETECTION_PILL_SELECTOR = '.detection-object[data-detection-label], .detection-motion[data-detection-label], .detection-sound[data-detection-label]';

// Re-colour every rendered object, motion or sound pill under ``root`` (default: the page).
function applyDetectionPillColors(root) {
  const scope = root && typeof root.querySelectorAll === 'function' ? root : (typeof document !== 'undefined' ? document : null);
  if (!scope) return;
  if (typeof scope.matches === 'function' && scope.matches(DETECTION_PILL_SELECTOR)) {
    applyDetectionPillColor(scope);
  }
  scope.querySelectorAll(DETECTION_PILL_SELECTOR).forEach(applyDetectionPillColor);
}

// Share the box colour map with the object pills. Called by the loader below
// and by overlay.js (setOverlayBoxColors) so playback pages fetch it once.
function setDetectionPillColors(colors) {
  const next = Object.create(null);
  if (colors && typeof colors === 'object') {
    for (const [label, color] of Object.entries(colors)) {
      const key = String(label || '').trim().toLowerCase();
      if (key && DETECTION_PILL_HEX_RE.test(String(color || ''))) next[key] = String(color).toLowerCase();
    }
  }
  detectionPillColors = next;
  applyDetectionPillColors();
}

let detectionPillColorsRequested = false;

// Fetch the map the first time an object pill is actually rendered. Pages with
// no object pills (Alerts, Sounds, ...) must not make this request.
function ensureDetectionPillColors() {
  if (detectionPillColorsRequested) return;
  if (typeof setOverlayBoxColors === 'function') return; // overlay.js loads it
  detectionPillColorsRequested = true;
  loadDetectionPillColors();
}

function loadDetectionPillColors() {
  if (typeof api !== 'function') return Promise.resolve();
  const ready = window.daygleAuthReady || Promise.resolve();
  return Promise.resolve(ready)
    .then(() => api('/api/overlay/box_colors'))
    .then((payload) => setDetectionPillColors(payload?.box_colors))
    .catch(() => { /* keep the default accent tint */ });
}

function detectionPill(label, confidence, isSound = false, count = 1) {
  const labelIsSound = isSound || isSoundLabel(label);
  const display = labelIsSound
    ? titleCase(String(label).replace(/_/g, ' '))
    : titleCase(String(label));
  const numericConfidence = confidence == null ? NaN : Number(confidence);
  const confidenceText = Number.isFinite(numericConfidence)
    ? ` · ${Math.round(numericConfidence * 100)}%`
    : '';
  // When the same label was detected across several events in one clip, a
  // single pill stands in for all of them (best confidence) plus a "×N"
  // multiplier -- so two Dog Bark events read as one "Dog Bark · 89% ×2"
  // pill instead of two near-identical pills stacked on the row.
  const numericCount = Math.round(Number(count));
  const countText = Number.isFinite(numericCount) && numericCount > 1
    ? ` <span class="detection-count">×${numericCount}</span>`
    : '';
  ensureDetectionPillColors();
  // Sound labels use their sound id ('dog_bark') as the colour key, matching
  // the Sound Colours pickers on the Sounds page.
  const colorKey = labelIsSound
    ? String(label || '').trim().toLowerCase().replace(/\s+/g, '_')
    : String(label || '').trim().toLowerCase();
  const color = detectionPillColors[colorKey];
  const colorClass = color ? ' has-detection-color' : '';
  const colorStyle = color ? ` style="--detection-color:${color}"` : '';
  if (labelIsSound) {
    return `<span class="detection detection-sound${colorClass}" data-detection-label="${escapeHtml(colorKey)}"${colorStyle}>🔊 ${escapeHtml(display)}${confidenceText}${countText}</span>`;
  }
  return `<span class="detection detection-object${colorClass}" data-detection-label="${escapeHtml(colorKey)}"${colorStyle}>${DETECTION_EYE_ICON} ${escapeHtml(display)}${confidenceText}${countText}</span>`;
}

// Colour pills rendered after the map arrives (lists stream in, rows are
// replaced) and re-colour any pills already on the page when it arrives.
if (typeof MutationObserver === 'function' && typeof document !== 'undefined' && document.documentElement) {
  new MutationObserver((mutations) => {
    if (!Object.keys(detectionPillColors).length) return;
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (node.nodeType === 1) applyDetectionPillColors(node);
      }
    }
  }).observe(document.documentElement, { childList: true, subtree: true });
}

// Amber "Still N Min" badge for a detection that fired a still-dwell alert
// (the Objects page "still for N minutes" setting): the object had been
// detected continuously still for N minutes -- a package left in view, a pet
// that settled down. Rendered beside the object pill on the dashboard and
// events list; the badge is absent for ordinary detections.
function stillAlertBadge(minutes) {
  const parsed = Number.parseInt(minutes, 10);
  const n = Number.isFinite(parsed) && parsed > 0 ? parsed : null;
  const label = n === null ? 'Still' : `Still ${n} Min`;
  const title = n === null ? 'Still alert' : `Still alert: detected continuously still for ${n} minutes`;
  return `<span class="detection detection-still-alert" title="${escapeHtml(title)}">${DETECTION_CLOCK_ICON} ${label}</span>`;
}

// Render the teal/green "Motion" pill (running-man icon + a percentage).
// Shared by the recordings list, dashboard activity feed and timeline so
// every surface shows the same chip styling. ``fraction`` is the share of the
// zone's pixels that changed (motion_fraction, 0-1) and is shown when known;
// motion confidence is that share over the scale fraction, capped at 1, so it
// reads 100% for most movement and is only the fallback for older clips.
function motionPill(confidence = null, fraction = null) {
  const numericFraction = fraction == null ? NaN : Number(fraction);
  // The Objects page stores the motion box colour under the reserved 'motion'
  // key, so the motion pill takes its tint from the same map as object pills.
  ensureDetectionPillColors();
  const color = detectionPillColors.motion;
  const colorClass = color ? ' has-detection-color' : '';
  const colorStyle = color ? ` style="--detection-color:${color}"` : '';
  if (Number.isFinite(numericFraction)) {
    const text = formatMotionFraction(numericFraction);
    const title = `${text} of the zone's pixels changed`;
    return `<span class="detection detection-motion${colorClass}" data-detection-label="motion"${colorStyle} title="${escapeHtml(title)}">${DETECTION_MOTION_ICON} Motion · ${text}</span>`;
  }
  const numericConfidence = confidence == null ? NaN : Number(confidence);
  const confidenceText = Number.isFinite(numericConfidence)
    ? ` · ${Math.round(numericConfidence * 100)}%`
    : '';
  return `<span class="detection detection-motion${colorClass}" data-detection-label="motion"${colorStyle}>${DETECTION_MOTION_ICON} Motion${confidenceText}</span>`;
}

// Changed-pixel share as a percentage: one decimal below 10% (small moves
// are the common case: a person across a wide yard is a few percent), whole
// numbers above.
function formatMotionFraction(fraction) {
  const percent = Math.max(0, Math.min(1, Number(fraction) || 0)) * 100;
  if (percent > 0 && percent < 0.1) return '<0.1%';
  return `${percent < 10 ? percent.toFixed(1) : Math.round(percent)}%`;
}

// Largest changed-pixel share among motion detections, or null when none of
// them recorded one (objects, and motion saved before the share was kept).
function motionFractionOf(detections) {
  let best = null;
  for (const d of (detections || [])) {
    if (!d || String(d.label || '').trim().toLowerCase() !== 'motion') continue;
    if (d.motion_fraction == null) continue;
    const value = Number(d.motion_fraction);
    if (Number.isFinite(value) && (best === null || value > best)) best = value;
  }
  return best;
}

// Render the neutral "Continuous" pill for always-on recording chunks.
// Continuous recordings carry no triggering detection, so the recordings
// list shows this chip (instead of the bare "No detections" fallback that
// reads as broken) to say the clip is a scheduled continuous segment.
function continuousPill() {
  return `<span class="detection detection-continuous">${DETECTION_CONTINUOUS_ICON} Continuous</span>`;
}

// ── Face-identity pills + filters (Recordings + Snapshots) ───────────────
// Face recognition annotates person detections in the live loop and stores a
// compact summary on the event metadata as
//   metadata.face_identities = { people: [{person_id, name, ...}], unknown: N }
// (see app/face_identity.py::face_identity_metadata). Faces are NOT a new
// top-level detection type -- a face only exists because a person was
// detected -- so these helpers render identity as an inline pill on the
// existing person/object row and let the pages filter by "which person" or
// "Unknown". Events that ran no face through recognition carry no
// ``face_identities`` key, so every helper below is a no-op for them and
// non-face deployments see nothing new.
const DETECTION_FACE_ICON = '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>';

// Normalise a stored ``face_identities`` object into
//   { people: Map(key -> {key, personId, name, count}), unknown: N }
// collapsing duplicate people (same person on several tracks/events) and
// coercing any malformed shape to empty. ``key`` is the stable filter token
// shared by the dropdown option value and the match test below: ``id:<pid>``
// for an enrolled person (falling back to ``name:<lower>`` for a legacy row
// that stored a name but no id).
function normalizeFaceIdentities(faceIdentities) {
  const fi = faceIdentities && typeof faceIdentities === 'object' ? faceIdentities : {};
  const people = new Map();
  const rawPeople = Array.isArray(fi.people) ? fi.people : [];
  for (const person of rawPeople) {
    if (!person || typeof person !== 'object') continue;
    const name = String(person.name || '').trim();
    const key = person.person_id != null
      ? `id:${person.person_id}`
      : (name ? `name:${name.toLowerCase()}` : '');
    if (!key) continue;
    const existing = people.get(key);
    if (existing) {
      existing.count += 1;
    } else {
      people.set(key, {
        key,
        personId: person.person_id != null ? person.person_id : null,
        name: name || 'Unknown person',
        count: 1,
      });
    }
  }
  const unknown = Math.max(0, Math.round(Number(fi.unknown) || 0));
  return { people, unknown };
}

function eventFaceIdentities(event) {
  const meta = (event && event.metadata) || {};
  return normalizeFaceIdentities(meta.face_identities);
}

// Merge the identities across every event linked to a recording -- the
// triggering ``event`` plus the clip's ``events`` array -- deduped by event id
// so an event that is both the trigger and a member is not counted twice. A
// person's ``count`` becomes the number of distinct events they appeared in
// over the clip (a "sightings" tally), which is why the recordings row renders
// the Unknown pill without a numeric count (see ``faceIdentityPills``): summing
// per-frame unknown faces across events would overstate how many strangers
// there were, while "seen" is honest.
function collectRecordingFaceIdentities(recording) {
  const merged = { people: new Map(), unknown: 0 };
  const seen = new Set();
  const sources = [];
  const pushSource = (event) => {
    if (!event || typeof event !== 'object') return;
    const id = event.id;
    if (id != null && seen.has(id)) return;
    if (id != null) seen.add(id);
    sources.push(event);
  };
  if (recording) {
    pushSource(recording.event);
    if (Array.isArray(recording.events)) recording.events.forEach(pushSource);
  }
  for (const source of sources) {
    const { people, unknown } = eventFaceIdentities(source);
    if (unknown > 0) merged.unknown += 1;
    for (const [key, person] of people) {
      const existing = merged.people.get(key);
      if (existing) existing.count += 1;
      else merged.people.set(key, { ...person, count: 1 });
    }
  }
  return merged;
}

function asNormalizedFaceIdentities(identities) {
  return identities && identities.people instanceof Map
    ? identities
    : normalizeFaceIdentities(identities);
}

// Render identity pills from either a raw ``face_identities`` object or an
// already-normalised structure. ``countUnknown`` is false for recordings
// (where the merged unknown tally is a sightings count, not a headcount) so
// the Unknown pill shows no ``×N`` there; snapshots (a single event/frame)
// pass the default true so "Unknown ×2" reads exactly.
function faceIdentityPills(identities, options = {}) {
  const norm = asNormalizedFaceIdentities(identities);
  const countUnknown = options.countUnknown !== false;
  const pills = [];
  for (const person of norm.people.values()) {
    const countText = person.count > 1 ? ` <span class="detection-count">×${person.count}</span>` : '';
    pills.push(`<span class="detection detection-face" title="Recognised person">${DETECTION_FACE_ICON} ${escapeHtml(person.name)}${countText}</span>`);
  }
  if (norm.unknown > 0) {
    const countText = countUnknown && norm.unknown > 1 ? ` <span class="detection-count">×${norm.unknown}</span>` : '';
    pills.push(`<span class="detection detection-face-unknown" title="Face not matched to an enrolled person">${DETECTION_FACE_ICON} Unknown${countText}</span>`);
  }
  return pills.join('');
}

// True when ``identities`` satisfies a face-filter selection. Values:
//   ''         -> no face filter (always matches)
//   'any'      -> any recognised or unknown face present
//   'unknown'  -> at least one unrecognised face
//   'id:<pid>' / 'name:<lower>' -> that specific enrolled person present
function matchesFaceFilter(identities, value) {
  if (!value) return true;
  const norm = asNormalizedFaceIdentities(identities);
  if (value === 'any') return norm.people.size > 0 || norm.unknown > 0;
  if (value === 'unknown') return norm.unknown > 0;
  return norm.people.has(value);
}

// A recording is "motion-only" when:
//  * it isn't a sound recording,
//  * no concrete object label is attached to it (the join-table labels
//    array and the per-event detections are both empty once the generic
//    trigger words are filtered out), and
//  * it isn't an always-on chunk (see ``isContinuousOnlyRecording``) -
//    a label-less event clip is motion-only even when continuous mode
//    stamped its trigger_type as 'continuous'.
//
// Used by every surface that renders a recording (recordings list, the
// playback modal on both pages, and the timeline) so the boundary lives in
// exactly one place.
function isMotionOnlyRecording(recording) {
  if (!recording) return false;
  if (recording?.event?.metadata?.source === 'sound-detection') return false;
  const labelCandidates = [];
  if (Array.isArray(recording.labels)) labelCandidates.push(...recording.labels);
  if (Array.isArray(recording.detections)) {
    for (const d of recording.detections) labelCandidates.push(d?.label);
  }
  const hasConcrete = labelCandidates.some((label) => {
    const normalized = String(label || '').trim().toLowerCase();
    return normalized && !GENERIC_TRIGGER_LABELS.has(normalized);
  });
  if (hasConcrete) return false;
  // Always-on chunks (no triggering event, no trigger label) are classified
  // as continuous, not motion; a label-less event clip is motion-only even
  // when continuous mode stamped its trigger_type as 'continuous'.
  if (isContinuousOnlyRecording(recording)) return false;
  return true;
}

// A recording is "continuous-only" when it is an always-on capture chunk: a
// trigger_type 'continuous' / 'none' / 'off' recording with no linked
// triggering event and no trigger label. This is the partner of
// ``isMotionOnlyRecording``: together they split the recording space into
// event-triggered clips (motion/object/sound) and always-on segments.
// Always-on chunks are identified structurally (no event link), NOT by the
// absence of object labels - a 1-hour chunk that happened to catch an object
// is still a continuous recording and must stay on the Continuous card.
function isContinuousOnlyRecording(recording) {
  if (!recording) return false;
  if (recording?.event?.metadata?.source === 'sound-detection') return false;
  // Event clips recorded while continuous mode is enabled are also stamped
  // trigger_type='continuous' (with the event's trigger label), so the event
  // link + label are what separate them from real always-on chunks.
  if (recording.event_id !== null && recording.event_id !== undefined) return false;
  if (recording.trigger_label) return false;
  const triggerType = String(recording.trigger_type || 'motion').trim().toLowerCase();
  return ['continuous', 'none', 'off'].includes(triggerType);
}

// Motion intensity lives as a 'motion'-labelled entry on either the event
// detections or any track frame. Surface the strongest one so the
// recordings list / modal / timeline can render "Motion · NN%" alongside
// the concrete-object pills.
function motionConfidenceFor(recording) {
  let best = null;
  const consider = (det) => {
    if (!det) return;
    if (String(det.label || '').trim().toLowerCase() !== 'motion') return;
    const c = Number(det.confidence);
    if (!Number.isFinite(c)) return;
    if (best === null || c > best) best = c;
  };
  for (const d of (recording?.detections || [])) consider(d);
  for (const sample of (recording?.track || [])) {
    for (const d of (sample?.detections || [])) consider(d);
  }
  return best;
}

// Changed-pixel share for a recording: its event detections and, when loaded,
// its playback track. Null when the clip predates motion_fraction.
function motionFractionFor(recording) {
  const values = [motionFractionOf(recording?.detections)];
  for (const sample of (recording?.track || [])) values.push(motionFractionOf(sample?.detections));
  const known = values.filter((value) => value !== null);
  return known.length ? Math.max(...known) : null;
}

// Mixed recordings keep their object classification, but still need a
// separate Motion pill anywhere their saved event/track contains frame motion.
// Keeping this reader beside motionConfidenceFor prevents Events, Recordings,
// Snapshots and the timeline from drifting on multi-event clips.
function recordingHasMotion(recording) {
  return motionConfidenceFor(recording) !== null
    || (recording?.detections || []).some((d) => String(d?.label || '').trim().toLowerCase() === 'motion')
    || (recording?.track || []).some((sample) => (sample?.detections || []).some((d) => String(d?.label || '').trim().toLowerCase() === 'motion'));
}

// ─── Shared recording helpers (recordings list + timeline) ────────────────
// The /api/recordings and /api/recordings/timeline endpoints return the same
// recording shape, so the recordings list and the timeline page share these
// readers here instead of keeping parallel copies that can silently drift
// (the Dog Bark legend bug was exactly such a drift). Page-specific bits that
// depend on per-page state - configuredLabels filtering, timeline colours -
// deliberately stay in their own files.
function isSoundRecording(recording) {
  return recording?.event?.metadata?.source === 'sound-detection';
}

// The detected objects a clip holds, whatever started it: its stored labels
// (or its events' detections on a clip without any), less trigger words and
// sounds. AI tags are reported apart and never count.
function recordingObjectLabels(recording) {
  const stored = Array.isArray(recording?.labels) && recording.labels.length
    ? recording.labels
    : (Array.isArray(recording?.events) ? recording.events : [])
      .flatMap((event) => (Array.isArray(event?.detections) ? event.detections : []).map((d) => d?.label));
  return [...new Set(stored
    .map((label) => String(label || '').trim().toLowerCase())
    .filter((label) => label && !GENERIC_TRIGGER_LABELS.has(label) && !isSoundLabel(label)))];
}

function recordingTriggerType(recording) {
  return String(recording.trigger_type || 'motion').trim().toLowerCase() || 'motion';
}

function recordingTriggerLabel(recording) {
  return String(recording.trigger_label || '').trim().toLowerCase() || null;
}

function recordingZoneNames(recording) {
  const names = new Set();
  const remember = (detection) => {
    if (isSoundLabel(detection?.label)) return;
    const zoneName = String(detection?.zone_name || '').trim();
    if (zoneName) names.add(zoneName);
  };
  for (const d of (recording.detections || [])) remember(d);
  // A sound has no zone, but an object that joined its clip may.
  if (isSoundRecording(recording)) {
    for (const event of (recording.events || [])) (event?.detections || []).forEach(remember);
  }
  // The live detection track (recording.track, loaded for the playback modal
  // and timeline) can carry zone names for objects detected after the trigger
  // event. Fold those in so the playback-card Zone row is complete even when
  // the event's detections table row lacks a zone name.
  for (const sample of (recording.track || [])) {
    for (const d of (sample?.detections || [])) remember(d);
  }
  return [...names];
}

// Returns an array of { label, confidence } sorted by confidence descending.
// One entry per unique detected label (deduped via recording.labels and the
// live track), each carrying its best-seen confidence. A clip a sound started
// lists its sounds first, then any object seen in it (marked ``object``).
function recordingDetectionSummary(recording) {
  if (isSoundRecording(recording)) {
    return [
      ...soundDetectionSummary(recording),
      ...objectDetectionSummary(recording)
        .filter((entry) => !isSoundLabel(entry.label))
        .map((entry) => ({ ...entry, object: true })),
    ];
  }
  return objectDetectionSummary(recording);
}

function objectDetectionSummary(recording) {
  // Build best-confidence map from the saved event detections and, when
  // present, the clip's live detection track. Multi-object recordings can pick
  // up additional labels while the clip is extended; those labels are persisted
  // in recording.labels, but their confidence may only exist in the track.
  const best = new Map();
  const rememberBest = (detection) => {
    const label = String(detection?.label || '').trim().toLowerCase();
    if (!label) return;
    const rawConfidence = Number(detection?.confidence);
    if (!Number.isFinite(rawConfidence)) return;
    if (!best.has(label) || rawConfidence > best.get(label)) best.set(label, rawConfidence);
  };
  for (const d of (recording.detections || [])) rememberBest(d);
  for (const sample of (recording.track || [])) {
    for (const d of (sample?.detections || [])) rememberBest(d);
  }
  // Persisted per-label confidence (recording_labels.confidence) covers secondary
  // objects that only appeared after the trigger, whose confidence is otherwise
  // absent from the event detections the list endpoints load.
  for (const [label, confidence] of Object.entries(recording.label_confidences || {})) {
    rememberBest({ label, confidence });
  }
  // Count how many distinct events contributed each concrete label so the
  // recordings list can show "Person ×2" when the same object triggered
  // several events inside one clip, rather than repeating the pill. Counting
  // per-event (not per raw detection) keeps the multiplier meaningful -- a
  // frame-by-frame track would otherwise inflate it into the hundreds.
  const eventCounts = labelEventCounts(recording);
  if (isSoundRecording(recording)) {
    // Its own detections are the sound event's; objects joined the clip later.
    for (const event of (Array.isArray(recording.events) ? recording.events : [])) {
      for (const d of (Array.isArray(event?.detections) ? event.detections : [])) rememberBest(d);
    }
  }
  // Use recording.labels as the authoritative label list when available.
  const authLabels = Array.isArray(recording.labels) && recording.labels.length
    ? recording.labels.map((l) => String(l || '').trim().toLowerCase()).filter((l) => l && !GENERIC_TRIGGER_LABELS.has(l))
    : Array.from(best.keys()).filter((l) => !GENERIC_TRIGGER_LABELS.has(l));
  return authLabels
    .map((label) => ({
      label,
      confidence: best.has(label) ? best.get(label) : null,
      count: eventCounts.get(label) || 1,
    }))
    .sort((a, b) => (b.confidence ?? -1) - (a.confidence ?? -1));
}

// Number of distinct events in a clip that carried each concrete object label.
// Each event contributes at most one increment per label (a Set per event) so
// a single event that localised the same object across many frames counts once.
function labelEventCounts(recording) {
  const counts = new Map();
  for (const event of (Array.isArray(recording?.events) ? recording.events : [])) {
    const detections = Array.isArray(event?.detections) ? event.detections : [];
    const labelsInEvent = new Set(
      detections
        .map((d) => String(d?.label || '').trim().toLowerCase())
        .filter((label) => label && !GENERIC_TRIGGER_LABELS.has(label)),
    );
    for (const label of labelsInEvent) counts.set(label, (counts.get(label) || 0) + 1);
  }
  return counts;
}

// Aggregate a sound recording's linked events into one entry per sound class,
// carrying the strongest confidence seen and a count of how many events fired
// that class. A clip that logged two dog barks reads as one "Dog Bark ×2" pill
// instead of two separate near-identical pills. Falls back to the recording's
// primary event metadata when no per-event detections are attached.
function soundDetectionSummary(recording) {
  const agg = new Map();
  const add = (rawLabel, confidence) => {
    const label = String(rawLabel || '').trim().toLowerCase();
    if (!label) return;
    const numeric = Number(confidence);
    const conf = Number.isFinite(numeric) ? numeric : null;
    const current = agg.get(label);
    if (!current) {
      agg.set(label, { confidence: conf, count: 1 });
      return;
    }
    current.count += 1;
    if (conf != null && (current.confidence == null || conf > current.confidence)) {
      current.confidence = conf;
    }
  };
  for (const event of (Array.isArray(recording?.events) ? recording.events : [])) {
    const detections = Array.isArray(event?.detections) ? event.detections : [];
    const soundDetections = detections.filter((d) => isSoundLabel(d && d.label));
    if (soundDetections.length) {
      for (const d of soundDetections) add(d.label, d.confidence);
      continue;
    }
    // An object that joined the clip is not a sound.
    if (detections.length) continue;
    const meta = event?.metadata || {};
    const label = meta.class_label || meta.label || event?.trigger_label;
    if (label) add(label, typeof meta.confidence === 'number' ? meta.confidence : null);
  }
  if (!agg.size) {
    const meta = recording.event?.metadata || {};
    const label = (meta.class_label || meta.label || recording.trigger_label || 'sound').toLowerCase();
    return [{ label, confidence: Number(meta.confidence || 0), count: 1 }];
  }
  return Array.from(agg.entries())
    .map(([label, value]) => ({ label, confidence: value.confidence, count: value.count }))
    .sort((a, b) => (b.confidence ?? -1) - (a.confidence ?? -1));
}

// ─── Shared log table formatting ──────────────────────────────────────────
// Audit + camera-log entries use the same locale-aware "Nov 4, 2025, 12:30:45"
// format. Centralised here so a future tweak (e.g. honouring the user's
// time-format preference on these lists) lands in one place rather than two.
// Log entries come from the audit_log + camera_log tables which store the
// wall-clock ISO timestamp the operator should see. ``formatDate`` honours
// the operator's preferred date/time format (via
// ``formatUserDate`` + ``formatUserTime``) and timezone
// (``window.daygleDatePrefs.timezone``). The previous implementation called
// ``.toLocaleString()`` with a fixed English-locale option object that
// ignored the operator preference - the camera-log and audit pages were
// out of step with the rest of the dashboard. Delegating here keeps both
// pages consistent with live / recordings / timeline in one place.
function formatLogTime(iso) {
  if (!iso) return '-';
  try {
    return formatDate(iso);
  } catch {
    return String(iso || '-');
  }
}

// ─── Shared log pagination size ───────────────────────────────────────────
// Audit + camera-log pages paginate identically (50 rows / page). Kept here
// so the limits stay in sync; if one ever needs to change the other follows.
const LOG_PAGE_SIZE = 50;

function renderTimeSelect(value, dataAttr, dataAttrValue) {
  const [hStr, mStr] = (value || '').split(':');
  const selH = hStr !== undefined && hStr !== '' ? parseInt(hStr, 10) : -1;
  const selM = mStr !== undefined && mStr !== '' ? parseInt(mStr, 10) : -1;
  const use12h = (window.daygleDatePrefs || {}).timeFormat === '12h';
  const minutes = Array.from({ length: 12 }, (_, i) => i * 5)
    .map((m) => `<option value="${String(m).padStart(2, '0')}"${selM === m ? ' selected' : ''}>${String(m).padStart(2, '0')}</option>`)
    .join('');

  let hourOpts;
  let ampmSel = '';
  if (use12h) {
    const isPm = selH >= 12;
    const h12 = selH < 0 ? -1 : selH % 12 === 0 ? 12 : selH % 12;
    hourOpts = Array.from({ length: 12 }, (_, i) => i + 1)
      .map((h) => `<option value="${h}"${h12 === h ? ' selected' : ''}>${h}</option>`)
      .join('');
    ampmSel = `<select class="time-select-ampm" aria-label="AM or PM"><option value="am"${!isPm && selH >= 0 ? ' selected' : ''}>AM</option><option value="pm"${isPm ? ' selected' : ''}>PM</option></select>`;
  } else {
    hourOpts = Array.from({ length: 24 }, (_, i) => `<option value="${String(i).padStart(2, '0')}"${selH === i ? ' selected' : ''}>${String(i).padStart(2, '0')}</option>`).join('');
  }

  return `<span class="time-select-wrap" ${dataAttr}="${escapeHtml(dataAttrValue)}"><select class="time-select-hour" aria-label="Hour"><option value="">--</option>${hourOpts}</select><span class="time-select-colon">:</span><select class="time-select-minute" aria-label="Minute"><option value="">--</option>${minutes}</select>${ampmSel}</span>`;
}

function timeSelectValue(wrap) {
  const hRaw = wrap.querySelector('.time-select-hour').value;
  const m = wrap.querySelector('.time-select-minute').value;
  if (!hRaw || !m) return null;
  const ampmEl = wrap.querySelector('.time-select-ampm');
  if (ampmEl) {
    let h = parseInt(hRaw, 10) % 12;
    if (ampmEl.value === 'pm') h += 12;
    return `${String(h).padStart(2, '0')}:${m}`;
  }
  return `${hRaw}:${m}`;
}

// Writes an HH:MM value into a renderTimeSelect picker. Snaps minutes to
// the nearest 5-minute step and clamps the result to 23:55 so deep-link
// / clock values that can't be represented (e.g. "14:23" -> "14:25",
// "23:59" -> "23:55") still land on a choice the picker can display.
// Mirrors the 12h↔24h conventions used by timeSelectValue and
// renderTimeSelect: hour 0 (midnight) and hour 12 (noon) both surface
// as "12" with the matching AM/PM, and the 24h writer pads to two
// digits ("00"-"23"). Programmatic writes do NOT fire a 'change' event
// on <select>, so callers that need the surrounding UI to react
// (loadRecordings, loadTimeline) invoke their own handler.
function setTimeSelectValue(wrap, hhmm) {
  if (!wrap) return;
  const [hStr, mStr] = String(hhmm || '').split(':');
  const h = parseInt(hStr, 10);
  if (!Number.isFinite(h)) return;
  const totalMinutes = h * 60 + (parseInt(mStr, 10) || 0);
  const clampedTotal = Math.max(0, Math.min(1439, totalMinutes));
  const snappedMinutes = Math.min(1435, Math.round(clampedTotal / 5) * 5);
  const snappedHour = Math.floor(snappedMinutes / 60);
  const snappedMinute = snappedMinutes % 60;
  const minuteEl = wrap.querySelector('.time-select-minute');
  const hourEl = wrap.querySelector('.time-select-hour');
  const ampmEl = wrap.querySelector('.time-select-ampm');
  if (minuteEl) minuteEl.value = String(snappedMinute).padStart(2, '0');
  if (ampmEl) {
    const h12 = snappedHour % 12 || 12;
    if (hourEl) hourEl.value = String(h12);
    ampmEl.value = snappedHour >= 12 ? 'pm' : 'am';
  } else if (hourEl) {
    hourEl.value = String(snappedHour).padStart(2, '0');
  }
}

// Dim a setting that another setting currently makes do nothing, and say why
// under it. The field stays enabled so its value is still saved and comes back
// into play when the other setting changes.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function setFieldInactive(field, inactive, reason) {
  const label = field && field.closest ? field.closest('label') : null;
  if (!label) return;
  label.classList.toggle('field-inactive', Boolean(inactive));
  let note = label.querySelector('.field-inactive-note');
  if (inactive) {
    if (!note) {
      note = document.createElement('small');
      note.className = 'field-inactive-note';
      label.appendChild(note);
    }
    note.textContent = reason;
  } else if (note) {
    note.remove();
  }
}

function titleCase(value) {
  return String(value || '')
    .split(/[\s_]+/)
    .filter(Boolean)
    .map((token) => token.charAt(0).toUpperCase() + token.slice(1))
    .join(' ');
}

// Words the log pages keep as acronyms when turning a machine key into a
// label (``gpu_fallback`` -> ``GPU Fallback``, ``sha256`` -> ``SHA-256``).
const LOG_LABEL_ACRONYMS = {
  ai: 'AI', api: 'API', cpu: 'CPU', gpu: 'GPU', fps: 'FPS', id: 'ID', ids: 'IDs',
  int8: 'INT8', ip: 'IP', json: 'JSON', nms: 'NMS', onnx: 'ONNX', ptz: 'PTZ',
  rtsp: 'RTSP', sha256: 'SHA-256', tflite: 'TFLite', url: 'URL', yamnet: 'YAMNet',
};

// Title Case label for a log machine key (event type, details key, step).
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function logLabel(value) {
  return String(value || '')
    .split(/[\s_]+/)
    .filter(Boolean)
    .map((token) => LOG_LABEL_ACRONYMS[token.toLowerCase()]
      || token.charAt(0).toUpperCase() + token.slice(1))
    .join(' ');
}

// Normalise the persisted shape of an email-recipients field so the
// /sounds and /zones rule editors agree on what the backend needs to see.
// Inputs arrive in two shapes: (1) a comma-separated string from the rule
// row's <input type="email"> field, (2) a list of strings from the JSON
// round-trip. Both collapse to the canonical ``Array<string> of trimmed,
// non-empty addresses`` that the API expects.
function normalizeEmailList(value) {
  const source = Array.isArray(value) ? value : String(value || '').split(',');
  return source.map((recipient) => String(recipient).trim()).filter(Boolean);
}

// Preserve user references chosen on Alerts when Zones re-sends the whole rule.
function normalizePushRecipients(value) {
  const refs = normalizeEmailList(value).flatMap((entry) => {
    const match = USER_RECIPIENT_RE.exec(entry);
    return match ? [`user:${BigInt(match[1])}`] : [];
  });
  return [...new Set(refs)];
}

// ─── Recipient picker (Alerts page, Settings > camera offline) ─────────────
// Email and push recipients are picked from the system's users rather than
// typed in. A ticked user is stored as ``user:<id>`` and the server looks up
// that user's current email address or ntfy topic (set on their Profile) when
// it sends (app/alert_recipients.py), so a change or a deactivated user takes
// effect without editing every alert. A plain email address left over from
// before this picker is converted to its user on load when it matches one;
// entries that reach nobody are kept and listed so they can be unticked,
// never dropped.
const USER_RECIPIENT_RE = /^user:(\d+)$/i;

// What each channel needs from a user, and how the picker words it.
const RECIPIENT_CHANNELS = {
  email: {
    legend: 'Email Recipients',
    contact: (user) => (String(user.email || '').includes('@') ? String(user.email).trim() : ''),
    noun: 'email',
    missing: 'No email address',
    none: 'No users have an email address yet. Add one on the <a href="/users">Users</a> page.',
  },
  push: {
    legend: 'Push Recipients',
    contact: (user) => String(user.ntfy_topic || '').trim(),
    noun: 'push',
    missing: 'No push topic',
    none: 'No users have a push topic yet. Each user sets one on their <a href="/profile">Profile</a> page (admins can on the <a href="/users">Users</a> page).',
  },
};

function userRecipientId(value) {
  const match = USER_RECIPIENT_RE.exec(String(value || '').trim());
  return match ? Number(match[1]) : null;
}

function userDisplayName(user) {
  const fullName = [user.first_name, user.last_name].map((part) => String(part || '').trim()).filter(Boolean).join(' ');
  return fullName || String(user.username || '').trim() || String(user.email || '').trim() || `User ${user.id}`;
}

function isActiveUser(user) {
  return Boolean(user) && user.is_active !== false && user.is_active !== 0;
}

function isRecipientUser(user, channel = 'email') {
  return isActiveUser(user) && Boolean(RECIPIENT_CHANNELS[channel].contact(user));
}

// Swap plain addresses that belong to an active user for that user's
// reference, keeping order and dropping duplicates. Strings (people rules
// store a comma-separated string) come back as strings.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function toRecipientRefs(value, users) {
  const byEmail = new Map();
  (users || []).filter((user) => isRecipientUser(user, 'email')).forEach((user) => {
    const key = String(user.email).trim().toLowerCase();
    if (!byEmail.has(key)) byEmail.set(key, `user:${user.id}`);
  });
  const seen = new Set();
  const refs = [];
  normalizeEmailList(value).forEach((entry) => {
    const id = userRecipientId(entry);
    const ref = id !== null ? `user:${id}` : (byEmail.get(entry.toLowerCase()) || entry);
    if (seen.has(ref.toLowerCase())) return;
    seen.add(ref.toLowerCase());
    refs.push(ref);
  });
  return Array.isArray(value) ? refs : refs.join(', ');
}

function recipientOptions(selected, users, channel = 'email') {
  const config = RECIPIENT_CHANNELS[channel];
  const chosen = normalizeEmailList(selected).map((entry) => {
    const id = userRecipientId(entry);
    return id !== null ? `user:${id}` : entry;
  });
  const chosenKeys = new Set(chosen.map((entry) => entry.toLowerCase()));
  const options = (users || []).filter((user) => isRecipientUser(user, channel))
    .map((user) => ({ value: `user:${user.id}`, name: userDisplayName(user), detail: config.contact(user), checked: chosenKeys.has(`user:${user.id}`), orphan: false }))
    .sort((a, b) => a.name.localeCompare(b.name));
  const listed = new Set(options.map((option) => option.value));
  chosen.forEach((entry) => {
    if (listed.has(entry.toLowerCase())) return;
    listed.add(entry.toLowerCase());
    const id = userRecipientId(entry);
    if (id === null) {
      options.push({ value: entry, name: entry, detail: 'Not a user', checked: true, orphan: true });
      return;
    }
    const user = (users || []).find((item) => Number(item.id) === id);
    options.push({
      value: entry,
      name: user ? userDisplayName(user) : `Deleted user #${id}`,
      detail: !user ? `Gets no ${config.noun}` : !isActiveUser(user) ? `Inactive, gets no ${config.noun}` : config.missing,
      checked: true,
      orphan: true,
    });
  });
  return options;
}

// ``channel`` is 'email' or 'push'. ``emptyNote`` is shown under the list
// (e.g. where the alert falls back to a default address or topic).
// ``legend`` overrides the channel's heading.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function renderRecipientPicker(selected, users, { emptyNote = '', channel = 'email', legend = '' } = {}) {
  const config = RECIPIENT_CHANNELS[channel];
  const options = recipientOptions(selected, users, channel);
  const body = options.length
    ? options.map((option) => `<label class="alerts-recipient-option${option.orphan ? ' is-orphan' : ''}" title="${escapeHtml(option.orphan ? `No ${config.noun} goes to this entry from the user list. Untick it to remove it.` : option.detail)}"><input type="checkbox" data-recipient value="${escapeHtml(option.value)}" ${option.checked ? 'checked' : ''}><span class="alerts-recipient-name">${escapeHtml(option.name)}</span><span class="alerts-recipient-email">${escapeHtml(option.detail)}</span></label>`).join('')
    : `<p class="form-help muted">${config.none}</p>`;
  const note = emptyNote ? `<p class="form-help muted alerts-recipient-empty-note">${escapeHtml(emptyNote)}</p>` : '';
  return `<fieldset class="alerts-recipient-field" data-recipient-picker="${channel}"><legend>${escapeHtml(legend || config.legend)}</legend><div class="alerts-recipient-list">${body}</div>${note}</fieldset>`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function pickedRecipients(picker) {
  return [...picker.querySelectorAll('input[data-recipient]:checked')].map((input) => input.value);
}

// ─── Behavioural tripwire (Tier 1: directional line-crossing) ───────────────
// Pure geometry + normalisation for the per-zone "tripwire" line drawn on the
// Zones canvas (web/zone_canvas.js) and stored on ``zone.tripwire``. Mirrors the
// backend (app/behaviour.py + app/zone_schema.py::normalize_zone_tripwire) so
// the on-canvas preview, the direction arrow, and which lines count as "valid"
// all agree with what the server will actually fire on. Lives in the shared
// bundle (not the zone scripts) so it loads on every page and is unit-testable via the
// utils.js vm harness (the same pattern as the motion-boundary helpers).

const TRIPWIRE_DIRECTIONS = ['forward', 'backward', 'both'];

// Match normalize_zone_point()'s 4-dp rounding so a client-drawn endpoint and
// the value the server stores round-trip to the exact same coordinates.
function roundTripwireCoord(value) {
  return Math.round((Number(value) || 0) * 1e4) / 1e4;
}

function tripwireClamp01(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return Math.max(0, Math.min(1, number));
}

// Coerce a tripwire endpoint ({x,y} or [x,y]) to a clamped {x,y}, or null.
function tripwirePoint(value) {
  let x = null;
  let y = null;
  if (Array.isArray(value) && value.length >= 2) {
    x = tripwireClamp01(value[0]);
    y = tripwireClamp01(value[1]);
  } else if (value && typeof value === 'object') {
    x = tripwireClamp01(value.x);
    y = tripwireClamp01(value.y);
  }
  return x == null || y == null ? null : { x, y };
}

// A zone's normalized bounding box, from its polygon points when present or its
// legacy x/y/width/height. Width/height are floored so a default line placed
// inside a degenerate zone never collapses to a point.
function tripwireZoneBounds(zone) {
  const points = zone && Array.isArray(zone.points) ? zone.points : null;
  if (points && points.length >= 2) {
    const xs = points.map((point) => Number(point && point.x)).filter(Number.isFinite);
    const ys = points.map((point) => Number(point && point.y)).filter(Number.isFinite);
    if (xs.length && ys.length) {
      const x = Math.min(...xs);
      const y = Math.min(...ys);
      return { x, y, width: Math.max(0.02, Math.max(...xs) - x), height: Math.max(0.02, Math.max(...ys) - y) };
    }
  }
  const num = (value, fallback) => (Number.isFinite(Number(value)) ? Number(value) : fallback);
  const x = Math.max(0, Math.min(1, num(zone && zone.x, 0)));
  const y = Math.max(0, Math.min(1, num(zone && zone.y, 0)));
  return { x, y, width: Math.max(0.02, num(zone && zone.width, 1 - x)), height: Math.max(0.02, num(zone && zone.height, 1 - y)) };
}

// A sensible starting line for a zone with no tripwire yet: a horizontal
// segment across the middle of the zone, inset from the edges so both endpoints
// sit inside the area and are easy to grab. Never degenerate.
function tripwireDefaultLine(zone) {
  const bounds = tripwireZoneBounds(zone);
  const midY = roundTripwireCoord(bounds.y + bounds.height / 2);
  const inset = Math.min(0.12, bounds.width * 0.2);
  let left = bounds.x + inset;
  let right = bounds.x + bounds.width - inset;
  if (right - left < 0.05) {
    // Very narrow zone: centre a fixed-width segment inside the frame instead.
    const centre = Math.max(0, Math.min(1, bounds.x + bounds.width / 2));
    left = Math.max(0, centre - 0.1);
    right = Math.min(1, Math.max(left + 0.1, centre + 0.1));
  }
  return {
    a: { x: roundTripwireCoord(Math.max(0, left)), y: midY },
    b: { x: roundTripwireCoord(Math.min(1, right)), y: midY },
  };
}

// Signed orientation of point c relative to the directed line a->b:
//   > 0 : c is LEFT of a->b,  < 0 : RIGHT,  == 0 : collinear.
// Identical sign convention to app/behaviour.py::_orientation, so "forward"
// here (left -> right) is exactly the crossing the backend fires on.
function tripwireOrientation(a, b, c) {
  return (b.x - a.x) * (c.y - a.y) - (b.y - a.y) * (c.x - a.x);
}

// Unit vector from the line's midpoint toward the FORWARD destination side (the
// RIGHT side of a->b, where a forward crossing ends up), or null for a
// degenerate line. In frame coordinates (x right, y down) this is (uy, -ux) for
// the unit tangent (ux, uy) -- it lands where tripwireOrientation(a,b,·) < 0,
// so the drawn arrow always points the way a "forward" crossing travels.
function tripwireForwardNormal(a, b) {
  const dx = b.x - a.x;
  const dy = b.y - a.y;
  const length = Math.hypot(dx, dy);
  if (length < 1e-9) return null;
  return { x: dy / length, y: -dx / length };
}

function tripwireMidpoint(a, b) {
  return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 };
}

// Client-side mirror of normalize_zone_tripwire(): returns a normalized
// tripwire object, or null when no usable line is configured -- so a zone
// without a valid tripwire drops the field entirely, exactly like the backend.
// A degenerate line (coincident endpoints) is rejected.
function normalizeTripwire(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const a = tripwirePoint(raw.a);
  const b = tripwirePoint(raw.b);
  if (!a || !b) return null;
  if (Math.abs(a.x - b.x) < 1e-6 && Math.abs(a.y - b.y) < 1e-6) return null;
  let direction = String(raw.direction || 'both').trim().toLowerCase();
  if (!TRIPWIRE_DIRECTIONS.includes(direction)) direction = 'both';
  let cooldown = Number.parseInt(raw.cooldown_seconds, 10);
  if (raw.cooldown_seconds == null || !Number.isFinite(cooldown)) cooldown = 30;
  else cooldown = Math.max(0, cooldown);
  const labels = Array.isArray(raw.labels)
    ? [...new Set(raw.labels.map((label) => String(label).trim().toLowerCase()).filter(Boolean))]
    : [];
  return {
    enabled: normalizeRuleBoolean(raw.enabled, true),
    name: String(raw.name || 'Tripwire').trim() || 'Tripwire',
    a: { x: roundTripwireCoord(a.x), y: roundTripwireCoord(a.y) },
    b: { x: roundTripwireCoord(b.x), y: roundTripwireCoord(b.y) },
    direction,
    labels,
    cooldown_seconds: cooldown,
    record_on_detect: normalizeRuleBoolean(raw.record_on_detect, true),
    email_enabled: normalizeRuleBoolean(raw.email_enabled, false),
    email_recipients: normalizeEmailList(raw.email_recipients),
    push_enabled: normalizeRuleBoolean(raw.push_enabled, false),
    // Push recipients chosen on the Alerts page. Mirrors
    // app.zone_schema.normalize_zone_tripwire; dropping it here would clear
    // them on the next Zones save.
    push_recipients: normalizePushRecipients(raw.push_recipients),
    // Notify quiet-hours window (edited on the Alerts page). Preserved here so
    // a Zones save can't drop delivery settings made on Alerts; the backend
    // re-normalises to zero-padded HH:MM.
    notify_start: tripwireHhmm(raw.notify_start),
    notify_end: tripwireHhmm(raw.notify_end),
  };
}

// Coerce an HH:MM time to a canonical zero-padded string, or null. Kept lenient
// (the backend's normalize_hhmm is authoritative on save); rejects anything
// that isn't hours 0-23 and minutes 0-59.
function normalizeRuleBoolean(value, defaultValue) {
  if (value == null) return defaultValue;
  if (typeof value === 'boolean') return value;
  return ['1', 'true', 'yes', 'on', 'enabled'].includes(String(value).trim().toLowerCase());
}

function tripwireHhmm(value) {
  const match = /^(\d{1,2}):(\d{2})$/.exec(String(value == null ? '' : value).trim());
  if (!match) return null;
  const hours = Number(match[1]);
  const minutes = Number(match[2]);
  if (hours > 23 || minutes > 59) return null;
  return `${String(hours).padStart(2, '0')}:${match[2]}`;
}

// ─── Behavioural loiter rule (Tier 2: statistical long-dwell) ───────────────
// Client mirror of app/zone_schema.py::normalize_zone_loiter, used by the Zones
// save path so a save never drops delivery settings made on the Alerts page and
// the in-memory shape matches what the backend stores. Returns null when no
// loiter rule is present (the field is then dropped, keeping the zone's shape).
function normalizeLoiter(raw) {
  if (!raw || typeof raw !== 'object') return null;
  let minDwell = Number.parseInt(raw.min_dwell_seconds, 10);
  if (raw.min_dwell_seconds == null || !Number.isFinite(minDwell)) minDwell = 30;
  minDwell = Math.max(1, minDwell);
  let sensitivity = Number(raw.sensitivity);
  if (raw.sensitivity == null || !Number.isFinite(sensitivity)) sensitivity = 3.0;
  sensitivity = Math.round(Math.max(0, Math.min(10, sensitivity)) * 1000) / 1000;
  let cooldown = Number.parseInt(raw.cooldown_seconds, 10);
  if (raw.cooldown_seconds == null || !Number.isFinite(cooldown)) cooldown = 120;
  cooldown = Math.max(0, cooldown);
  const labels = Array.isArray(raw.labels)
    ? [...new Set(raw.labels.map((label) => String(label).trim().toLowerCase()).filter(Boolean))]
    : [];
  return {
    enabled: normalizeRuleBoolean(raw.enabled, true),
    name: String(raw.name || 'Loitering').trim() || 'Loitering',
    labels,
    min_dwell_seconds: minDwell,
    sensitivity,
    cooldown_seconds: cooldown,
    record_on_detect: normalizeRuleBoolean(raw.record_on_detect, true),
    email_enabled: normalizeRuleBoolean(raw.email_enabled, false),
    email_recipients: normalizeEmailList(raw.email_recipients),
    push_enabled: normalizeRuleBoolean(raw.push_enabled, false),
    push_recipients: normalizePushRecipients(raw.push_recipients),
    notify_start: tripwireHhmm(raw.notify_start),
    notify_end: tripwireHhmm(raw.notify_end),
  };
}

// Client mirror of app/zone_schema.py::normalize_zone_time (Tier-2 unusual
// time-of-day), used by the Zones save path. Same contract as normalizeLoiter:
// returns null when no rule is present so the field is dropped, else the
// normalized policy with delivery/quiet-hours preserved.
function normalizeTime(raw) {
  if (!raw || typeof raw !== 'object') return null;
  let threshold = Number(raw.threshold);
  if (raw.threshold == null || !Number.isFinite(threshold)) threshold = 0.15;
  threshold = Math.round(Math.max(0, Math.min(1, threshold)) * 10000) / 10000;
  let cooldown = Number.parseInt(raw.cooldown_seconds, 10);
  if (raw.cooldown_seconds == null || !Number.isFinite(cooldown)) cooldown = 1800;
  cooldown = Math.max(0, cooldown);
  const labels = Array.isArray(raw.labels)
    ? [...new Set(raw.labels.map((label) => String(label).trim().toLowerCase()).filter(Boolean))]
    : [];
  return {
    enabled: normalizeRuleBoolean(raw.enabled, true),
    name: String(raw.name || 'Unusual Time').trim() || 'Unusual Time',
    labels,
    threshold,
    cooldown_seconds: cooldown,
    record_on_detect: normalizeRuleBoolean(raw.record_on_detect, true),
    email_enabled: normalizeRuleBoolean(raw.email_enabled, false),
    email_recipients: normalizeEmailList(raw.email_recipients),
    push_enabled: normalizeRuleBoolean(raw.push_enabled, false),
    push_recipients: normalizePushRecipients(raw.push_recipients),
    notify_start: tripwireHhmm(raw.notify_start),
    notify_end: tripwireHhmm(raw.notify_end),
  };
}

// Client mirror of app/zone_schema.py::normalize_zone_activity (Tier-2 activity
// spike), used by the Zones save path. Same contract as the other behaviour
// normalizers: null when absent (field dropped), else the normalized policy.
function normalizeActivity(raw) {
  if (!raw || typeof raw !== 'object') return null;
  let minCount = Number.parseInt(raw.min_count, 10);
  if (raw.min_count == null || !Number.isFinite(minCount)) minCount = 5;
  minCount = Math.max(1, minCount);
  let sensitivity = Number(raw.sensitivity);
  if (raw.sensitivity == null || !Number.isFinite(sensitivity)) sensitivity = 3.0;
  sensitivity = Math.round(Math.max(0, Math.min(10, sensitivity)) * 1000) / 1000;
  let cooldown = Number.parseInt(raw.cooldown_seconds, 10);
  if (raw.cooldown_seconds == null || !Number.isFinite(cooldown)) cooldown = 900;
  cooldown = Math.max(0, cooldown);
  const labels = Array.isArray(raw.labels)
    ? [...new Set(raw.labels.map((label) => String(label).trim().toLowerCase()).filter(Boolean))]
    : [];
  return {
    enabled: normalizeRuleBoolean(raw.enabled, true),
    name: String(raw.name || 'Activity Spike').trim() || 'Activity Spike',
    labels,
    min_count: minCount,
    sensitivity,
    cooldown_seconds: cooldown,
    record_on_detect: normalizeRuleBoolean(raw.record_on_detect, true),
    email_enabled: normalizeRuleBoolean(raw.email_enabled, false),
    email_recipients: normalizeEmailList(raw.email_recipients),
    push_enabled: normalizeRuleBoolean(raw.push_enabled, false),
    push_recipients: normalizePushRecipients(raw.push_recipients),
    notify_start: tripwireHhmm(raw.notify_start),
    notify_end: tripwireHhmm(raw.notify_end),
  };
}

// ─── Behavioural co-presence rule (multi-object alerts) ─────────────────────
// Client mirror of app/zone_schema.py::normalize_zone_co_presence, used by the
// Zones save path. Same contract as the other behaviour normalizers: null when
// absent (field dropped), else the normalized policy with delivery and
// quiet-hours preserved so a Zones save cannot erase settings made on Alerts.
const CO_PRESENCE_DEFAULT_WINDOW_SECONDS = 15;
const CO_PRESENCE_MAX_WINDOW_SECONDS = 300;

function coPresenceLabels(value) {
  const source = Array.isArray(value) ? value : (typeof value === 'string' ? value.split(',') : []);
  return [...new Set(source.map((label) => String(label).trim().toLowerCase()).filter(Boolean))]
    .filter((label) => label !== 'motion' && label !== 'face');
}

function normalizeCoPresence(raw) {
  if (!raw || typeof raw !== 'object') return null;
  const allOf = coPresenceLabels(raw.all_of);
  // A label is either required or an alternative, never both.
  const anyOf = coPresenceLabels(raw.any_of).filter((label) => !allOf.includes(label));
  let windowSeconds = Number.parseInt(raw.window_seconds, 10);
  if (raw.window_seconds == null || !Number.isFinite(windowSeconds)) windowSeconds = CO_PRESENCE_DEFAULT_WINDOW_SECONDS;
  windowSeconds = Math.max(1, Math.min(CO_PRESENCE_MAX_WINDOW_SECONDS, windowSeconds));
  let cooldown = Number.parseInt(raw.cooldown_seconds, 10);
  if (raw.cooldown_seconds == null || !Number.isFinite(cooldown)) cooldown = 60;
  cooldown = Math.max(0, cooldown);
  return {
    enabled: normalizeRuleBoolean(raw.enabled, true),
    name: String(raw.name || 'Co-presence').trim() || 'Co-presence',
    all_of: allOf,
    any_of: anyOf,
    window_seconds: windowSeconds,
    cooldown_seconds: cooldown,
    record_on_detect: normalizeRuleBoolean(raw.record_on_detect, true),
    email_enabled: normalizeRuleBoolean(raw.email_enabled, false),
    email_recipients: normalizeEmailList(raw.email_recipients),
    push_enabled: normalizeRuleBoolean(raw.push_enabled, false),
    push_recipients: normalizePushRecipients(raw.push_recipients),
    notify_start: tripwireHhmm(raw.notify_start),
    notify_end: tripwireHhmm(raw.notify_end),
    suppress_object_alerts: normalizeRuleBoolean(raw.suppress_object_alerts, false),
  };
}

// ─── User display preferences (date_format / time_format) ──────────────────
// Populated by nav.js after /api/auth/me resolves, but exposed as early as
// possible so every page (dashboard, events, alerts, recordings, etc.) renders
// timestamps the way the user configured on the Profile page. Defaults match
// the previous toLocaleString() behaviour so any caller that runs before the
// auth fetch settles still gets a sensible value.
window.daygleDatePrefs = window.daygleDatePrefs || { dateFormat: 'locale', timeFormat: '24h' };

function setDaygleDatePrefs(prefs) {
  if (!prefs) return;
  if (prefs.date_format) window.daygleDatePrefs.dateFormat = prefs.date_format;
  else if (prefs.dateFormat) window.daygleDatePrefs.dateFormat = prefs.dateFormat;
  if (prefs.time_format) window.daygleDatePrefs.timeFormat = prefs.time_format;
  else if (prefs.timeFormat) window.daygleDatePrefs.timeFormat = prefs.timeFormat;
  if (prefs.temp_unit || prefs.tempUnit) {
    setDaygleTempUnit(prefs.temp_unit || prefs.tempUnit);
  }
  // Pages that already render can opt-in to a refresh hook (e.g. to redraw
  // timestamps after the user changes their profile). The hook is no-op by
  // default; pages override it on demand.
  if (typeof window.daygleDatePrefsChanged === 'function') {
    try { window.daygleDatePrefsChanged(window.daygleDatePrefs); } catch (_err) { /* ignore */ }
  }
}

// ─── Temperature display unit (Celsius / Fahrenheit) ──────────────────────
// The per-account choice saved on the Profile page (users.temp_unit) decides
// how temperatures are shown - the GPU card on Admin > System and the GPU
// Health thresholds on Settings > Maintenance. Everything stored or
// configured in the app stays in Celsius (nvidia-smi reports Celsius and the
// GPU Health thresholds are stored in Celsius), so this layer only converts
// for display and back when a form is submitted. Seeded on every page by
// nav.js alongside the date/time preferences and carried on the same
// cross-tab broadcast below.
window.daygleTempUnit = 'c';

function normalizeDaygleTempUnit(unit) {
  return String(unit || '').trim().toLowerCase() === 'f' ? 'f' : 'c';
}

function setDaygleTempUnit(unit) {
  window.daygleTempUnit = normalizeDaygleTempUnit(unit);
}

function getDaygleTempUnit() {
  return window.daygleTempUnit;
}

function daygleTemperatureSymbol(unit = window.daygleTempUnit) {
  return normalizeDaygleTempUnit(unit) === 'f' ? '°F' : '°C';
}

// Celsius → the user's unit, or null for a missing/non-numeric reading so
// callers can render their own placeholder.
function daygleTemperatureInUnit(celsius, unit = window.daygleTempUnit) {
  // ``Number(null)`` and ``Number('')`` are both 0, which would render a
  // missing reading as a real 0 °C - treat those (and booleans) as absent.
  if (celsius === null || celsius === undefined || typeof celsius === 'boolean') return null;
  if (typeof celsius === 'string' && celsius.trim() === '') return null;
  const value = Number(celsius);
  if (!Number.isFinite(value)) return null;
  return normalizeDaygleTempUnit(unit) === 'f' ? ((value * 9) / 5) + 32 : value;
}

// The user's unit → Celsius, or null for a missing/non-numeric value. Forms
// that edit a stored Celsius setting (GPU Health thresholds) use this on
// submit so the API keeps receiving Celsius. Unrounded: callers decide the
// precision (the integer settings round).
function daygleTemperatureFromUnit(value, unit = window.daygleTempUnit) {
  if (value === null || value === undefined || typeof value === 'boolean') return null;
  if (typeof value === 'string' && value.trim() === '') return null;
  const numeric = Number(value);
  if (!Number.isFinite(numeric)) return null;
  return normalizeDaygleTempUnit(unit) === 'f' ? ((numeric - 32) * 5) / 9 : numeric;
}

// Display-ready temperature, e.g. "85°C" / "185°F". ``decimals`` defaults to
// 0 because GPU readings are whole degrees.
function formatTemperature(celsius, options = {}) {
  const unit = options.unit ?? window.daygleTempUnit;
  const decimals = Number.isInteger(options.decimals) ? options.decimals : 0;
  const value = daygleTemperatureInUnit(celsius, unit);
  if (value === null) return '-';
  return `${value.toFixed(decimals)}${daygleTemperatureSymbol(unit)}`;
}

// ─── Cross-tab broadcast (Profile page → every other open Daygle tab) ──────
// Used after the user saves a new date_format / time_format on the Profile
// page. BroadcastChannel gives instant in-tab delivery on modern browsers;
// localStorage fires `storage` events on every other tab as a fallback so
// the change still propagates on browsers without BroadcastChannel support
// (and survives a quick page reload because the value is persisted).
const DAYGLE_PREFS_CHANNEL = 'daygle-prefs';
const DAYGLE_PREFS_STORAGE_KEY = 'daygle.datePrefs';
const DAYGLE_PREFS_MESSAGE_TYPE = 'daygle-date-prefs';

// ─── Page-preference storage keys ──────────────────────────────────────────
// The recordings, timeline and live pages used to declare their own per-page
// localStorage key for the detection-tracking overlay toggle. Moving them
// here keeps the constants discoverable via window.daygleUi, stops future
// page scripts from re-declaring them locally, and gives a single place to
// bump namespacing. The recordings + timeline keys are deliberately kept
// INDEPENDENT so toggling the overlay on /recordings doesn't quietly flip
// the same preference on /timeline - unify them only if a global "always
// show detection tracking" preference is desired.
const RECORDINGS_OVERLAY_TOGGLE_KEY = 'daygle.recordings.overlay.enabled';
const TIMELINE_OVERLAY_TOGGLE_KEY = 'daygle.timeline.overlay.enabled';
const LIVE_AI_TRACK_KEY = 'daygle.live.overlay.track.enabled';

function broadcastDaygleDatePrefs(prefs) {
  if (!prefs) return;
  const payload = JSON.stringify({
    type: DAYGLE_PREFS_MESSAGE_TYPE,
    dateFormat: prefs.dateFormat || prefs.date_format || window.daygleDatePrefs.dateFormat,
    timeFormat: prefs.timeFormat || prefs.time_format || window.daygleDatePrefs.timeFormat,
    tempUnit: prefs.tempUnit || prefs.temp_unit || window.daygleTempUnit,
  });
  if (typeof BroadcastChannel === 'function') {
    try {
      const channel = new BroadcastChannel(DAYGLE_PREFS_CHANNEL);
      channel.postMessage(payload);
      channel.close();
    } catch (_err) { /* ignore */ }
  }
  try { localStorage.setItem(DAYGLE_PREFS_STORAGE_KEY, payload); } catch (_err) { /* ignore */ }
}

function subscribeDaygleDatePrefs() {
  function handleMessage(raw) {
    let data = raw;
    if (typeof raw === 'string') {
      try { data = JSON.parse(raw); } catch (_err) { return; }
    }
    if (!data || data.type !== DAYGLE_PREFS_MESSAGE_TYPE) return;
    setDaygleDatePrefs({
      date_format: data.dateFormat,
      time_format: data.timeFormat,
      temp_unit: data.tempUnit,
    });
  }
  if (typeof BroadcastChannel === 'function') {
    try {
      const channel = new BroadcastChannel(DAYGLE_PREFS_CHANNEL);
      channel.addEventListener('message', (event) => handleMessage(event.data));
    } catch (_err) { /* ignore */ }
  }
  // The `storage` event only fires on OTHER tabs of the same origin, so it
  // complements the BroadcastChannel above without double-firing locally.
  window.addEventListener('storage', (event) => {
    if (event.key === DAYGLE_PREFS_STORAGE_KEY) handleMessage(event.newValue);
  });
}

subscribeDaygleDatePrefs();

function formatUserDate(isoDateString) {
  if (!isoDateString) return '';
  const [year, month, day] = String(isoDateString).slice(0, 10).split('-');
  if (!year || !month || !day) return String(isoDateString);
  switch (window.daygleDatePrefs.dateFormat) {
    case 'iso': return `${year}-${month}-${day}`;
    case 'us': return `${month}/${day}/${year}`;
    case 'au': return `${day}/${month}/${year}`;
    default:
      // Browser locale: anchor at midday to avoid TZ rolling the date
      // back/forward across the day boundary.
      return new Date(`${year}-${month}-${day}T12:00:00`).toLocaleDateString();
  }
}

function formatUserTime(date) {
  if (!date) return '';
  if (window.daygleDatePrefs.timeFormat === '12h') {
    return date.toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit', hour12: true });
  }
  return date.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', hour12: false });
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function timeAgo(isoString) {
  if (!isoString) return '';
  const date = new Date(isoString);
  if (Number.isNaN(date.getTime())) return '';
  const diff = Math.floor((Date.now() - date.getTime()) / 1000);
  if (diff < 5) return 'Just now';
  if (diff < 60) return `${diff}s ago`;
  const minutes = Math.floor(diff / 60);
  if (minutes < 60) return `${minutes}m ago`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  if (days < 7) return `${days}d ago`;
  return formatDate(isoString);
}

function formatDate(value) {
  if (!value) return 'Unknown time';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return 'Unknown time';
  // Derive the date from the SAME local Date object that formatUserTime uses.
  // Slicing the raw ISO string takes the UTC date, which disagrees with the
  // locally-converted time whenever the viewer's timezone crosses midnight
  // relative to UTC (e.g. a UTC+10 morning event is stored as the previous
  // UTC day) - producing a "Started" date that is a day off from the wall clock.
  const localIso = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
  return `${formatUserDate(localIso)} ${formatUserTime(date)}`;
}

function formatDateTime(value) {
  return formatDate(value);
}

// ─── Date-range "since" bound (alerts page + dashboard activity feed) ──────
// Both the alerts page and the dashboard filter by a UI range preset
// ('today' / '7d' / '30d' / 'all') and send a `since` ISO bound to
// /api/alerts, /api/events and /api/stats. The backend compares stored UTC
// ISO timestamps lexically (`created_at >= ?`), so the bound MUST be the
// START OF THE LOCAL DAY expressed in UTC -- NOT the UTC date string. The
// old code sent `new Date().toISOString().split('T')[0]` (the UTC date),
// which for operators in timezones AHEAD of UTC silently dropped every
// alert fired between local midnight and UTC midnight (those rows carry
// yesterday's UTC date): the alerts page "Today" tab showed 1 of 6 alerts
// while "7d" showed them all.
function daygleLocalDayStartIso(daysAgo) {
  const d = new Date();
  d.setDate(d.getDate() - daysAgo);
  d.setHours(0, 0, 0, 0); // local midnight of that local day
  return d.toISOString();
}

function daygleSinceParamForRange(range) {
  if (range === 'today') return daygleLocalDayStartIso(0);
  if (range === '7d') return daygleLocalDayStartIso(7);
  if (range === '30d') return daygleLocalDayStartIso(30);
  return ''; // 'all' - no since filter
}

// Seconds-of-day → wall clock (e.g. 37800 → "10:30" or "10:30 am"). Honours
// the user's timeFormat preference so timeline ticks match the rest of the
// app instead of being hardcoded to 24h.
function formatUserClock(seconds) {
  if (!Number.isFinite(Number(seconds))) return '';
  const safeSeconds = Math.max(0, Number(seconds));
  const totalMinutes = Math.floor(safeSeconds / 60);
  const h = Math.floor(totalMinutes / 60) % 24;
  const m = totalMinutes % 60;
  if (window.daygleDatePrefs.timeFormat === '12h') {
    const period = h < 12 ? 'am' : 'pm';
    const h12 = h % 12 || 12;
    return `${h12}:${String(m).padStart(2, '0')} ${period}`;
  }
  return `${String(h).padStart(2, '0')}:${String(m).padStart(2, '0')}`;
}

// ─── Unified camera label helper ─────────────────────────────────────────
// Shared by the dashboard (app.js), recordings list (recordings.js), and
// timeline (timeline.js). Handles both calling conventions:
//   cameraLabel(recording)              - extract name from recording/event object
//   cameraLabel(cameraName, cameraId)   - two-argument string form
function cameraLabel(cameraNameOrRecording, cameraId) {
  // Object-style: cameraLabel(recording) or cameraLabel(cameraConfig)
  if (cameraNameOrRecording && typeof cameraNameOrRecording === 'object') {
    const metadata = cameraNameOrRecording?.event?.metadata || {};
    return metadata.camera_name || cameraNameOrRecording.camera_id || cameraNameOrRecording.source || 'unknown';
  }
  // String-style: cameraLabel(cameraName, cameraId)
  const name = String(cameraNameOrRecording || '').trim();
  const id = String(cameraId || '').trim();
  return name || id || '';
}

// ─── Explicit public surface (window.daygleUi) ───────────────────────────-
// All helpers above attach to window implicitly via top-level function / const
// declarations. That's historically been good enough for these pages, but it
// makes shadowing cheap (any local `let api = ...` would override the global)
// and creates a footgun the first time someone wraps a helper inside a future
// ES module. Re-expose every helper on one explicit `daygleUi` object so the
// contract is discoverable, future-module-friendly, and identical to what an
// ambient type would declare: `window.daygleUi.api / showToast / ...`. The
// bare-name call sites keep working as free aliases - they're now backed by
// the same functions you see here.
// ─── Theme management (light / dark / system) ─────────────────────────────
// Manages the ``light`` class on ``<html>`` based on the user's saved
// preference from the Profile page. Three modes:
//   'light'  → always ``class="light"``
//   'dark'   → no class (default dark mode)
//   'system' → watches ``matchMedia('(prefers-color-scheme: light)')``
//              and adds/removes ``light`` class reactively.
// The resolved class is cached in localStorage["daygle.theme"] so the
// script in each HTML <head> (web/theme-init.js) can apply it before paint.

function applyDaygleTheme(themePref) {
  // themePref is one of 'system', 'light', 'dark'. Resolve to a boolean:
  // true = add "light" class, false = remove it.
  let isLight = false;
  if (themePref === 'light') {
    isLight = true;
  } else if (themePref === 'system') {
    isLight = window.matchMedia('(prefers-color-scheme: light)').matches;
  }
  // else 'dark' → isLight stays false

  document.documentElement.classList.toggle('light', isLight);

  // Cache the resolved theme for web/theme-init.js, which runs before paint. Store
  // 'dark' explicitly (rather than an empty string) so the pre-paint script can
  // distinguish "user chose dark" from "no choice yet" - the latter now
  // defaults to light.
  const cache = isLight ? 'light' : 'dark';
  try { localStorage.setItem('daygle.theme', cache); } catch (_err) { /* ignore */ }
}

// Listen for OS-level theme changes when in 'system' mode. Cleaned up
// when the user picks an explicit theme.
let _daygleThemeMediaListener = null;

function watchDaygleSystemTheme() {
  unwatchDaygleSystemTheme();
  const mq = window.matchMedia('(prefers-color-scheme: light)');
  _daygleThemeMediaListener = () => {
    // Only re-apply if the effective preference is 'system'
    const pref = window.daygleThemePref || 'system';
    if (pref === 'system') {
      document.documentElement.classList.toggle('light', mq.matches);
      const cache = mq.matches ? 'light' : 'dark';
      try { localStorage.setItem('daygle.theme', cache); } catch (_err) { /* ignore */ }
    }
  };
  mq.addEventListener('change', _daygleThemeMediaListener);
}

function unwatchDaygleSystemTheme() {
  if (_daygleThemeMediaListener) {
    try {
      window.matchMedia('(prefers-color-scheme: light)').removeEventListener('change', _daygleThemeMediaListener);
    } catch (_err) { /* ignore */ }
    _daygleThemeMediaListener = null;
  }
}

// Apply the user's saved theme preference. Called on page load after auth
// resolves, and on profile save when the preference changes.
window.daygleThemePref = 'light'; // default until auth resolves

function setDaygleThemePref(theme) {
  window.daygleThemePref = theme || 'light';
  applyDaygleTheme(window.daygleThemePref);
  if (window.daygleThemePref === 'system') {
    watchDaygleSystemTheme();
  } else {
    unwatchDaygleSystemTheme();
  }
  // Broadcast to other tabs so they pick up the change instantly.
  broadcastDaygleThemePref(theme);
}

function getDaygleThemePref() {
  return window.daygleThemePref;
}

// ─── Cross-tab theme broadcast ───────────────────────────────────────────
const DAYGLE_THEME_STORAGE_KEY = 'daygle.themePref';
const DAYGLE_THEME_CHANNEL = 'daygle-theme';
const DAYGLE_THEME_MESSAGE_TYPE = 'daygle-theme-prefs';

function broadcastDaygleThemePref(theme) {
  const payload = JSON.stringify({
    type: DAYGLE_THEME_MESSAGE_TYPE,
    theme: theme || 'light',
  });
  if (typeof BroadcastChannel === 'function') {
    try {
      const channel = new BroadcastChannel(DAYGLE_THEME_CHANNEL);
      channel.postMessage(payload);
      channel.close();
    } catch (_err) { /* ignore */ }
  }
  try { localStorage.setItem(DAYGLE_THEME_STORAGE_KEY, payload); } catch (_err) { /* ignore */ }
}

function subscribeDaygleThemePref() {
  function handleMessage(raw) {
    let data = raw;
    if (typeof raw === 'string') {
      try { data = JSON.parse(raw); } catch (_err) { return; }
    }
    if (!data || data.type !== DAYGLE_THEME_MESSAGE_TYPE) return;
    // Skip if the theme hasn't actually changed. BroadcastChannel delivers
    // messages to the SAME tab that posted them, which would otherwise
    // re-enter setDaygleThemePref → broadcastDaygleThemePref and create an
    // infinite loop causing the site to flash between themes every second.
    if (data.theme === window.daygleThemePref) return;
    setDaygleThemePref(data.theme);
  }
  if (typeof BroadcastChannel === 'function') {
    try {
      const channel = new BroadcastChannel(DAYGLE_THEME_CHANNEL);
      channel.addEventListener('message', (event) => handleMessage(event.data));
    } catch (_err) { /* ignore */ }
  }
  window.addEventListener('storage', (event) => {
    if (event.key === DAYGLE_THEME_STORAGE_KEY) handleMessage(event.newValue);
  });
}

subscribeDaygleThemePref();

function getDaygleDatePrefs() {
  return window.daygleDatePrefs;
}

// "Ignore small light changes": a plain Low / Medium / High picker over the
// motion pixel threshold (how much one pixel must brighten or darken, 1-255,
// to count as changed). The picker is a nameless <select> paired with the
// real numeric input, so forms keep submitting the number; Custom reveals it.
const PIXEL_THRESHOLD_PRESETS = [
  { value: 15, label: 'Low (Catch Faint Movement)' },
  { value: 30, label: 'Medium (Recommended)' },
  { value: 50, label: 'High (Noisy or IR Night Cameras)' },
];

// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function pixelThresholdPresetHtml(inputName, { allowDefault = false, defaultLabel = 'Global Default' } = {}) {
  const options = (allowDefault ? [`<option value="">${escapeHtml(defaultLabel)}</option>`] : [])
    .concat(PIXEL_THRESHOLD_PRESETS.map((preset) => `<option value="${preset.value}">${escapeHtml(preset.label)}</option>`))
    .concat(['<option value="custom">Custom...</option>']);
  return `<select data-pixel-threshold-preset="${escapeHtml(inputName)}" aria-label="Ignore small light changes">${options.join('')}</select>`;
}

function _pixelThresholdPair(select) {
  const form = select.closest('form') || document;
  return form.querySelector(`[name="${select.dataset.pixelThresholdPreset}"]`);
}

// Point every picker under ``root`` at its input's current value (call after
// a form is filled programmatically, which fires no change events).
function syncPixelThresholdPresets(root = document) {
  root.querySelectorAll('[data-pixel-threshold-preset]').forEach((select) => {
    const input = _pixelThresholdPair(select);
    if (!input) return;
    const raw = String(input.value ?? '').trim();
    const allowDefault = Boolean(select.querySelector('option[value=""]'));
    let choice = 'custom';
    if (raw === '' && allowDefault) choice = '';
    else if (raw === '') choice = '30';
    else if (PIXEL_THRESHOLD_PRESETS.some((preset) => String(preset.value) === String(Number(raw)))) choice = String(Number(raw));
    select.value = choice;
    input.hidden = choice !== 'custom';
  });
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for later scripts
function bindPixelThresholdPresets(root = document) {
  root.querySelectorAll('[data-pixel-threshold-preset]').forEach((select) => {
    if (select.dataset.pixelThresholdBound) return;
    select.dataset.pixelThresholdBound = '1';
    const input = _pixelThresholdPair(select);
    if (!input) return;
    select.addEventListener('change', () => {
      if (select.value === 'custom') {
        input.hidden = false;
        input.focus();
        return;
      }
      input.value = select.value;
      input.hidden = true;
      input.dispatchEvent(new Event('change', { bubbles: true }));
    });
  });
  syncPixelThresholdPresets(root);
}

window.daygleUi = {
  // Preserve methods registered by nav.js, which loads before this shared
  // utility bundle. The registry is intentionally additive so loading utils
  // cannot silently discard nav-specific helpers such as the auth countdown.
  ...(window.daygleUi || {}),
  // API + auth
  api, setApiAuth, getApiAuth, refreshDaygleAuth, scheduleNextAuthRefresh,
  handleSessionLoss, defaultReturnTo,
  // UI helpers
  showToast, escapeHtml, safeHtml, titleCase, normalizeEmailList, requireElements, initDaygleTabs,
  detectionPill, motionPill, formatMotionFraction, motionFractionOf, continuousPill, stillAlertBadge, isSoundLabel, SOUND_CLASS_IDS, DETECTION_EYE_ICON, DETECTION_MOTION_ICON, DETECTION_CLOCK_ICON, DETECTION_CONTINUOUS_ICON,
  aiDescriptionTip, eventFalsePositive, falsePositiveBadge, falsePositiveButton, bindFalsePositiveButtons,
  aiDetectionMark, recordingLabelVerdict,
  // Face-identity pills + filters (recordings + snapshots)
  DETECTION_FACE_ICON, normalizeFaceIdentities, eventFaceIdentities, collectRecordingFaceIdentities, faceIdentityPills, matchesFaceFilter,
  isGenericTriggerLabel, GENERIC_TRIGGER_LABELS,
  isMotionOnlyRecording, isContinuousOnlyRecording, motionConfidenceFor, motionFractionFor, recordingHasMotion,
  // Shared recording readers (recordings list + timeline).
  isSoundRecording, recordingObjectLabels, recordingTriggerType, recordingTriggerLabel, recordingZoneNames, recordingDetectionSummary, cameraLabel,
  renderTimeSelect, timeSelectValue, setTimeSelectValue,
  // Logs (audit + camera-log share these)
  formatLogTime, LOG_PAGE_SIZE,
  // User-facing date/time renderers (honour daygleDatePrefs)
  formatUserDate, formatUserTime, formatDate, formatDateTime, formatUserClock,
  setDaygleDatePrefs, getDaygleDatePrefs,
  // Temperature display unit (Profile preference; GPU card on Admin > System)
  formatTemperature, daygleTemperatureSymbol, daygleTemperatureInUnit, daygleTemperatureFromUnit, setDaygleTempUnit, getDaygleTempUnit,
  // Date-range "since" bounds (alerts page + dashboard share these)
  daygleSinceParamForRange, daygleLocalDayStartIso,
  // Behavioural tripwire geometry + normalisation (Zones canvas ↔ backend)
  TRIPWIRE_DIRECTIONS, roundTripwireCoord, tripwirePoint, tripwireZoneBounds,
  tripwireDefaultLine, tripwireOrientation, tripwireForwardNormal, tripwireMidpoint,
  normalizeTripwire, normalizeLoiter, normalizeTime, normalizeActivity, normalizeCoPresence,
  CO_PRESENCE_DEFAULT_WINDOW_SECONDS, CO_PRESENCE_MAX_WINDOW_SECONDS,
  // Theme management
  setDaygleThemePref, getDaygleThemePref, applyDaygleTheme,
  watchDaygleSystemTheme, unwatchDaygleSystemTheme,
  // Cross-tab preferences broadcast
  broadcastDaygleDatePrefs, subscribeDaygleDatePrefs,
  // Page-preference storage keys. Page scripts reference the bare
  // identifiers below; top-level const declarations in this file resolve by
  // name in later scripts loaded into the same realm. (window.X is NOT a
  // property - that's how const differs from var - so reach for the bare
  // name or window.daygleUi.X, never window.X.)
  RECORDINGS_OVERLAY_TOGGLE_KEY, TIMELINE_OVERLAY_TOGGLE_KEY, LIVE_AI_TRACK_KEY, DAYGLE_PREFS_STORAGE_KEY,
};
