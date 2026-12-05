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

test('a failed polling refresh reports lost contact instead of staying on "Updating Connector…"', () => {
  const handler = clickHandler('updateCloudflareConnectorBtn');
  const refresh = handler.indexOf('refreshCloudflareConnector()');
  const caught = handler.indexOf('catch (error)', refresh);
  assert.ok(refresh !== -1, 'the update handler must poll the status');
  assert.ok(caught > refresh, 'the polling refresh must be caught');
  assert.match(handler, /showConnectorLostContact\(error\)/, 'the lost poll must reach the card');
  // The poll failure must NOT be reported as a failed update: the update may
  // still be running server-side.
  const lostAt = handler.indexOf('showConnectorLostContact(error)');
  const failAt = handler.indexOf('showConnectorUpdateFailure(error)');
  assert.ok(failAt < lostAt, 'the update-failed path belongs to the POST, not the poll');
});

test('an expired polling window reports lost contact instead of polling forever', () => {
  const handler = clickHandler('updateCloudflareConnectorBtn');
  assert.match(
    handler,
    /showConnectorLostContact\(null, `Stopped waiting for the update after \$\{CONNECTOR_POLL_TIMEOUT_MS \/ 60000\} minutes\.`\)/,
    'expiring mid-update must render the lost-contact state with its own wording',
  );
  // The deadline branch must stay after the "finished" branch: a poll that
  // lands on a completed update should still report the success.
  const finished = handler.indexOf('!next?.update?.running');
  const expired = handler.indexOf('Date.now() > deadline');
  assert.ok(finished !== -1 && expired > finished, 'the finished check must come first');

  assert.match(
    settingsJs,
    /function showConnectorLostContact\(error, message = null\) \{/,
    'the timeout supplies its own wording',
  );
  const body = functionBody('showConnectorLostContact');
  assert.match(body, /error: message \|\| connectorFailureMessage/, 'an explicit message wins over a request error');
});

test('a failed first read reports unknown status, not a failed check', () => {
  // The page-load read has its own failure path; it must not run through the
  // "Connector Check Failed" branch, because no check was ever requested.
  assert.match(
    settingsJs,
    /read_failed: true,\n\s+error: connectorFailureMessage\('Could not read the connector version', error\),/,
    'the first read must render its own failure with the server reason',
  );

  const render = functionBody('renderCloudflareConnector');
  const readBranch = render.indexOf('status?.read_failed');
  assert.notEqual(readBranch, -1, 'the card needs a read-failure branch');
  assert.ok(
    readBranch < render.indexOf('status?.error && !latest'),
    'it must win over the check-failed branch',
  );
  const slice = render.slice(readBranch, readBranch + 600);
  assert.match(slice, /Connector Status Unknown/, 'a read failure is an unknown state, not a check result');
  assert.match(slice, /Check Connector Updates/, 'it must tell the operator to re-check');
  assert.doesNotMatch(slice, /Connector Check Failed/, 'no check ran, so nothing can have failed');
  assert.match(slice, /status\.error/, 'the read error itself must be shown');
});

test('the lost-contact render keeps the version and asks for a re-check', () => {
  const body = functionBody('showConnectorLostContact');
  assert.match(body, /const previous = lastConnectorStatus \|\| \{\};/);
  assert.match(body, /\.\.\.previous/, 'the installed version must stay on the card');
  assert.match(body, /lost_contact: true/);
  assert.match(body, /running: false/, 'the polling state must not persist');

  const render = functionBody('renderCloudflareConnector');
  const branch = render.indexOf('update.lost_contact');
  assert.notEqual(branch, -1, 'the card needs a lost-contact branch');
  assert.ok(branch < render.indexOf('update.finished_at && update.ok'), 'it must win over update results');
  const slice = render.slice(branch, branch + 700);
  assert.match(slice, /Connector Status Unknown/);
  assert.match(slice, /Check Connector Updates/, 'it must tell the operator to re-check');
  assert.match(slice, /may still be running/, 'and must not claim the update failed');
});

test('the shared failure message carries the server reason and reads as a sentence', () => {
  const body = functionBody('connectorFailureMessage');
  assert.match(body, /error\?\.message/, 'the server detail is what the operator needs');
  assert.match(body, /replace\(\/\[\.!\?\]\+\$\/, ''\)/, 'a trailing period must not double up');
  assert.match(body, /`\$\{prefix\}: \$\{detail\}\.`/, 'the reason is appended as one sentence');
  assert.match(body, /sent no reason/, 'a rejection with no message still explains itself');
});
