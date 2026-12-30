// Regression tests for faults found while reading the dashboard scripts page
// by page: settings a save dropped or showed wrongly, footage the default time
// range hid, and states a page left looking fine when they were not.
//
// Run with:
//   node --test tests/test_dashboard_page_audit.test.js
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { ADMIN, loadPage } from './helpers/page.mjs';

const camera = (id, extra = {}) => ({ id, name: id.toUpperCase(), enabled: true, detection: { zones: [], sound: { enabled: true, rules: [] } }, ...extra });

test('saving Face Recognition keeps every other object setting, box colours included', async () => {
  const objects = {
    default_mode: 'moving', labels: { cat: 'any' }, group_modes: { pet: 'still' }, still_alerts: { car: 5 },
    box_colors: { person: '#ff5a5f' }, group_box_colors: { animal: '#fbbf24' }, available_labels: ['person', 'cat'],
  };
  const page = await loadPage('face-recognition.html', {
    api: {
      'GET /api/settings/objects': objects,
      'PUT /api/settings/objects': (request) => request.body,
      '/api/settings/face-recognition': { enabled: true, model_loaded: true },
      '/api/settings/ai': {},
      '/api/persons': { persons: [] },
      '/api/unknown-faces': { faces: [], total: 0 },
    },
  });
  try {
    const form = page.$('[name="face_mode"]').form;
    page.input('[name="face_mode"]', 'still');
    form.dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
    await page.settle();
    const [put] = page.requestsTo('PUT', '/api/settings/objects');
    const stored = { ...objects };
    delete stored.available_labels;
    assert.deepEqual(put.body, { ...stored, labels: { cat: 'any', face: 'still' } });
  } finally {
    page.close();
  }
});

test('a saved alert time off the quarter hour is shown, not read as Any Time', async () => {
  const page = await loadPage('alerts.html', { api: { 'GET /api/config': { cameras: [] }, 'GET /api/cameras': { cameras: [] } } });
  try {
    const { document } = page.window;
    const mount = document.createElement('div');
    const pick = (value) => {
      mount.innerHTML = page.window.eval(`timeSelect(${JSON.stringify(value)}, 'data-field="notify_start"')`);
      return mount.querySelector('select').value;
    };
    assert.equal(pick('22:10'), '22:10');
    assert.equal(pick('22:15'), '22:15');
    assert.equal(pick(null), '');
    assert.equal(mount.querySelectorAll('option').length, 97, 'no extra option when nothing is saved');
  } finally {
    page.close();
  }
});

async function soundsPage() {
  const page = await loadPage('sounds.html', {
    url: 'http://camera.test/detection/sounds?camera=front',
    api: {
      'GET /api/config': { cameras: [camera('front'), camera('back')] },
      'GET /api/sound/classes': { classes: [] },
      'GET /api/sound/status': { running: false, last_confidences: {} },
      'GET /api/settings/objects': { box_colors: {} },
    },
  });
  page.questions = [];
  page.window.confirm = (question) => { page.questions.push(question); return true; };
  return page;
}

test('Sounds: ?camera= picks the first camera only, not every reload', async () => {
  const page = await soundsPage();
  try {
    assert.match(page.text('#soundEditorTitle'), /^FRONT/);
    page.input('#soundEnabled', 'false', 'change');
    page.click('tr[data-camera-row="back"]');
    await page.settle();
    assert.equal(page.questions.length, 1);
    assert.match(page.text('#soundEditorTitle'), /^BACK/, 'the chosen camera wins over the link');
  } finally {
    page.close();
  }
});

test('Sounds: a changed Check Interval is an unsaved change', async () => {
  const page = await soundsPage();
  try {
    page.input('#soundDetectionInterval', '0.2', 'change');
    page.click('tr[data-camera-row="back"]');
    await page.settle();
    assert.equal(page.questions.length, 1, 'the unsaved interval is not dropped silently');
  } finally {
    page.close();
  }
});

test('the Timeline shows the whole day by default, and a chosen end time still cuts it', async () => {
  const page = await loadPage('timeline.html', { settle: false, api: {} });
  try {
    const range = () => ({ ...page.window.eval('getTimeRangeConfig()') });
    assert.equal(range().toSeconds, 24 * 3600);
    page.window.eval("setTimeSelectValue(els.toTime, '18:30')");
    assert.equal(range().toSeconds, 18.5 * 3600);
  } finally {
    page.close();
  }
});

test('a custom library range with the default end time runs to the end of the day', async () => {
  const page = await loadPage('events.html', { settle: false, api: {} });
  try {
    const until = (timeTo) => Date.parse(page.window.eval(
      `libraryFilterWindow({ ...libraryDefaultState(), range: 'custom', dateFrom: '2026-03-04', dateTo: '2026-03-05'${timeTo ? `, timeTo: '${timeTo}'` : ''} }).until`,
    ));
    assert.equal(until(), new Date(2026, 2, 5, 23, 59, 59, 999).getTime());
    assert.equal(until('23:50'), new Date(2026, 2, 5, 23, 50, 59, 999).getTime());
  } finally {
    page.close();
  }
});

test('the Timeline player gives the time in the viewer\'s own format and zone', async () => {
  const recording = { id: 7, started_at: '2026-03-05T23:30:00+00:00', media_ready: false, events: [], detections: [] };
  const page = await loadPage('timeline.html', { api: { 'GET /api/recordings/7': recording } });
  try {
    page.window.HTMLMediaElement.prototype.pause = () => {};
    page.window.HTMLMediaElement.prototype.load = () => {};
    await page.window.eval('playRecording(7)');
    const shown = page.window.eval(`formatDateTime('${recording.started_at}')`);
    assert.equal(page.text('#videoModalSubtitle'), `Recording captured ${shown.replace(/\s+/g, ' ')}.`);
  } finally {
    page.close();
  }
});

test('the 12-hour setting is applied in a browser whose own clock is 24-hour', async () => {
  const page = await loadPage('events.html', {
    settle: false,
    beforeScripts(window) {
      const native = window.Date.prototype.toLocaleTimeString;
      window.Date.prototype.toLocaleTimeString = function british(_locale, options) { return native.call(this, 'en-GB', options); };
    },
    api: {},
  });
  try {
    const at = (format) => page.window.eval(`window.daygleDatePrefs.timeFormat = '${format}'; formatUserTime(new Date(2026, 2, 5, 15, 5))`);
    assert.match(at('12h'), /^0?3:05\s?pm$/i);
    assert.equal(at('24h'), '15:05');
  } finally {
    page.close();
  }
});

test('Live stops saying online when the picture cannot be fetched', async () => {
  const page = await loadPage('live.html', {
    url: 'http://camera.test/live?camera=front',
    beforeScripts(window) {
      window.URL.createObjectURL = () => 'blob:1';
      window.URL.revokeObjectURL = () => {};
    },
    api: {
      'GET /api/config': { cameras: [camera('front')] },
      'GET /api/cameras': { cameras: [camera('front')] },
      'GET /api/live/detection-status': { detections: [] },
      'GET /api/live/snapshot': {},
    },
  });
  try {
    const status = page.window.eval('liveEls.status');
    page.window.eval('liveEls.frame').dispatchEvent(new page.window.Event('load'));
    assert.ok(status.classList.contains('live-status-online'));
    page.route('GET /api/live/snapshot', { status: 503, body: { detail: 'No frame' } });
    await page.window.eval('refreshFrame()');
    assert.ok(status.classList.contains('live-status-offline'));
    assert.ok(!status.classList.contains('live-status-online'));
  } finally {
    page.close();
  }
});

test('Unknown Faces goes back a page when the last face on the last page is handled', async () => {
  const queue = Array.from({ length: 21 }, (_, i) => ({ id: i + 1, created_at: '2026-03-05T10:00:00Z' }));
  const page = await loadPage('face-recognition.html', {
    api: {
      '/api/settings/objects': {},
      '/api/settings/face-recognition': { enabled: true, model_loaded: true },
      '/api/settings/ai': {},
      '/api/persons': { persons: [] },
      'GET /api/unknown-faces': (request) => {
        const offset = Number(new URL(request.url, 'http://x').searchParams.get('offset'));
        return { faces: queue.slice(offset, offset + 20), total: queue.length };
      },
      'POST /api/unknown-faces/21/dismiss': () => { queue.pop(); return {}; },
    },
  });
  try {
    page.click('#reviewNext');
    await page.settle();
    assert.equal(page.$$('.unknown-face-card').length, 1);
    page.click('.unknown-face-card[data-face-id="21"] .secondary');
    await page.settle();
    assert.equal(page.$$('.unknown-face-card').length, 20);
    assert.equal(page.$('#reviewEmpty').hidden, true);
  } finally {
    page.close();
  }
});

test('playing a recording that is gone says so', async () => {
  const page = await loadPage('recordings.html', { api: { 'GET /api/recordings/9': { status: 404, body: { detail: 'Recording not found' } } } });
  try {
    const button = page.document.createElement('button');
    button.dataset.playRecording = '9';
    page.document.body.appendChild(button);
    page.window.eval('bindRecordingButtons()');
    page.click(button);
    await page.settle();
    assert.ok(page.toasts().some((toast) => toast.error && /Recording not found/.test(toast.text)), JSON.stringify(page.toasts()));
  } finally {
    page.close();
  }
});

test('the zone delete question shows the name as typed', async () => {
  const cameras = [camera('front', { detection: { zones: [{ id: 'z', name: "Bob's yard", points: [{ x: 0, y: 0 }, { x: 1, y: 0 }, { x: 1, y: 1 }], object_rules: [] }] } })];
  const page = await loadPage('zones.html', {
    url: 'http://camera.test/zones?camera=front',
    api: { 'GET /api/config': { cameras }, 'GET /api/cameras': { cameras }, 'GET /api/me': ADMIN },
  });
  try {
    const questions = [];
    page.window.confirm = (question) => { questions.push(question); return false; };
    page.click('[data-delete-zone="0"]');
    assert.deepEqual(questions, ["Delete the Bob's yard area?"]);
  } finally {
    page.close();
  }
});


// Answers for recording 1 arrive after everything asked for later.
async function playerPage(name) {
  const clip = (id, ready = true) => ({
    id, camera_id: 'yard', started_at: '2026-03-05T23:30:00+00:00', media_ready: ready, events: [], detections: [],
  });
  const page = await loadPage(`${name}.html`, {
    api: {
      'GET /api/recordings/1': clip(1), 'GET /api/recordings/2': clip(2), 'GET /api/recordings/3': clip(3, false),
    },
  });
  const media = page.window.HTMLMediaElement.prototype;
  media.pause = () => {};
  media.load = () => {};
  media.play = async () => {};
  page.window.eval(`{ const direct = api; api = async (url, options) => {
    const answer = await direct(url, options);
    if (url === '/api/recordings/1') await new Promise((done) => setTimeout(done, 60));
    return answer;
  }; }`);
  const player = () => page.window.eval(`({
    src: els.clipPlayer.getAttribute('src') || '',
    download: els.videoModalDownload.hidden ? '' : els.videoModalDownload.getAttribute('href'),
    hidden: els.clipPlayerCard.hidden,
  })`);
  return { page, player, run: (code) => page.window.eval(code) };
}

for (const [name, close] of [['recordings', 'hideInlinePlayer()'], ['timeline', 'closeVideoModal()']]) {
  test(`${name}: the player shows the clip clicked last, and stays closed once closed`, async () => {
    const { page, player, run } = await playerPage(name);
    try {
      await Promise.all([run('playRecording(1)'), run('playRecording(2)')]);
      assert.match(player().src, /\/api\/recordings\/2\//);
      assert.match(player().download, /\/api\/recordings\/2\//);

      const late = run('playRecording(1)');
      run(close);
      await late;
      assert.deepEqual({ ...player() }, { src: '', download: '', hidden: true });
    } finally {
      page.close();
    }
  });

  test(`${name}: a clip that is still being prepared does not keep the previous one`, async () => {
    const { page, player, run } = await playerPage(name);
    try {
      await run('playRecording(2)');
      await run('playRecording(3)');
      assert.deepEqual({ ...player() }, { src: '', download: '', hidden: false });
    } finally {
      page.close();
    }
  });
}
