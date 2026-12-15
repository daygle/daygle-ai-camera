// The page-level wiring for the Zones page, split out of web/zones.js: the
// two Save buttons, the overlay sync on resize, the Escape, Ctrl/Cmd+S and
// Ctrl/Cmd+Z shortcuts, and the guard that warns about unsaved changes.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads last on the page, after
// every other zone script (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs), and only registers listeners. It shares
// its names through the page globals, exactly as before the split, and adds
// no new ones.
//
// Every listener reads the page globals at event time: saveZones (the save
// path) sends the request, syncZoneOverlayToImage and renderDraftPolygon
// redraw the overlay, hasUnsavedZoneChanges gates Ctrl/Cmd+S and the unload
// prompt, and undoLastShapeConversion backs Ctrl/Cmd+Z. Escape only leaves
// drawing mode, so a half-drawn polygon is dropped without a save.

document.getElementById('saveZonesBtnHeader')?.addEventListener('click', saveZones);
document.getElementById('saveZonesBtn')?.addEventListener('click', saveZones);

window.addEventListener('resize', syncZoneOverlayToImage);

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && drawingMode) {
    drawingMode = false;
    draftPolygon = null;
    setAddZoneLabel('Draw Polygon');
    renderDraftPolygon();
  }
});

window.addEventListener('beforeunload', (event) => {
  if (!hasUnsavedZoneChanges) return;
  event.preventDefault();
  event.returnValue = '';
});

document.addEventListener('keydown', (event) => {
  if ((event.ctrlKey || event.metaKey) && event.key === 's') {
    event.preventDefault();
    if (hasUnsavedZoneChanges) saveZones();
  }
});

// Ctrl/Cmd+Z undoes the most recent shape conversion (full frame / rectangle).
// Inside an editable field it is left to the browser so typing can be undone.
document.addEventListener('keydown', (event) => {
  if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
  if (String(event.key).toLowerCase() !== 'z') return;
  const target = event.target;
  if (target && typeof target.closest === 'function' && target.closest('input, textarea, select, [contenteditable]')) return;
  if (undoLastShapeConversion()) event.preventDefault();
});
