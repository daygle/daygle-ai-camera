// The Cameras and Live pages show the size measured from the stream, never the
// camera's saved width and height: those default to 1280 × 720 whatever the
// camera sends, so a camera moved to its 4K main stream looked unchanged.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { loadPage } from './helpers/page.mjs';

const CAMERAS = [{ id: 'c1', name: 'Drive', enabled: true, stream_url: 'rtsp://drive', width: 1280, height: 720, detection: { zones: [] } }];
const fps = { configured: null, detected: 20, effective: 20, source: 'detected' };
const MEASURED = { fps, resolution: { width: 3840, height: 2160 }, resolution_source: 'detected' };
const DEFAULTS = { fps, resolution: { width: 1280, height: 720 }, resolution_source: 'configured' };

const api = (status) => ({
  'GET /api/config': { cameras: CAMERAS, profile_presets: [] },
  'GET /api/cameras': { cameras: CAMERAS },
  'GET /api/cameras/health': { cameras: {} },
  'GET /api/settings/label_groups': { groups: [] },
  'GET /api/live/detection-status': { detections: [] },
  'GET /api/status': status,
});

for (const [name, status, cameras, live, tile] of [
  ['a measured size', MEASURED, '3840 × 2160', '3840 × 2160', '3840×2160'],
  ['a default size', DEFAULTS, 'Not detected yet', 'Detecting resolution…', 'Detecting resolution…'],
]) {
  test(`${name} on the Cameras page`, async () => {
    const page = await loadPage('cameras.html', { api: api(status) });
    try {
      assert.equal(page.text('.cell-video strong'), cameras);
    } finally {
      page.close();
    }
  });

  test(`${name} on the Live page`, async () => {
    const page = await loadPage('live.html', { url: 'http://camera.test/live?camera=c1', api: api(status) });
    try {
      assert.equal(page.text('#streamDetailResolution'), live);
    } finally {
      page.close();
    }
  });

  test(`${name} on the All Cameras tiles`, async () => {
    const page = await loadPage('live.html', { url: 'http://camera.test/live', api: api(status) });
    try {
      page.window.eval("renderCameraGrid()");
      assert.ok(page.text('.live-camera-tile-meta').startsWith(tile), page.text('.live-camera-tile-meta'));
    } finally {
      page.close();
    }
  });
}
