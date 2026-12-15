// The event wiring for the zone rows on the Zones page, split out of
// web/zones.js: the name field, the enabled checkbox, the ignore area
// remove buttons, the per-area Save button, the full frame and polygon
// shape switch, Undo, Delete, and the row click that selects an area.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rules_panel.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// bindZoneControls runs after every render of the zone rows: web/zone_list.js
// calls it right after it writes the rows into the page. It only wires nodes it
// finds, so calling it twice on one render is safe, and the handlers read the
// zone array at click time.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindZoneControls(zones) {
  document.querySelectorAll('[data-zone-name]').forEach((input) => {
    input.addEventListener('focus', () => { selectedZoneIndex = Number(input.dataset.zoneName); updateSelectionStyles(); });
    input.addEventListener('input', () => {
      const index = Number(input.dataset.zoneName);
      zones[index].name = input.value;
      const label = liveEls.zoneOverlay.querySelector(`.zone-label[data-zone-index="${index}"]`);
      const nameSpan = label?.querySelector('.zone-label-name');
      if (nameSpan) nameSpan.textContent = input.value || `Zone ${index + 1}`;
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-enabled]').forEach((checkbox) => {
    checkbox.addEventListener('change', () => {
      const index = Number(checkbox.dataset.zoneEnabled);
      selectedZoneIndex = index;
      zones[index].enabled = checkbox.checked;
      renderZones();
      refreshFrame();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-remove-ignore-area]').forEach((button) => {
    button.addEventListener('click', (event) => {
      event.stopPropagation();
      const [zoneIndex, areaIndex] = button.dataset.removeIgnoreArea.split(':').map(Number);
      const areas = zoneIgnoreAreas(zones[zoneIndex]);
      areas.splice(areaIndex, 1);
      if (!areas.length) delete zones[zoneIndex].ignore_areas;
      selectedZoneIndex = zoneIndex;
      renderZones();
      markZoneUnsaved();
    });
  });
  // Per-area Save: same operation as the footer/header Save buttons - the whole
  // camera's zone config is persisted at once.
  document.querySelectorAll('[data-save-zone]').forEach((button) => {
    button.addEventListener('click', () => saveZones());
  });
  // Switch an existing zone between the full frame and a custom polygon shape.
  // Converting to full frame applies immediately with NO confirm dialog: the
  // previous shape is remembered first, so the Undo button and the Polygon
  // option can always bring it back. "Softer" selections just ready the zone
  // for reshaping, which every zone supports via its corner dots and mid-edge
  // + handles.
  document.querySelectorAll('[data-zone-shape]').forEach((button) => {
    button.addEventListener('click', () => {
      const index = Number(button.dataset.zoneShape);
      const zone = zones[index];
      if (!zone) return;
      const mode = button.dataset.zoneShapeMode;
      if (mode === 'full' && !isFullFrameZone(zone)) {
        convertZoneToFullFrame(zone);
        selectedZoneIndex = index;
        renderZones();
        refreshFrame();
        markZoneUnsaved();
        liveEls.status.textContent = 'Zone converted to full frame - click Save Zones to apply.';
      } else if (mode === 'polygon' && isFullFrameZone(zone)) {
        // Restore the pre-conversion shape when one is remembered, otherwise
        // just select the zone so its reshape handles appear.
        if (!restorePreviousZoneShape(index)) {
          selectedZoneIndex = index;
          renderZones();
          liveEls.status.textContent = 'Drag a corner dot or click a mid-edge "+" to reshape this zone.';
        }
      }
    });
  });
  document.querySelectorAll('[data-undo-zone-shape]').forEach((button) => {
    button.addEventListener('click', () => {
      restorePreviousZoneShape(Number(button.dataset.undoZoneShape));
    });
  });
  document.querySelectorAll('[data-delete-zone]').forEach((button) => {
    button.addEventListener('click', () => {
      const index = Number(button.dataset.deleteZone);
      const zone = zones[index];
      const ruleCount = Array.isArray(zone?.object_rules) ? zone.object_rules.length : 0;
      const label = escapeHtml(zone?.name || `Zone ${index + 1}`);
      const ruleHint = ruleCount
        ? ` This zone has ${ruleCount} object rule${ruleCount === 1 ? '' : 's'} that will also be deleted.`
        : '';
      if (!window.confirm(`Delete the ${label} area?${ruleHint}`)) return;
      zones.splice(index, 1);
      selectedZoneIndex = null;
      renderZones();
      refreshFrame();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-select-zone]').forEach((row) => {
    row.addEventListener('click', (event) => {
      if (event.target.closest('input, select, button')) return;
      selectedZoneIndex = Number(row.dataset.selectZone);
      renderZones();
    });
  });
}
