// Behavioral regression tests for the shared playback overlay track sampler.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const here = path.dirname(fileURLToPath(import.meta.url));
const overlaySource = readFileSync(path.resolve(here, '../web/overlay.js'), 'utf8');
const sandbox = { window: { devicePixelRatio: 1 } };
vm.createContext(sandbox);
vm.runInContext(overlaySource, sandbox);

const box = (x, y = 0.2) => ({ x, y, width: 0.2, height: 0.3 });
const detection = (x, confidence = 0.8) => ({ label: 'person', confidence, box: box(x) });
const track = [
  { t: 0, detections: [detection(0)] },
  { t: 1, detections: [] },
  { t: 2, detections: [detection(0.2)] },
];


test('diagnostic-only tracks retain static event overlay and dropped boxes', () => {
  for (const page of ['recordings.js', 'timeline.js']) {
    const source = readFileSync(path.resolve(here, '../web', page), 'utf8');
    const start = source.indexOf('function drawClipOverlay(vfcMediaTime) {');
    const end = source.indexOf('// Clip segment timeline:', start);
    assert.ok(start >= 0 && end > start);
    const draws = [];
    const kept = { label: 'person', box: box(0.1) };
    const rejected = { label: 'car', box: box(0.5) };
    const diagnosticTrack = [{ t: 1, detections: [], dropped: [rejected] }];
    const context = vm.createContext({
      els: { clipOverlay: { getContext: () => ({ setTransform() {}, clearRect() {} }) }, clipPlayer: { currentTime: 1 } },
      overlayEnabled: true, showDroppedBoxes: true,
      activeRecording: { detections: [kept] },
      resizeOverlayCanvas() {}, recordingTrack: () => diagnosticTrack,
      drawDroppedBoxesOnCanvas: (_canvas, items) => draws.push(['dropped', items]),
      droppedDetectionsAtTime: () => [rejected],
      drawDetectionBoxesOnCanvas: (_canvas, items) => draws.push(['kept', items]),
      shouldRenderOverlayForTime: () => true,
      filterObjectPriorityDetections: (items) => items,
      filterByConfiguredLabels: (items) => items,
      GENERIC_TRIGGER_LABELS: new Set(),
    });
    vm.runInContext(source.slice(start, end), context);
    context.drawClipOverlay(1);
    assert.deepEqual(draws, page === 'recordings.js'
      ? [['dropped', [rejected]], ['kept', [kept]]]
      : [['kept', [kept]]]);
  }
});


test('overlay boxes and label backgrounds use readable transparency', () => {
  // A 2D context that records the alpha and fill each shape is drawn with.
  const drawn = [];
  const state = { globalAlpha: 1, fillStyle: '', strokeStyle: '' };
  const ctx = new Proxy(state, {
    get(target, prop) {
      if (prop in target) return target[prop];
      if (prop === 'measureText') return (text) => ({ width: String(text).length * 6 });
      return (...args) => drawn.push({ op: prop, alpha: target.globalAlpha, fill: target.fillStyle, args });
    },
    set(target, prop, value) { target[prop] = value; return true; },
  });
  const canvas = { width: 640, height: 360, clientWidth: 640, clientHeight: 360, getContext: () => ctx };
  const frame = { clientWidth: 640, clientHeight: 360 };
  sandbox.drawDetectionBoxesOnCanvas(canvas, [detection(0.1)], frame);
  const boxes = drawn.filter(({ op }) => op === 'strokeRect');
  assert.equal(boxes.length, 1);
  assert.equal(boxes[0].alpha, 0.78, 'boxes are drawn slightly see-through');
  assert.equal(state.globalAlpha, 1, 'the alpha is restored after the box');
  const labelBackground = drawn.find(({ op, fill }) => /fill|roundRect/.test(op) && fill === 'rgba(7, 11, 19, 0.58)');
  assert.ok(labelBackground, 'the label sits on a translucent dark background');
});


test('a continued track stays visible alongside overlapping motion', () => {
  const motion = { label: 'motion', box: box(0.1) };
  const confirmed = detection(0.1);
  const continued = { ...confirmed, confidence: 0.39, display_only: true, track_continued: true };

  assert.deepEqual([...sandbox.filterObjectPriorityDetections([motion, confirmed])], [confirmed]);
  assert.deepEqual([...sandbox.filterObjectPriorityDetections([motion, continued])], [motion, continued]);
});

test('motion and object detections use distinct overlay colors', () => {
  assert.equal(sandbox.overlayColorForDetection({ label: 'motion', motion_event: true }), '#49e6a3');
  assert.equal(sandbox.overlayColorForDetection({ label: 'person', confidence: 0.9 }), '#47d6ff');
});

test('Zones cards pick up the server overlay palette without replacing the cards', async () => {
  const accents = {};
  const cards = ['person', 'cat', 'animal', 'motion', 'face', 'car'].map((label) => ({
    dataset: { zoneCardLabel: label },
    style: { setProperty(property, value) {
      assert.equal(property, '--zone-card-accent');
      accents[label] = value;
    } },
  }));
  const container = { querySelectorAll: () => cards };
  const zoneSource = readFileSync(path.resolve(here, '../web/zone_card_colors.js'), 'utf8');
  // The colour table lives in zone_card_colors.js on its own, from its first
  // line to the end.
  const colorCode = zoneSource.slice(zoneSource.indexOf('let zoneGroupBoxColors'));
  const requests = [];
  const context = vm.createContext({
    window: {},
    document: { getElementById: () => container },
    api(route) {
      requests.push(route);
      if (route === '/api/settings/objects') return { group_box_colors: { animal: '#e5ae31', car: 'invalid' } };
      return { box_colors: { person: '#ff0055', cat: '#e5ae31', motion: '#00ee55', face: '#6688ff' } };
    },
  });
  vm.runInContext(overlaySource, context);
  await vm.runInContext(colorCode, context);
  assert.deepEqual(accents, {
    person: '#ff0055', cat: '#e5ae31', animal: '#e5ae31',
    motion: '#00ee55', face: '#6688ff', car: '#47d6ff',
  });
  assert.deepEqual(requests.sort(), ['/api/overlay/box_colors', '/api/settings/objects']);
});


test('object priority removes overlapping playback motion but keeps unrelated motion', () => {
  const person = { label: 'person', confidence: 0.9, box: box(0.2) };
  const overlappingMotion = { label: 'motion', motion_event: true, box: box(0.2) };
  const unrelatedMotion = { label: 'motion', motion_event: true, box: box(0.8) };
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox.filterObjectPriorityDetections([person, overlappingMotion, unrelatedMotion]))),
    [person, unrelatedMotion],
  );
});


test('overlayMotionStateTag maps moving/still to their tag colors', () => {
  // Round-trip through JSON: values built inside the vm realm carry the sandbox
  // realm's prototypes, which deepStrictEqual rejects on reference equality.
  const plain = (value) => JSON.parse(JSON.stringify(value));
  assert.deepEqual(plain(sandbox.overlayMotionStateTag({ motion_state: 'moving' })), { text: 'Moving', color: '#49e6a3' });
  assert.deepEqual(plain(sandbox.overlayMotionStateTag({ motion_state: 'still' })), { text: 'Still', color: '#fbbf24' });
});


test('overlayMotionStateTag returns null without a classification', () => {
  assert.equal(sandbox.overlayMotionStateTag({ label: 'person' }), null);
  assert.equal(sandbox.overlayMotionStateTag({ motion_state: 'any' }), null);
  assert.equal(sandbox.overlayMotionStateTag(null), null);
});


test('overlayTrackIdTag renders the tracker identity for positive integer ids', () => {
  const plain = (value) => JSON.parse(JSON.stringify(value));
  assert.deepEqual(plain(sandbox.overlayTrackIdTag({ track_id: 12 })), { text: '#12', color: '#49e6a3' });
  assert.deepEqual(plain(sandbox.overlayTrackIdTag({ track_id: 1 })), { text: '#1', color: '#49e6a3' });
});


test('overlayTrackIdTag returns null without a usable id', () => {
  // Legacy events / pre-tracker samples carry no id; junk values must not
  // render either (0 and negatives are not valid tracker ids).
  assert.equal(sandbox.overlayTrackIdTag({ label: 'person' }), null);
  assert.equal(sandbox.overlayTrackIdTag({ track_id: 0 }), null);
  assert.equal(sandbox.overlayTrackIdTag({ track_id: -3 }), null);
  assert.equal(sandbox.overlayTrackIdTag({ track_id: 'junk' }), null);
  assert.equal(sandbox.overlayTrackIdTag(null), null);
});


test('sampleTrackAtTime interpolates through a short missed sample', () => {
  const sampled = sandbox.sampleTrackAtTime(track, 1.5);
  assert.equal(sampled.length, 1);
  assert.ok(sampled[0].box.x > 0 && sampled[0].box.x < 0.2);
});

test('matchDetection keeps same-class objects attached to their stable track id', () => {
  const first = { label: 'person', track_id: 4, box: box(0.10) };
  const second = { label: 'person', track_id: 9, box: box(0.70) };
  const target = { label: 'person', track_id: 9, box: box(0.72) };
  assert.equal(sandbox.matchDetection([first, second], target).track_id, 9);
});


test('matchDetection does not let a higher-overlap no-id box steal an id match', () => {
  // Regression: the target's own track overlaps only slightly, while an
  // untracked same-label detection (junk/stale row with no id) overlaps more.
  // The stable id wins regardless of IoU.
  const own = { label: 'person', track_id: 9, box: box(0.70) };
  const unknown = { label: 'person', confidence: 0.9, box: box(0.72) };
  const target = { label: 'person', track_id: 9, box: box(0.79) };
  assert.equal(sandbox.matchDetection([own, unknown], target).track_id, 9);
});


test('interpolation and projection do not reuse a previous object for new arrivals', () => {
  const previous = { ...detection(0.2), track_id: 1 };
  const newcomer = { ...detection(0.21), track_id: 2 };
  const own = { ...detection(0.25), track_id: 1 };
  const samples = [{ t: 0, detections: [previous] }, { t: 1, detections: [newcomer, own] }];
  const interpolated = sandbox.sampleTrackAtTime(samples, 0.5);
  assert.equal(interpolated.length, 1);
  assert.equal(interpolated[0].track_id, 1);
  const projected = sandbox.projectDetections([previous], [newcomer, own], 0, 1, 2, 1);
  assert.equal(projected[0].box.x, newcomer.box.x);
  assert.equal(projected[1].box.x, 0.3);
});


test('cached dimensions are isolated by canvas and reference', () => {
  const canvas = (width, height) => ({ clientWidth: width, clientHeight: height, width: 0, height: 0, getContext: () => ({}) });
  const a = canvas(100, 50);
  const b = canvas(300, 150);
  const refA = { clientWidth: 100, clientHeight: 50 };
  const refB = { clientWidth: 300, clientHeight: 150 };
  sandbox.resizeOverlayCanvas(a, refA);
  sandbox.resizeOverlayCanvas(b, refB);
  assert.equal(sandbox._readElementDims(a, refA).cssWidth, 100);
  assert.equal(sandbox._readElementDims(b, refB).cssWidth, 300);
});


test('zero overlap threshold does not suppress unrelated motion', () => {
  const object = { label: 'person', box: box(0) };
  const motion = { label: 'motion', box: box(0.8) };
  assert.equal(sandbox.filterObjectPriorityDetections([object, motion], 0).length, 2);
});


test('sampleTrackAtTime stops drawing after the track hold window', () => {
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime(track, 5.1))), []);
});


test('sampleTrackAtTime caps the end hold on a wide-spaced track', () => {
  // 10s spacing (slowest configurable interval): 3x spacing would hold 30s.
  const sparse = [
    { t: 0, detections: [detection(0.1)] },
    { t: 10, detections: [detection(0.1)] },
  ];
  assert.equal(sandbox.sampleTrackAtTime(sparse, 12.5).length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime(sparse, 13.5))), []);
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime([
    { t: 20, detections: [detection(0.1)] },
    { t: 30, detections: [] },
  ], 16.5))), []);
});


test('sampleTrackAtTime end hold uses local spacing, not the track mean', () => {
  // One long stall early inflates the mean spacing (~2.4s -> 7s hold
  // uncapped, 3s capped); the tail is sampled every 0.5s, so hold 1.5s.
  const stalled = [
    { t: 0, detections: [detection(0.1)] },
    { t: 10, detections: [detection(0.1)] },
    { t: 10.5, detections: [detection(0.1)] },
    { t: 11, detections: [detection(0.1)] },
    { t: 11.5, detections: [detection(0.1)] },
    { t: 12, detections: [detection(0.1)] },
  ];
  assert.equal(sandbox.sampleTrackAtTime(stalled, 13.4).length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime(stalled, 13.7))), []);
});


test('sampleTrackAtTime does not bridge a miss across a long blind gap', () => {
  const sparse = [
    { t: 0, detections: [detection(0)] },
    { t: 10, detections: [] },
    { t: 20, detections: [detection(0.2)] },
  ];
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime(sparse, 5))), []);
});


test('sampleTrackAtTime bridges one missed cycle at the 2s adaptive ceiling', () => {
  const stretched = [
    { t: 0, detections: [detection(0)] },
    { t: 2, detections: [] },
    { t: 4, detections: [detection(0.2)] },
  ];
  const sampled = sandbox.sampleTrackAtTime(stretched, 3);
  assert.equal(sampled.length, 1);
  assert.ok(sampled[0].box.x > 0 && sampled[0].box.x < 0.2);
});


test('sampleTrackAtTime bridges two consecutive missed samples', () => {
  const twoMisses = [
    { t: 0, detections: [detection(0)] },
    { t: 0.5, detections: [] },
    { t: 1, detections: [] },
    { t: 1.5, detections: [detection(0.1)] },
  ];
  const sampled = sandbox.sampleTrackAtTime(twoMisses, 0.75);
  assert.equal(sampled.length, 1);
  assert.ok(Math.abs(sampled[0].box.x - 0.05) < 1e-9);
  // Detection-to-detection gap beyond the window: no bridge.
  const wide = [
    { t: 0, detections: [detection(0)] },
    { t: 0.5, detections: [] },
    { t: 1, detections: [] },
    { t: 1.5, detections: [] },
    { t: 2, detections: [detection(0.3)] },
  ];
  assert.deepEqual(JSON.parse(JSON.stringify(sandbox.sampleTrackAtTime(wide, 0.75))), []);
});


test('matchDetection falls back to geometry when the target id is absent (churned id)', () => {
  const previous = { label: 'person', track_id: 550, box: box(0.40) };
  const target = { label: 'person', track_id: 554, box: box(0.45) };
  assert.equal(sandbox.matchDetection([previous], target).track_id, 550);
});


test('matchDetection still refuses a closer box with a different id when the target id is present', () => {
  // Two people crossing: the target's own track is in the candidate list, so
  // the nearer box belonging to someone else must not be chosen.
  const own = { label: 'person', track_id: 9, box: box(0.60) };
  const other = { label: 'person', track_id: 4, box: box(0.50) };
  const target = { label: 'person', track_id: 9, box: box(0.51) };
  assert.equal(sandbox.matchDetection([own, other], target).track_id, 9);
});


test('sampleTrackAtTime interpolates across samples whose track ids churned', () => {
  const churned = [
    { t: 30.91, detections: [{ label: 'person', track_id: 550, confidence: 0.9, box: box(0.40) }] },
    { t: 32.32, detections: [{ label: 'person', track_id: 554, confidence: 0.9, box: box(0.50) }] },
  ];
  const sampled = sandbox.sampleTrackAtTime(churned, 31.615);
  assert.equal(sampled.length, 1);
  assert.ok(Math.abs(sampled[0].box.x - 0.45) < 1e-6, String(sampled[0].box.x));
});


test('sampleTrackAtTime never paints a first detection into the pre-roll', () => {
  const lateStart = [{ t: 16, detections: [detection(0.4)] }];
  assert.equal(sandbox.sampleTrackAtTime(lateStart, 15.9).length, 0);
  assert.equal(sandbox.sampleTrackAtTime(lateStart, 16).length, 1);
});


test('sampleTrackAtTime does not introduce unmatched objects before their sample', () => {
  const arrival = [
    { t: 0, detections: [] },
    { t: 1, detections: [detection(0.2)] },
  ];
  assert.equal(sandbox.sampleTrackAtTime(arrival, 0.5).length, 0);
  assert.equal(sandbox.sampleTrackAtTime(arrival, 1).length, 1);
  const person = { ...detection(0.2), track_id: 9 };
  const dog = { ...detection(0.4), label: 'dog', track_id: 10 };
  const mixed = [
    { t: 0, detections: [person] },
    { t: 1, detections: [person, dog] },
  ];
  assert.equal(sandbox.sampleTrackAtTime(mixed, 0.5).length, 1);
  assert.equal(sandbox.sampleTrackAtTime(mixed, 1).length, 2);
});


test('sampleTrackAtTime keeps backward bridging on the correct time fraction', () => {
  const missed = [
    { t: 30.91, detections: [detection(0.4)] },
    { t: 31.84, detections: [] },
    { t: 32.32, detections: [detection(0.5)] },
  ];
  const sample = sandbox.sampleTrackAtTime(missed, 31.9);
  const expected = 0.4 + 0.1 * ((31.9 - 30.91) / (32.32 - 30.91));
  assert.ok(Math.abs(sample[0].box.x - expected) < 1e-9);
});


test('normalizeDetectionBox maps pixel boxes into normalized coordinates', () => {
  assert.deepEqual(
    JSON.parse(JSON.stringify(sandbox.normalizeDetectionBox({ x: 320, y: 180, width: 160, height: 90 }, 1280, 720))),
    { x: 0.25, y: 0.25, width: 0.125, height: 0.125 },
  );
});


test('sampleTrackAtTime shows a box seen on a single check until the next check', () => {
  // Recording 24085: a fast car seen on one check each time, then gone.
  const car = (id, x) => ({ label: 'car', confidence: 0.85, track_id: id, box: box(x) });
  const passing = [
    { t: 13.2, detections: [] },
    { t: 13.7, detections: [car(402, 0.1)] },
    { t: 14.4, detections: [{ ...car(401, 0.6), box: { x: 0.6, y: 0.7, width: 0.1, height: 0.1 } }] },
    { t: 15.3, detections: [] },
    { t: 17.5, detections: [] },
  ];
  assert.equal(sandbox.sampleTrackAtTime(passing, 14.0)[0]?.track_id, 402);
  assert.equal(sandbox.sampleTrackAtTime(passing, 15.0)[0]?.track_id, 401);
  // Held until the next check at most, and never more than a second.
  assert.equal(sandbox.sampleTrackAtTime(passing, 15.4).length, 0);
  const slow = [{ t: 0, detections: [detection(0.1)] }, { t: 3, detections: [] }, { t: 6, detections: [] }];
  assert.equal(sandbox.sampleTrackAtTime(slow, 0.9).length, 1);
  assert.equal(sandbox.sampleTrackAtTime(slow, 1.1).length, 0);
});


test('per-label box colours override the object colour; motion uses its own entry', () => {
  try {
    sandbox.setOverlayBoxColors({ Person: '#FF0000', car: 'not-a-colour', motion: '#00ff00' });
    assert.equal(sandbox.overlayColorForDetection({ label: 'person', confidence: 0.9 }), '#ff0000');
    assert.equal(sandbox.overlayColorForDetection({ label: 'car', confidence: 0.9 }), '#47d6ff');
    assert.equal(sandbox.overlayColorForDetection({ label: 'dog', confidence: 0.9 }), '#47d6ff');
    assert.equal(sandbox.overlayColorForDetection({ label: 'motion', motion_event: true }), '#00ff00');
    assert.equal(sandbox.overlayColorForDetection({ label: 'person', motion_event: true }), '#00ff00');
    sandbox.setOverlayBoxColors({ person: '#ff0000' });
    assert.equal(sandbox.overlayColorForDetection({ label: 'motion', motion_event: true }), '#49e6a3');
  } finally {
    sandbox.setOverlayBoxColors({});
  }
});


test('a target between two samples interpolates back along the pair', () => {
  // The live snapshot on screen can be older than the newest detection
  // sample; its box belongs where the object was when that frame was taken.
  const previous = { label: 'cat', box: box(0.2), track_id: 4 };
  const current = { label: 'cat', box: box(0.4), track_id: 4 };
  const halfway = sandbox.projectDetections([previous], [current], 1000, 2000, 1500, 2500);
  assert.ok(Math.abs(halfway[0].box.x - 0.3) < 1e-9);
  // Exactly on the newest sample, or before both samples: the newest box.
  assert.equal(sandbox.projectDetections([previous], [current], 1000, 2000, 2000, 2500)[0].box.x, 0.4);
  assert.equal(sandbox.projectDetections([previous], [current], 1000, 2000, 500, 2500)[0].box.x, 0.4);
  // Forward projection is unchanged.
  assert.ok(Math.abs(sandbox.projectDetections([previous], [current], 1000, 2000, 2500, 2500)[0].box.x - 0.5) < 1e-9);
});


test('labels sharing a corner do not cover each other', () => {
  // The doorway frame: the person box and a box inside it shared a top-left
  // corner, so the person's label hid under the other one.
  const placed = [];
  const first = sandbox.placeLabel(placed, 345, 88, 272, 120, 20, 450);
  const second = sandbox.placeLabel(placed, 346, 98, 67, 90, 20, 450);
  assert.equal(first, 88 - 20 - 4);
  assert.equal(second, 98 + 4);
  // A third box at the same spot drops below its box.
  assert.equal(sandbox.placeLabel(placed, 346, 98, 67, 90, 20, 450), 98 + 67 + 4);
  // Largest box first, stable otherwise.
  const order = sandbox.labelOrder([
    { label: 'cat', box: { x: 0.43, y: 0.22, width: 0.1, height: 0.15 } },
    { label: 'person', box: { x: 0.43, y: 0.2, width: 0.18, height: 0.6 } },
  ], 800, 450);
  assert.deepEqual(Array.from(order, (entry) => entry.detection.label), ['person', 'cat']);
  // Each entry carries the box normalized once, for the draw loop to reuse.
  assert.equal(order[0].box.width, 0.18);
});


test('labelOrder drops detections whose box cannot be normalized', () => {
  const order = sandbox.labelOrder([
    { label: 'cat', box: { x: 0.1, y: 0.1, width: 0, height: 0.2 } },
    { label: 'dog', box: { x: 'junk', y: 0.1, width: 0.2, height: 0.2 } },
    { label: 'person', box: { x: 0.1, y: 0.1, width: 0.2, height: 0.2 } },
  ], 800, 450);
  assert.deepEqual(Array.from(order, (entry) => entry.detection.label), ['person']);
});


test('standalone draw falls back to the canvas size before the reference size', () => {
  const canvas = { clientWidth: 400, clientHeight: 200 };
  const ref = { clientWidth: 800, clientHeight: 450 };
  const dims = sandbox._readElementDims(canvas, ref);
  assert.equal(dims.cssWidth, 400);
  assert.equal(dims.cssHeight, 200);
  assert.equal(sandbox._readElementDims({ clientWidth: 0, clientHeight: 0 }, ref).cssWidth, 800);
});


function recordingContext() {
  const calls = [];
  const ctx = {
    calls,
    setTransform() {},
    strokeRect(...args) { calls.push(['strokeRect', ...args]); },
    fillRect(...args) { calls.push(['fillRect', ...args]); },
    fillText(...args) { calls.push(['fillText', ...args]); },
    measureText: (text) => ({ width: String(text).length * 6 }),
  };
  return ctx;
}


test('label pills stay on the canvas for a box at the right edge', () => {
  const ctx = recordingContext();
  const canvas = { clientWidth: 400, clientHeight: 300, width: 400, height: 300, getContext: () => ctx };
  const ref = { clientWidth: 400, clientHeight: 300, naturalWidth: 400, naturalHeight: 300 };
  sandbox.drawDetectionBoxesOnCanvas(canvas, [{
    label: 'person', confidence: 0.9, motion_state: 'moving', track_id: 7,
    box: { x: 0.95, y: 0.5, width: 0.05, height: 0.3 },
  }], ref);
  const fills = ctx.calls.filter((call) => call[0] === 'fillRect');
  assert.equal(fills.length, 3);
  const [, firstX] = fills[0];
  const [, lastX, , lastWidth] = fills[fills.length - 1];
  assert.ok(firstX >= 0);
  assert.ok(lastX + lastWidth <= 400, `pill group ends at ${lastX + lastWidth}`);
  // The box itself is still drawn where the object is.
  const stroke = ctx.calls.find((call) => call[0] === 'strokeRect');
  assert.equal(stroke[1], 380);
});


test('label pills start at the box when there is room', () => {
  const ctx = recordingContext();
  const canvas = { clientWidth: 400, clientHeight: 300, width: 400, height: 300, getContext: () => ctx };
  const ref = { clientWidth: 400, clientHeight: 300, naturalWidth: 400, naturalHeight: 300 };
  sandbox.drawDetectionBoxesOnCanvas(canvas, [{
    label: 'person', confidence: 0.9, box: { x: 0.25, y: 0.5, width: 0.2, height: 0.3 },
  }], ref);
  const fill = ctx.calls.find((call) => call[0] === 'fillRect');
  assert.equal(fill[1], 100);
});


test('playback bridges a tracked cat missing from samples that still contain another object', () => {
  const cat = (x) => ({ label: 'cat', track_id: 42, box: box(x) });
  const car = { label: 'car', track_id: 43, box: box(0.6) };
  const samples = [
    { t: 0, detections: [cat(0.1), car] },
    { t: 0.5, detections: [car] },
    { t: 1, detections: [car] },
    { t: 1.5, detections: [cat(0.25), car] },
    { t: 2, detections: [car] },
  ];

  for (const time of [0.5, 0.75, 1, 1.25]) {
    const rows = sandbox.sampleTrackAtTime(samples, time);
    assert.equal(rows.length, 2);
    assert.ok(Math.abs(rows.find((row) => row.track_id === 42).box.x - (0.1 + time * 0.1)) < 1e-9);
  }
  const departing = sandbox.sampleTrackAtTime(samples, 1.75).find((row) => row.track_id === 42);
  assert.ok(Math.abs(departing.box.x - 0.275) < 1e-9);
  assert.equal(sandbox.sampleTrackAtTime(samples, 2).some((row) => row.track_id === 42), false);
  assert.deepEqual(samples[1].detections, [car]);
});


test('playback does not fill long gaps or bridge between different track IDs amid other detections', () => {
  const cat = (id) => ({ label: 'cat', track_id: id, box: box(0.1) });
  const car = { label: 'car', track_id: 43, box: box(0.6) };
  for (const [returnTime, id] of [[1.5, 44], [5, 42]]) {
    const samples = [
      { t: 0, detections: [cat(42), car] },
      { t: 0.5, detections: [car] },
      { t: returnTime - 0.5, detections: [car] },
      { t: returnTime, detections: [cat(id), car] },
    ];
    assert.equal(sandbox.sampleTrackAtTime(samples, 0.75).some((row) => row.label === 'cat'), false);
  }
});

const motionBox = (x, extra = {}) => ({ label: 'motion', confidence: 0.5, box: box(x), ...extra });

test('a parked car does not hide what moves across it', () => {
  const car = { label: 'car', confidence: 0.9, box: { x: 0, y: 0, width: 0.8, height: 0.8 } };
  const moving = motionBox(0.3);
  const labels = (state) => sandbox.filterObjectPriorityDetections([{ ...car, motion_state: state }, moving])
    .map((item) => item.label);
  assert.deepEqual([...labels('still')], ['car', 'motion']);
  assert.deepEqual([...labels('moving')], ['car'], 'a moving car explains the motion on it');
});

test('one zone\'s motion box never slides across to another zone\'s', () => {
  const twoZones = [
    { t: 0, detections: [motionBox(0.1, { zone_id: 'left' })] },
    { t: 1, detections: [motionBox(0.3, { zone_id: 'right' })] },
  ];
  assert.deepEqual(Array.from(sandbox.sampleTrackAtTime(twoZones, 0.5), (item) => item.box.x), [0.1]);
  const oneZone = twoZones.map((sample) => ({ ...sample, detections: [{ ...sample.detections[0], zone_id: 'left' }] }));
  assert.ok(Math.abs(sandbox.sampleTrackAtTime(oneZone, 0.5)[0].box.x - 0.2) < 1e-9);
});

test('an object leaving the picture gets narrower instead of keeping its size', () => {
  const at = (x) => [{ label: 'car', track_id: 1, box: { x, y: 0.2, width: 0.2, height: 0.3 } }];
  const [leaving] = sandbox.projectDetections(at(0.2), at(0.05), 0, 1, 2, 5);
  assert.equal(leaving.box.x, 0);
  assert.ok(Math.abs(leaving.box.width - 0.1) < 1e-9, `width ${leaving.box.width}`);
  const [gone] = sandbox.projectDetections(at(0.4), at(0.05), 0, 1, 2, 5);
  assert.equal(gone.box.width, 0, 'nothing is drawn once it is out of the picture');
});


test('playback draws the members of a group rule and of an alert-only rule', () => {
  const rules = [
    { label: 'Animal', enabled: true, record_on_detect: true, min_confidence: 0.3 },
    // Alerts live on the schedules, so a rule that never records still counts.
    { label: 'person', record_on_detect: false, min_confidence: 0.6, alert_schedules: [{ push_enabled: false }, { push_enabled: true }] },
    { label: 'car', record_on_detect: false, alert_schedules: [{ push_enabled: false }] },
    { label: 'dog', enabled: true, min_confidence: 0.2 },
    { label: 'truck', enabled: false },
  ];
  const cameras = [{ detection: { zones: [{ object_rules: rules }] } }, {}];
  const labels = sandbox.configuredOverlayLabels(cameras, { animal: ['cat', 'dog'], pet: ['hamster'] });
  assert.deepEqual(Object.fromEntries(labels), { motion: 0.45, animal: 0.3, cat: 0.3, dog: 0.2, person: 0.6 });
  // A server that sends no groups still gives the rules' own labels.
  assert.deepEqual([...sandbox.configuredOverlayLabels(cameras).keys()], ['motion', 'animal', 'person', 'dog']);

  for (const page of ['recordings.js', 'timeline.js']) {
    const source = readFileSync(path.resolve(here, '../web', page), 'utf8');
    assert.ok(source.includes('configuredOverlayLabels(settings?.cameras, settings?.label_groups)'), page);
    const start = source.indexOf('function filterByConfiguredLabels(');
    const context = vm.createContext({ configuredLabels: labels });
    vm.runInContext(source.slice(start, source.indexOf('\n}\n', start) + 3), context);
    const kept = context.filterByConfiguredLabels([{ label: 'cat' }, { label: 'bench' }, { label: 'motion' }]);
    assert.deepEqual(kept.map((d) => d.label), ['cat', 'motion'], page);
  }
});
