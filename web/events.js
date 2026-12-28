// events.js - Dedicated Events page (the single activity feed).
// Loaded by events.html only. Shows GRANULAR detection events (one row per
// occurrence) from /api/events, filtered through the filter bar shared with
// /recordings and /snapshots (web/library_filters.js): keyword search, time
// range, type, camera, label, face, alerted-only and sort. An alert is just a property of an event (whether a
// notification fired), surfaced as an indicator on the row - there is no
// separate alerts page. Each row links to the recording it belongs to, and a
// recording spans many events (event.recording_id).
//
// isSoundLabel, GENERIC_TRIGGER_LABELS, detectionPill, motionPill, formatDate,
// timeAgo, escapeHtml, cameraLabel and api() are all provided by
// web/utils.js; createLibraryFilters by web/library_filters.js.

const els = {
  eventFeed: document.getElementById('eventFeed'),
  filterMount: document.getElementById('eventFilters'),
  statMotionEvents: document.getElementById('statMotionEvents'),
  statObjectEvents: document.getElementById('statObjectEvents'),
  statSoundEvents: document.getElementById('statSoundEvents'),
};

let allEvents = [];
// The shared filter bar; created on DOMContentLoaded.
let filters = null;

// The type pill (object / motion / sound) is a classification the client
// derives from each event's detections, so it filters the loaded rows here;
// every other filter is applied by /api/events.
function activeType() {
  return filters ? filters.query().type : 'all';
}

// ─── Server-side pagination ─────────────────────────────────────────────────
// The list STREAMS: the first server page paints immediately, further pages
// arrive when the user asks ("Load more") or scrolls near the bottom
// (sentinel), so a huge history is never fetched wholesale before the first
// rows are on screen. allEvents holds only the pages loaded so far - the
// type pills, the stat cards and the column sorts all describe that loaded
// set, and the result count says when more is available.
const EVENTS_PAGE_SIZE = 200;
let eventsPager = null;
// Each loadEvents() supersedes the previous one: a late page from an old
// session must not land in the new list (or paint into the new table).
let eventsLoadSession = 0;
let eventsMoreLoading = false;
// True while the incremental renderer has FINISHED painting the current
// table. A streamed page can only be appended to a <tbody> whose previous
// render completed; anything else repaints the whole loaded set instead.
let eventsRowsReady = false;
// A clip still being written has no playable media yet. As on the recordings
// page, the Play action stays disabled ("Preparing...") until the file lands;
// reloading the page or changing a filter picks up newly ready clips.
// (The 3s auto-refresh that used to re-query the feed while a clip was
// preparing was removed along with the recordings page's: it rebuilt the
// whole list and reset streamed pages while the user was reading.)

// Click-to-sort column headers re-order the currently loaded list
// client-side. `null` means the server order (newest first) applies;
// clicking a column cycles asc → desc → back to the default. The sort
// survives filter changes and the reload they trigger (the new list is
// simply re-sorted by the same key). Mirrors /recordings.
let eventsSortState = null;

function eventSortValue(event, key) {
  switch (key) {
    case 'type': {
      const kind = eventKind(event);
      if (kind === 'sound') return 2;
      return kind === 'motion' ? 1 : 0;
    }
    case 'camera': return String(eventCameraLabel(event) || '').toLowerCase();
    case 'detections': {
      if (eventKind(event) === 'motion') return 0;
      // Count distinct concrete labels (mirrors the recordings page's
      // per-clip detection summary) so duplicate rows of the same object
      // don't inflate the key.
      return new Set(concreteLabels(event)).size;
    }
    case 'when': return Date.parse(event.created_at) || 0;
    default: return 0;
  }
}

function compareEvents(left, right) {
  if (!eventsSortState) return 0;
  const leftValue = eventSortValue(left, eventsSortState.key);
  const rightValue = eventSortValue(right, eventsSortState.key);
  let result;
  if (typeof leftValue === 'number' && typeof rightValue === 'number') {
    result = leftValue - rightValue;
  } else {
    result = String(leftValue).localeCompare(String(rightValue), undefined, { numeric: true, sensitivity: 'base' });
  }
  return eventsSortState.dir === 'asc' ? result : -result;
}

function renderSortHeader(label, key) {
  const active = eventsSortState && eventsSortState.key === key;
  const ariaSort = active ? (eventsSortState.dir === 'asc' ? 'ascending' : 'descending') : 'none';
  const glyph = active ? (eventsSortState.dir === 'asc' ? '▲' : '▼') : '⇅';
  const cls = active ? 'table-sort-btn is-active' : 'table-sort-btn';
  return `<th scope="col" aria-sort="${ariaSort}"><button type="button" class="${cls}" data-sort-key="${key}" aria-label="Sort by ${label}">${label}<span class="table-sort-glyph" aria-hidden="true">${glyph}</span></button></th>`;
}

function bindSortHeaders() {
  document.querySelectorAll('#eventFeed [data-sort-key]').forEach((button) => {
    button.addEventListener('click', () => {
      const key = button.dataset.sortKey;
      if (eventsSortState && eventsSortState.key === key) {
        eventsSortState = eventsSortState.dir === 'asc'
          ? { key, dir: 'desc' }
          : null;
      } else {
        // Date columns read newest-first by default so a single click lands on
        // the familiar order; every other column starts ascending.
        eventsSortState = { key, dir: key === 'when' ? 'desc' : 'asc' };
      }
      renderList();
    });
  });
}

// ─── Event classification ───────────────────────────────────────────────────
// Mirrors the recordings page: sound events come from the sound
// detector; motion-only events carry no concrete object label; everything else
// is an object event.
function concreteLabels(event) {
  return (event.detections || [])
    .map((d) => String(d && d.label || '').trim().toLowerCase())
    .filter((label) => label && !GENERIC_TRIGGER_LABELS.has(label));
}

function eventIsSound(event) {
  if (!event) return false;
  if (String(event.source || '').toLowerCase() === 'sound') return true;
  if (event.metadata && event.metadata.source === 'sound-detection') return true;
  if ((event.detections || []).some((d) => isSoundLabel(d && d.label))) return true;
  return isSoundLabel(event.metadata && event.metadata.label);
}

function eventIsMotionOnly(event) {
  if (!event || eventIsSound(event)) return false;
  const detections = event.detections || [];
  if (!detections.length) return false;
  return concreteLabels(event).length === 0
    && detections.some((d) => String(d && d.label || '').trim().toLowerCase() === 'motion');
}

function eventKind(event) {
  if (eventIsSound(event)) return 'sound';
  if (eventIsMotionOnly(event)) return 'motion';
  return 'object';
}

// ─── Row rendering ──────────────────────────────────────────────────────────
// The Type cell shows the category pill (Object / Motion / Sound Event) with
// the alert indicator beside it, and the event id underneath - the concrete
// labels live in the Detections column as pills, so the ref line stays short.
function eventPills(event) {
  const kind = eventKind(event);
  if (kind === 'sound') {
    const meta = event.metadata || {};
    const soundDetections = (event.detections || []).filter((d) => isSoundLabel(d && d.label));
    if (soundDetections.length) {
      return soundDetections.map((d) => detectionPill(d.label, d.confidence, true)).join('');
    }
    const label = meta.class_label || meta.label;
    const conf = typeof meta.confidence === 'number' ? meta.confidence : null;
    return label ? detectionPill(label, conf, true) : '';
  }
  if (kind === 'motion') {
    const strongest = (event.detections || [])
      .filter((d) => String(d && d.label || '').toLowerCase() === 'motion')
      .reduce((best, d) => (d && d.confidence > (best ? best.confidence : -1) ? d : best), null);
    return motionPill(strongest ? strongest.confidence : null, motionFractionOf(event.detections));
  }
  const detections = event.detections || [];
  const objectDetections = detections
    .filter((d) => d && d.label && !GENERIC_TRIGGER_LABELS.has(String(d.label).trim().toLowerCase()));
  const motionDetections = detections
    .filter((d) => String(d && d.label || '').trim().toLowerCase() === 'motion');
  const strongestMotion = motionDetections.reduce(
    (best, d) => (d && Number(d.confidence) > (best ? Number(best.confidence) : -1) ? d : best),
    null,
  );
  const motionBadge = motionDetections.length ? motionPill(strongestMotion?.confidence ?? null, motionFractionOf(motionDetections)) : '';
  return `${motionBadge}${objectDetections.map((d) => detectionPill(d.label, d.confidence) + aiDetectionMark(d) + (d.still_alert ? stillAlertBadge(d.still_alert_minutes) : '')).join('')}`
    || '<span class="muted">No detections</span>';
}

function eventCameraLabel(event) {
  const meta = event.metadata || {};
  return cameraLabel(meta.camera_name, meta.camera_id) || event.source || 'unknown';
}

// AI alert verification verdict (see app/ai_verification.py): "Filtered"
// when the vision model found no real object (the notification may have been
// stopped), "Verified" when it confirmed every checked label, and
// "Unverified" when the alert went out without a verdict (the model was
// unsure, unreachable, slow or skipped for a backlog), so a model that has
// stopped answering is visible here rather than only in the AI Log. The
// reasons sit in an info bubble beside the badge: a hover-only title never
// shows on a phone, and the bubble opens on tap and keyboard focus too.
function aiVerdictText(label, value) {
  const name = String(label).replace(/_/g, ' ');
  let verdict = value.error ? `error (${value.error})`
    : value.unsure ? 'unsure'
      : value.present === false ? 'not present'
        : value.present ? 'confirmed' : 'unchecked';
  if (value.reason && !value.error) verdict += ` - ${value.reason}`;
  if (value.instead) verdict += `; looks like ${/^[aeiou]/i.test(value.instead) ? 'an' : 'a'} ${value.instead}`;
  return `${name}: ${verdict}`;
}

function aiVerificationInfo(record) {
  if (!record || typeof record !== 'object') return null;
  const details = Object.entries(record.labels || {}).map(([label, value]) => aiVerdictText(label, value || {})).join('. ');
  if (record.status === 'confirmed') {
    return { kind: 'verified', text: 'Verified', summary: 'The AI model confirmed this alert.', details };
  }
  if (record.status === 'filtered') {
    // A filtered event can still notify when another of its alerts passed.
    const summary = record.delivered === false
      ? 'Notification not sent: the AI model judged this a false alarm.'
      : 'The AI model rejected part of this alert; the rest was still sent.';
    return { kind: 'filtered', text: 'Filtered', summary, details };
  }
  if (['unsure', 'error', 'skipped'].includes(record.status)) {
    // An alert raised only for the model to confirm (an object the detector
    // read as another label) is held back, not sent, without a yes.
    if (record.delivered === false) {
      return {
        kind: 'unverified', text: 'Unverified',
        summary: 'Notification not sent: the AI model has to confirm this object and could not.',
        details,
      };
    }
    const summary = record.status === 'unsure'
      ? 'The AI model could not tell from the snapshot, so the alert was sent.'
      : record.status === 'skipped'
        ? `Sent without AI verification${record.reason ? `: ${String(record.reason).replace(/[.\s]+$/, '')}` : ''}.`
        : 'The AI model could not check this alert, so it was sent unverified.';
    return { kind: 'unverified', text: 'Unverified', summary, details };
  }
  return null;
}

// A plain "Verified" repeats what the ✓ after each object already says, so
// it is left out when every object carries the AI's ✓ (or 🔄). Filtered and
// Unverified always show: they explain what happened to the notification.
function aiVerificationBadge(event) {
  const info = aiVerificationInfo((event.metadata || {}).ai_verification);
  if (!info) return '';
  if (info.kind === 'verified') {
    const objects = (event.detections || []).filter((d) => d && d.label && d.label !== 'motion');
    if (objects.length && objects.every((d) => d.ai_status === 'confirmed' || d.ai_status === 'reclassified')) return '';
  }
  const tip = escapeHtml(`${info.summary}${info.details ? ` ${info.details}.` : ''}`.replace(/\.\.$/, '.'));
  return `<span class="detection detection-ai-${info.kind}">🤖 ${info.text}</span>`
    + `<span class="info-tip ai-verdict-tip" data-tip="${tip}" title="${tip}" tabindex="0" role="note" aria-label="AI verification: ${tip}"></span>`;
}

// An alert row is written when a rule matches; AI verification may then stop
// the notification, which the Filtered badge beside it explains.
function alertBadgeTitle(event) {
  const record = (event.metadata || {}).ai_verification;
  return record && record.delivered === false
    ? 'An alert rule matched, but AI verification stopped the notification'
    : 'An alert notification was fired for this event';
}

// The clip this event links to, as /api/events describes it: the row links to
// event.recording_id, and event.recordings carries that clip's media_ready flag
// - the same flag the recordings page disables its Play button on. A payload
// without the list reads as ready, so a playable clip is never disabled.
function eventRecording(event) {
  if (event.recording_id == null || !Array.isArray(event.recordings)) return null;
  return event.recordings.find(
    (recording) => recording && String(recording.id) === String(event.recording_id),
  ) || null;
}

function eventRecordingPreparing(event) {
  const recording = eventRecording(event);
  return Boolean(recording && recording.media_ready === false);
}

function renderEventRow(event) {
  const created = event.created_at || '';
  const camera = eventCameraLabel(event);
  const kind = eventKind(event);
  const typeClass = kind === 'sound' ? 'activity-item-sound'
    : kind === 'motion' ? 'activity-item-motion'
    : 'activity-item-event';
  const typeLabel = kind === 'sound' ? 'Sound Event'
    : kind === 'motion' ? 'Motion Event'
    : 'Object Event';
  const alerted = Boolean(event.alert);
  const alertBadge = alerted
    ? `<span class="detection detection-alert" title="${alertBadgeTitle(event)}">🔔 Alert</span>`
    : '';
  const aiBadge = aiVerificationBadge(event);
  const falsePositive = eventFalsePositive(event);
  // AI tags join the detection pills in one row, so they read as a trailing
  // label on the event. The model's plain-English write-up for the same
  // record (app/ai_verification.py) rides along as an info-tip bubble: it is
  // a full sentence, and rendering it inline stretched every row of the feed.
  const description = (event.metadata || {}).ai_description || {};
  const aiTags = aiTagPills(description.tags);
  const aiTip = aiDescriptionTip(description.text);
  // Then up to two more actions: open the annotated snapshot (green detection
  // boxes, as in alert emails) and/or open the recording the event belongs to.
  // Distinct colours (green = snapshot, violet = recording) keep the two
  // destinations readable at a glance.
  const actions = [];
  // The false-positive mark comes first. Signed-in users can mark an object
  // event a false positive (or say it was real); motion and sound events have
  // no object to judge.
  if (kind === 'object') actions.push(falsePositiveButton('event', event.id, Boolean(falsePositive), { iconOnly: true }));
  if (event.has_snapshot) {
    actions.push(`<a class="secondary activity-item-action activity-item-action-icon activity-item-action-snapshot" href="/api/events/${encodeURIComponent(event.id)}/snapshot" target="_blank" rel="noopener" title="Snapshot" aria-label="Open snapshot for event ${escapeHtml(String(event.id))}"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2" ry="2"/><circle cx="8.5" cy="8.5" r="1.5"/><path d="M21 15l-5-5L5 21"/></svg></a>`);
  }
  if (event.recording_id != null) {
    // A clip still being written cannot play yet, so the row shows the same
    // disabled "Preparing..." action the recordings page uses instead of a link
    // that would land on a recording which is not ready.
    actions.push(eventRecordingPreparing(event)
      ? '<button class="secondary activity-item-action activity-item-action-icon" disabled title="Preparing..." aria-label="Preparing recording"><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg></button>'
      : `<a class="secondary activity-item-action activity-item-action-icon activity-item-action-play" href="/recordings/${encodeURIComponent(event.recording_id)}" title="Play" aria-label="Open recording for event ${escapeHtml(String(event.id))}"><svg width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><polygon points="6 4 20 12 6 20 6 4"/></svg></a>`);
  }
  const recordingAction = actions.filter(Boolean).length ? actions.join('') : '<span class="muted">-</span>';
  return `
    <tr class="activity-table-row ${typeClass}" data-event-row="${escapeHtml(String(event.id))}">
      <td class="activity-cell-type"><div class="activity-item-type-row"><span class="activity-item-type">${escapeHtml(typeLabel)}</span>${alertBadge}${aiBadge}${falsePositiveBadge(falsePositive)}</div><span class="activity-cell-ref">Event #${escapeHtml(String(event.id))}</span></td>
      <td class="activity-cell-camera">${escapeHtml(camera)}</td>
      <td class="activity-cell-detections"><div class="activity-item-badges">${eventPills(event)}${aiTags}${aiTip}</div></td>
      <td class="activity-cell-when">
        <div class="activity-item-when">
          <div class="activity-item-when-relative">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></svg>
            <span>${escapeHtml(timeAgo(created))}</span>
          </div>
          <span class="activity-item-when-absolute">${escapeHtml(formatDate(created))}</span>
        </div>
      </td>
      <td class="activity-cell-actions"><div class="cell-actions">${recordingAction}</div></td>
    </tr>
  `;
}

function visibleEvents() {
  const type = activeType();
  if (type === 'all') return allEvents;
  return allEvents.filter((event) => eventKind(event) === type);
}

function renderStats() {
  let object = 0;
  let motion = 0;
  let sound = 0;
  for (const event of allEvents) {
    const kind = eventKind(event);
    if (kind === 'sound') sound += 1;
    else if (kind === 'motion') motion += 1;
    else if (kind === 'object') object += 1;
  }
  if (els.statMotionEvents) els.statMotionEvents.textContent = String(motion);
  if (els.statObjectEvents) els.statObjectEvents.textContent = String(object);
  if (els.statSoundEvents) els.statSoundEvents.textContent = String(sound);
}

// The status line counts the LOADED rows and says when the history has more,
// so a count on a partially-streamed list never reads as the full history.
function updateEventListStatus() {
  if (!filters) return;
  const events = visibleEvents();
  const more = Boolean(eventsPager && !eventsPager.done);
  if (!events.length) {
    filters.setCount(more ? 'More events available' : '0 events');
    return;
  }
  filters.setCount(`${events.length} event${events.length === 1 ? '' : 's'}${more ? ' loaded · more available' : ''}`);
}

function renderListFooter() {
  if (!eventsPager || eventsPager.done) return '';
  return `
    <div class="list-load-more" id="event-feed-more">
      <button type="button" class="secondary list-load-more-btn" id="event-feed-more-btn">Load More</button>
      <span class="muted">Older events load as you scroll.</span>
    </div>`;
}

function wireLoadMore() {
  const button = document.getElementById('event-feed-more-btn');
  // The footer button survives streamed appends, so bind its click handler
  // once instead of stacking a new listener on every appended page.
  if (button && !button.dataset.daygleBound) {
    button.dataset.daygleBound = '1';
    button.addEventListener('click', () => loadMoreEvents());
  }
  const sentinel = document.getElementById('event-feed-more');
  setLoadMoreSentinel('events', (eventsPager && !eventsPager.done) ? sentinel : null, loadMoreEvents);
}

// Append one streamed page's visible rows to the painted table. Falls back to
// a full repaint when appending is unsafe: a custom column sort must re-order
// the whole loaded set, the empty state has no <tbody>, and a half-painted
// render would lose its unpainted rows to a superseding append.
function appendEventRows(rows) {
  const tbody = document.getElementById('event-feed-rows');
  if (!tbody || !eventsRowsReady || eventsSortState) {
    renderList();
    return;
  }
  eventsRowsReady = false;
  renderIncrementally(tbody, rows, renderEventRow, {
    append: true,
    onComplete: () => {
      eventsRowsReady = true;
      observeMediaLifecycle(els.eventFeed);
    },
  });
  wireLoadMore();
}

async function loadMoreEvents() {
  if (!eventsPager || eventsPager.done || eventsMoreLoading) return;
  eventsMoreLoading = true;
  const session = eventsLoadSession;
  try {
    const page = await eventsPager.loadPage();
    if (session !== eventsLoadSession) return;
    allEvents = allEvents.concat(page.items);
    renderStats();
    const type = activeType();
    appendEventRows(page.items.filter(
      (event) => type === 'all' || eventKind(event) === type,
    ));
    updateEventListStatus();
  } catch (_err) {
    if (session !== eventsLoadSession) return;
    if (typeof showToast === 'function') showToast('Failed to load more events.', true);
  } finally {
    eventsMoreLoading = false;
  }
}

function renderList() {
  const events = visibleEvents();
  updateEventListStatus();
  if (!els.eventFeed) return;
  if (!events.length) {
    releaseMediaLifecycle(els.eventFeed);
    els.eventFeed.innerHTML = `
      <div class="activity-empty-state">
        <div class="activity-empty-icon" aria-hidden="true">
          <svg width="40" height="40" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="m19 9-5 5-4-4-3 3"/></svg>
        </div>
        <h2>No Events Match the Current Filters</h2>
        <p class="muted">Try a wider time range, clearing a filter, or wait for a new detection.</p>
      </div>${renderListFooter()}`;
    eventsRowsReady = false;
    wireLoadMore();
    return;
  }
  const ordered = eventsSortState
    ? events.slice().sort(compareEvents)
    : events;
  // Item 15: rows are painted incrementally (first screenful synchronous, the
  // rest across frames) so a wide time range with thousands of events does not
  // block the main thread. The table chrome and its sortable headers render
  // immediately and are bound outside the incremental region.
  releaseMediaLifecycle(els.eventFeed);
  els.eventFeed.innerHTML =
    '<div class="cameras-table-wrap"><table class="rule-table activity-table">' +
    '<thead><tr>' +
      renderSortHeader('Type', 'type') +
      renderSortHeader('Camera', 'camera') +
      renderSortHeader('Detections', 'detections') +
      renderSortHeader('When', 'when') +
      '<th class="cell-center" scope="col">Actions</th>' +
    '</tr></thead>' +
    '<tbody id="event-feed-rows"></tbody>' +
    '</table></div>' +
    renderListFooter();
  const rows = document.getElementById('event-feed-rows');
  eventsRowsReady = false;
  renderIncrementally(rows, ordered, renderEventRow, {
    onComplete: () => {
      eventsRowsReady = true;
      observeMediaLifecycle(els.eventFeed);
    },
  });
  bindSortHeaders();
  wireLoadMore();
}

// ─── Plain-English (AI) search ──────────────────────────────────────────────
// The bar's Ask AI button searches the AI event descriptions
// (GET /api/event-search). Results replace the feed until any filter changes,
// which reloads the normal list.
function describeInterpretation(interp, count) {
  if (!interp) return '';
  const parts = [];
  if (interp.terms && interp.terms.length) {
    parts.push(interp.terms.map((group) => group.join(' / ')).join(' + '));
  }
  if (interp.camera) parts.push(`on ${interp.camera}`);
  const fmt = (iso) => (iso ? formatDate(iso) : '');
  if (interp.since || interp.until) {
    parts.push(interp.since && interp.until ? `${fmt(interp.since)} - ${fmt(interp.until)}`
      : interp.since ? `since ${fmt(interp.since)}` : `until ${fmt(interp.until)}`);
  }
  const how = interp.interpreted_by === 'model' ? 'AI-interpreted' : 'keyword';
  const relaxed = interp.relaxed ? ' No event matched everything, so these match any of the terms.' : '';
  return `AI search: ${count} result${count === 1 ? '' : 's'} (${how}: ${parts.join(', ') || 'any described event'}).${relaxed} Change any filter to return to the full feed.`;
}

async function runEventSearch(query) {
  if (!els.eventFeed) return;
  eventsLoadSession += 1;
  const session = eventsLoadSession;
  releaseMediaLifecycle(els.eventFeed);
  els.eventFeed.innerHTML = '<p class="muted">Searching…</p>';
  filters?.setNote('Searching event descriptions…');
  setLoadMoreSentinel('events', null, loadMoreEvents);
  eventsPager = null;
  let searchFailed = false;
  try {
    const result = await api(`/api/event-search?q=${encodeURIComponent(query)}`);
    if (session !== eventsLoadSession) return;
    allEvents = result.items || [];
    filters?.setNote(describeInterpretation(result.interpretation, allEvents.length));
  } catch (error) {
    if (session !== eventsLoadSession) return;
    allEvents = [];
    searchFailed = true;
    filters?.setNote(`AI search failed: ${error.message}`);
  }
  renderStats();
  if (searchFailed) {
    releaseMediaLifecycle(els.eventFeed);
    els.eventFeed.innerHTML = '<p class="muted empty-state">Could not search event descriptions. Check the AI settings or try again.</p>';
    updateEventListStatus();
    return;
  }
  if (!allEvents.length) {
    releaseMediaLifecycle(els.eventFeed);
    els.eventFeed.innerHTML = '<p class="muted empty-state">No described events matched. Only events described by the AI model are searchable this way; turn on Alert Events or Other Events descriptions under Intelligence → AI, or describe past events there. The Search button matches labels, cameras, zones and faces on every event.</p>';
    updateEventListStatus();
    return;
  }
  renderList();
}

// The /api/events query for the bar's current state. The type pill is left
// out on purpose: it is applied client-side by visibleEvents().
function eventsQueryString(query) {
  const params = new URLSearchParams();
  if (query.since) params.set('since', query.since);
  if (query.until) params.set('until', query.until);
  if (query.q) params.set('q', query.q);
  if (query.camera_id) params.set('camera_id', query.camera_id);
  if (query.label) params.set('label', query.label);
  if (query.face) params.set('face', query.face);
  if (query.alerted_only) params.set('alerted_only', 'true');
  if (query.ai_check) params.set('ai_check', query.ai_check);
  if (query.false_positive) params.set('false_positive', query.false_positive);
  if (query.sort && query.sort !== 'newest') params.set('sort', query.sort);
  return params.toString();
}

async function loadEvents() {
  filters?.setNote('');
  if (els.eventFeed) {
    releaseMediaLifecycle(els.eventFeed);
    els.eventFeed.innerHTML = '<p class="muted">Loading events…</p>';
  }
  // Restore scroll after the full re-render below (renderList() replaces
  // innerHTML and resets scroll to the top).
  let scrollTop = 0;
  if (els.eventFeed && typeof els.eventFeed.getBoundingClientRect === 'function') {
    const wrap = els.eventFeed.closest('.cameras-table-wrap');
    if (wrap) scrollTop = wrap.scrollTop;
  }
  eventsLoadSession += 1;
  const session = eventsLoadSession;
  const query = eventsQueryString(filters ? filters.query() : libraryDefaultQuery());
  // One page first: the list paints off the first response and streams the
  // rest on demand instead of awaiting the whole history.
  eventsPager = createCursorPager(`/api/events${query ? `?${query}` : ''}`, EVENTS_PAGE_SIZE);
  allEvents = [];
  try {
    const page = await eventsPager.loadPage();
    if (session !== eventsLoadSession) return;
    allEvents = page.items;
  } catch (_err) {
    if (session !== eventsLoadSession) return;
    allEvents = [];
    // The failed stream must not leave the old sentinel wired to a dead pager.
    setLoadMoreSentinel('events', null, loadMoreEvents);
    if (els.eventFeed) {
      releaseMediaLifecycle(els.eventFeed);
      els.eventFeed.innerHTML = '<p class="muted empty-state">Could not load events.</p>';
    }
    if (typeof showToast === 'function') showToast('Failed to load events.', true);
    return;
  }
  if (session !== eventsLoadSession) return;
  renderStats();
  renderList();
  // Restore the vertical scroll the user had before the refresh.
  if (els.eventFeed && typeof els.eventFeed.getBoundingClientRect === 'function') {
    const wrap = els.eventFeed.closest('.cameras-table-wrap');
    if (wrap) wrap.scrollTop = scrollTop;
  }
}

// Re-render the custom-range time pickers when Profile > Time Format changes
// in another tab, and the rows so their timestamps follow the new format.
window.daygleDatePrefsChanged = function daygleDatePrefsChanged() {
  filters?.refreshTimePickers();
  if (allEvents.length) renderList();
};

document.addEventListener('DOMContentLoaded', async () => {
  // Await the shared /api/auth/me so the False Positive button only renders
  // for admins (the backend enforces this either way).
  await window.daygleAuthReady;
  if (!els.filterMount) return;
  filters = createLibraryFilters({
    mount: els.filterMount,
    kind: 'events',
    noun: 'events',
    types: ['all', 'object', 'motion', 'sound'],
    searchPlaceholder: 'Search events: person, driveway, red car, a face name, #event ID…',
    showAiCheck: true,
    showFalsePositive: true,
    onAiSearch: runEventSearch,
    onChange: (_query, reason) => {
      // The type pill only re-filters what is loaded; everything else is a
      // server-side filter and reloads the list.
      if (reason === 'type' && eventsPager) renderList();
      else loadEvents();
    },
  });
  // A marked row is patched in place, so the list keeps its scroll and pages.
  bindFalsePositiveButtons(els.eventFeed, (_kind, id, _value, response) => {
    const event = allEvents.find((item) => String(item.id) === String(id));
    if (!event) return;
    Object.assign(event, response || {});
    const row = els.eventFeed.querySelector(`[data-event-row="${CSS.escape(String(id))}"]`);
    if (row) row.outerHTML = renderEventRow(event);
  });
  loadEvents();
});
