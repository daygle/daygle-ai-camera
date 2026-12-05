// Regression tests for the Connector Version card's failure reporting on the
// Settings page (Settings → Network & Access).
//
// The card's Check and Update buttons call endpoints a reverse proxy can refuse
// before the app ever sees the request - a 403 when the proxy rewrites Host
// without X-Forwarded-Host, or a dropped connection / 5xx. The fetch rejects, so
// no status comes back and the handler itself must render the failure; without
// that the card keeps its old text and the click looks like it did nothing.
//
// settings.js touches the DOM at load, so these tests read the source as text,
// the same static-analysis approach as tests/test_settings_reset_defaults_js.test.js.
//
// Run with:
//   node --test tests/test_settings_connector_card_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const here = path.dirname(fileURLToPath(import.meta.url));
const settingsJs = readFileSync(path.resolve(here, '../web/settings.js'), 'utf8');

// Slice the balanced {...} block that opens right after `anchor`. Template
// literals keep their ${...} braces balanced, so a plain counter is enough and
// a reformat inside the block cannot break the extraction.
function balancedBlock(source, anchor, label) {
  assert.notEqual(anchor, -1, `${label} must exist in settings.js`);
  const start = source.indexOf('{', anchor);
  assert.notEqual(start, -1, `${label} must open a block`);
  let depth = 0;
  for (let i = start; i < source.length; i += 1) {
    if (source[i] === '{') depth += 1;
    else if (source[i] === '}') {
      depth -= 1;
      if (depth === 0) return source.slice(start, i + 1);
    }
  }
  throw new Error(`unbalanced block for ${label}`);
}

function clickHandler(buttonId) {
  const anchor = settingsJs.indexOf(`document.getElementById('${buttonId}')?.addEventListener('click'`);
  return balancedBlock(settingsJs, anchor, `the ${buttonId} click handler`);
}

function functionBody(name) {
  const anchor = settingsJs.indexOf(`function ${name}(`);
  return balancedBlock(settingsJs, anchor, `${name}()`);
}

test('a refused Check request is rendered on the card', () => {
  const handler = clickHandler('checkCloudflareConnectorBtn');
  assert.match(handler, /catch \(error\)/, 'the check handler must catch a failed request');
  assert.match(
    handler,
    /error: connectorFailureMessage\('The check did not run', error\)/,
    'the check failure must reach the card with the server reason',
  );
  assert.match(
    handler,
    /\.\.\.\(lastConnectorStatus \|\| \{\}\)/,
    'the check failure must keep the version the card already knows',
  );
});

test('a refused Update request is rendered on the card', () => {
  const handler = clickHandler('updateCloudflareConnectorBtn');
  const api = handler.indexOf('connector/update');
  const caught = handler.indexOf('catch (error)');
  assert.notEqual(caught, -1, 'the update handler must catch a failed request');
  assert.ok(caught > api, 'the catch must wrap the update POST, not only the polling loop');
  assert.match(handler, /showConnectorUpdateFailure\(error\)/, 'the failure must reach the card');
});

test('the update failure keeps the version and reuses the update-failed state', () => {
  const body = functionBody('showConnectorUpdateFailure');
  assert.match(body, /const previous = lastConnectorStatus \|\| \{\};/, 'it must start from the last known status');
  assert.match(body, /\.\.\.previous/, 'so the installed version and release stay on the card');
  assert.match(body, /running: false/, 'the card must not stay on "Updating Connector…"');
  assert.match(body, /ok: false/, 'the card\'s Connector Update Failed branch is the report');
  assert.match(body, /connectorFailureMessage\('The update did not start', error\)/);
});

test('the shared failure message carries the server reason and reads as a sentence', () => {
  const body = functionBody('connectorFailureMessage');
  assert.match(body, /error\?\.message/, 'the server detail is what the operator needs');
  assert.match(body, /replace\(\/\[\.!\?\]\+\$\/, ''\)/, 'a trailing period must not double up');
  assert.match(body, /`\$\{prefix\}: \$\{detail\}\.`/, 'the reason is appended as one sentence');
  assert.match(body, /sent no reason/, 'a rejection with no message still explains itself');
});
