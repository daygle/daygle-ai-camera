// The sidebar layout: daily pages at the top, set-once configuration in
// collapsible admin groups, sibling pages as tabs of one section, and every
// page still reachable. Driven through real pages; the layout CSS and the
// static page markup are checked as text.
import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, readdirSync } from 'node:fs';
import path from 'node:path';
import { loadPage, ADMIN, WEB_DIR } from './helpers/page.mjs';

const css = readFileSync(path.join(WEB_DIR, 'styles.css'), 'utf8');

// The System page, opened at any path: the nav builds itself from the URL.
function navPage(pathname = '/system', api = {}) {
  return loadPage('system.html', {
    url: `http://camera.test${pathname}`,
    api: { 'GET /api/system/resources': {}, 'GET /api/system/storage': {}, ...api },
  });
}

const links = (page, selector) => page.$$(selector).map((a) => [a.getAttribute('href'), a.textContent.trim()]);

test('Live is the home entry, followed by Events and Recordings', async () => {
  const page = await navPage();
  try {
    assert.deepEqual(links(page, '.app-nav-links .nav-section:first-child a'), [['/', 'Live'], ['/events', 'Events'], ['/recordings', 'Recordings']]);
    assert.doesNotMatch(page.$('.app-nav').textContent, /Dashboard/);
    assert.deepEqual(page.errors, []);
  } finally {
    page.close();
  }
});

test('configuration lives in admin-only Setup, Intelligence and Administrator groups', async () => {
  const page = await navPage();
  try {
    const groups = page.$$('.app-nav .nav-group').map((group) => [group.querySelector('.nav-group-trigger').textContent.trim(), group.dataset.admin]);
    assert.deepEqual(groups, [['Setup', 'true'], ['Intelligence', 'true'], ['Administrator', 'true']]);
    assert.ok(page.$$('.app-nav .nav-group').every((group) => !group.hidden), 'shown to an admin');
  } finally {
    page.close();
  }
  const viewer = await navPage('/system', { 'GET /api/auth/me': { ...ADMIN, user: { ...ADMIN.user, username: 'viewer', role: 'viewer' } } });
  try {
    assert.ok(viewer.$$('.app-nav .nav-group').every((group) => group.hidden), 'hidden from a viewer');
  } finally {
    viewer.close();
  }
});

test('Donate is the last entry, for every user, and opens the funding page without naming this server', async () => {
  const account = readFileSync(path.join(WEB_DIR, '../.github/FUNDING.yml'), 'utf8').match(/^github: (\S+)/m)[1];
  for (const role of ['admin', 'viewer']) {
    const page = await navPage('/system', { 'GET /api/auth/me': { ...ADMIN, user: { ...ADMIN.user, role } } });
    try {
      const donate = page.$$('.app-nav-links a').at(-1);
      assert.equal(donate.textContent.trim(), 'Donate');
      assert.equal(donate.getAttribute('href'), `https://github.com/sponsors/${account}`);
      assert.equal(donate.getAttribute('target'), '_blank');
      assert.match(donate.getAttribute('rel'), /noreferrer/);
      assert.equal(donate.closest('[hidden], [data-admin]'), null);
    } finally {
      page.close();
    }
  }
});

test('every page is either a sidebar entry or a section tab', async () => {
  const reachable = new Set();
  const sidebar = await navPage();
  const sidebarHrefs = sidebar.$$('.app-nav-links a').map((a) => a.getAttribute('href')).filter((href) => href.startsWith('/'));
  sidebar.close();
  for (const href of sidebarHrefs) {
    reachable.add(href);
    const page = await navPage(href);
    try {
      for (const tab of page.$$('.page-tabs a')) reachable.add(tab.getAttribute('href'));
    } finally {
      page.close();
    }
  }
  for (const href of ['/cameras', '/zones', '/alerts', '/detection', '/detection/sounds', '/detection/faces', '/ai',
    '/models', '/models/faces', '/models/cameras', '/models/sound', '/models/settings', '/settings', '/users', '/system',
    '/camera-log', '/ai-log', '/application-log', '/audit', '/recordings/timeline', '/snapshots']) {
    assert.ok(reachable.has(href), `${href} is not reachable from the navigation`);
  }
});

test('section tabs sit under the heading, with icons, and the eyebrow is a breadcrumb', async () => {
  const page = await navPage('/camera-log');
  try {
    const strip = page.$('.page-tabs');
    assert.ok(strip, 'the section has a tab strip');
    assert.ok(strip.previousElementSibling.matches('.hero, header, .page-header') || strip.previousElementSibling.querySelector('h1'),
      'the strip follows the page heading');
    assert.deepEqual(links(page, '.page-tabs a').map(([href]) => href), ['/system', '/camera-log', '/ai-log', '/application-log', '/audit']);
    const active = page.$('.page-tabs a.active');
    assert.equal(active.getAttribute('href'), '/camera-log');
    assert.equal(active.getAttribute('aria-current'), 'page');
    for (const tab of page.$$('.page-tabs a')) {
      const icon = tab.querySelector('.page-tab-icon');
      assert.ok(icon && icon.textContent.trim(), `${tab.getAttribute('href')} has an icon`);
      assert.equal(icon.getAttribute('aria-hidden'), 'true');
    }
    assert.equal(page.$('.eyebrow').textContent, 'Administrator › System');
  } finally {
    page.close();
  }
});

test('every section shows icons on all its tabs', async () => {
  let tabs = 0;
  for (const href of ['/', '/recordings', '/detection', '/models', '/system']) {
    const page = await navPage(href);
    try {
      for (const tab of page.$$('.page-tabs a')) {
        tabs += 1;
        assert.ok(tab.querySelector('.page-tab-icon')?.textContent.trim(), `${tab.getAttribute('href')} has an icon`);
      }
    } finally {
      page.close();
    }
  }
  assert.ok(tabs >= 15, `expected at least 15 section tabs, saw ${tabs}`);
});

test('a theme chosen in the sidebar is applied and saved to the profile', async () => {
  const page = await navPage('/system', {
    'GET /api/auth/me': { ...ADMIN, user: { ...ADMIN.user, id: 1 } },
    'PUT /api/profile': (req) => req.body,
  });
  try {
    const root = page.document.documentElement;
    for (const [id, theme] of [['navThemeDark', 'dark'], ['navThemeLight', 'light'], ['navThemeSystem', 'system']]) {
      page.click(`#${id}`);
      await page.settle();
      assert.equal(page.requestsTo('PUT', '/api/profile').at(-1).body.theme, theme, id);
    }
    page.click('#navThemeDark');
    await page.settle();
    assert.equal(root.classList.contains('light'), false);
    page.click('#navThemeToggle');
    await page.settle();
    assert.equal(root.classList.contains('light'), true, 'the toggle flips dark to light');
    assert.equal(page.requestsTo('PUT', '/api/profile').at(-1).body.theme, 'light');
    page.click('#navThemeToggle');
    await page.settle();
    assert.equal(root.classList.contains('light'), false, 'and light back to dark');
    assert.equal(page.requestsTo('PUT', '/api/profile').at(-1).body.theme, 'dark');
  } finally {
    page.close();
  }
});

test('an account with no id (no-auth mode) applies the theme without saving it', async () => {
  const page = await navPage('/system', { 'PUT /api/profile': (req) => req.body });
  try {
    page.click('#navThemeDark');
    await page.settle();
    assert.equal(page.document.documentElement.classList.contains('light'), false);
    assert.equal(page.requestsTo('PUT', '/api/profile').length, 0);
  } finally {
    page.close();
  }
});

test('the page is marked ready once the nav is built', async () => {
  const page = await navPage();
  try {
    assert.ok(page.document.body.classList.contains('has-sidebar'));
    assert.ok(page.document.body.classList.contains('nav-ready'));
  } finally {
    page.close();
  }
});

test('pages paint in the sidebar layout before nav.js runs (markup and CSS, checked as text)', () => {
  for (const file of readdirSync(WEB_DIR).filter((name) => name.endsWith('.html'))) {
    assert.match(readFileSync(path.join(WEB_DIR, file), 'utf8'), /<body class="has-sidebar">/, file);
  }
  assert.match(css, /body\.has-sidebar:not\(\.nav-ready\) > main \{\s*visibility: hidden;\s*animation: daygle-nav-reveal 0s linear 1s forwards;/);
  assert.match(css, /@keyframes daygle-nav-reveal \{ to \{ visibility: visible; \} \}/);
});

test('the sidebar is fixed on desktop and a drawer on phones (CSS, checked as text)', () => {
  assert.match(css, /body\.has-sidebar \{ padding-left: var\(--sidebar-w\);/);
  assert.match(css, /\.app-nav\.nav-open \.app-nav-body \{[^}]*transform: none;[^}]*visibility: visible;/);
  // The closed drawer is visibility:hidden so Tab and screen readers skip
  // its off-screen links.
  assert.match(css, /\.app-nav-body \{[^}]*transform: translateX\(-100%\);[^}]*visibility: hidden;/);
  assert.match(css, /body\.has-sidebar \.shell \{ width: auto; max-width: none;/);
});
