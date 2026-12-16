// Canvas markup for the Zones page, split out of web/zones.js: everything
// that turns one zone into the elements on the frame overlay - its polygon
// and label, its corner and mid-edge handles, its ignore-area boxes, and the
// tripwire line with its direction arrow and endpoint handles.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_shapes.js and web/zone_canvas.js, and before web/zone_page_events.js
// (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly
// as before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// The hooks this markup builds (data-point-index, data-add-point,
// data-tripwire-end, data-zone-index, .zone-label, .monitor-zone-polygon) are
// the other half of the drag contract in web/zone_canvas.js. web/zone_list.js
// calls
// renderZoneBox and renderIgnoreAreaList when it renders the overlay and the
// zone list. A rename on either side silently stops dragging or drops the
// ignore-area chips instead of throwing, so
// tests/test_zone_canvas_selectors.test.js and
// tests/test_zone_ignore_areas_js.test.js pin both sides.
//
// Calls into web/zone_geometry.js (isFullFrameZone) and the page state in
// web/zone_editor_state.js (selectedZoneIndex, drawingMode) happen at render
// time, after both have loaded, so the load order above is enough.
// SVG arrow(s) drawn from the tripwire midpoint indicating the counting
// direction: one along the forward (right-hand) normal for 'forward', the
// reverse for 'backward', both for 'both'. Coordinates are in the 0..100
// viewBox space shared with the zone polygons.
function tripwireArrowMarkup(a, b, direction) {
  const normal = tripwireForwardNormal(a, b);
  if (!normal) return '';
  const mid = tripwireMidpoint(a, b);
  const mx = mid.x * 100;
  const my = mid.y * 100;
  const STEM = 9;
  const HEAD = 3.4;
  const round = (value) => Math.round(value * 100) / 100;
  const oneArrow = (sign) => {
    const dx = normal.x * sign;
    const dy = normal.y * sign;
    const tipX = mx + dx * STEM;
    const tipY = my + dy * STEM;
    // Splay the two head strokes along the arrow's perpendicular (the line
    // tangent), backed off from the tip along -direction.
    const px = -dy;
    const py = dx;
    const h1x = tipX - dx * HEAD + px * HEAD * 0.7;
    const h1y = tipY - dy * HEAD + py * HEAD * 0.7;
    const h2x = tipX - dx * HEAD - px * HEAD * 0.7;
    const h2y = tipY - dy * HEAD - py * HEAD * 0.7;
    return `<polyline points="${round(mx)},${round(my)} ${round(tipX)},${round(tipY)}"></polyline>`
      + `<polyline points="${round(h1x)},${round(h1y)} ${round(tipX)},${round(tipY)} ${round(h2x)},${round(h2y)}"></polyline>`;
  };
  if (direction === 'forward') return oneArrow(1);
  if (direction === 'backward') return oneArrow(-1);
  return oneArrow(1) + oneArrow(-1);
}

// The tripwire line, its direction arrow, and (when the zone is selected)
// draggable endpoint handles, layered over the zone polygon.
function renderTripwireOverlay(zone, index) {
  const wire = tripwireOf(zone);
  if (!wire || wire.enabled === false) return '';
  const a = tripwirePoint(wire.a);
  const b = tripwirePoint(wire.b);
  if (!a || !b) return '';
  const selected = index === selectedZoneIndex;
  const ax = a.x * 100;
  const ay = a.y * 100;
  const bx = b.x * 100;
  const by = b.y * 100;
  const handles = selected && !drawingMode ? (
    `<i class="zone-handle tripwire-handle" data-tripwire-index="${index}" data-tripwire-end="a" title="Drag to move the line start" style="left:${ax}%;top:${ay}%"></i>`
    + `<i class="zone-handle tripwire-handle" data-tripwire-index="${index}" data-tripwire-end="b" title="Drag to move the line end" style="left:${bx}%;top:${by}%"></i>`
  ) : '';
  return `
    <svg class="monitor-tripwire${selected ? ' selected' : ''}" data-zone-index="${index}" viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
      <line x1="${ax}" y1="${ay}" x2="${bx}" y2="${by}"></line>
      ${tripwireArrowMarkup(a, b, wire.direction || 'both')}
    </svg>
    ${handles}
  `;
}

// Ignore areas (added from AI Insights, app/ai_insights.py): inside one, the
// zone does not match its label. The server keeps them on every save; here
// they are drawn on the selected zone and can be removed. An area whose
// centre fell outside the zone after the zone was redrawn has no effect.
function zoneIgnoreAreas(zone) {
  return Array.isArray(zone.ignore_areas) ? zone.ignore_areas : [];
}

function pointInZone(zone, x, y) {
  const points = zone.points || [];
  let inside = false;
  for (let i = 0, j = points.length - 1; i < points.length; j = i, i += 1) {
    const a = points[i];
    const b = points[j];
    if ((a.y > y) !== (b.y > y) && x < ((b.x - a.x) * (y - a.y)) / (b.y - a.y) + a.x) inside = !inside;
  }
  return inside;
}

function ignoreAreaInZone(zone, area) {
  return pointInZone(zone, Number(area.x) + Number(area.width) / 2, Number(area.y) + Number(area.height) / 2);
}

function ignoreAreaName(area) {
  return titleCase(String(area.label || '').replace(/_/g, ' '));
}

// Drawn for every zone, shown only for the selected one (updateSelectionStyles).
function renderIgnoreAreaBoxes(zone, index) {
  const selected = index === selectedZoneIndex ? ' selected' : '';
  return zoneIgnoreAreas(zone).map((area) => {
    const stale = !ignoreAreaInZone(zone, area);
    const box = `left:${area.x * 100}%;top:${area.y * 100}%;width:${area.width * 100}%;height:${area.height * 100}%`;
    return `<span class="zone-ignore-area${stale ? ' is-stale' : ''}${selected}" data-zone-index="${index}" style="${box}" title="${escapeHtml(`${ignoreAreaName(area)} ignored here${stale ? ' (outside this area: no effect)' : ''}`)}"><span>${escapeHtml(ignoreAreaName(area))}</span></span>`;
  }).join('');
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderIgnoreAreaList(zone, index) {
  const areas = zoneIgnoreAreas(zone);
  if (!areas.length) return '';
  const chips = areas.map((area, areaIndex) => {
    const stale = !ignoreAreaInZone(zone, area);
    const name = escapeHtml(ignoreAreaName(area));
    return `<span class="chip zone-ignore-chip${stale ? ' is-stale' : ''}" title="${stale ? 'This spot is now outside the area, so it has no effect' : `${name} is not detected inside this spot`}">${name}${stale ? ' · outside area' : ''}<button type="button" data-remove-ignore-area="${index}:${areaIndex}" aria-label="Stop ignoring ${name} in this spot" title="Stop ignoring">×</button></span>`;
  }).join('');
  return `<div class="zone-ignore-areas"><span class="zone-ignore-title">Ignored Spots</span>${chips}</div>`;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function renderZoneBox(zone, index) {
  const selected = index === selectedZoneIndex ? ' selected' : '';
  const points = zone.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const labelPoint = { x: zone.x, y: zone.y };
  // Compact shape badge on the canvas label (hover shows the full name).
  // The third entry is the CSS suffix (.zone-shape-badge--<suffix>).
  const shapeBadge = isFullFrameZone(zone)
    ? ['Full', 'Full frame', 'full']
    : ['Poly', 'Polygon', 'poly'];
  const handles = zone.points.map((point, pointIndex) => (
    `<i class="zone-handle zone-point-handle" data-zone-index="${index}" data-point-index="${pointIndex}" style="left:${point.x * 100}%;top:${point.y * 100}%"></i>`
  )).join('');
  // Mid-edge '+' handles let an existing zone gain extra vertices (e.g. turn a
  // full-frame rectangle into a custom polygon). Only the selected zone shows
  // them so the canvas isn't littered with handles for every area.
  const addPointHandles = index === selectedZoneIndex && !drawingMode
    ? zone.points.map((point, pointIndex) => {
        const next = zone.points[(pointIndex + 1) % zone.points.length];
        const midX = (point.x + next.x) / 2;
        const midY = (point.y + next.y) / 2;
        return `<i class="zone-handle zone-add-point-handle" data-zone-index="${index}" data-add-point="${index}:${pointIndex}" title="Add a point" style="left:${midX * 100}%;top:${midY * 100}%"></i>`;
      }).join('')
    : '';
  return `
    <svg class="monitor-zone-polygon${selected}" data-zone-index="${index}" viewBox="0 0 100 100" preserveAspectRatio="none">
      <polygon data-zone-index="${index}" points="${points}"></polygon>
    </svg>
    <span class="zone-label${selected}" data-zone-index="${index}" style="left:${labelPoint.x * 100}%;top:${labelPoint.y * 100}%">
      <span class="zone-label-name">${escapeHtml(zone.name || `Zone ${index + 1}`)}</span>
      <i class="zone-shape-badge zone-shape-badge--${shapeBadge[2]}" title="${shapeBadge[1]} shape">${shapeBadge[0]}</i>
    </span>
    ${handles}
    ${addPointHandles}
    ${renderIgnoreAreaBoxes(zone, index)}
    ${renderTripwireOverlay(zone, index)}
  `;
}

// Update one area's overlay elements in place while it is dragged. Rebuilding
// the whole zone list, rule cards and every handle on each pointermove made
// dragging expensive on cameras with several areas. renderZones() still runs
// once on pointerup to reconcile the page.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_canvas.js
function updateZoneOverlayGeometry(zone, index) {
  const overlay = liveEls.zoneOverlay;
  if (!overlay) return;
  const points = zone.points.map((point) => `${point.x * 100},${point.y * 100}`).join(' ');
  const polygon = overlay.querySelector(`.monitor-zone-polygon[data-zone-index="${index}"] polygon`);
  if (polygon) polygon.setAttribute('points', points);
  const label = overlay.querySelector(`.zone-label[data-zone-index="${index}"]`);
  if (label) {
    label.style.left = `${zone.x * 100}%`;
    label.style.top = `${zone.y * 100}%`;
    const fullFrame = isFullFrameZone(zone);
    const badge = label.querySelector('.zone-shape-badge');
    if (badge) {
      badge.className = `zone-shape-badge zone-shape-badge--${fullFrame ? 'full' : 'poly'}`;
      badge.title = `${fullFrame ? 'Full frame' : 'Polygon'} shape`;
      badge.textContent = fullFrame ? 'Full' : 'Poly';
    }
  }
  zone.points.forEach((point, pointIndex) => {
    const handle = overlay.querySelector(`.zone-point-handle[data-zone-index="${index}"][data-point-index="${pointIndex}"]`);
    if (handle) {
      handle.style.left = `${point.x * 100}%`;
      handle.style.top = `${point.y * 100}%`;
    }
    const addHandle = overlay.querySelector(`[data-add-point="${index}:${pointIndex}"]`);
    if (addHandle) {
      const next = zone.points[(pointIndex + 1) % zone.points.length];
      addHandle.style.left = `${((point.x + next.x) / 2) * 100}%`;
      addHandle.style.top = `${((point.y + next.y) / 2) * 100}%`;
    }
  });
  const ignoreBoxes = overlay.querySelectorAll(`.zone-ignore-area[data-zone-index="${index}"]`);
  zoneIgnoreAreas(zone).forEach((area, areaIndex) => {
    const box = ignoreBoxes[areaIndex];
    if (!box) return;
    box.style.left = `${area.x * 100}%`;
    box.style.top = `${area.y * 100}%`;
    box.style.width = `${area.width * 100}%`;
    box.style.height = `${area.height * 100}%`;
    box.classList.toggle('is-stale', !ignoreAreaInZone(zone, area));
  });
  const wire = tripwireOf(zone);
  const wireSvg = overlay.querySelector(`.monitor-tripwire[data-zone-index="${index}"]`);
  let a = null;
  let b = null;
  if (!wire) {
    // Dragging the endpoints onto each other normalizes the tripwire away;
    // clear the stale line now instead of leaving it until pointerup.
    if (wireSvg) wireSvg.innerHTML = '';
  } else {
    a = tripwirePoint(wire.a);
    b = tripwirePoint(wire.b);
    if (wireSvg && a && b) {
      wireSvg.innerHTML = `<line x1="${a.x * 100}" y1="${a.y * 100}" x2="${b.x * 100}" y2="${b.y * 100}"></line>`
        + tripwireArrowMarkup(a, b, wire.direction || 'both');
    }
  }
  [['a', a], ['b', b]].forEach(([end, point]) => {
    const handle = overlay.querySelector(`.tripwire-handle[data-tripwire-index="${index}"][data-tripwire-end="${end}"]`);
    if (handle && point) {
      handle.style.left = `${point.x * 100}%`;
      handle.style.top = `${point.y * 100}%`;
    }
  });
}
