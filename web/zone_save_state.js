// The save and unsaved state for the Zones page, split out of web/zones.js:
// the dirty flag, the unsaved banner, the per-area Save reveal, and the
// busy state that disables every Save control while a save is in flight.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_field_bindings.js and before web/zone_list.js and
// web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page
// globals, exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// markZoneUnsaved runs from every editing script on the page, and only does
// the DOM work on the first call, so a burst of edits costs one status
// write. web/zone_page_events.js reads the flag for the beforeunload guard
// and for Ctrl/Cmd+S, and saveZones calls markZoneSaved and setZoneSaving
// around its request.

let hasUnsavedZoneChanges = false;

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function markZoneUnsaved() {
  if (hasUnsavedZoneChanges) return;
  hasUnsavedZoneChanges = true;
  const btn = document.getElementById('saveZonesBtnHeader');
  if (btn) btn.style.display = '';
  liveEls.status.textContent = 'Unsaved changes - click Save Zones to apply.';
  liveEls.status.classList.add('has-unsaved');
  // Reveal the per-area Save buttons while there is something to save.
  liveEls.zoneList?.classList.add('has-unsaved');
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function markZoneSaved() {
  hasUnsavedZoneChanges = false;
  const btn = document.getElementById('saveZonesBtnHeader');
  if (btn) btn.style.display = 'none';
  liveEls.status.classList.remove('has-unsaved');
  liveEls.zoneList?.classList.remove('has-unsaved');
}

// Disable every Save control (header button, the detection-scope Save Zones
// button, and each per-area Save button) while a save is in flight. Look the
// buttons up live from the DOM so a missing one is simply skipped instead of
// throwing.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function setZoneSaving(saving) {
  document.querySelectorAll('#saveZonesBtnHeader, #saveZonesBtn, [data-save-zone]').forEach((btn) => {
    btn.disabled = saving;
  });
}
