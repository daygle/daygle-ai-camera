// Loads a real dashboard page (web/<page>.html and the scripts it loads, in
// order) into a jsdom window with a fake API, so tests can check what a page
// renders and sends instead of what its source text says.
//
//   const page = await loadPage('cameras.html', {
//     api: { 'GET /api/config': { cameras: [...] } },
//   });
//   page.$('select[name="profile_day_preset"]');
//   page.requests;          // every API request, with its parsed JSON body
//   page.close();           // stops the page's timers; call it in a finally
//
// EventSource is a fake the test drives: page.eventSources lists every stream
// the page opened, each with open(), send(data) (an object is sent as JSON),
// fail() and a closed flag.
//
// API routes are 'METHOD /path' (the query string is ignored unless the key
// has one) or just '/path' for any method. A value is the JSON body, or a
// function (request) => body | { status, body }. A route the test did not
// list answers 404 and is recorded in page.unhandled, so a test sees an
// unexpected call. GET /api/auth/me answers an admin, and the nav's session
// poll an hour left, unless the test lists them.
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { JSDOM, VirtualConsole } from 'jsdom';

const here = path.dirname(fileURLToPath(import.meta.url));
export const WEB_DIR = path.resolve(here, '../../web');

export const ADMIN = {
  user: { username: 'admin', role: 'admin', first_name: 'Ada', last_name: 'Admin', date_format: 'locale', time_format: '24h' },
  csrf_token: 'test-csrf',
  expires_at: '2099-01-01T00:00:00Z',
};

const readWeb = (name) => readFileSync(path.join(WEB_DIR, name), 'utf8');

function routeFor(routes, method, url) {
  const parsed = new URL(url, 'http://camera.test');
  const withQuery = parsed.pathname + parsed.search;
  for (const key of [`${method} ${withQuery}`, `${method} ${parsed.pathname}`, withQuery, parsed.pathname]) {
    if (Object.prototype.hasOwnProperty.call(routes, key)) return routes[key];
  }
  return undefined;
}

// Browsers expose a form's named controls as properties (form.face_mode);
// jsdom does not, so add them for the page's forms, now and as forms are
// added. As in a browser, a control named like a built-in property
// (form.name) shadows it.
function exposeNamedFormFields(window) {
  const expose = (form) => {
    for (const control of form.elements) {
      const { name } = control;
      // [LegacyOverrideBuiltIns]: only skip names already exposed.
      if (!name || Object.prototype.hasOwnProperty.call(form, name)) continue;
      Object.defineProperty(form, name, { configurable: true, get: () => form.elements[name] });
    }
  };
  const scan = (root) => {
    if (root.tagName === 'FORM') expose(root);
    root.querySelectorAll?.('form').forEach(expose);
    const owner = root.closest?.('form');
    if (owner) expose(owner);
  };
  scan(window.document);
  new window.MutationObserver((mutations) => {
    for (const mutation of mutations) {
      for (const node of mutation.addedNodes) if (node.nodeType === 1) scan(node);
    }
  }).observe(window.document, { childList: true, subtree: true });
}

export async function loadPage(page, { api = {}, url, settle = true, beforeScripts, slowScript } = {}) {
  const html = readWeb(page);
  const scripts = [];
  // Take every script out of the page (parsed without running anything) and
  // run them below, in page order, once the window has its fakes.
  const parsed = new JSDOM(html);
  for (const element of [...parsed.window.document.querySelectorAll('script')]) {
    const src = element.getAttribute('src');
    if (src) {
      const name = new URL(src, 'http://camera.test').pathname.replace(/^\/static\//, '');
      scripts.push({ name, code: readWeb(name) });
    } else {
      scripts.push({ name: `${page} inline script`, code: element.textContent });
    }
    element.remove();
  }
  const markup = parsed.serialize();
  parsed.window.close();

  const errors = [];
  const virtualConsole = new VirtualConsole();
  virtualConsole.on('jsdomError', (error) => {
    // jsdom cannot navigate; a page sending the browser elsewhere is recorded
    // in page.navigations instead. Nor can it draw: "Not implemented" notices
    // (canvas getContext, ...) are jsdom's gaps, not the page's. Uncaught
    // script errors arrive here too.
    if (!/navigation|^Not implemented/i.test(error.message)) errors.push(error.detail || error);
  });

  const routes = {
    'GET /api/auth/me': ADMIN,
    'GET /api/auth/session-remaining': { remaining_seconds: 3600, expires_at: ADMIN.expires_at },
    ...api,
  };
  const requests = [];
  const unhandled = [];
  const navigations = [];
  let pending = 0;
  const dom = new JSDOM(markup, {
    url: url || `http://camera.test/${page.replace(/\.html$/, '')}`,
    // The page's own scripts (web/), run as real classic scripts so their
    // top-level const/let share one global scope, as in a browser.
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    virtualConsole,
  });
  const { window } = dom;

  window.fetch = async (input, options = {}) => {
    const target = typeof input === 'string' ? input : input.url;
    const method = (options.method || 'GET').toUpperCase();
    let body = options.body;
    if (typeof body === 'string') {
      try { body = JSON.parse(body); } catch { /* not JSON: keep the text */ }
    }
    const request = { method, url: target, path: new URL(target, window.location.href).pathname, body };
    requests.push(request);
    pending += 1;
    try {
      await Promise.resolve();
      let answer = routeFor(routes, method, target);
      if (answer === undefined) {
        unhandled.push(`${method} ${target}`);
        answer = { status: 404, body: { detail: 'Not Found' } };
      } else if (typeof answer === 'function') {
        answer = await answer(request);
      }
      const isEnvelope = answer && typeof answer === 'object' && 'status' in answer && 'body' in answer
        && Object.keys(answer).every((key) => key === 'status' || key === 'body' || key === 'headers');
      const status = isEnvelope ? answer.status : 200;
      const payload = isEnvelope ? answer.body : answer;
      return new Response(typeof payload === 'string' ? payload : JSON.stringify(payload ?? null), {
        status,
        headers: { 'content-type': typeof payload === 'string' ? 'text/plain' : 'application/json', ...(isEnvelope ? answer.headers : {}) },
      });
    } finally {
      pending -= 1;
    }
  };
  const eventSources = [];
  class FakeEventSource {
    constructor(streamUrl) {
      this.url = streamUrl;
      this.closed = false;
      this.onopen = null;
      this.onmessage = null;
      this.onerror = null;
      eventSources.push(this);
    }
    close() { this.closed = true; }
    open() { this.onopen?.(new window.Event('open')); }
    send(data) {
      this.onmessage?.(new window.MessageEvent('message', { data: typeof data === 'string' ? data : JSON.stringify(data) }));
    }
    fail() { this.onerror?.(new window.Event('error')); }
  }
  window.EventSource = FakeEventSource;
  window.Response = Response;
  window.Headers = Headers;
  window.AbortController = AbortController;
  window.matchMedia = window.matchMedia || ((query) => ({
    matches: false, media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {},
  }));
  window.scrollTo = () => {};
  window.HTMLElement.prototype.scrollIntoView = function scrollIntoView() {};
  window.alert = (message) => { navigations.push({ alert: String(message) }); };
  window.confirm = () => true;
  window.print = () => {};
  window.addEventListener('unhandledrejection', (event) => errors.push(event.reason));
  exposeNamedFormFields(window);
  if (beforeScripts) beforeScripts(window);

  // With slowScript, that script and the ones after it arrive only once every
  // request made so far has been answered: on a slow link, or after an update.
  // The document stays "loading" until they have run, as in a browser.
  const { document } = window;
  const swallow = (event) => event.stopImmediatePropagation();
  if (slowScript) {
    Object.defineProperty(document, 'readyState', { configurable: true, get: () => 'loading' });
    window.addEventListener('DOMContentLoaded', swallow, true);
  }
  for (const script of scripts) {
    if (script.name === slowScript) {
      for (let i = 0; i < 20; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
    }
    const element = document.createElement('script');
    element.textContent = `${script.code}\n//# sourceURL=${script.name}`;
    document.body.appendChild(element);
  }
  if (slowScript) {
    window.removeEventListener('DOMContentLoaded', swallow, true);
    delete document.readyState;
    document.dispatchEvent(new window.Event('DOMContentLoaded', { bubbles: true }));
  }
  // jsdom fires DOMContentLoaded and load itself once the scripts above have
  // run (it finishes parsing asynchronously), so the page's handlers run
  // once, as in a browser.

  const result = {
    window,
    document: window.document,
    requests,
    unhandled,
    errors,
    navigations,
    eventSources,
    $: (selector) => window.document.querySelector(selector),
    $$: (selector) => [...window.document.querySelectorAll(selector)],
    text: (selector) => window.document.querySelector(selector)?.textContent.replace(/\s+/g, ' ').trim() ?? null,
    // The toasts shown so far (showToast in web/utils.js), oldest first.
    toasts: () => [...window.document.querySelectorAll('#toastContainer .toast')]
      .map((toast) => ({ text: toast.textContent.replace(/\s+/g, ' ').trim(), error: toast.classList.contains('error') })),
    requestsTo: (method, pathname) => requests.filter((r) => r.method === method && r.path === pathname),
    // Lets the page's promises and zero-delay timers run until no request is
    // in flight and nothing new happens.
    async settle(rounds = 20) {
      for (let i = 0; i < rounds; i += 1) {
        const before = requests.length;
        await new Promise((resolve) => setTimeout(resolve, 0));
        await new Promise((resolve) => window.setTimeout(resolve, 0));
        if (pending === 0 && requests.length === before && i > 2) break;
      }
    },
    route(key, value) { routes[key] = value; },
    click(target) {
      const element = typeof target === 'string' ? window.document.querySelector(target) : target;
      if (!element) throw new Error(`nothing to click: ${target}`);
      element.dispatchEvent(new window.MouseEvent('click', { bubbles: true, cancelable: true }));
    },
    input(target, value, eventName = 'input') {
      const element = typeof target === 'string' ? window.document.querySelector(target) : target;
      if (!element) throw new Error(`no field: ${target}`);
      if (element.type === 'checkbox' || element.type === 'radio') element.checked = Boolean(value);
      else element.value = value;
      element.dispatchEvent(new window.Event(eventName, { bubbles: true }));
      if (eventName === 'input') element.dispatchEvent(new window.Event('change', { bubbles: true }));
    },
    close() { window.close(); },
  };
  if (settle) await result.settle();
  return result;
}
