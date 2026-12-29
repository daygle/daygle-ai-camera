// Behavioural tests for the recording Detection Log (web/detection_log.js).
//
// Run with:
//   node --test tests/test_detection_log_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = readFileSync(path.resolve(here, '../web/detection_log.js'), 'utf8');

function load() {
  const context = vm.createContext({
    window: { addEventListener() {} },
    escapeHtml: (value) => String(value ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;'),
    titleCase: (value) => String(value).replace(/\b\w/g, (c) => c.toUpperCase()),
  });
  vm.runInContext(readFileSync(path.resolve(here, '../web/utils.js'), 'utf8'), context);
  vm.runInContext(source, context);
  return context;
}

// Recording 23591, abridged: a person kept until the bush, then only drops.
const TRACK = [
  { t: 1.9, detections: [] },
  { t: 3.9, detections: [] },
  { t: 10.568, detections: [{ label: 'person', confidence: 0.945, box: { x: 0.16, y: 0.32, width: 0.07, height: 0.26 }, motion_state: 'moving', motion_basis: 'mask', track_id: 125, track_age: 2 }] },
  { t: 12.45, detections: [], dropped: [{ label: 'person', confidence: 0.55, box: { x: 0.8, y: 0.3, width: 0.05, height: 0.2 }, reason: 'Below the person rule minimum (0.65)' }] },
  { t: 12.92, detections: [] },
  { t: 13.46, detections: [] },
  { t: 14.41, detections: [] },
];

test('rows show each check that saw something, and collapse runs of empty checks', () => {
  const log = load();
  const rows = log.detectionLogRows(TRACK);
  assert.deepEqual([...rows.map((row) => row.kind)], ['gap', 'sample', 'sample', 'gap']);
  assert.equal(rows[0].count, 2);
  assert.equal(rows[0].from, 1.9);
  assert.equal(rows[0].to, 3.9);
  assert.equal(rows[3].count, 3);
  assert.equal(rows[2].dropped[0].reason, 'Below the person rule minimum (0.65)');
});

test('summary counts checks, kept and dropped detections', () => {
  const summary = load().detectionLogSummary(TRACK);
  assert.deepEqual({ ...summary }, { checks: 7, kept: 1, dropped: 1 });
});

test('kept detections say how they were classified', () => {
  const log = load();
  assert.equal(log.describeKeptDetection(TRACK[2].detections[0]), 'moving (mask) · #125 · seen 2x');
  assert.equal(
    log.describeKeptDetection({ label: 'car', motion_state: 'still', motion_basis: 'displacement', track_displacement: 0.0042 }),
    'still (displacement 0.004)',
  );
  assert.equal(log.describeKeptDetection({ label: 'person', track_id: 3 }), 'camera moving · #3');
});

test('html lists kept and dropped entries with seek times, escaping server text', () => {
  const log = load();
  const html = log.detectionLogHtml([
    { t: 2, detections: [], dropped: [{ label: '<b>cat</b>', confidence: 0.4, reason: 'Below <threshold>' }] },
  ]);
  assert.match(html, /data-seek="2"/);
  assert.match(html, /0:02\.0/);
  assert.match(html, /Dropped/);
  assert.ok(!html.includes('<b>cat</b>'));
  assert.ok(html.includes('Below &lt;threshold&gt;'));
  assert.match(log.detectionLogHtml([]), /No detection checks/);
});

test('object entries identify their detection pass and optional re-check', () => {
  const log = load();
  assert.match(log.describeKeptDetection({ detector_pass: 'full_frame', second_look: true }), /full frame.*Second Look/);
  assert.match(log.describeDroppedDetection({ detector_pass: 'tile', reason: 'Below minimum' }), /tile.*Below minimum/);
});

test('dropped boxes show only around the check that dropped them', () => {
  const log = load();
  assert.equal(log.droppedDetectionsAtTime(TRACK, 12.0).length, 0);
  assert.equal(log.droppedDetectionsAtTime(TRACK, 12.45).length, 1);
  assert.equal(log.droppedDetectionsAtTime(TRACK, 12.8).length, 1);
  assert.equal(log.droppedDetectionsAtTime(TRACK, 13.0).length, 0); // next check (12.92) dropped nothing
  assert.equal(log.droppedDetectionsAtTime([], 1).length, 0);
});

test('log times read as minutes:seconds', () => {
  const log = load();
  assert.equal(log.formatDetectionLogTime(0), '0:00.0');
  assert.equal(log.formatDetectionLogTime(75.25), '1:15.3');
});

test('dropped entries lead with their tracker id so a parked car reads as itself', () => {
  const log = load();
  assert.equal(
    log.describeDroppedDetection({ label: 'car', track_id: 176, track_age: 886, reason: 'Judged still (displacement); car is set to Moving Only' }),
    '#176 · seen 886x · Judged still (displacement); car is set to Moving Only',
  );
  assert.equal(log.describeDroppedDetection({ label: 'car', reason: 'Below the detection minimum (0.32 < 0.50)' }), 'Below the detection minimum (0.32 < 0.50)');
  assert.match(log.detectionLogHtml([{ t: 1, detections: [], dropped: [{ label: 'car', confidence: 0.88, track_id: 176, track_age: 2, reason: 'x' }] }]), /#176 · seen 2x · x/);
});

test('auto-tracking decisions read as a PTZ line on their check', () => {
  const log = load();
  assert.equal(
    log.describePtzDecision({ state: 'tracking', event: 'move', label: 'person', track_id: 12, error: [0.22, -0.03], move: { pan: 0.5, tilt: 0, zoom: 0, seconds: 0.8 } }),
    'Following Person #12 · off centre x +0.22 y −0.03 · moved right for 0.8s',
  );
  assert.equal(
    log.describePtzDecision({ state: 'tracking', event: 'wait_picture', label: 'person', track_id: 9, switched_from: 12, error: [0.3, 0] }),
    'Following Person #9 (was #12) · off centre x +0.30 y +0.00 · waiting for the picture to settle after the last move',
  );
  assert.equal(log.describePtzDecision({ state: 'idle', event: 'lost', lost_label: 'cat', lost_track_id: 3 }), 'Lost the Cat #3');
  assert.equal(log.describePtzDecision({ state: 'paused' }), 'Paused for manual control');
  // A check where only auto-tracking acted still gets its own row.
  const rows = log.detectionLogRows([{ t: 1, detections: [], ptz: { state: 'tracking', event: 'holding', label: 'cat' } }]);
  assert.equal(rows[0].kind, 'sample');
  assert.match(log.detectionLogHtml([{ t: 1, detections: [], ptz: { state: 'tracking', event: 'holding', label: 'cat' } }]), /PTZ<\/span>.*holding still/);
});

test('dropped boxes on the video carry their tracker id and a title-case tag', () => {
  const log = load();
  assert.equal(log.droppedBoxLabel({ label: 'car', confidence: 0.77, track_id: 176 }), 'Car 77% · #176 · Dropped');
  assert.equal(log.droppedBoxLabel({ label: 'car', confidence: 0.4 }), 'Car 40% · Dropped');
});

test('kept detections that skipped confirmation say so', () => {
  const log = load();
  assert.equal(
    log.describeKeptDetection({ label: 'person', motion_state: 'moving', motion_basis: 'mask', track_id: 9, track_age: 1, confirmed_by: 'confidence' }),
    'moving (mask) · #9 · seen 1x · confirmed by confidence',
  );
});

test('kept detections confirmed through a label group say so', () => {
  const log = load();
  assert.equal(
    log.describeKeptDetection({ label: 'dog', motion_state: 'moving', motion_basis: 'mask', track_id: 12, track_age: 1, confirmed_by: 'group' }),
    'moving (mask) · #12 · seen 1x · confirmed by label group',
  );
});

test('display-only boxes are drawn on playback but are not kept detections', () => {
  // A cat sitting down under Moving Only rides along display-only; the log
  // already lists it under dropped, with the reason.
  const cat = { label: 'cat', confidence: 0.8, box: { x: 0.2, y: 0.5, width: 0.1, height: 0.1 }, motion_state: 'still', track_id: 1 };
  const track = [{ t: 1, detections: [{ ...cat, display_only: true }], dropped: [{ ...cat, reason: 'Judged still; cat is set to Moving Only' }] }];
  const log = load();
  assert.deepEqual({ ...log.detectionLogSummary(track) }, { checks: 1, kept: 0, dropped: 1 });
  assert.equal(log.detectionLogRows(track)[0].kept.length, 0);
});

test('motion log entries prefer the changed-pixel share over the capped score', () => {
  const log = load();
  const motion = { label: 'motion', confidence: 1 };
  const render = (detection) => log.detectionLogHtml([{ t: 2.9, detections: [detection] }]);
  assert.match(render({ ...motion, motion_fraction: 0.032 }), /Motion · 3.2% of zone pixels changed/);
  assert.match(render({ ...motion, motion_fraction: 0 }), /Motion · 0.0% of zone pixels changed/);
  assert.match(render({ ...motion, motion_fraction: 0.0005 }), /Motion · &lt;0.1% of zone pixels changed/);
  assert.match(render(motion), /Motion · 100% score/);
});

test('continued tracks show the actual score and stay out of kept detection totals', () => {
  const log = load();
  const track = [{ t: 1, detections: [{
    label: 'bird', confidence: 0.39, track_id: 1214, motion_state: 'moving',
    display_only: true, track_continued: true,
  }] }];
  const html = log.detectionLogHtml(track);
  assert.match(html, /Continued track<\/span><strong>Bird 39%<\/strong>/);
  assert.match(html, /#1214/);
  assert.deepEqual({ ...log.detectionLogSummary(track) }, { checks: 1, kept: 0, dropped: 0 });
});

test('the exported text holds every row, with where each box was', () => {
  const log = load();
  const text = log.detectionLogText([
    ...TRACK,
    { t: 65, detections: [], dropped: [{ label: 'car', confidence: 0.5, track_id: 4, track_age: 2, reason: 'Judged still\n(displacement)' }], ptz: { state: 'paused' } },
  ], ['Detection Log for recording #7']);
  assert.deepEqual(text.split('\r\n'), [
    'Detection Log for recording #7',
    'Checks: 8 · 1 kept · 2 dropped',
    '',
    '0:01.9 - 0:03.9 (2 checks)',
    '  Nothing seen',
    '',
    '0:10.6',
    '  Kept: Person 95% · moving (mask) · #125 · seen 2x [box x 16.0% y 32.0% w 7.0% h 26.0%]',
    '',
    '0:12.4',
    '  Dropped: Person 55% · Below the person rule minimum (0.65) [box x 80.0% y 30.0% w 5.0% h 20.0%]',
    '',
    '0:12.9 - 0:14.4 (3 checks)',
    '  Nothing seen',
    '',
    '1:05.0',
    '  Dropped: Car 50% · #4 · seen 2x · Judged still (displacement)',
    '  PTZ: Paused for manual control',
    '',
  ]);
});

test('a dropped box over the edge of the frame is drawn up to that edge', () => {
  const log = load();
  const boxes = [];
  const ctx = {
    save() {}, restore() {}, setTransform() {}, setLineDash() {}, fillRect() {}, fillText() {},
    measureText: () => ({ width: 10 }), strokeRect: (...rect) => boxes.push(rect.map(Math.round)),
  };
  const video = { clientWidth: 100, clientHeight: 100, videoWidth: 100, videoHeight: 100 };
  const canvas = { width: 100, getContext: () => ctx };
  log.drawDroppedBoxesOnCanvas(canvas, [
    { label: 'cat', box: { x: 0.8, y: 0.9, width: 0.5, height: 0.5 } },
    { label: 'cat', box: { x: -0.1, y: 0.2, width: 0.3, height: 0.1 } },
  ], video);
  assert.deepEqual(boxes, [[80, 90, 20, 10], [0, 20, 20, 10]]);
});
