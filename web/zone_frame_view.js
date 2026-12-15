// The camera-frame and overlay view helpers for the Zones page, split out of
// web/zones.js: the visible image rectangle inside the frame (letterboxing
// included), the overlay position and size, the area counter beside the zone
// list, and the selected-row and selected-shape classes.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_geometry.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// syncZoneOverlayToImage and updateZonesStats run on every render (from
// web/zone_list.js), on window resize and after a camera refresh in web/live.js.
// updateSelectionStyles runs from the zone row bindings in
// web/zone_row_bindings.js. The helpers read liveEls at call time only, so the
// load order does not matter for them.

function visibleImageRect() {
  const frameRect = liveEls.frame.getBoundingClientRect();
  const naturalWidth = liveEls.frame.naturalWidth || selectedCamera?.width || 16;
  const naturalHeight = liveEls.frame.naturalHeight || selectedCamera?.height || 9;
  const imageRatio = naturalWidth / naturalHeight;
  const frameRatio = frameRect.width / frameRect.height;
  let width = frameRect.width;
  let height = frameRect.height;
  let left = frameRect.left;
  let top = frameRect.top;
  if (frameRatio > imageRatio) {
    width = height * imageRatio;
    left += (frameRect.width - width) / 2;
  } else {
    height = width / imageRatio;
    top += (frameRect.height - height) / 2;
  }
  return { left, top, width, height };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function syncZoneOverlayToImage() {
  if (!liveEls.zoneOverlay || !liveEls.frameWrap || !liveEls.frame) return;
  const wrapRect = liveEls.frameWrap.getBoundingClientRect();
  const imageRect = visibleImageRect();
  liveEls.zoneOverlay.style.left = `${imageRect.left - wrapRect.left}px`;
  liveEls.zoneOverlay.style.top = `${imageRect.top - wrapRect.top}px`;
  liveEls.zoneOverlay.style.width = `${imageRect.width}px`;
  liveEls.zoneOverlay.style.height = `${imageRect.height}px`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateZonesStats() {
  if (!selectedCamera) return;
  const detection = cameraDetection();
  const zones = detection.zones || [];
  // The "N areas" label beside the zone list is the only counter the page has;
  // the old stat cards (zone count, rule count, camera name) are gone from
  // zones.html, so their lookups were dead hooks writing nowhere.
  const zonesListCount = document.getElementById('zonesListCount');
  if (zonesListCount) {
    zonesListCount.textContent = `${zones.length} area${zones.length === 1 ? '' : 's'}`;
  }
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function updateSelectionStyles() {
  liveEls.zoneOverlay?.querySelectorAll('.monitor-zone-polygon, .zone-label, .zone-ignore-area').forEach((element) => {
    element.classList.toggle('selected', Number(element.dataset.zoneIndex) === selectedZoneIndex);
  });
  liveEls.zoneList?.querySelectorAll('[data-select-zone]').forEach((row) => {
    row.classList.toggle('selected', Number(row.dataset.selectZone) === selectedZoneIndex);
  });
}
