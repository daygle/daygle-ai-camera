// Every page loads its scripts as classic <script> tags that share one global
// scope, so a script may only use, while it loads, the names that the scripts
// before it have already declared. Using one any earlier throws a
// ReferenceError, and the rest of that script never runs.
//
// This test reads each page's script order, expanding the Zones bundle into the
// ZONE_SCRIPTS it joins, and works out what each script needs at load time:
//
//   - names read by its top-level code, or by a function it calls right away
//     (an IIFE)
//   - for each top-level call to a page function, the globals that function
//     reads, and so on down the calls it makes
//
// Code in a function that runs later (an event listener, a DOMContentLoaded
// handler, a timer) is skipped: every script has loaded by then. So is a name
// the script checks with `typeof` first, which is how a script handles one that
// may not be on the page yet. Each of those names must be declared at the top
// level of an earlier script (or the same one), set as `window.NAME = ...`
// there, or be a browser global.
//
// A second check covers the code that runs later: every global any of a
// page's scripts uses must be declared by some script on that page, so a
// script dropped from a page fails here even when only click handlers need it.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as espree from 'espree';
import * as eslintScope from 'eslint-scope';
import globals from 'globals';
import { BUNDLE_NAME, ZONE_SCRIPTS } from '../scripts/build_zones_bundle.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
const webDir = path.resolve(here, '../web');
const BROWSER_GLOBALS = new Set([...Object.keys(globals.browser), ...Object.keys(globals.builtin)]);

function pageScripts(page) {
  const html = readFileSync(path.join(webDir, page), 'utf8');
  const scripts = [...html.matchAll(/<script src="\/static\/([^"?]+\.js)(?:\?[^"]*)?"><\/script>/g)].map((m) => m[1]);
  return scripts.flatMap((name) => (name === BUNDLE_NAME ? ZONE_SCRIPTS : [name]));
}

const analysed = new Map();

// What one script declares at its top level, what its load-time code reads
// and calls, and which globals each of its top-level functions reads and calls.
function analyse(name) {
  if (analysed.has(name)) return analysed.get(name);
  const ast = espree.parse(readFileSync(path.join(webDir, name), 'utf8'), { ecmaVersion: 'latest', sourceType: 'script', range: true });
  const parents = new Map();
  (function walk(node, parent) {
    parents.set(node, parent);
    for (const value of Object.values(node)) {
      for (const child of Array.isArray(value) ? value : [value]) {
        if (child && typeof child.type === 'string' && child !== parent) walk(child, node);
      }
    }
  })(ast, null);
  const scopeManager = eslintScope.analyze(ast, { ecmaVersion: 2022, sourceType: 'script' });
  const globalScope = scopeManager.globalScope;

  const declared = new Set(globalScope.variables.map((variable) => variable.name));
  for (const statement of ast.body) {
    const expression = statement.type === 'ExpressionStatement' ? statement.expression : null;
    const target = expression?.type === 'AssignmentExpression' ? expression.left : null;
    if (target?.type === 'MemberExpression' && !target.computed && target.object.type === 'Identifier'
        && target.object.name === 'window') {
      declared.add(target.property.name);
    }
  }

  const typeofGuarded = new Set();
  for (const [node, parent] of parents) {
    if (node.type === 'Identifier' && parent?.type === 'UnaryExpression' && parent.operator === 'typeof') {
      typeofGuarded.add(node.name);
    }
  }
  const isCall = (identifier) => {
    const parent = parents.get(identifier);
    return (parent?.type === 'CallExpression' || parent?.type === 'NewExpression') && parent.callee === identifier;
  };
  // Code runs at load time in the global scope, or in a function that is
  // called on the spot from load-time code.
  const runsAtLoad = (scope) => {
    for (let current = scope; current.type !== 'global'; current = current.upper) {
      if (current.type === 'function') {
        const parent = parents.get(current.block);
        if (!(parent?.type === 'CallExpression' && parent.callee === current.block)) return false;
      }
    }
    return true;
  };

  const allUses = new Set();
  const loadReads = new Set();
  const loadCalls = new Set();
  const functionUses = new Map(); // top-level function -> [{ name, call }]
  for (const reference of [...globalScope.through, ...globalScope.references]) {
    if (reference.resolved && reference.resolved.scope !== globalScope) continue;
    const { name: used } = reference.identifier;
    if (typeofGuarded.has(used)) continue;
    const call = isCall(reference.identifier);
    allUses.add(used);
    if (runsAtLoad(reference.from)) {
      loadReads.add(used);
      if (call) loadCalls.add(used);
    }
    let outer = reference.from;
    while (outer.upper && outer.upper.type !== 'global') outer = outer.upper;
    if (outer.type === 'function' && outer.block.type === 'FunctionDeclaration') {
      const fn = outer.block.id.name;
      if (!functionUses.has(fn)) functionUses.set(fn, []);
      functionUses.get(fn).push({ name: used, call });
    }
  }
  const result = { declared, allUses, loadReads, loadCalls, functionUses };
  analysed.set(name, result);
  return result;
}

// Returns one message for each name a script needs before any script declares it.
function loadOrderProblems(scripts) {
  const declared = new Set(BROWSER_GLOBALS);
  const functionUses = new Map();
  const problems = [];
  for (const name of scripts) {
    const script = analyse(name);
    for (const declaredName of script.declared) declared.add(declaredName);
    for (const [fn, uses] of script.functionUses) functionUses.set(fn, uses);
    const needs = new Map([...script.loadReads].map((used) => [used, used]));
    const calls = [...script.loadCalls].map((fn) => [fn, fn]);
    const called = new Set(script.loadCalls);
    while (calls.length) {
      const [fn, chain] = calls.pop();
      for (const { name: used, call } of functionUses.get(fn) || []) {
        if (!needs.has(used)) needs.set(used, `${chain} -> ${used}`);
        if (call && !called.has(used)) {
          called.add(used);
          calls.push([used, `${chain} -> ${used}`]);
        }
      }
    }
    for (const [used, chain] of needs) {
      if (!declared.has(used)) problems.push(`${name} uses ${used} while it loads (${chain}), before any script declares it`);
    }
  }
  return problems;
}

// live.js runs on the Live and Zones pages and touches the zone editor only
// behind its isZonesPage check, so on the Live page these names are never
// reached. The Zones page must still declare each one (checked below).
const ZONES_PAGE_ONLY = { 'live.js': ['selectedZoneIndex', 'syncZoneOverlayToImage', 'updateZonesStats'] };

// Returns one message for each global a page's scripts use, at any time, that
// none of them declares. Code that runs later (a click handler) needs its
// names too: a script missing from the page breaks the editor on first use
// without failing the load-time check above.
function undeclaredGlobals(scripts, { pageOnlyAllowed = true } = {}) {
  const declared = new Set(BROWSER_GLOBALS);
  for (const name of scripts) for (const declaredName of analyse(name).declared) declared.add(declaredName);
  const problems = [];
  for (const name of scripts) {
    const allowed = pageOnlyAllowed ? ZONES_PAGE_ONLY[name] || [] : [];
    for (const used of analyse(name).allUses) {
      if (!declared.has(used) && !allowed.includes(used)) problems.push(`${name} uses ${used}, which no script on the page declares`);
    }
  }
  return problems;
}

const pages = readdirSync(webDir).filter((file) => file.endsWith('.html')).sort();

test('the pages are found and load scripts', () => {
  assert.ok(pages.includes('zones.html') && pages.includes('live.html'), pages.join(', '));
  assert.ok(pageScripts('zones.html').includes('zone_canvas.js'), 'the Zones bundle was not expanded');
});

for (const page of pages) {
  const scripts = pageScripts(page);
  if (scripts.length === 0) continue;
  test(`${page} loads every script after the scripts it needs`, () => {
    assert.deepEqual(loadOrderProblems(scripts), []);
  });
  test(`${page} declares every global its scripts use`, () => {
    assert.deepEqual(undeclaredGlobals(scripts), []);
  });
}

test('the names live.js uses only on the Zones page are declared there, and still used', () => {
  assert.deepEqual(undeclaredGlobals(pageScripts('zones.html'), { pageOnlyAllowed: false }), []);
  const unused = ZONES_PAGE_ONLY['live.js'].filter((used) => !analyse('live.js').allUses.has(used));
  assert.deepEqual(unused, [], 'drop names live.js no longer uses from ZONES_PAGE_ONLY');
  const missingOnLive = undeclaredGlobals(pageScripts('live.html'), { pageOnlyAllowed: false }).map((problem) => problem.split(' ')[2].replace(/,$/, ''));
  assert.deepEqual(missingOnLive.sort(), [...ZONES_PAGE_ONLY['live.js']].sort());
});

test('a script missing from the page is reported even when only handlers use its names', () => {
  const zones = pageScripts('zones.html');
  for (const missing of ['zone_editor_state.js', 'zone_geometry.js', 'zone_list.js', 'zone_canvas_markup.js']) {
    const without = zones.filter((name) => name !== missing);
    assert.deepEqual(loadOrderProblems(without).filter((problem) => problem.includes('drawingMode')), [],
      'the load-time check alone does not see it');
    assert.ok(undeclaredGlobals(without).length > 0, `dropping ${missing} is reported`);
  }
  const withoutState = undeclaredGlobals(zones.filter((name) => name !== 'zone_editor_state.js'));
  assert.ok(withoutState.some((problem) => problem.startsWith('zone_canvas.js uses drawingMode')), withoutState.join('\n'));
  assert.ok(withoutState.some((problem) => problem.includes('uses selectedZoneIndex')), withoutState.join('\n'));
});

// The check must fail for orders that really break, as a browser shows them.
test('a script loaded before what it reads at load time is reported', () => {
  const zones = pageScripts('zones.html');
  const liveLast = [...zones.filter((name) => name !== 'live.js'), 'live.js'];
  assert.ok(
    loadOrderProblems(liveLast).some((problem) => problem.startsWith('zone_canvas.js uses liveEls ')),
    'zone_canvas.js adds its button listeners through liveEls while it loads',
  );
  const zoneScriptsReversed = [...zones.filter((name) => !ZONE_SCRIPTS.includes(name)), ...[...ZONE_SCRIPTS].reverse()];
  assert.ok(
    loadOrderProblems(zoneScriptsReversed).some((problem) => problem.startsWith('zone_page_events.js uses saveZones ')),
    'zone_page_events.js hands saveZones to its Save button while it loads',
  );
});

test('a function called while a script loads is followed into the globals it reads', () => {
  // live.js calls bindZoneDrawing at load time only behind a typeof check, so
  // that call is not followed; a direct call would be.
  const live = analyse('live.js');
  assert.ok(!live.loadCalls.has('bindZoneDrawing'));
  const canvas = analyse('zone_canvas.js');
  assert.ok(canvas.loadReads.has('liveEls'));
  assert.ok(!canvas.loadReads.has('renderZones'), 'renderZones runs from pointer handlers, not at load');
});
