// The Zones page loads its editor as one script, web/zones.bundle.js, built by
// scripts/build_zones_bundle.mjs from the web/zone_*.js sources. The bundle is
// a committed file (the app serves web/ as-is, with no build step), so this
// suite fails whenever it no longer matches what the sources build:
//
//   1. the committed bundle is byte-for-byte what the build script produces
//      (fix: npm run build:zones)
//   2. every web/zone_*.js file is in the bundle, and nothing else is
//   3. joining the files did not merge or split any statement
//   4. zones.html loads the bundle once, straight after live.js, as its last
//      script, and no longer loads the zone scripts one by one
//
// Run with:
//   node --test tests/test_zones_bundle.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import * as espree from 'espree';
import { BUNDLE_NAME, WEB_DIR, ZONE_SCRIPTS, buildZonesBundle } from '../scripts/build_zones_bundle.mjs';

const read = (name) => readFileSync(path.join(WEB_DIR, name), 'utf8').replace(/\r\n/g, '\n');

test('the committed zones bundle matches its sources', () => {
  assert.ok(
    read(BUNDLE_NAME) === buildZonesBundle(),
    `web/${BUNDLE_NAME} is out of date with the web/zone_*.js sources: run npm run build:zones and commit the result`,
  );
});

test('the bundle lists every zone script exactly once', () => {
  const onDisk = readdirSync(WEB_DIR).filter((name) => /^zone_.*\.js$/.test(name)).sort();
  assert.equal(new Set(ZONE_SCRIPTS).size, ZONE_SCRIPTS.length, 'ZONE_SCRIPTS names a script twice');
  assert.deepEqual([...ZONE_SCRIPTS].sort(), onDisk, 'ZONE_SCRIPTS must list exactly the web/zone_*.js files');
});

// Concatenating classic scripts can change their meaning: a file that ends
// without a semicolon followed by one that starts with ( or [ would join two
// statements into one call. Every source's top-level statements must survive
// into the bundle one for one.
test('joining the zone scripts keeps every top-level statement', () => {
  const statements = (source) => espree.parse(source, { ecmaVersion: 'latest' }).body.length;
  const expected = ZONE_SCRIPTS.reduce((total, name) => total + statements(read(name)), 0);
  assert.equal(statements(read(BUNDLE_NAME)), expected);
});

test('zones.html loads the bundle right after live.js, as its last script', () => {
  const html = read('zones.html');
  const tags = [...html.matchAll(/<script src="\/static\/([^"?]+)"><\/script>/g)].map((match) => match[1]);
  assert.deepEqual(
    tags.filter((name) => name.startsWith('zone_')),
    [],
    'zones.html must load the zone scripts through the bundle, not one by one',
  );
  assert.equal(tags.filter((name) => name === BUNDLE_NAME).length, 1, `zones.html must load ${BUNDLE_NAME} once`);
  assert.equal(tags.at(-1), BUNDLE_NAME, `${BUNDLE_NAME} must be the last script on the page`);
  assert.equal(tags.at(-2), 'live.js', `${BUNDLE_NAME} must load straight after live.js: the zone scripts read liveEls`);
});
