// Renders the real pages with markup in every text value the API returns:
// names, labels, AI text, log lines and usernames. The values must show as
// text; one that is left unescaped becomes an <x-evil> element.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { loadPage } from './helpers/page.mjs';

// Ends an attribute or a tag it is written into, then adds an element.
const evil = (text) => `${text}'"><x-evil></x-evil>`;
const now = new Date().toISOString();

const zone = {
  id: 'z1', name: evil('Drive'), enabled: true, x: 0, y: 0,
  points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }],
  ignore_areas: [{ label: evil('cat'), x: 0.1, y: 0.1, width: 0.2, height: 0.2 }],
  object_rules: [{ label: evil('person'), enabled: true, email_recipients: [evil('a@example.com')] }],
};
const camera = {
  id: evil('front'), name: evil('Front'), enabled: true, backend: 'rtsp', host: evil('host'), path: evil('/live'),
  detection: { zones: [zone] },
};
const event = {
  id: 7, camera_id: camera.id, camera_name: camera.name, source: 'camera', created_at: now, has_snapshot: true,
  recording_id: 3, alert: true,
  detections: [{ label: evil('dog'), confidence: 0.9, zone_name: zone.name }],
  false_positive: { source: 'user', by: evil('sam'), at: now },
  metadata: {
    camera_name: camera.name,
    ai_description: { text: evil('A dog'), tags: [evil('pet')] },
    ai_verification: { status: 'filtered', delivered: false, labels: { [evil('dog')]: { present: false, reason: evil('leaf'), instead: evil('bush') } } },
    face_identities: { people: [{ person_id: 1, name: evil('Ann') }], unknown: 1 },
  },
};
const recording = {
  ...event, id: 3, event_id: 7, event, events: [event], started_at: now, duration_seconds: 5, media_ready: true,
  ai_labels: [evil('pet')], trigger_label: evil('dog'), status: 'complete',
};
const user = {
  id: 2, username: evil('amy'), first_name: evil('Amy'), last_name: evil('Lee'), email: evil('amy@example.com'),
  role: 'viewer', enabled: true, created_at: now, last_login_at: now,
};
const facets = { labels: [{ value: evil('dog'), label: evil('dog'), count: 1 }], faces: [{ person_id: 1, name: evil('Ann') }], cameras: [camera] };
const shared = {
  'GET /api/cameras': { cameras: [camera] },
  'GET /api/config': { cameras: [camera] },
  'GET /api/library/facets': facets,
  'GET /api/overlay/box_colors': { box_colors: { [evil('dog')]: evil('#ff0000') } },
  'GET /api/users': [user],
};

const PAGES = {
  'events.html': { shows: 'Front', api: { 'GET /api/events': { items: [event], next_cursor: null } } },
  'snapshots.html': { shows: 'Front', api: { 'GET /api/snapshots': { items: [event], next_cursor: null } } },
  'recordings.html': { shows: 'Front', api: { 'GET /api/recordings': { items: [recording], next_cursor: null } } },
  'users.html': { shows: 'amy', api: {} },
  'live.html': { shows: 'Front', api: {} },
  'cameras.html': { shows: 'Front', api: {} },
  'zones.html': { shows: 'Drive', api: {} },
  'alerts.html': {
    shows: 'Front',
    api: {
      'GET /api/sound/classes': { classes: [] }, 'GET /api/persons': { persons: [{ id: 1, name: evil('Ann') }] },
      'GET /api/settings/face-detection-rules': { rules: [] },
    },
  },
  'timeline.html': {
    shows: 'Front',
    // The details panel is only filled once a clip is opened.
    open: '.timeline-segment',
    api: {
      'GET /api/recordings/3': recording,
      'GET /api/recordings/timeline': {
        cameras: [camera], selected_camera_id: camera.id, day: now.slice(0, 10),
        recordings: [{ ...recording, timeline_start_seconds: 60, timeline_duration_seconds: 5 }],
      },
    },
  },
};

for (const [name, { api, shows, open }] of Object.entries(PAGES)) {
  test(`${name} shows markup in API values as text`, async () => {
    const page = await loadPage(name, { api: { ...shared, ...api } });
    try {
      if (open) {
        page.click(open);
        await page.settle();
        assert.ok(page.text('#recordingDetails').includes(evil(shows)), 'the details panel opened');
      }
      assert.equal(page.$$('x-evil').length, 0, page.$('x-evil')?.parentElement?.outerHTML.slice(0, 400));
      // The hostile values did reach the page.
      const shown = `${page.document.body.textContent} ${page.$$('input').map((input) => input.value).join(' ')}`;
      assert.ok(shown.includes(evil(shows)), `${name} never showed ${evil(shows)}`);
    } finally {
      page.close();
    }
  });
}

test('a snapshot thumbnail that cannot load is removed', async () => {
  const page = await loadPage('snapshots.html', { api: { ...shared, ...PAGES['snapshots.html'].api } });
  try {
    const image = page.$('#snapshotGallery img.lazy-media');
    image.dispatchEvent(new page.window.Event('error'));
    assert.equal(page.$('#snapshotGallery img.lazy-media'), null);
  } finally {
    page.close();
  }
});

for (const [name, form] of [['timeline.html', '#timelineFilterForm'], ['sounds.html', '#soundSettingsForm'], ['cameras.html', '#camerasFilterForm']]) {
  test(`Enter in ${name} ${form} does not reload the page`, async () => {
    const page = await loadPage(name, { api: { ...shared, 'GET /api/sound/classes': { classes: [] } } });
    try {
      const submit = new page.window.Event('submit', { bubbles: true, cancelable: true });
      page.$(form).dispatchEvent(submit);
      assert.equal(submit.defaultPrevented, true);
    } finally {
      page.close();
    }
  });
}
