// Canvas draw and drag for the Zones page, split out of web/zones.js: the
// polygon drafting flow, the zone/point/tripwire dragging, and the
// full-frame shortcut - everything that turns a pointer event on the frame
// overlay into a zone edit.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/live.js and
// before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs), and shares its names through
// the page globals, exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// Load order matters twice here. This script reads liveEls at load time for
// the button listeners, so it must come AFTER live.js. It reads and writes
// the page state declared in web/zone_editor_state.js (selectedZoneIndex,
// drawingMode) and calls its render/normalise helpers at pointer time, so
// zone_editor_state.js must have loaded before the first click - which it has,
// because both scripts load before the page is usable.
//
// The drag handles are found by the data hooks that zone_canvas_markup.js
// builds in renderZoneBox and renderTripwireOverlay (data-point-index,
// data-add-point,
// data-tripwire-end, .zone-label, ...). tests/test_zone_canvas_selectors
// .test.js pins that contract, because a rename on either side silently
// stops dragging instead of throwing.

// Page state for the draft polygon and the in-flight drag: the imports of
// the pointer code moved with it. web/zone_page_events.js still clears
// draftPolygon on Escape, so it stays a page global (WEB_SHARED_GLOBALS).
let draftPolygon = null;
let zoneDrag = null;

function pointFromEvent(event) {
  const rect = liveEls.zoneOverlay.getBoundingClientRect();
  return { x: clamp((event.clientX - rect.left) / rect.width), y: clamp((event.clientY - rect.top) / rect.height) };
}

function pointDistancePx(first, second, rect) {
  const dx = (first.x - second.x) * rect.width;
  const dy = (first.y - second.y) * rect.height;
  return Math.sqrt((dx * dx) + (dy * dy));
}

function updateDraggedZone(event) {
  if (!zoneDrag) return;
  const point = pointFromEvent(event);
  const zone = cameraDetection().zones[zoneDrag.index];
  if (!zone) return;
  const dx = point.x - zoneDrag.startPoint.x;
  const dy = point.y - zoneDrag.startPoint.y;
  if (!zoneDrag.moved && dx === 0 && dy === 0) return;
  if (zoneDrag.mode === 'move') {
    const xs = zoneDrag.startPoints.map((startPoint) => startPoint.x);
    const ys = zoneDrag.startPoints.map((startPoint) => startPoint.y);
    const safeDx = clamp(dx, -Math.min(...xs), 1 - Math.max(...xs));
    const safeDy = clamp(dy, -Math.min(...ys), 1 - Math.max(...ys));
    zone.points = zoneDrag.startPoints.map((startPoint) => ({ x: roundCoord(startPoint.x + safeDx), y: roundCoord(startPoint.y + safeDy) }));
  } else if (zoneDrag.mode === 'point') {
    zone.points[zoneDrag.pointIndex] = normalizePoint(point);
  } else if (zoneDrag.mode === 'tripwire') {
    const wire = tripwireOf(zone);
    if (!wire) return;
    wire[zoneDrag.end] = normalizePoint(point);
  }
  zoneDrag.moved = true;
  normalizeZone(zone);
  updateZoneOverlayGeometry(zone, zoneDrag.index);
  markZoneUnsaved();
}

function draftPolygonMarkup() {
  if (!draftPolygon?.points.length) return '';
  const points = [...draftPolygon.points, draftPolygon.preview].filter(Boolean);
  const pointList = points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const completedPointList = draftPolygon.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const handles = draftPolygon.points.map((point, index) => {
    const closesShape = index === 0 && draftPolygon.points.length >= 3;
    return `<i class="zone-handle zone-point-handle draft-point${closesShape ? ' close-draft-point' : ''}" ${closesShape ? 'data-close-draft="true" title="Close area"' : ''} style="left:${point.x * 100}%;top:${point.y * 100}%"></i>`;
  }).join('');
  return `
    <svg class="monitor-zone-polygon draft" viewBox="0 0 100 100" preserveAspectRatio="none">
      ${draftPolygon.points.length >= 3 ? `<polygon class="draft-fill" points="${completedPointList}"></polygon>` : ''}
      <polyline points="${pointList}"></polyline>
    </svg>
    ${handles}
  `;
}

function renderDraftPolygon() {
  liveEls.zoneOverlay.querySelectorAll('.draft, .draft-point').forEach((element) => element.remove());
  liveEls.zoneOverlay.insertAdjacentHTML('beforeend', draftPolygonMarkup());
}

function finishDraftPolygon() {
  if (!draftPolygon || draftPolygon.points.length < 3) return;
  const zones = cameraDetection().zones;
  zones.push({
    id: `zone-${Date.now()}`,
    name: `Zone ${zones.length + 1}`,
    points: draftPolygon.points.map(normalizePoint),
    enabled: true,
    object_labels: [],
    object_rules: [],
  });
  selectedZoneIndex = zones.length - 1;
  normalizeZone(zones[selectedZoneIndex]);
  draftPolygon = null;
  drawingMode = false;
  setAddZoneLabel('Draw Polygon');
  renderZones();
  refreshFrame();
  markZoneUnsaved();
}

function addFullFrameZone() {
  if (!selectedCamera) return;
  const zones = cameraDetection().zones;
  zones.push({
    id: `zone-${Date.now()}`,
    name: `Zone ${zones.length + 1}`,
    points: [
      { x: 0, y: 0 },
      { x: 1, y: 0 },
      { x: 1, y: 1 },
      { x: 0, y: 1 },
    ],
    enabled: true,
    object_labels: [],
    object_rules: [],
  });
  selectedZoneIndex = zones.length - 1;
  draftPolygon = null;
  drawingMode = false;
  zoneDrag = null;
  setAddZoneLabel('Draw Polygon');
  normalizeZone(zones[selectedZoneIndex]);
  renderZones();
  refreshFrame();
  markZoneUnsaved();
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for earlier scripts (live.js hooks)
function bindZoneDrawing() {
  if (!liveEls.zoneOverlay) return;
  liveEls.zoneOverlay.addEventListener('pointerdown', (event) => {
    if (!selectedCamera) return;
    if (drawingMode) {
      event.preventDefault();
      const point = pointFromEvent(event);
      const firstPoint = draftPolygon?.points[0];
      const overlayRect = liveEls.zoneOverlay.getBoundingClientRect();
      const closeToFirstPoint = firstPoint && draftPolygon.points.length >= 3 && pointDistancePx(point, firstPoint, overlayRect) <= CLOSE_DRAFT_DISTANCE_PX;
      if (event.target.closest('[data-close-draft]') || closeToFirstPoint) {
        finishDraftPolygon();
        return;
      }
      draftPolygon ||= { points: [], preview: point };
      draftPolygon.points.push(point);
      draftPolygon.preview = point;
      setAddZoneLabel(draftPolygon.points.length >= 3 ? 'Finish Area' : 'Cancel Drawing');
      renderDraftPolygon();
      liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      return;
    }
    const addPointHandle = event.target.closest('[data-add-point]');
    if (addPointHandle) {
      event.preventDefault();
      const [zoneIndex, edgeIndex] = addPointHandle.dataset.addPoint.split(':').map(Number);
      const zone = cameraDetection().zones[zoneIndex];
      const current = zone?.points?.[edgeIndex];
      const next = zone?.points?.[(edgeIndex + 1) % zone.points.length];
      if (current && next) {
        zone.points.splice(edgeIndex + 1, 0, {
          x: (current.x + next.x) / 2,
          y: (current.y + next.y) / 2,
        });
        normalizeZone(zone);
        selectedZoneIndex = zoneIndex;
        renderZones();
        markZoneUnsaved();
      }
      return;
    }
    const tripwireHandle = event.target.closest('[data-tripwire-end]');
    if (tripwireHandle) {
      event.preventDefault();
      const index = Number(tripwireHandle.dataset.tripwireIndex);
      const zone = cameraDetection().zones[index];
      if (zone && tripwireOf(zone)) {
        selectedZoneIndex = index;
        zoneDrag = {
          index,
          mode: 'tripwire',
          end: tripwireHandle.dataset.tripwireEnd,
          startPoint: pointFromEvent(event),
        };
        liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      }
      return;
    }
    const pointHandle = event.target.closest('[data-point-index]');
    const zoneBox = event.target.closest('.monitor-zone-polygon[data-zone-index], .zone-label[data-zone-index], polygon[data-zone-index]');
    if (pointHandle || zoneBox) {
      event.preventDefault();
      const index = Number((pointHandle || zoneBox).dataset.zoneIndex);
      const zone = cameraDetection().zones[index];
      const selectionChanged = selectedZoneIndex !== index;
      selectedZoneIndex = index;
      zoneDrag = {
        index,
        mode: pointHandle ? 'point' : 'move',
        pointIndex: pointHandle ? Number(pointHandle.dataset.pointIndex) : null,
        startPoint: pointFromEvent(event),
        startPoints: zone.points.map((zonePoint) => ({ ...zonePoint })),
        selectionChanged,
        moved: false,
      };
      liveEls.zoneOverlay.setPointerCapture(event.pointerId);
      updateSelectionStyles();
    }
  });
  liveEls.zoneOverlay.addEventListener('pointermove', (event) => {
    if (zoneDrag) {
      updateDraggedZone(event);
      return;
    }
    if (!draftPolygon) return;
    draftPolygon.preview = pointFromEvent(event);
    renderDraftPolygon();
  });
  liveEls.zoneOverlay.addEventListener('pointerup', (event) => {
    if (zoneDrag) {
      updateDraggedZone(event);
      const refreshHandles = zoneDrag.selectionChanged || zoneDrag.moved;
      zoneDrag = null;
      if (refreshHandles) renderZones();
    }
  });
  liveEls.zoneOverlay.addEventListener('pointercancel', () => {
    zoneDrag = null;
    renderZones();
    if (draftPolygon) renderDraftPolygon();
  });
  liveEls.zoneOverlay.addEventListener('dblclick', (event) => {
    if (drawingMode) return;
    const pointHandle = event.target.closest('[data-point-index]');
    if (!pointHandle) return;
    event.preventDefault();
    const zoneIndex = Number(pointHandle.dataset.zoneIndex);
    const pointIndex = Number(pointHandle.dataset.pointIndex);
    const zone = cameraDetection().zones[zoneIndex];
    // A polygon needs at least 3 vertices; dropping below that would collapse
    // the zone into a line and make the even-odd hit test meaningless.
    if (!zone || zone.points.length <= 3) return;
    zone.points.splice(pointIndex, 1);
    normalizeZone(zone);
    renderZones();
    markZoneUnsaved();
  });
}

function toggleDrawingMode() {
  if (drawingMode && draftPolygon?.points.length >= 3) {
    finishDraftPolygon();
    return;
  }
  drawingMode = !drawingMode;
  draftPolygon = null;
  zoneDrag = null;
  setAddZoneLabel(drawingMode ? 'Cancel Drawing' : 'Draw Polygon');
  renderZones();
}

liveEls.addZoneBtn?.addEventListener('click', toggleDrawingMode);

liveEls.fullFrameZoneBtn?.addEventListener('click', () => {
  addFullFrameZone();
  liveEls.status.textContent = 'Full-frame zone added - click Save Zones to apply.';
});
