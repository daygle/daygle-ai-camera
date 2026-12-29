// window.showToast() is now provided by web/utils.js, which every page loads
// after nav.js but before the page's own script. Keeping the
// DAYGLE_BUTTON_ICONS / icon decorator below here because they only make
// sense in the context of the rendered nav bar.

const DAYGLE_BUTTON_ICONS = {
  add: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><line x1="12" y1="5" x2="12" y2="19"/><line x1="5" y1="12" x2="19" y2="12"/></svg>',
  apply: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>',
  arrowLeft: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m15 18-6-6 6-6"/></svg>',
  arrowRight: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m9 18 6-6-6-6"/></svg>',
  bell: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/></svg>',
  checkCircle: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 11.1V12a10 10 0 1 1-5.9-9.1"/><path d="m9 11 3 3L22 4"/></svg>',
  close: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" aria-hidden="true"><line x1="18" y1="6" x2="6" y2="18"/><line x1="6" y1="6" x2="18" y2="18"/></svg>',
  download: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M7 10l5 5 5-5"/><path d="M12 15V3"/></svg>',
  edit: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4 12.5-12.5z"/></svg>',
  filter: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 3H2l8 9.5V20l4 2v-9.5L22 3z"/></svg>',
  key: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="7.5" cy="15.5" r="5.5"/><path d="m12 11 8-8"/><path d="m16 7 3 3"/><path d="m18 5 3 3"/></svg>',
  logout: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4"/><path d="m16 17 5-5-5-5"/><path d="M21 12H9"/></svg>',
  power: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2v10"/><path d="M18.4 6.6a9 9 0 1 1-12.8 0"/></svg>',
  refresh: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 0 1-15.5 6.2"/><path d="M3 12A9 9 0 0 1 18.5 5.8"/><path d="M18.5 2v4h-4"/><path d="M5.5 22v-4h4"/></svg>',
  reset: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v6h6"/></svg>',
  restore: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7"/><path d="M3 4v6h6"/><path d="M12 7v5l3 2"/></svg>',
  save: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8"/><path d="M7 3v5h8"/></svg>',
  search: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/></svg>',
  shield: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>',
  spark: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2 3 14h8l-1 8 11-14h-8l1-6z"/></svg>',
  trash: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>',
  upload: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><path d="M17 8l-5-5-5 5"/><path d="M12 3v12"/></svg>',
  user: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 21a8 8 0 0 0-16 0"/><circle cx="12" cy="7" r="4"/></svg>',
  link: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71"/><path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71"/></svg>',
  move: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="5 9 2 12 5 15"/><polyline points="9 5 12 2 15 5"/><polyline points="15 19 12 22 9 19"/><polyline points="19 9 22 12 19 15"/><line x1="2" y1="12" x2="22" y2="12"/><line x1="12" y1="2" x2="12" y2="22"/></svg>',
  video: '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M23 7l-7 5 7 5V7z"/><rect x="1" y="5" width="15" height="14" rx="2" ry="2"/></svg>',
};

const DAYGLE_BUTTON_ICON_BY_LABEL = new Map([
  ['add camera', DAYGLE_BUTTON_ICONS.add],
  ['apply', DAYGLE_BUTTON_ICONS.apply],
  ['apply filters', DAYGLE_BUTTON_ICONS.filter],
  ['apply update', DAYGLE_BUTTON_ICONS.upload],
  ['advanced', DAYGLE_BUTTON_ICONS.shield],
  ['alerts', DAYGLE_BUTTON_ICONS.bell],
  ['all', DAYGLE_BUTTON_ICONS.checkCircle],
  ['cancel', DAYGLE_BUTTON_ICONS.close],
  ['change password', DAYGLE_BUTTON_ICONS.key],
  ['check for updates', DAYGLE_BUTTON_ICONS.search],
  ['check model', DAYGLE_BUTTON_ICONS.search],
  ['clear', DAYGLE_BUTTON_ICONS.reset],
  ['connection', DAYGLE_BUTTON_ICONS.link],
  ['create user', DAYGLE_BUTTON_ICONS.user],
  ['detections', DAYGLE_BUTTON_ICONS.search],
  ['disable', DAYGLE_BUTTON_ICONS.power],
  ['download', DAYGLE_BUTTON_ICONS.download],
  ['download & install', DAYGLE_BUTTON_ICONS.download],
  ['download database backup', DAYGLE_BUTTON_ICONS.download],
  ['edit', DAYGLE_BUTTON_ICONS.edit],
  ['enable', DAYGLE_BUTTON_ICONS.power],
  ['in use', DAYGLE_BUTTON_ICONS.checkCircle],
  ['logout', DAYGLE_BUTTON_ICONS.logout],
  ['next', DAYGLE_BUTTON_ICONS.arrowRight],
  ['previous', DAYGLE_BUTTON_ICONS.arrowLeft],
  ['ptz', DAYGLE_BUTTON_ICONS.move],
  ['recording', DAYGLE_BUTTON_ICONS.video],
  ['refresh', DAYGLE_BUTTON_ICONS.refresh],
  ['reload detector', DAYGLE_BUTTON_ICONS.refresh],
  ['remove', DAYGLE_BUTTON_ICONS.trash],
  ['remove camera', DAYGLE_BUTTON_ICONS.trash],
  ['reset filters', DAYGLE_BUTTON_ICONS.reset],
  ['reset defaults', DAYGLE_BUTTON_ICONS.reset],
  ['reset password', DAYGLE_BUTTON_ICONS.key],
  ['restore database', DAYGLE_BUTTON_ICONS.restore],
  ['run purge now', DAYGLE_BUTTON_ICONS.trash],
  ['save camera', DAYGLE_BUTTON_ICONS.save],
  ['suggest cat profiles', DAYGLE_BUTTON_ICONS.spark],
  ['save clip settings', DAYGLE_BUTTON_ICONS.save],
  ['save live settings', DAYGLE_BUTTON_ICONS.save],
  ['save login security', DAYGLE_BUTTON_ICONS.shield],
  ['save mail server', DAYGLE_BUTTON_ICONS.save],
  ['save offline alert settings', DAYGLE_BUTTON_ICONS.bell],
  ['save onnx settings', DAYGLE_BUTTON_ICONS.save],
  ['save profile', DAYGLE_BUTTON_ICONS.save],
  ['save push settings', DAYGLE_BUTTON_ICONS.bell],
  ['save retention', DAYGLE_BUTTON_ICONS.save],
  ['save sounds', DAYGLE_BUTTON_ICONS.save],
  ['save storage', DAYGLE_BUTTON_ICONS.save],
  ['send test email', DAYGLE_BUTTON_ICONS.bell],
  ['send test notification', DAYGLE_BUTTON_ICONS.bell],
  ['start clean', DAYGLE_BUTTON_ICONS.trash],
  ['test detector', DAYGLE_BUTTON_ICONS.spark],
  ['update', DAYGLE_BUTTON_ICONS.upload],
  ['use', DAYGLE_BUTTON_ICONS.checkCircle],
]);

function normalizedButtonLabel(button) {
  return String(button.textContent || '')
    .replace(/^\+\s*/, '')
    .replace(/[×✕]/g, 'close')
    .replace(/\s+/g, ' ')
    .trim()
    .toLowerCase();
}

function decorateDaygleButton(control) {
  if (!(control instanceof HTMLElement)) return;
  if (control.dataset.iconDecorated === 'true') return;
  if (control.querySelector('svg, img')) {
    control.dataset.iconDecorated = 'true';
    return;
  }
  if (control.classList.contains('app-nav-toggle') || control.classList.contains('nav-dropdown-trigger')) return;
  const label = normalizedButtonLabel(control);
  const icon = control.classList.contains('modal-close')
    ? DAYGLE_BUTTON_ICONS.close
    : DAYGLE_BUTTON_ICON_BY_LABEL.get(label);
  if (!icon) return;
  if (control.classList.contains('modal-close')) control.textContent = '';
  control.insertAdjacentHTML('afterbegin', icon);
  control.classList.add('daygle-icon-button');
  control.dataset.iconDecorated = 'true';
}

function decorateDaygleButtons(root = document) {
  root.querySelectorAll?.('button, a.secondary, a.button-link').forEach(decorateDaygleButton);
}

function startDaygleButtonIconDecorator() {
  decorateDaygleButtons();
  const observer = new MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) {
        if (!(node instanceof HTMLElement)) continue;
        if (node.matches?.('button, a.secondary, a.button-link')) decorateDaygleButton(node);
        decorateDaygleButtons(node);
      }
    }
  });
  observer.observe(document.body, { childList: true, subtree: true });
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', startDaygleButtonIconDecorator, { once: true });
} else {
  startDaygleButtonIconDecorator();
}

// ─── Single /api/auth/me fetch shared with every page ──────────────────
// Kicked off synchronously at script-load time and exposed as a promise so
// every page's loadAuth() can simply `await window.daygleAuthReady` instead
// of issuing its own redundant /api/auth/me. By the time the inner `await`
// resumes, utils.js (loaded after nav.js) has populated setApiAuth() and
// window.daygleAuth, so subsequent api() calls see the CSRF token.
//
// The try/catch / !response.ok guards leave window.daygleAuth empty when the
// user is unauthenticated - every page bundle already handles that case.
//
// A failed check is NOT a signed-out answer: a 502 while the app restarts
// (or a proxy in front of it hiccups) or a connection dropped on a phone
// leaves the session perfectly valid. The nav therefore keeps retrying
// (retryFailedAuthCheck below) whenever this ends without a user.
// A request can stall instead of failing (the network changed under a sleeping
// laptop). Give up on it, so the retries get a chance.
const DAYGLE_AUTH_TIMEOUT_MS = 15000;
// The answer can arrive before utils.js, which stores it: this file asks as
// soon as it runs, and utils.js is a separate, larger download. The user was
// then dropped, and the nav sat at "Sign in" with the admin groups hidden
// until a click. DOMContentLoaded comes after every script on the page has run.
async function daygleSharedScriptsLoaded() {
  if (typeof setApiAuth === 'function' || document.readyState !== 'loading') return;
  await new Promise((resolve) => {
    document.addEventListener('DOMContentLoaded', resolve, { once: true });
  });
}
window.daygleAuthReady = (async () => {
  try {
    const response = await fetch('/api/auth/me', { signal: globalThis.AbortSignal?.timeout?.(DAYGLE_AUTH_TIMEOUT_MS) });
    const payload = response.ok ? await response.json() : null;
    await daygleSharedScriptsLoaded();
    if (!response.ok) {
      // If the session is gone and this is a protected page, send the user to
      // the login screen instead of leaving a stale page with a "Sign in"
      // avatar.  Public pages (login/setup/logout) skip the redirect so the
      // server can serve them without an infinite loop.
      if (response.status === 401 && typeof window.daygleUi?.handleSessionLoss === 'function') {
        const path = window.location?.pathname || '/';
        const publicPages = ['/login', '/setup', '/logout'];
        if (!publicPages.includes(path)) {
          window.daygleUi.handleSessionLoss('Session expired - please sign in again');
          return null;
        }
      }
      return null;
    }
    // Normalise a missing user to ``null`` - exactly what utils.js's
    // refreshDaygleAuthOnce does. It must NOT be ``{}``: an empty object is
    // TRUTHY, so it would satisfy onReturnToForeground's signed-in check, and
    // the account control would wedge at the "Sign in" skeleton
    // (renderNavAccount requires user.username) while the foreground refresh
    // believed it still had a user and skipped re-verifying. The session was
    // never lost - only the cached user object was unusable - so it stayed
    // "signed out" until an unrelated click fired a request that repainted it.
    const user = payload?.user || null;
    const csrfToken = payload.csrf_token || '';
    const expiresAt = payload.expires_at || '';
    // Pipe into the shared holder. By the time we reach here the fetch has
    // resolved, so utils.js (which loads synchronously between nav.js and
    // the page's JS) has registered setApiAuth and the window.daygleUi
    // registry. setApiAuth() is the canonical writer of window.daygleAuth -
    // this single call covers the user + csrfToken + expiresAt trio, so
    // there's no redundant direct assignment below it.
    if (typeof setApiAuth === 'function') {
      setApiAuth(user, csrfToken, expiresAt);
    }
    // Propagate display preferences so utils.formatDate honours the
    // user's chosen date_format / time_format on every page (dashboard,
    // events, alerts, recordings, etc.) - not just the ones that already
    // implemented their own local formatters - and so temperature readouts
    // (the GPU card on Admin > System) use the chosen Celsius/Fahrenheit unit.
    if (typeof window.setDaygleDatePrefs === 'function') {
      window.setDaygleDatePrefs({
        date_format: user?.date_format || 'locale',
        time_format: user?.time_format || '24h',
        temp_unit: user?.temp_unit || 'c',
      });
    }
    // scheduleNextAuthRefresh is idempotent and respects the cached token -
    // safe to call here even on the initial load. Pairs with the lazy
    // renewal in app/auth.py::get_session so the server-side row rotates
    // on the very same cadence as the client-side refresh timer.
    if (typeof window.scheduleNextAuthRefresh === 'function') {
      window.scheduleNextAuthRefresh();
    }
    // Tell other Tabs of the same user about the new CSRF token. Without
    // this, opening Tab B after Tab A logged in would leave Tab B showing
    // a stale user's avatar (or "?" if its own session expired) until its
    // scheduled refresh fires.
    if (typeof window.broadcastAuthStateToOtherTabs === 'function' && user && csrfToken) {
      window.broadcastAuthStateToOtherTabs(user, csrfToken, expiresAt);
    }
    return { user, csrfToken, expiresAt };
  } catch {
    await daygleSharedScriptsLoaded();
    return null;
  }
})();

(async function () {
  if (document.querySelector('.app-nav')) {
    document.body.classList.add('nav-ready');
    return;
  }
  const currentPath = window.location.pathname;
  const nav = document.createElement('nav');
  nav.className = 'app-nav';
  nav.setAttribute('aria-label', 'Main');

  /* ── Active-target matching ──────────────────────────────────────────────
   * A target matches the current path on an exact hit or when the path
   * continues past a "/" boundary (so "/recordings" matches "/recordings/42"
   * but never "/recordings-archive"); "/" only matches the home page. Each
   * sidebar entry may cover several pages (``matches``): Recordings also
   * lights up on Timeline and Snapshots, which are tabs of that section. */
  function pathMatchesNav(path, match) {
    if (match === '/') return path === '/';
    return path === match || path.startsWith(`${match}/`);
  }

  /* ── Icons (24px stroke icons, drawn at 16px) ── */
  const ICONS = {
    live: '<rect x="2" y="6" width="14" height="12" rx="2"/><path d="m22 8-6 4 6 4V8z"/>',
    events: '<path d="M22 12h-4l-3 9L9 3l-3 9H2"/>',
    recordings: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 4v16M17 4v16M3 9h4M17 9h4M3 15h4M17 15h4"/>',
    cameras: '<path d="M14.5 4h-5L7 7H4a2 2 0 0 0-2 2v9a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2V9a2 2 0 0 0-2-2h-3l-2.5-3z"/><circle cx="12" cy="13" r="3"/>',
    zones: '<path d="M3 3h7v7H3zM14 3h7v7h-7zM14 14h7v7h-7zM3 14h7v7H3z"/>',
    alerts: '<path d="M6 8a6 6 0 0 1 12 0c0 7 3 9 3 9H3s3-2 3-9"/><path d="M10.3 21a1.94 1.94 0 0 0 3.4 0"/>',
    detection: '<circle cx="11" cy="11" r="8"/><path d="m21 21-4.3-4.3"/>',
    ai: '<path d="M12 3l1.9 5.8L20 11l-6.1 2.2L12 19l-1.9-5.8L4 11l6.1-2.2z"/>',
    models: '<path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"/><path d="M3.3 7 12 12l8.7-5M12 22V12"/>',
    settings: '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06A1.65 1.65 0 0 0 4.68 15a1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06A1.65 1.65 0 0 0 9 4.68a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06A1.65 1.65 0 0 0 19.4 9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/>',
    users: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87M16 3.13a4 4 0 0 1 0 7.75"/>',
    system: '<rect x="2" y="3" width="20" height="14" rx="2"/><path d="M8 21h8M12 17v4M6 12l3-3 2 2 4-4 3 3"/>',
    donate: '<path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8l1 1.1L12 21.2l7.8-7.7 1-1.1a5.5 5.5 0 0 0 0-7.8z"/>',
  };
  const icon = (name) => `<svg class="nav-icon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${ICONS[name] || ''}</svg>`;

  // The same page as .github/FUNDING.yml.
  const DONATE_URL = 'https://github.com/sponsors/daygle';

  /* ── Sidebar structure ──────────────────────────────────────────────────
   * Daily pages at the top; set-once configuration in collapsible groups.
   * ``matches`` lists every page an entry owns (its page tabs, below). */
  const primaryLinks = [
    { href: '/', matches: ['/'], label: 'Live', icon: 'live' },
    { href: '/events', matches: ['/events'], label: 'Events', icon: 'events' },
    { href: '/recordings', matches: ['/recordings', '/snapshots'], label: 'Recordings', icon: 'recordings' },
  ];

  const dropdowns = [
    {
      id: 'navSetup',
      label: 'Setup',
      admin: true,
      links: [
        { href: '/cameras', matches: ['/cameras'], label: 'Cameras', icon: 'cameras' },
        { href: '/zones', matches: ['/zones'], label: 'Zones', icon: 'zones' },
        { href: '/alerts', matches: ['/alerts'], label: 'Alerts', icon: 'alerts' },
        // People enrolment lives in the People card on the Face Recognition
        // page (/detection/faces#people).
        { href: '/detection', matches: ['/detection'], label: 'Detection', icon: 'detection' },
      ],
    },
    {
      id: 'navIntel',
      label: 'Intelligence',
      admin: true,
      links: [
        { href: '/ai', matches: ['/ai'], label: 'AI', icon: 'ai' },
        { href: '/models', matches: ['/models'], label: 'Models', icon: 'models' },
      ],
    },
    {
      id: 'navAdmin',
      label: 'Administrator',
      admin: true,
      links: [
        { href: '/settings', matches: ['/settings'], label: 'Settings', icon: 'settings' },
        { href: '/users', matches: ['/users'], label: 'Users', icon: 'users' },
        { href: '/system', matches: ['/system', '/camera-log', '/ai-log', '/application-log', '/audit'], label: 'System', icon: 'system' },
      ],
    },
  ];

  /* ── Page tabs: sibling pages shown as one section ─────────────────────
   * Each group renders as a tab strip under the page heading. ``admin``
   * tabs are hidden for viewers by renderNavAccount like the sidebar. */
  const PAGE_TABS = [
    [
      { href: '/recordings', icon: '🎞️', label: 'Recordings', match: (p) => p === '/recordings' || /^\/recordings\/\d+$/.test(p) },
      { href: '/snapshots', icon: '📸', label: 'Snapshots' },
      { href: '/recordings/saved', icon: '🔖', label: 'Saved Videos' },
      { href: '/recordings/timeline', icon: '🕒', label: 'Timeline' },
    ],
    // The section's own URL is also the prefix of its sibling tabs, so its
    // tab matches exactly rather than by prefix.
    [
      { href: '/detection', icon: '📦', label: 'Objects', match: (p) => p === '/detection' },
      { href: '/detection/sounds', icon: '🔊', label: 'Sounds' },
      { href: '/detection/faces', icon: '👤', label: 'Faces' },
    ],
    [
      { href: '/models', icon: '📦', label: 'Object Models', match: (p) => p === '/models' },
      { href: '/models/faces', icon: '👤', label: 'Face Models' },
      { href: '/models/cameras', icon: '📷', label: 'Camera Models' },
      { href: '/models/sound', icon: '🔊', label: 'Sound Model' },
      { href: '/models/settings', icon: '⚙️', label: 'Settings' },
    ],
    [
      { href: '/system', icon: '🩺', label: 'Health' },
      { href: '/camera-log', icon: '📹', label: 'Camera Log' },
      { href: '/ai-log', icon: '🧠', label: 'AI Log' },
      { href: '/application-log', icon: '📄', label: 'Application Log' },
      { href: '/audit', icon: '🛡️', label: 'Audit Log' },
    ],
  ];

  // The single entry owning this page: the longest matching target.
  const activeHref = (() => {
    let best = null;
    let bestLength = -1;
    for (const link of [...primaryLinks, ...dropdowns.flatMap((dd) => dd.links)]) {
      for (const match of link.matches) {
        if (pathMatchesNav(currentPath, match) && match.length > bestLength) {
          best = link.href;
          bestLength = match.length;
        }
      }
    }
    return best;
  })();

  /* ── Group open state: the active group is always open; others remember
   * the user's last choice (Cloudflare-style collapsible sections). */
  const GROUP_STATE_KEY = 'daygle.navGroups';
  let savedGroups = {};
  try { savedGroups = JSON.parse(localStorage.getItem(GROUP_STATE_KEY) || '{}') || {}; } catch { savedGroups = {}; }

  const renderLink = (link) => {
    const active = link.href === activeHref;
    return `<a href="${link.href}" class="nav-item${active ? ' active' : ''}"${active ? ' aria-current="page"' : ''}>${icon(link.icon)}<span>${link.label}</span></a>`;
  };

  /* ── Build HTML ── */
  let html = `
    <a class="skip-link" href="#daygle-main">Skip to main content</a>
    <div class="app-topbar">
      <button class="app-nav-toggle" type="button" aria-label="Open navigation" aria-expanded="false" aria-controls="daygle-navigation">
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/><line x1="3" y1="18" x2="21" y2="18"/></svg>
      </button>
      <a class="app-brand" href="/">
        <img class="brand-mark brand-logo" src="/static/favicon.svg" alt="" width="28" height="28">
        <span class="brand-text">Daygle AI Camera</span>
      </a>
    </div>
    <div class="app-nav-body" id="daygle-navigation">
      <a class="app-brand app-sidebar-brand" href="/">
        <img class="brand-mark brand-logo" src="/static/favicon.svg" alt="" width="28" height="28">
        <span class="brand-text">Daygle AI Camera</span>
      </a>
      <button class="app-nav-drawer-close" type="button" aria-label="Close navigation">${DAYGLE_BUTTON_ICONS.close}</button>
      <div class="app-nav-links">
        <div class="nav-section">`;
  html += primaryLinks.map(renderLink).join('');
  html += `
        </div>`;

  for (const dd of dropdowns) {
    const containsActive = dd.links.some((link) => link.href === activeHref);
    const open = containsActive || savedGroups[dd.id] !== false;
    const adminAttr = dd.admin ? ' data-admin="true"' : '';
    html += `
        <div class="nav-group${open ? ' open' : ''}${containsActive ? ' active' : ''}" data-group="${dd.id}"${adminAttr}>
          <button type="button" class="nav-group-trigger" aria-expanded="${open}">
            <span>${dd.label}</span>
            <svg class="nav-group-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6 9 12 15 18 9"/></svg>
          </button>
          <div class="nav-group-links">${dd.links.map(renderLink).join('')}</div>
        </div>`;
  }

  // noreferrer: the page it opens is not told this server's address.
  html += `
        <div class="nav-section nav-support">
          <a href="${DONATE_URL}" class="nav-item" target="_blank" rel="noopener noreferrer" title="Support Daygle AI Camera (opens GitHub Sponsors in a new tab)">${icon('donate')}<span>Donate</span></a>
        </div>
      </div>
      <div class="app-nav-account">
        <div class="nav-dropdown" data-dropdown="account">
          <button type="button" class="nav-dropdown-trigger" aria-controls="daygle-account" aria-expanded="false">
            <span id="navAvatar" class="nav-avatar"></span>
            <span id="navUser" class="nav-dropdown-label">Profile</span>
            <svg class="nav-dropdown-chevron" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"><polyline points="18 15 12 9 6 15"/></svg>
          </button>
          <div class="nav-dropdown-menu" id="daygle-account">
            <a href="/profile" class="nav-dropdown-item">Profile</a>
            <div class="nav-menu-heading">Theme</div>
            <button id="navThemeSystem" class="nav-dropdown-item" type="button">System</button>
            <button id="navThemeLight" class="nav-dropdown-item" type="button">Light</button>
            <button id="navThemeDark" class="nav-dropdown-item" type="button">Dark</button>
            <div id="sessionCountdown" class="nav-countdown" hidden></div>
            <button id="navLogoutBtn" class="nav-dropdown-item" type="button">Logout</button>
          </div>
        </div>
        <button id="navThemeToggle" class="nav-theme-toggle" type="button" aria-label="Switch theme">
          <svg class="icon-sun" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
          <svg class="icon-moon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>
        </button>
      </div>
    </div>
    <div class="app-nav-scrim" aria-hidden="true"></div>`;

  nav.innerHTML = html;
  document.body.prepend(nav);
  document.body.classList.add('has-sidebar');

  /* ── Page tab strip for the current section ── */
  const tabGroup = PAGE_TABS.find((tabs) => tabs.some((tab) => (tab.match ? tab.match(currentPath) : pathMatchesNav(currentPath, tab.href))));
  const main = document.querySelector('main');
  if (main) {
    main.id ||= 'daygle-main';
    main.tabIndex = -1;
  }
  if (tabGroup && main) {
    const strip = document.createElement('nav');
    strip.className = 'page-tabs';
    strip.setAttribute('aria-label', 'Section');
    strip.innerHTML = tabGroup.map((tab) => {
      const active = tab.match ? tab.match(currentPath) : pathMatchesNav(currentPath, tab.href);
      // Every tab carries an icon beside its text, like the in-page tabs.
      return `<a href="${tab.href}" class="page-tab${active ? ' active' : ''}"${active ? ' aria-current="page"' : ''}><span class="page-tab-icon" aria-hidden="true">${tab.icon}</span><span>${tab.label}</span></a>`;
    }).join('');
    const hero = main.querySelector(':scope > .hero');
    if (hero) hero.after(strip);
    else main.prepend(strip);
    // On a phone the strip scrolls sideways (scrollbar hidden), so a later
    // tab such as Timeline or Audit Log could load with the current page's
    // own tab out of view. Centre the active tab without moving the page.
    const activeTab = strip.querySelector('.page-tab.active');
    if (activeTab && strip.scrollWidth > strip.clientWidth) {
      const offset = activeTab.getBoundingClientRect().left - strip.getBoundingClientRect().left;
      strip.scrollLeft += offset - (strip.clientWidth - activeTab.offsetWidth) / 2;
    }
  }

  /* ── Breadcrumb: the page's eyebrow names its place in the menu, e.g.
   * "Setup › Detection", so page headings never drift from the sidebar. */
  const eyebrow = main?.querySelector(':scope > .hero .eyebrow');
  const ownerGroup = dropdowns.find((dd) => dd.links.some((link) => link.href === activeHref));
  const ownerLink = [...primaryLinks, ...dropdowns.flatMap((dd) => dd.links)].find((link) => link.href === activeHref);
  if (eyebrow && ownerLink) {
    // Top-level pages (Live, Events, Recordings) need no breadcrumb: it would
    // only repeat the title.
    eyebrow.textContent = ownerGroup ? `${ownerGroup.label} › ${ownerLink.label}` : '';
    eyebrow.hidden = !ownerGroup;
  }
  // Sidebar, tabs and breadcrumb are in place: show the page (styles.css
  // holds <main> back until now so the layout never visibly rebuilds).
  document.body.classList.add('nav-ready');

  /* ── Group collapse ── */
  nav.querySelectorAll('.nav-group-trigger').forEach((trigger) => {
    trigger.addEventListener('click', () => {
      const group = trigger.closest('.nav-group');
      const open = !group.classList.contains('open');
      group.classList.toggle('open', open);
      trigger.setAttribute('aria-expanded', String(open));
      savedGroups[group.dataset.group] = open;
      try { localStorage.setItem(GROUP_STATE_KEY, JSON.stringify(savedGroups)); } catch { /* private mode */ }
    });
  });

  /* ── Account dropdown ── */
  let openDropdown = null;

  function closeAllDropdowns() {
    nav.querySelectorAll('.nav-dropdown.open').forEach((el) => {
      el.classList.remove('open');
      const trigger = el.querySelector('.nav-dropdown-trigger');
      if (trigger) trigger.setAttribute('aria-expanded', 'false');
    });
    openDropdown = null;
  }

  nav.querySelectorAll('.nav-dropdown-trigger').forEach((trigger) => {
    trigger.addEventListener('click', (e) => {
      e.stopPropagation();
      const wrapper = trigger.closest('.nav-dropdown');
      const isOpen = wrapper.classList.contains('open');
      closeAllDropdowns();
      if (!isOpen) {
        wrapper.classList.add('open');
        trigger.setAttribute('aria-expanded', 'true');
        openDropdown = wrapper;
      }
    });
  });

  /* Close dropdowns on outside click */
  document.addEventListener('click', (e) => {
    if (openDropdown && !openDropdown.contains(e.target)) {
      closeAllDropdowns();
    }
  });

  /* ── Mobile drawer ── */
  const toggle = nav.querySelector('.app-nav-toggle');
  const drawer = nav.querySelector('.app-nav-body');
  const closeDrawer = nav.querySelector('.app-nav-drawer-close');
  const topbar = nav.querySelector('.app-topbar');
  const skipLink = nav.querySelector('.skip-link');
  const drawerViewport = window.matchMedia('(max-width: 900px)');
  function setDrawer(open) {
    const wasOpen = nav.classList.contains('nav-open');
    const focusWasInside = drawer?.contains(document.activeElement);
    open = open && drawerViewport.matches;
    nav.classList.toggle('nav-open', open);
    document.body.classList.toggle('nav-drawer-open', open);
    if (toggle) toggle.setAttribute('aria-expanded', String(open));
    if (main) main.inert = open;
    if (topbar) topbar.inert = open;
    if (skipLink) skipLink.inert = open;
    if (drawer) drawer.inert = drawerViewport.matches && !open;
    if (open && !wasOpen) {
      closeDrawer?.focus({ preventScroll: true });
    } else if (!open && wasOpen) {
      closeAllDropdowns();
      if (drawerViewport.matches && focusWasInside) toggle?.focus({ preventScroll: true });
    }
  }
  setDrawer(false);
  drawerViewport.addEventListener('change', () => setDrawer(false));
  closeDrawer?.addEventListener('click', () => setDrawer(false));
  toggle?.addEventListener('click', (e) => {
    e.stopPropagation();
    setDrawer(!nav.classList.contains('nav-open'));
  });
  nav.querySelector('.app-nav-scrim')?.addEventListener('click', () => setDrawer(false));
  nav.querySelectorAll('.nav-item').forEach((link) => {
    link.addEventListener('click', () => setDrawer(false));
  });

  document.addEventListener('keydown', (e) => {
    if (e.defaultPrevented) return;
    if (e.key === 'Escape') {
      if (openDropdown) {
        const trigger = openDropdown.querySelector('.nav-dropdown-trigger');
        if (openDropdown.contains(document.activeElement)) trigger?.focus();
        closeAllDropdowns();
        e.preventDefault();
      } else if (nav.classList.contains('nav-open')) {
        setDrawer(false);
        e.preventDefault();
      }
    }
    if (e.key !== 'Tab' || !nav.classList.contains('nav-open')) return;
    const focusable = Array.from(drawer.querySelectorAll('a[href], button:not([disabled])'))
      .filter((element) => element.getClientRects().length && getComputedStyle(element).visibility === 'visible');
    const first = focusable[0];
    const last = focusable.at(-1);
    if (e.shiftKey ? document.activeElement === first : document.activeElement === last) {
      e.preventDefault();
      (e.shiftKey ? last : first)?.focus();
    }
  });

  /* ── Auth ── */
  // The single source of truth for the account dropdown lives at the TOP
  // LEVEL of this file (``renderNavAccount`` below), exposed on
  // ``window.daygleUi`` so the cross-tab auth-state-changed listener and
  // the visibilitychange/focus refresh hooks below can all re-paint the
  // avatar without coupling to the IIFE's captured ``nav`` reference.
  // Resolving ``window.daygleUi?.renderNavAccount?.(...)`` keeps the call
  // future-proof if the listener fires before utils.js's setApiAuth has
  // had a chance to dispatch the very first event (e.g. on the login page
  // where the bootstrap IIFE in nav.js never paints an account dropdown).
  await window.daygleAuthReady;
  if (window.daygleUi?.renderNavAccount) {
    window.daygleUi.renderNavAccount(window.daygleAuth?.user || null);
  }

  // ── Apply theme from user profile ──────────────────────────────
  const userTheme = window.daygleAuth?.user?.theme || 'light';
  if (typeof window.setDaygleThemePref === 'function') {
    window.setDaygleThemePref(userTheme);
  }
  // If utils.js hasn't loaded yet (load order), poll briefly for setDaygleThemePref.
  // This handles the edge case where nav.js runs before utils.js on slow connections.
  setActiveThemeButton(userTheme);

  // ── Theme buttons ─────────────────────────────────────────────────
  function setActiveThemeButton(theme) {
    ['system', 'light', 'dark'].forEach((t) => {
      const btn = document.getElementById('navTheme' + t.charAt(0).toUpperCase() + t.slice(1));
      if (btn) btn.classList.toggle('active', t === theme);
    });
    const quick = document.getElementById('navThemeToggle');
    if (quick) {
      const dark = !document.documentElement.classList.contains('light');
      quick.setAttribute('aria-label', dark ? 'Switch to light mode' : 'Switch to dark mode');
      quick.title = quick.getAttribute('aria-label');
      quick.classList.toggle('is-dark', dark);
    }
  }

  // Apply a theme and save it to the profile. Every page applies the
  // profile's theme on load, so a choice that was only applied locally
  // reverted on the next page.
  function chooseTheme(theme) {
    if (typeof window.setDaygleThemePref === 'function') window.setDaygleThemePref(theme);
    setActiveThemeButton(theme);
    const user = window.daygleAuth?.user;
    // A no-auth deployment's anonymous user has no account id, so there is no
    // profile row to persist the choice on: the PUT can only 400 and toast an
    // error on every theme switch. The choice still applied locally above.
    if (!user || user.id == null || typeof window.api !== 'function') return;
    user.theme = theme;
    window.api('/api/profile', { method: 'PUT', body: JSON.stringify({ theme }) })
      .catch((error) => window.showToast?.(`Could not save theme: ${error.message}`, true));
  }

  document.getElementById('navThemeSystem')?.addEventListener('click', () => chooseTheme('system'));
  document.getElementById('navThemeLight')?.addEventListener('click', () => chooseTheme('light'));
  document.getElementById('navThemeDark')?.addEventListener('click', () => chooseTheme('dark'));
  document.getElementById('navThemeToggle')?.addEventListener('click', () => {
    chooseTheme(document.documentElement.classList.contains('light') ? 'dark' : 'light');
  });

  const logoutBtn = document.getElementById('navLogoutBtn');
  if (logoutBtn) {
    logoutBtn.addEventListener('click', async () => {
      try {
        const token = (window.daygleAuth && window.daygleAuth.csrfToken) || '';
        const response = await fetch('/logout', { method: 'POST', headers: { 'X-CSRF-Token': token } });
        if (!response.ok && response.status !== 401) throw new Error('Logout failed');
      } catch {
        // GET /login does not revoke a session. Do not claim logout succeeded
        // or clear other tabs when the revocation request never reached us.
        window.showToast?.('Could not sign out. Check your connection and try again.', true);
        return;
      }
      // Broadcast to other open tabs so they immediately know the session
      // is gone, rather than waiting for their next refresh cycle or API 401.
      if (typeof window.broadcastAuthStateToOtherTabs === 'function') {
        window.broadcastAuthStateToOtherTabs(null, '', '');
      }
      // Use window.defaultReturnTo defensively: by the time the user clicks
      // Logout utils.js has long loaded, but a future refactor that defers
      // the listener binding still has to work without us reading a bare
      // identifier that resolves through the IIFE's closure.
      const safeTo = window.defaultReturnTo ? window.defaultReturnTo() : '/';
      window.location.href = '/login?returnTo=' + encodeURIComponent(safeTo);
    });
  }

  /* ── Session countdown ticker ───────────────────────────────────────
   * Ticks the countdown element in the account dropdown every 15 s from
   * the cached expiresAt, and re-syncs it from /api/auth/session-remaining
   * on start and every sixth tick (~90 s). Falls back to the
   * client-side expiresAt when the fetch fails (e.g. on a transitory
   * network blip). The threshold classes give the user early warning.
   *
   * Timer reference lives on window.daygleAuth._cdTimer so the guard in
   * renderNavAccount can detect whether the ticker is already running
   * when auth state changes (cross-tab sync, refresh, etc.).
   */
  const SESSION_WARN_SECONDS = 30 * 60;   // 30 min → yellow
  const SESSION_CRITICAL_SECONDS = 5 * 60;  //  5 min → red

  function formatCountdown(seconds) {
    if (seconds <= 0) return 'Expired';
    const h = Math.floor(seconds / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    if (h > 0) return `${h}h ${m}m remaining`;
    if (m > 0) return `${m}m ${s}s remaining`;
    return `${s}s remaining`;
  }

  function updateCountdown() {
    const el = document.getElementById('sessionCountdown');
    if (!el) return;
    if (!window.daygleAuth?.user || !window.daygleAuth?.expiresAt) {
      el.hidden = true;
      return;
    }
    // Compute from local expiresAt as the fast path, then let the
    // next server fetch correct any clock drift.
    const ms = Date.parse(window.daygleAuth.expiresAt) - Date.now();
    if (!Number.isFinite(ms) || ms <= 0) {
      el.textContent = 'Expired';
      el.className = 'nav-countdown critical';
      el.hidden = false;
      return;
    }
    const totalSec = Math.ceil(ms / 1000);
    el.textContent = formatCountdown(totalSec);
    el.className = 'nav-countdown' +
      (totalSec <= SESSION_CRITICAL_SECONDS ? ' critical' :
       totalSec <= SESSION_WARN_SECONDS ? ' warn' :
       '');
    el.hidden = false;
  }

  async function refreshCountdownFromServer() {
    let response;
    try {
      response = await fetch('/api/auth/session-remaining');
    } catch {
      // Fall back to client-side tick on network error; keep the ticker
      // running so the countdown resumes when connectivity returns.
      updateCountdown();
      return;
    }
    // A 401 here MIGHT mean the server-side session is gone - but it might
    // also be a transient blip (a momentary cookie race while the sliding
    // cookie is being re-set on a concurrent response, a proxy hiccup, a
    // single dropped request). The session-remaining poll is a COSMETIC
    // countdown feature; it must not be the thing that logs the user out on
    // its own authority, otherwise a single spurious 401 flips the nav to
    // "Sign in" and bounces an actively-valid session to /login. Defer to
    // the authoritative /api/auth/me check (refreshDaygleAuth): stop the
    // ticker, then let that fetch decide. refreshDaygleAuth only calls
    // handleSessionLoss when /api/auth/me ITSELF returns 401, and on success
    // it re-renders the account and restarts the ticker - so a transient
    // blip self-heals with no visible logout.
    if (response.status === 401) {
      stopCountdownTicker();
      const el = document.getElementById('sessionCountdown');
      if (el) el.hidden = true;
      if (typeof window.refreshDaygleAuth === 'function'
          && !window.daygleAuth?.redirecting) {
        window.refreshDaygleAuth()
          .then((result) => {
            // Session confirmed still valid -> resume the countdown ticker
            // that we stopped above. refreshDaygleAuth already re-rendered
            // the account via setApiAuth's event.
            if (result && result.user
                && typeof window.daygleUi?.startCountdownTicker === 'function') {
              window.daygleUi.startCountdownTicker();
            }
          })
          .catch(() => { /* refreshDaygleAuth handles a real 401 itself */ });
      }
      return;
    }
    if (!response.ok) { updateCountdown(); return; }
    try {
      const data = await response.json();
      if (data && Number.isFinite(data.remaining_seconds)) {
        // Sync the cached expiresAt so the local ticker stays accurate.
        if (window.daygleAuth && data.expires_at) {
          window.daygleAuth.expiresAt = data.expires_at;
        }
        const el = document.getElementById('sessionCountdown');
        if (el) {
          el.textContent = formatCountdown(data.remaining_seconds);
          el.className = 'nav-countdown' +
            (data.remaining_seconds <= SESSION_CRITICAL_SECONDS ? ' critical' :
             data.remaining_seconds <= SESSION_WARN_SECONDS ? ' warn' :
             '');
          el.hidden = false;
        }
      } else {
        updateCountdown();
      }
    } catch {
      // Malformed JSON body: fall back to the client-side tick.
      updateCountdown();
    }
  }

  function tickCountdown() {
    updateCountdown();
    // Refresh from server every ~6 ticks (90 s) to catch sliding-window
    // renewals and clock drift.
    if ((tickCountdown._serverTick || 0) <= 0) {
      tickCountdown._serverTick = 5;
      refreshCountdownFromServer();
    } else {
      tickCountdown._serverTick--;
    }
  }
  tickCountdown._serverTick = 5;

  function startCountdownTicker() {
    stopCountdownTicker();
    // Initial fetch immediately so the display is fresh.
    refreshCountdownFromServer();
    if (window.daygleAuth) {
      window.daygleAuth._cdTimer = setInterval(tickCountdown, 15_000);
    }
  }

  function stopCountdownTicker() {
    const timer = window.daygleAuth && window.daygleAuth._cdTimer;
    if (timer) {
      clearInterval(timer);
      if (window.daygleAuth) window.daygleAuth._cdTimer = null;
    }
    tickCountdown._serverTick = 5;
  }

  // Expose the countdown helpers on window.daygleUi HERE (inside the IIFE)
  // so the bareword identifiers resolve. The bottom-of-file Object.assign
  // below runs at module top-level where startCountdownTicker /
  // stopCountdownTicker are out of scope and the shorthand-property syntax
  // would otherwise throw ``ReferenceError: startCountdownTicker is not
  // defined`` (regression observed in browser console when triggering
  // ONNX model download from the settings page).
  window.daygleUi = Object.assign(window.daygleUi || {}, {
    startCountdownTicker,
    stopCountdownTicker,
  });

  // Kick off the ticker after the initial auth render.
  if (window.daygleAuth?.user) {
    startCountdownTicker();
  }

  /* ── Idle-refresh hooks (visibilitychange + focus) ──────────────────
   * Refresh when a tab has been away for a short while, not only when the
   * cached deadline is nearly reached. Browsers may throttle background
   * timers, and the server can renew the session on the first foreground
   * request; waiting until the cached deadline makes the account control
   * briefly look logged out even though the page itself is still valid.
   *
   * The refresh result flows through setApiAuth -> CustomEvent ->
   * ``daygleUi.renderNavAccount`` via the listener at the bottom of this
   * file, so no inline render call is needed here.
   */
  const AUTH_FOCUS_REFRESH_MARGIN_MS = 5 * 60 * 1000;
  const AUTH_IDLE_REFRESH_MS = 60 * 1000;
  // Public pages have no session to restore, so a null-user re-verify there
  // would bounce a legitimately signed-out visitor to /login on every focus.
  const PUBLIC_AUTH_PATHS = new Set(['/login', '/setup', '/logout']);
  let lastForegroundAt = Date.now();
  function isFreshForRefresh() {
    const exp = window.daygleAuth?.expiresAt;
    // An unknown expiry is NOT evidence of freshness. Returning true here let
    // `!wasIdle && isFreshForRefresh()` skip the re-verify on a tab that came
    // back within AUTH_IDLE_REFRESH_MS (a quick window switch), which is
    // exactly how a stale account control survived. Force a re-verify instead;
    // the _authRefreshPending de-dup in refreshDaygleAuth keeps it to one call.
    if (!exp) return false;
    const ms = Date.parse(exp) - Date.now();
    return !Number.isFinite(ms) || ms > AUTH_FOCUS_REFRESH_MARGIN_MS;
  }
  function onReturnToForeground() {
    const now = Date.now();
    const wasIdle = now - lastForegroundAt >= AUTH_IDLE_REFRESH_MS;
    lastForegroundAt = now;
    if (typeof window.refreshDaygleAuth !== 'function') return;
    // A real session-loss redirect is already in flight - don't race it.
    if (window.daygleAuth?.redirecting) return;
    // A truthy-but-empty user is NOT a signed-in state: renderNavAccount keys
    // off user.username, so {} renders the "Sign in" skeleton. Testing the
    // username (not just the object's truthiness) is what stops that wedged
    // state from skipping this re-verify.
    const authUser = window.daygleAuth?.user;
    if (!authUser || !authUser.username) {
      // The account renders as the static "Sign in" skeleton, but on a tab
      // that was frozen, discarded, or restored from bfcache this is usually
      // STALE client state while the server session is still valid: the
      // initial /api/auth/me was interrupted (throttled/frozen) and never
      // repainted the nav, and the old guard here returned early on the
      // assumption that a 401 redirect was already handling it - which is not
      // true when the user is null for any non-401 reason. That left the nav
      // stuck at "Sign in" until the next click happened to fire a request.
      // Re-verify authoritatively instead: /api/auth/me returns 200 (setApiAuth
      // repaints the nav) or 401 (handleSessionLoss redirects to /login).
      if (PUBLIC_AUTH_PATHS.has(window.location?.pathname)) return;
      window.refreshDaygleAuth().catch(() => { /* keep last-known auth on transient network blips */ });
      return;
    }
    if (!wasIdle && isFreshForRefresh()) return;
    window.refreshDaygleAuth().catch(() => { /* keep last-known auth on transient network blips */ });
  }
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') onReturnToForeground();
  });
  window.addEventListener('focus', onReturnToForeground);
  // bfcache restore (back/forward, or a discarded tab reactivated) does not
  // reliably fire visibilitychange/focus and never re-runs the initial
  // daygleAuthReady fetch, so the nav can reappear showing the static
  // "Sign in" skeleton. Re-verify on a persisted pageshow so a restored,
  // still-valid session repaints immediately instead of waiting for a click.
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) onReturnToForeground();
  });
  // A phone that drops and regains its connection fires no focus event.
  window.addEventListener('online', onReturnToForeground);

  /* ── Recover a "Sign in" nav that the session doesn't back up ────────
   * Whenever the nav shows the signed-out state on an app page - the
   * page-load /api/auth/me failed (a 502 while the app restarts, a dropped
   * connection), or a session-loss redirect never completed (an
   * unsaved-changes prompt cancelled it) - keep re-verifying with a backoff
   * until the server answers. Without this the nav sat at "Sign in" with
   * every admin group hidden until the window regained focus, which a page
   * left open on a second screen never does: the first click brought the
   * menu back, because the click focused the window.
   * refreshDaygleAuth repaints the nav on a 200 and redirects to /login on a
   * real 401; a transient failure leaves the state alone for the next try. */
  const AUTH_RETRY_DELAYS_MS = [1000, 2000, 4000, 8000, 15000];
  const AUTH_RETRY_STEADY_MS = 30000;
  // A redirect to /login normally leaves the page well inside this window;
  // re-verifying sooner would only repeat the session-loss toast.
  const AUTH_RETRY_AFTER_LOSS_MS = 5000;
  let authRecoveryActive = false;
  function retryFailedAuthCheck(attempt = 0) {
    if (window.daygleAuth?.user?.username || PUBLIC_AUTH_PATHS.has(window.location?.pathname)) {
      authRecoveryActive = false;
      return;
    }
    if (attempt === 0) {
      if (authRecoveryActive) return;
      authRecoveryActive = true;
    }
    const delay = AUTH_RETRY_DELAYS_MS[attempt] ?? AUTH_RETRY_STEADY_MS;
    setTimeout(async () => {
      const lossAge = Date.now() - (window.daygleAuth?.sessionLossAt || 0);
      const leaving = window.daygleAuth?.redirecting || lossAge < AUTH_RETRY_AFTER_LOSS_MS;
      if (!window.daygleAuth?.user?.username && !leaving && typeof window.refreshDaygleAuth === 'function') {
        try { await window.refreshDaygleAuth(); } catch { /* retried below */ }
      }
      const user = window.daygleAuth?.user;
      if (user?.username) {
        authRecoveryActive = false;
        // The first paint applied the default theme for want of a profile.
        const theme = user.theme || 'light';
        if (typeof window.setDaygleThemePref === 'function') window.setDaygleThemePref(theme);
        setActiveThemeButton(theme);
        return;
      }
      retryFailedAuthCheck(attempt + 1);
    }, delay);
  }
  // renderNavAccount (top level) starts this whenever it paints signed out.
  window.daygleUi = Object.assign(window.daygleUi || {}, {
    recoverSignedOutNav: () => retryFailedAuthCheck(),
  });
  // Any page-load check that ended without a user, whatever the reason: the
  // paint above ran before recoverSignedOutNav existed. Does nothing when
  // signed in or on a public page.
  retryFailedAuthCheck();
})();

// ─── Top-level account-area renderer ────────────────────────────────────
// Lives at the top level (NOT inside the nav-builder IIFE) so the cross-tab
// listener below - which has to register before any user interaction - can
// re-paint the account dropdown when a different tab toggles the auth
// state. The IIFE bootstrap calls this once after building the DOM, and
// every subsequent auth-state change (logout from another tab, csrf refresh,
// session-loss redirect) flows through one of three entry points:
//   1. window.daygleAuthReady resolution (initial paint)
//   2. daygle:auth-state-changed CustomEvent (utils.js cross-tab listener)
//   3. visibilitychange / window focus (idle-tab refresh)
function renderNavAccount(user) {
  const navUser = document.getElementById('navUser');
  const navAvatar = document.getElementById('navAvatar');
  const logoutBtn = document.getElementById('navLogoutBtn');
  const nav = document.querySelector('.app-nav');
  const safeReturnTo = (typeof window.defaultReturnTo === 'function')
    ? window.defaultReturnTo()
    : (window.location && (window.location.pathname + (window.location.search || ''))) || '/';
  const countdownEl = document.getElementById('sessionCountdown');
  if (!user || !user.username) {
    if (navUser) navUser.textContent = 'Sign in';
    if (navAvatar) navAvatar.textContent = '↳';
    if (countdownEl) countdownEl.hidden = true;
    // Promote the avatar into a clickable Sign in affordance rather than
    // the bare dropdown trigger. The dropdown stays for screens that err
    // on the keyboard-navigable side; the trigger now redirects when
    // clicked without a real session.
    const trigger = nav?.querySelector('.nav-dropdown[data-dropdown="account"] .nav-dropdown-trigger');
    if (trigger) {
      trigger.onclick = (e) => {
        e.preventDefault();
        e.stopPropagation();
        window.location.href = '/login?returnTo=' + encodeURIComponent(safeReturnTo);
      };
    }
    if (logoutBtn) logoutBtn.hidden = true;
    if (nav) nav.querySelectorAll('[data-admin="true"]').forEach((el) => { el.hidden = true; });
    // Signed out is only real if the server agrees: keep re-verifying so a
    // still-valid session repaints the menu without waiting for a click.
    window.daygleUi?.recoverSignedOutNav?.();
    return;
  }
  if (navUser) navUser.textContent = user.username;
  // Drop the "go to Sign in" click the signed-out paint installed, or the
  // account menu would bounce through /login after the session is restored.
  const accountTrigger = nav?.querySelector('.nav-dropdown[data-dropdown="account"] .nav-dropdown-trigger');
  if (accountTrigger) accountTrigger.onclick = null;
  if (navAvatar) {
    // Prefer personal names for the avatar initial: first_name if available,
    // first+last initials (e.g. "JD") when both are set, fall back to the
    // first letter of the username.  Names are stripped/empty-safe so a user
    // without a configured name always shows something sensible.
    const firstInitial = (user.first_name || '').trim().charAt(0).toUpperCase();
    const lastInitial = (user.last_name || '').trim().charAt(0).toUpperCase();
    const usernameInitial = (user.username || '').charAt(0).toUpperCase();
    if (firstInitial && lastInitial) {
      navAvatar.textContent = firstInitial + lastInitial;
    } else if (firstInitial) {
      navAvatar.textContent = firstInitial;
    } else {
      navAvatar.textContent = usernameInitial;
    }
  }
  if (nav) {
    // Auth can be temporarily unknown while a backgrounded tab revalidates.
    // Always restore admin groups when that refresh confirms an admin user.
    nav.querySelectorAll('[data-admin="true"]').forEach((el) => {
      el.hidden = user.role !== 'admin';
    });
  }
  if (logoutBtn) logoutBtn.hidden = false;
  // The countdown element exists in the DOM; the ticker manages its
  // visibility and content. If the ticker hasn't started yet (e.g.
  // cross-tab auth change), kick it off.
  if (countdownEl && typeof window.daygleUi?.startCountdownTicker === 'function' && !window.daygleAuth?._cdTimer) {
    window.daygleUi.startCountdownTicker();
  }
}

// Expose on the daygleUi registry so re-rendering is callable from any
// per-page script that mounts after nav.js (no parallel/duplicate defs).
window.daygleUi = Object.assign(window.daygleUi || {}, {
  renderNavAccount,
});

// subscribeDaygleAuthCrossTabs (utils.js) emits CustomEvent('daygle:auth-state-changed')
// on every localStorage 'storage' event received AND on a same-tab refresh
// result. We listen here to re-paint the avatar/account dropdown so it
// reflects the latest auth state without an explicit /api/auth/me round
// trip on every cross-tab write.
window.addEventListener('daygle:auth-state-changed', () => {
  renderNavAccount(window.daygleAuth && window.daygleAuth.user || null);
});
