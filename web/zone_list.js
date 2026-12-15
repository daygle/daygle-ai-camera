// The zone list on the Zones page, split out of web/zones.js: for every
// area, the row with its name field, the Full frame/Polygon shape switch,
// the visibility toggle, the Remove and Save buttons, and its ignored-spot
// chips.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_canvas_markup.js and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It
// shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// The row markup is the other half of the wiring in web/zone_row_bindings.js:
// bindZoneControls finds the rows by data-select-zone, data-zone-name,
// data-zone-shape, data-undo-zone-shape, data-zone-enabled,
// data-delete-zone, data-save-zone and data-remove-ignore-area. A rename on
// either side drops the handler instead of throwing, so the page looks fine
// but the control stops working. live.js and zone_canvas.js call
// renderZones() after every change, so they too depend on this file loading
// on zones.html.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and live.js
function renderZones() {
  if (!selectedCamera) return;
  syncZoneOverlayToImage();
  const zones = cameraDetection().zones;
  zones.forEach(normalizeZone);
  liveEls.zoneOverlay.innerHTML = zones.map((zone, index) => (zone.enabled === false ? '' : renderZoneBox(zone, index))).join('');
  updateZonesStats();
  if (!zones.length) {
    liveEls.zoneList.innerHTML = '<div class="empty">No Zone Areas yet. Click "Draw polygon", place corner dots on the footage, then click the first dot to close the area - or add the whole frame at once.</div>';
    renderObjectDetectionRules();
    return;
  }
  liveEls.zoneList.innerHTML = zones.map((zone, index) => {
    const fullFrame = isFullFrameZone(zone);
    const zoneLabel = escapeHtml(zone.name || `Zone ${index + 1}`);
    const hasUndo = Boolean(zone._previousPoints);
    const polygonTitle = hasUndo
      ? 'Restore the shape from before the last conversion'
      : 'Custom shape - drag corner dots or click a mid-edge dot to add a point';
    const shapeOption = (mode, label, active, title) => `
      <button type="button" class="zone-shape-option${active ? ' is-active' : ''}" data-zone-shape="${index}" data-zone-shape-mode="${mode}" aria-pressed="${active}" title="${title}">${label}</button>`;
    return `
    <div class="item zone-row ${index === selectedZoneIndex ? 'selected' : ''}${zone.enabled === false ? ' disabled' : ''}" data-select-zone="${index}">
      <div class="zone-row-main">
        <div class="zone-name-field">
          ${ICONS.edit}
          <input data-zone-name="${index}" value="${zoneLabel}" placeholder="Zone name…" aria-label="Name for ${zoneLabel}" />
        </div>
        <div class="zone-shape-field">
          <div class="zone-shape-head">
            <span>Shape</span>
            ${hasUndo ? `<button type="button" class="zone-shape-undo" data-undo-zone-shape="${index}" title="Restore the shape this area had before its last conversion">${ICONS.undo}Undo</button>` : ''}
          </div>
          <div class="zone-shape-toggle" role="group" aria-label="Shape for ${zoneLabel}">
            ${shapeOption('full', 'Full frame', fullFrame, 'Cover the whole camera frame')}
            ${shapeOption('polygon', 'Polygon', !fullFrame, polygonTitle)}
          </div>
        </div>
        <div class="zone-visibility-field">
          <span>Visibility</span>
          <label class="toggle-control zone-visibility-toggle ${zone.enabled !== false ? 'is-shown' : 'is-hidden'}" title="${zone.enabled !== false ? 'Hide this area on the preview' : 'Show this area on the preview'}">
            <input type="checkbox" data-zone-enabled="${index}" ${zone.enabled !== false ? 'checked' : ''} aria-label="${zone.enabled !== false ? 'Hide' : 'Show'} ${zoneLabel} area" />
            <span>${zone.enabled !== false ? 'Shown' : 'Hidden'}</span>
          </label>
        </div>
        <div class="zone-row-actions">
          <button class="btn-danger zone-action-btn" type="button" data-delete-zone="${index}">${ICONS.remove}Remove</button>
          <button class="primary zone-action-save" type="button" data-save-zone="${index}" title="Save all zone changes">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.25" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M19 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h11l5 5v11a2 2 0 0 1-2 2z"/><path d="M17 21v-8H7v8"/><path d="M7 3v5h8"/></svg>
            Save
          </button>
        </div>
      </div>
      ${renderIgnoreAreaList(zone, index)}
    </div>
  `;
  }).join('');
  bindZoneControls(zones);
  renderObjectDetectionRules();
}
