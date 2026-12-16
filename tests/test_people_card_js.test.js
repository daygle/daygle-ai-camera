// The People card on the Faces page (/detection/faces#people), driven through
// the real page.
//
// The card's markup outlived the script that fills it: a cleanup commit
// deleted web/people.js as "obsolete", leaving an empty People card with an
// Add Person form that did nothing. These tests keep the page, its script and
// the People API wired together.
//
// Run with:
//   node --test tests/test_people_card_js.test.js

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

function facesPage({ persons = [], faces = [], api = {} } = {}) {
  let people = persons.map((person) => ({ ...person }));
  return loadPage('face-recognition.html', {
    url: 'http://camera.test/detection/faces',
    api: {
      'GET /api/settings/face-recognition': { enabled: true, model_loaded: true, enrolled_people: people.length },
      'GET /api/settings/ai': { face_enabled: true, face_model_loaded: true },
      'GET /api/settings/objects': { labels: {} },
      'GET /api/persons': () => ({ persons: people }),
      'GET /api/unknown-faces': { faces, total: faces.length },
      'POST /api/persons': (req) => {
        const person = { id: people.length + 1, face_count: 0, ...req.body };
        people = [...people, person];
        return person;
      },
      ...api,
    },
  });
}

const card = (page, id) => page.$(`#peopleList [data-person-id="${id}"]`);
const action = (page, id, name) => card(page, id).querySelector(`[data-action="${name}"]`);

test('people are listed with their face counts; names and notes are escaped', async () => {
  const page = await facesPage({
    persons: [
      { id: 1, name: 'Ann <b>', notes: '<img src=x onerror=1>', face_count: 1 },
      { id: 2, name: 'Bo', face_count: 3 },
    ],
  });
  try {
    assert.equal(page.$('#peopleEmpty').hidden, true);
    assert.equal(card(page, 1).querySelector('strong').textContent, 'Ann <b>');
    assert.equal(card(page, 1).querySelector('p.muted').textContent, '<img src=x onerror=1>');
    assert.equal(card(page, 1).querySelector('img'), null, 'notes are text, not markup');
    assert.match(card(page, 1).textContent, /1 face\b/);
    assert.match(card(page, 2).textContent, /3 faces/);
  } finally {
    page.close();
  }
});

test('an empty list shows the empty note', async () => {
  const page = await facesPage();
  try {
    assert.equal(page.$('#peopleEmpty').hidden, false);
    assert.equal(page.$$('#peopleList [data-person-id]').length, 0);
  } finally {
    page.close();
  }
});

test('adding a person POSTs, refreshes the list and tells the Review card', async () => {
  const page = await facesPage();
  try {
    const before = page.requestsTo('GET', '/api/persons').length;
    page.input('#addPersonForm [name="name"]', '  Cy  ');
    page.input('#addPersonForm [name="notes"]', 'neighbour');
    page.$('#addPersonForm').dispatchEvent(new page.window.Event('submit', { cancelable: true }));
    await page.settle();
    assert.deepEqual({ ...page.requestsTo('POST', '/api/persons')[0].body }, { name: 'Cy', notes: 'neighbour' });
    assert.ok(card(page, 1), 'the new person is listed');
    assert.equal(page.$('#addPersonForm [name="name"]').value, '', 'the form resets');
    // people.js reloads once; the Review card reloads its assign list from the event.
    assert.ok(page.requestsTo('GET', '/api/persons').length >= before + 2, 'the Review card refreshed too');
  } finally {
    page.close();
  }
});

test('renaming PATCHes and deleting removes through the People API', async () => {
  const page = await facesPage({
    persons: [{ id: 4, name: 'Dee', face_count: 0 }],
    api: { 'PATCH /api/persons/4': {}, 'DELETE /api/persons/4': {} },
  });
  try {
    page.window.prompt = () => ' Dee Dee ';
    page.click(action(page, 4, 'rename'));
    await page.settle();
    assert.deepEqual({ ...page.requestsTo('PATCH', '/api/persons/4')[0].body }, { name: 'Dee Dee' });

    const asked = [];
    page.window.confirm = (message) => { asked.push(message); return true; };
    page.click(action(page, 4, 'delete'));
    await page.settle();
    assert.deepEqual(asked, ['Delete Dee and all their enrolled faces?']);
    assert.equal(page.requestsTo('DELETE', '/api/persons/4').length, 1);
  } finally {
    page.close();
  }
});

test('a person\'s faces show their thumbnails, and a photo enrols through POST', async () => {
  const page = await facesPage({
    persons: [{ id: 5, name: 'Eve', face_count: 2 }],
    api: {
      'GET /api/persons/5': { id: 5, faces: [{ id: 11, source: 'enrolled', has_thumbnail: true }, { id: 12, source: 'auto', has_thumbnail: false }] },
      'POST /api/persons/5/faces': {},
    },
  });
  try {
    page.click(action(page, 5, 'faces'));
    await page.settle();
    const panel = card(page, 5).querySelector('[data-faces]');
    assert.equal(panel.hidden, false);
    assert.equal(panel.querySelector('img').getAttribute('src'), '/api/persons/5/faces/11/thumbnail');
    assert.match(panel.textContent, /Remove auto-learned \(1\)/);

    const input = action(page, 5, 'enroll');
    const file = new page.window.File(['jpeg'], 'me.jpg', { type: 'image/jpeg' });
    Object.defineProperty(input, 'files', { value: [file] });
    input.dispatchEvent(new page.window.Event('change', { bubbles: true }));
    await page.settle();
    const [post] = page.requestsTo('POST', '/api/persons/5/faces');
    assert.ok(post, 'the photo is sent');
    assert.equal(card(page, 5).querySelector('[data-faces]').hidden, false, 'the open face list is reopened after the refresh');
  } finally {
    page.close();
  }
});

test('assigning a face on the Review card refreshes the People card', async () => {
  const page = await facesPage({
    persons: [{ id: 6, name: 'Fin', face_count: 0 }],
    faces: [{ id: 21, camera_id: 'c1', created_at: new Date().toISOString() }],
    api: { 'POST /api/unknown-faces/21/assign': { person_name: 'Fin' } },
  });
  try {
    const faceCard = page.$('.unknown-face-card[data-face-id="21"]');
    page.input(faceCard.querySelector('select'), '6', 'change');
    const before = page.requestsTo('GET', '/api/persons').length;
    page.click(faceCard.querySelector('.btn-success'));
    await page.settle();
    assert.deepEqual({ ...page.requestsTo('POST', '/api/unknown-faces/21/assign')[0].body }, { person_id: 6 });
    // Review reloads its own list once, and the People card reloads from the event.
    assert.equal(page.requestsTo('GET', '/api/persons').length, before + 2);
  } finally {
    page.close();
  }
});

test('the Faces page says when recognition is enabled but not actually running', async () => {
  const runtime = async (status, ai) => {
    const page = await facesPage({ api: { 'GET /api/settings/face-recognition': status, 'GET /api/settings/ai': ai } });
    try {
      const banner = page.$('#frRuntime');
      return { text: banner.textContent, problem: banner.classList.contains('is-problem'), hidden: banner.hidden };
    } finally {
      page.close();
    }
  };
  const failed = await runtime({ enabled: true, model_loaded: false, unavailable_reason: 'Failed to load the face embedding model.' }, { face_enabled: true, face_model_loaded: true });
  assert.match(failed.text, /enabled but not running: Failed to load the face embedding model\./);
  assert.ok(failed.problem);
  const noDetector = await runtime({ enabled: true, model_loaded: true, enrolled_people: 1 }, { face_enabled: true, face_model_loaded: false });
  assert.match(noDetector.text, /face detection model is not loaded/);
  const running = await runtime({ enabled: true, model_loaded: true, enrolled_people: 1 }, { face_enabled: true, face_model_loaded: true });
  assert.match(running.text, /Recognition is running · 1 person enrolled/);
  assert.ok(!running.problem);
  assert.equal(running.hidden, false);
});

test('the Alerts page calls recognised-face policies Face, not Person', async () => {
  // "Person" is also an object label (the object detector's person class),
  // so the face-recognition alert type must not share its name.
  const page = await loadPage('alerts.html', {
    url: 'http://camera.test/alerts',
    api: { 'GET /api/cameras': { cameras: [] }, 'GET /api/sound/classes': { classes: [] }, 'GET /api/persons': { persons: [] } },
  });
  try {
    assert.equal(page.$('option[value="people"]').textContent, 'Face');
    const buttons = page.$$('button').map((button) => button.textContent.trim());
    assert.ok(buttons.some((text) => /Add Face Alert/.test(text)));
    assert.ok(!buttons.some((text) => /Add Person Alert/.test(text)));
  } finally {
    page.close();
  }
});
