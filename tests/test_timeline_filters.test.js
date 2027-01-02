// The Timeline's filters: the shared filter bar (web/library_filters.js) with
// its time range, camera and sort switched off, applied to the loaded day by
// matchesTimelineFilters() in web/timeline.js - keyword, type, label, face and
// alerted-only - plus the Label/Face options built from the day's clips.
//
// timeline.js touches the DOM at load, so it runs in a vm context behind the
// same lightweight stubs as test_timeline_card_key.test.js.
//
// Run with:
//   node --test tests/test_timeline_filters.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';
import { loadPage } from './helpers/page.mjs';

const here = path.dirname(fileURLToPath(import.meta.url));
// Normalise line endings so regexes written with \n also match Windows CRLF checkouts.
const read = (name) => readFileSync(path.resolve(here, '../web', name), 'utf8').replace(/\r\n/g, '\n');

function element() {
  return {
    innerHTML: '', textContent: '', value: '', checked: false,
    dataset: {}, style: {}, classList: { add() {}, remove() {}, toggle() {} },
    setAttribute() {}, removeAttribute() {}, getAttribute() { return null; },
    addEventListener() {}, removeEventListener() {}, appendChild() {},
    querySelector() { return null; }, querySelectorAll() { return []; },
  };
}

function createSandbox(search = '') {
  const sandbox = {
    window: {
      addEventListener() {}, removeEventListener() {},
      location: { search, pathname: '/timeline' },
      // Never resolves: the page bootstrap (and its API calls) stays parked.
      daygleAuthReady: new Promise(() => {}),
      history: null,
    },
    document: {
      getElementById: () => element(),
      querySelector: () => null,
      querySelectorAll: () => [],
      createElement: () => element(),
      addEventListener() {}, removeEventListener() {},
    },
    localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
    BroadcastChannel: undefined,
    URLSearchParams,
    console,
  };
  sandbox.window.history = {
    replaceState(_state, _title, url) { sandbox.window.location.search = url.slice(url.indexOf('?') >= 0 ? url.indexOf('?') : url.length); },
  };
  sandbox.window.daygleUi = null;
  vm.createContext(sandbox);
  vm.runInContext(read('utils.js'), sandbox);
  vm.runInContext(read('library_filters.js'), sandbox);
  vm.runInContext(read('clip_timeline.js'), sandbox);
  vm.runInContext(read('timeline.js'), sandbox);
  return sandbox;
}

const person = {
  id: 1, camera_id: 'front', trigger_type: 'object', trigger_label: 'person', labels: ['person'], ai_labels: ['parcel'],
  alerted: true,
  event: { id: 10, metadata: { camera_name: 'Front Door', ai_description: { text: 'A courier in a red jacket.' }, face_identities: { people: [{ person_id: 7, name: 'Alice' }], unknown: 0 } } },
  detections: [{ label: 'person', confidence: 0.9, zone_name: 'Driveway' }],
};
const motion = {
  id: 2, camera_id: 'front', trigger_type: 'motion', labels: [], alerted: false,
  event: { id: 11, metadata: { face_identities: { people: [], unknown: 1 } } },
  detections: [{ label: 'motion', confidence: 0.5 }],
};
const sound = {
  id: 3, camera_id: 'front', trigger_type: 'object', alerted: false,
  event: { id: 12, metadata: { source: 'sound-detection', class_label: 'dog_bark' } },
};

function matching(sandbox, query) {
  sandbox.__query = { ...vm.runInContext('libraryDefaultQuery()', sandbox), ...query };
  sandbox.__recordings = [person, motion, sound];
  return vm.runInContext('__recordings.filter((r) => matchesTimelineFilters(r, __query)).map((r) => r.id)', sandbox);
}

test('detected objects and AI tags are matched and listed apart', () => {
  const sandbox = createSandbox();
  const tags = (list) => ({ metadata: { ai_description: { tags: list } } });
  sandbox.__recordings = [
    { id: 21, labels: ['cat'], ai_labels: [], detections: [{ label: 'cat' }], events: [tags(['Cat', 'bowl'])] },
    { id: 22, labels: ['dog'], ai_labels: ['cat'], detections: [{ label: 'dog' }] },
  ];
  const ids = (query) => {
    sandbox.__query = { ...vm.runInContext('libraryDefaultQuery()', sandbox), ...query };
    return Array.from(vm.runInContext('__recordings.filter((r) => matchesTimelineFilters(r, __query)).map((r) => r.id)', sandbox));
  };
  assert.deepEqual(ids({ label: 'cat' }), [21]);
  assert.deepEqual(ids({ ai_tag: 'cat' }), [21, 22], 'a tag naming a detected object still counts');
  assert.deepEqual(ids({ ai_tag: 'cat', label: 'dog' }), [22]);
  const facets = JSON.parse(vm.runInContext('JSON.stringify(timelineFacets(__recordings))', sandbox));
  assert.deepEqual(facets.labels, [{ value: 'cat', count: 1 }, { value: 'dog', count: 1 }]);
  assert.deepEqual(facets.ai_tags, [{ value: 'bowl', count: 1 }, { value: 'cat', count: 2 }]);
});

test('an object group matches a clip showing any of its members, once', () => {
  const sandbox = createSandbox();
  sandbox.__recordings = [
    { id: 31, labels: ['cat', 'dog'], ai_labels: [], detections: [{ label: 'cat' }, { label: 'dog' }] },
    { id: 32, labels: ['bird'], ai_labels: ['cat'], detections: [{ label: 'bird' }] },
    { id: 33, labels: ['car'], ai_labels: ['animal'], detections: [{ label: 'car' }] },
  ];
  sandbox.__groups = { pet: ['cat', 'dog'], animal: ['bird', 'cat', 'dog'], tools: ['ladder'] };
  vm.runInContext('timelineLabelGroups = __groups', sandbox);
  const ids = (label) => {
    sandbox.__query = { ...vm.runInContext('libraryDefaultQuery()', sandbox), label };
    return Array.from(vm.runInContext('__recordings.filter((r) => matchesTimelineFilters(r, __query)).map((r) => r.id)', sandbox));
  };
  assert.deepEqual(ids('group:pet'), [31], 'an AI tag is not a detection');
  assert.deepEqual(ids('group:animal'), [31, 32], 'nor is a tag named like the group');
  assert.deepEqual(ids('group:gone'), []);
  assert.deepEqual(ids('group:constructor'), []);
  const facets = JSON.parse(vm.runInContext('JSON.stringify(timelineFacets(__recordings))', sandbox));
  assert.deepEqual(facets.groups, [{ value: 'animal', count: 2 }, { value: 'pet', count: 1 }], 'an empty group is not offered');
});

test('a clip is found by its own id or its event id, exactly', () => {
  const sandbox = createSandbox();
  for (const [q, ids] of [['#2', [2]], ['2', [2]], ['#12', [3]], ['#1', [1]], ['#99', []], ['#', []], ['#10 parcel', [1]], ['#11 parcel', []]]) {
    assert.deepEqual(matching(sandbox, { q }), ids, q);
  }
});

test('the Timeline mounts the shared bar without its range, camera or sort', async () => {
  const page = await loadPage('timeline.html', {
    url: 'http://camera.test/timeline',
    api: {
      'GET /api/overlay/box_colors': {},
      'GET /api/config': { cameras: [] },
      'GET /api/recordings/timeline': { day: '2026-01-01', camera: { id: 'c1' }, cameras: [{ id: 'c1', name: 'Front' }], recordings: [] },
    },
  });
  try {
    const bar = page.$('#timelineFilters');
    assert.ok(bar.querySelector('input[type="search"], input'), 'the shared bar is mounted');
    const shown = (label) => [...bar.querySelectorAll('label')]
      .filter((field) => field.querySelector('span')?.textContent === label)
      .some((field) => !field.hidden);
    assert.equal(shown('Camera'), false, 'the day picker already has its own camera');
    assert.equal(shown('Sort'), false);
    assert.equal(bar.querySelector('[aria-label="Time range"]').hidden, true, 'the day is the range');
    assert.equal(shown('Detected'), true);
    assert.equal(page.$('#timelineFilterSelect'), null);
    // Facets come from the loaded day, not the library facets API.
    assert.equal(page.requestsTo('GET', '/api/library/facets').length, 0);
    assert.deepEqual(page.unhandled, []);
  } finally {
    page.close();
  }
});

test('timeline details keep detection counts and the motion badge', async () => {
  const page = await loadPage('timeline.html', {
    url: 'http://camera.test/timeline',
    api: {
      'GET /api/overlay/box_colors': {},
      'GET /api/config': { cameras: [] },
      'GET /api/recordings/timeline': { day: '2026-01-01', camera: { id: 'c1' }, cameras: [{ id: 'c1', name: 'Front' }], recordings: [] },
    },
  });
  try {
    page.window.renderRecordingDetails({
      id: 5,
      started_at: '2026-01-01T10:00:00Z',
      duration_seconds: 12,
      labels: ['person'],
      detections: [
        { label: 'person', confidence: 0.9 },
        { label: 'motion', confidence: 0.5 },
      ],
      events: [
        { detections: [{ label: 'person' }] },
        { detections: [{ label: 'person' }] },
      ],
    });
    const text = page.$('#recordingDetails').textContent;
    assert.match(text, /×2/, 'the shared label shows its event count');
    assert.match(text, /Motion/, 'the mixed clip keeps its motion pill');
  } finally {
    page.close();
  }
});

test('type, label, AI tag, face, alerted-only and keyword filters narrow the day', () => {
  const sandbox = createSandbox();
  assert.deepEqual(matching(sandbox, {}), [1, 2, 3]);
  assert.deepEqual(matching(sandbox, { type: 'motion' }), [2]);
  assert.deepEqual(matching(sandbox, { type: 'sound' }), [3]);
  assert.deepEqual(matching(sandbox, { type: 'object' }), [1]);
  assert.deepEqual(matching(sandbox, { label: 'person' }), [1]);
  assert.deepEqual(matching(sandbox, { label: 'parcel' }), [], 'an AI tag is not a detection');
  assert.deepEqual(matching(sandbox, { ai_tag: 'parcel' }), [1]);
  assert.deepEqual(matching(sandbox, { label: 'motion' }), [2]);
  assert.deepEqual(matching(sandbox, { face: 'id:7' }), [1]);
  assert.deepEqual(matching(sandbox, { face: 'unknown' }), [2]);
  assert.deepEqual(matching(sandbox, { alerted_only: true }), [1]);
  assert.deepEqual(matching(sandbox, { q: 'red JACKET' }), [1], 'AI description, case-insensitive');
  assert.deepEqual(matching(sandbox, { q: 'driveway alice' }), [1], 'zone + face name, every word');
  assert.deepEqual(matching(sandbox, { q: 'driveway dog' }), []);
});

test('the Object type also finds an object in a clip a sound started', () => {
  const sandbox = createSandbox();
  const found = (recording, type) => {
    sandbox.__query = { ...vm.runInContext('libraryDefaultQuery()', sandbox), type };
    sandbox.__recording = recording;
    return vm.runInContext('matchesTimelineFilters(__recording, __query)', sandbox);
  };
  const barkThenCat = { ...sound, labels: ['cat', 'dog_bark'] };
  assert.equal(found(barkThenCat, 'object'), true);
  assert.equal(found(barkThenCat, 'sound'), true);
  assert.equal(found(barkThenCat, 'motion'), false);
  assert.equal(found({ ...sound, labels: ['dog_bark'], ai_labels: ['cat'] }, 'object'), false, 'an AI tag is not a detection');
  sandbox.__recording = barkThenCat;
  assert.equal(vm.runInContext('recordingTriggerSummary(__recording)', sandbox), '🔊 dog_bark', 'the cat did not trigger it');
});

test('Detected, AI Tag and Face options come from the loaded day', () => {
  const sandbox = createSandbox();
  sandbox.__recordings = [person, motion, sound];
  const facets = JSON.parse(vm.runInContext('JSON.stringify(timelineFacets(__recordings))', sandbox));
  const labels = Object.fromEntries(facets.labels.map((item) => [item.value, item]));
  assert.equal(labels.person.count, 1);
  assert.equal(labels.parcel, undefined);
  assert.ok(facets.ai_tags.some((item) => item.value === 'parcel' && item.count === 1));
  assert.equal(labels.motion, undefined, 'Motion is offered once, as an extra label');
  assert.deepEqual(facets.faces.people, [{ value: 'id:7', name: 'Alice', count: 1 }]);
  assert.equal(facets.faces.unknown, 1);
});

test('old ?filter= deep links map onto type and label', () => {
  for (const [legacy, key, value] of [['__sound__', 'type', 'sound'], ['motion', 'type', 'motion'], ['person', 'label', 'person']]) {
    const sandbox = createSandbox(`?camera_id=front&filter=${legacy}`);
    vm.runInContext('migrateLegacyFilterParam()', sandbox);
    const params = new URLSearchParams(sandbox.window.location.search);
    assert.equal(params.get('filter'), null);
    assert.equal(params.get(key), value);
    assert.equal(params.get('camera_id'), 'front', 'the Timeline keeps its own camera parameter');
  }
});

test('the bar leaves the Timeline\'s camera and time parameters alone', () => {
  const sandbox = createSandbox();
  const controls = '({ range: false, camera: false, sort: false })';
  const state = vm.runInContext(`libraryStateFromSearch('?camera_id=front&label=person&sort=oldest', ['all'], ${controls})`, sandbox);
  assert.equal(state.camera, '', 'camera_id belongs to the Timeline picker, not the bar');
  assert.equal(state.sort, 'newest');
  assert.equal(state.label, 'person');
  const search = vm.runInContext(`librarySearchFromState({ ...libraryDefaultState(), alerted: true }, '?camera_id=front&day=2026-06-01&from_time=08:00', ${controls})`, sandbox);
  const params = new URLSearchParams(search);
  assert.equal(params.get('camera_id'), 'front');
  assert.equal(params.get('day'), '2026-06-01');
  assert.equal(params.get('from_time'), '08:00');
  assert.equal(params.get('alerted'), '1');
  assert.equal(params.get('range'), null);
});
