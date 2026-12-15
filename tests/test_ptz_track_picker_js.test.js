// Camera > PTZ "Follow These Objects": a chip picker, backed by a hidden
// comma-separated field, driven through the real Cameras page.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const LABEL_GROUPS = {
  groups: { pets: ['cat', 'dog'], vehicles: ['car', 'truck'] },
  available_labels: ['person', 'cat', 'dog', 'car', 'motion', 'face'],
};

// The server stores the labels as a list; the form joins them into one field.
async function camerasPage({ labels = ['Cat', 'dog', '', 'cat ', 'Pet'], beforeScripts } = {}) {
  return loadPage('cameras.html', {
    beforeScripts,
    api: {
      'GET /api/config': {
        cameras: [{
          id: 'drive', name: 'Drive', enabled: true, backend: 'onvif', host: '10.0.0.5', detection: {},
          ptz: { enabled: true, auto_track: { enabled: true, labels } },
        }],
        profile_presets: [],
      },
      'GET /api/cameras/health': { cameras: {} },
      'GET /api/status': { detection: {} },
      'GET /api/cameras/drive/ptz/presets': { presets: [] },
      'GET /api/settings/label_groups': LABEL_GROUPS,
      'PUT /api/cameras': (request) => ({ cameras: request.body.cameras }),
    },
  });
}

async function openPicker(page) {
  page.click('.cam-edit-btn[data-index="0"]');
  await page.settle();
  const field = page.$('#edit-form-0 .ptz-track-field');
  assert.ok(field, 'the PTZ tab has the Follow These Objects picker');
  return {
    field,
    hidden: field.querySelector('[name="ptz_auto_track_labels"]'),
    chips: () => [...field.querySelectorAll('.multi-select-chip')].map((chip) => chip.firstChild.textContent),
    toggle: field.querySelector('[data-ptz-track-toggle]'),
    dropdown: field.querySelector('[data-ptz-track-dropdown]'),
    filter: field.querySelector('[data-ptz-track-filter]'),
    options: () => [...field.querySelectorAll('[data-ptz-track-options] .multi-select-option input')].map((box) => box.value),
    headings: () => [...field.querySelectorAll('.multi-select-heading')].map((heading) => heading.textContent),
  };
}

test('saved labels open as de-duplicated, lowercase chips in a hidden field', async () => {
  const page = await camerasPage();
  try {
    const picker = await openPicker(page);
    assert.equal(picker.hidden.type, 'hidden');
    assert.equal(page.$('#edit-form-0 input[type="text"][name="ptz_auto_track_labels"]'), null);
    assert.deepEqual(picker.chips(), ['Cat', 'Dog', 'Pet']);
    assert.equal(picker.toggle.firstElementChild.textContent, '3 selected');
  } finally {
    page.close();
  }
});

test('nothing picked says it follows a person', async () => {
  const page = await camerasPage({ labels: [] });
  try {
    const picker = await openPicker(page);
    assert.deepEqual(picker.chips(), []);
    assert.equal(picker.toggle.firstElementChild.textContent, 'Select objects… (Person if none)');
  } finally {
    page.close();
  }
});

test('the dropdown lists groups, then the model\'s objects, and keeps a saved label the model dropped', async () => {
  const page = await camerasPage();
  try {
    const picker = await openPicker(page);
    page.click(picker.toggle);
    await page.settle();
    assert.equal(picker.dropdown.hidden, false);
    assert.deepEqual(picker.headings(), ['Groups', 'Objects']);
    // motion and face are not trackable objects; "pet" is no longer a model
    // class but stays so it can be removed.
    assert.deepEqual(picker.options(), ['pets', 'vehicles', 'person', 'cat', 'dog', 'car', 'pet']);

    page.input(picker.filter, 'veh');
    assert.deepEqual(picker.options(), ['vehicles']);
    page.input(picker.filter, 'zebra');
    assert.equal(picker.field.querySelector('.multi-select-empty').textContent, 'No matching objects.');
    assert.equal(page.requestsTo('GET', '/api/settings/label_groups').length, 1);
  } finally {
    page.close();
  }
});

test('ticking and removing objects updates the chips and what is saved', async () => {
  const page = await camerasPage();
  try {
    const picker = await openPicker(page);
    page.click(picker.toggle);
    await page.settle();
    const box = (value) => picker.field.querySelector(`[data-ptz-track-options] input[value="${value}"]`);
    assert.equal(box('cat').checked, true);
    page.input(box('vehicles'), true, 'change');
    assert.deepEqual(picker.chips(), ['Cat', 'Dog', 'Pet', 'Vehicles']);
    page.input(box('cat'), false, 'change');
    assert.deepEqual(picker.chips(), ['Dog', 'Pet', 'Vehicles']);

    page.click(picker.field.querySelector('[data-remove="pet"]'));
    picker.field.querySelector('[data-remove="dog"]')
      .dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
    assert.deepEqual(picker.chips(), ['Vehicles']);
    assert.equal(picker.hidden.value, 'vehicles');

    page.$('#edit-form-0').dispatchEvent(new page.window.Event('submit', { bubbles: true, cancelable: true }));
    await page.settle();
    const [save] = page.requestsTo('PUT', '/api/cameras');
    assert.equal(save.body.cameras[0].ptz.auto_track.labels, 'vehicles');
  } finally {
    page.close();
  }
});

test('a click outside the picker closes it, Escape too', async () => {
  const page = await camerasPage();
  try {
    const picker = await openPicker(page);
    page.click(picker.toggle);
    await page.settle();
    page.click(picker.field.querySelector('[data-ptz-track-options]'));
    assert.equal(picker.dropdown.hidden, false, 'a click inside keeps it open');
    page.click(page.document.body);
    assert.equal(picker.dropdown.hidden, true);
    assert.equal(picker.toggle.getAttribute('aria-expanded'), 'false');

    page.click(picker.toggle);
    picker.filter.dispatchEvent(new page.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    assert.equal(picker.dropdown.hidden, true);
  } finally {
    page.close();
  }
});

test('reopening the editor does not add document click listeners', async () => {
  // The grid is rebuilt, and the picker bound again, every time an editor
  // opens or closes. A document listener added per bind would pile up (and
  // keep every discarded dropdown reachable) for the life of the page.
  let documentClickListeners = 0;
  const page = await camerasPage({
    beforeScripts(window) {
      const add = window.document.addEventListener.bind(window.document);
      window.document.addEventListener = (type, ...rest) => {
        if (type === 'click') documentClickListeners += 1;
        return add(type, ...rest);
      };
    },
  });
  try {
    await openPicker(page);
    const afterFirstOpen = documentClickListeners;
    for (let i = 0; i < 4; i += 1) {
      page.click('.cam-edit-collapse-btn');
      await page.settle();
      await openPicker(page);
    }
    assert.equal(documentClickListeners, afterFirstOpen);
    assert.equal(page.requestsTo('GET', '/api/settings/label_groups').length, 1, 'the choices are fetched once per page');
  } finally {
    page.close();
  }
});
