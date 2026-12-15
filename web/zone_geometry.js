// The zone polygon shape helpers for the Zones page, split out of
// web/zones.js: the full-frame test and its four corner points, the
// in-session undo of a shape conversion (remember, restore, Ctrl+Z), the
// rectangle-to-points fallback and the stored x/y/width/height bounds.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_cards.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// isFullFrameZone, convertZoneToFullFrame, restorePreviousZoneShape,
// undoLastShapeConversion and updateZoneBounds are called from
// web/zone_row_bindings.js (the zone rows and Shape toggle), from
// web/zone_page_events.js (the Ctrl+Z handler) and from web/zone_list.js and
// web/zone_canvas_markup.js when they render. The
// undo state never reaches the saved JSON: it lives on non-enumerable
// properties, and the backend rebuilds zones from a fixed key set.

// A "full frame" zone is just a polygon whose points are the four corners of
// the camera frame. Detected by shape rather than a stored flag so a rectangle
// reshaped back to the frame corners reads as full frame again, and any drag of
// a corner or an added vertex naturally flips it back to a polygon.
const FULL_FRAME_POINTS = [
  { x: 0, y: 0 },
  { x: 1, y: 0 },
  { x: 1, y: 1 },
  { x: 0, y: 1 },
];

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function isFullFrameZone(zone) {
  const points = zone?.points;
  if (!Array.isArray(points) || points.length !== FULL_FRAME_POINTS.length) return false;
  return points.every((point, index) => {
    const corner = FULL_FRAME_POINTS[index];
    return Math.abs(point.x - corner.x) < 0.001 && Math.abs(point.y - corner.y) < 0.001;
  });
}

// Remember the shape a zone had before it was converted to full frame so the
// conversion can be undone in-session. Stored as non-enumerable properties so
// they never leak into the saved JSON payload (the backend rebuilds zones with
// a fixed key set anyway, so they can never persist). `_convertedSeq` is a
// monotonic sequence used by Ctrl+Z to undo the most recent conversion when
// several zones have one pending.
let shapeUndoSeq = 0;

function rememberZoneShape(zone, points) {
  Object.defineProperty(zone, '_previousPoints', {
    value: points.map((point) => ({ ...point })),
    enumerable: false,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(zone, '_convertedSeq', {
    value: ++shapeUndoSeq,
    enumerable: false,
    configurable: true,
    writable: true,
  });
}

function clearRememberedShape(zone) {
  delete zone._previousPoints;
  delete zone._convertedSeq;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function convertZoneToFullFrame(zone) {
  rememberZoneShape(zone, zone.points);
  zone.points = FULL_FRAME_POINTS.map((point) => ({ ...point }));
  normalizeZone(zone);
}

// Restore the shape a zone had before its most recent shape-replacing
// conversion. Returns true when a previous shape existed and was restored.
function undoZoneShape(zone) {
  const points = zone?._previousPoints;
  if (!Array.isArray(points) || points.length < 3) return false;
  zone.points = points.map((point) => ({ ...point }));
  clearRememberedShape(zone);
  normalizeZone(zone);
  return true;
}

// Shared by the Shape toggle's "Polygon" option and the per-zone Undo button:
// bring back the pre-conversion shape, or select the zone for reshaping when
// there was none (every zone already has editable corner points - it only
// changes shape once a corner is dragged or a vertex added).
function restorePreviousZoneShape(index) {
  const zones = cameraDetection().zones;
  const zone = zones[index];
  if (!zone || !undoZoneShape(zone)) return false;
  selectedZoneIndex = index;
  renderZones();
  refreshFrame();
  markZoneUnsaved();
  liveEls.status.textContent = 'Previous shape restored - click Save Zones to apply.';
  return true;
}

// Ctrl+Z support: undo the most recent shape-replacing conversion across all
// zones, in reverse conversion order. Returns true when something was undone.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function undoLastShapeConversion() {
  const zones = cameraDetection().zones;
  let targetIndex = -1;
  let latestSeq = 0;
  zones.forEach((zone, index) => {
    const seq = Number(zone?._convertedSeq) || 0;
    if (seq > latestSeq) {
      latestSeq = seq;
      targetIndex = index;
    }
  });
  if (targetIndex < 0) return false;
  return restorePreviousZoneShape(targetIndex);
}

function rectanglePoints(zone) {
  const x = clamp(Number(zone.x) || 0);
  const y = clamp(Number(zone.y) || 0);
  const width = clamp(Number(zone.width) || 0.01, 0.01, 1 - x);
  const height = clamp(Number(zone.height) || 0.01, 0.01, 1 - y);
  return [
    { x, y },
    { x: x + width, y },
    { x: x + width, y: y + height },
    { x, y: y + height },
  ];
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateZoneBounds(zone) {
  const points = zone.points || rectanglePoints(zone);
  const xs = points.map((point) => point.x);
  const ys = points.map((point) => point.y);
  const left = Math.min(...xs);
  const top = Math.min(...ys);
  const right = Math.max(...xs);
  const bottom = Math.max(...ys);
  zone.x = roundCoord(left);
  zone.y = roundCoord(top);
  zone.width = roundCoord(Math.max(0.01, right - left));
  zone.height = roundCoord(Math.max(0.01, bottom - top));
}
