// The save path for the Zones page, split out of web/zones.js: the rule key
// lookup every rule binder uses, and the save request itself.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_save_state.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// parseZoneRuleKey reads "zone:rule" and returns the live rule, so a binder
// never holds a stale copy. saveZones normalizes every zone, PUTs the camera,
// reloads the list and reports the result in the status line; a 401 redirect
// skips the UI updates. web/zone_page_events.js wires the Save buttons and
// web/zone_row_bindings.js the per-area one; both call it.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function parseZoneRuleKey(value) {
  const [zoneIndex, ruleIndex] = String(value).split(':').map((part) => Number.parseInt(part, 10));
  return { zoneIndex, ruleIndex, rule: cameraDetection().zones[zoneIndex]?.object_rules?.[ruleIndex] };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
async function saveZones() {
  try {
    setZoneSaving(true);
    cameraDetection().zones.forEach(normalizeZone);
    await api(`/api/cameras/${encodeURIComponent(selectedCamera.id)}`, { method: 'PUT', body: JSON.stringify(selectedCamera) });
    const payload = await api('/api/cameras');
    const cameraId = selectedCamera.id;
    cameras = payload.cameras || [];
    setSelectedCamera(cameraId);
    markZoneSaved();
    liveEls.status.textContent = 'Zones saved successfully.';
    window.showToast?.('Zones saved successfully.');
    await refreshDetectionStatus();
  } catch (error) {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    liveEls.status.textContent = error.message;
    window.showToast?.(error.message, true);
  } finally {
    setZoneSaving(false);
  }
}
