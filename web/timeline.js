const els = {
  cameraSelect: document.getElementById('timelineCameraSelect'),
  timelineDate: document.getElementById('timelineDate'),
  fromTime: null, // populated by renderTimelineTimeSelects() below
  toTime: null,   // populated by renderTimelineTimeSelects() below
  // Mount for the filter bar shared with /events, /recordings and /snapshots.
  filterMount: document.getElementById('timelineFilters'),
  timelineLoadBtn: document.getElementById('timelineLoadBtn'),
  // The timeline visualisation now renders into four parallel cards
  // (Objects + Motion + Sounds + Continuous). Their per-card DOM refs live on TIMELINE_CARDS
  // (populated by initTimelineCards() further down) so a single render
  // call can fan out to both tracks without scattering element IDs
  // through this map. Segment clicks also stream through document-level
  // delegation so we don't keep a hand-bound listener per card.
  // timelineLegend is intentionally NOT exposed here any more: after the
  // two-card split the page dropped both the #timelineLegend element and
  // per-card renderCardKey()
  // driven by the shared partitionRecordingsForKeys() helper.
  clipPlayer: document.getElementById('clipPlayer'),
  clipOverlay: document.getElementById('clipOverlay'),
  clipOverlayToggle: document.getElementById('clipOverlayToggle'),
  recordingDetails: document.getElementById('recordingDetails'),
  clipPlayerCard: document.getElementById('clipPlayerCard'),
  clipPlayerTitle: document.getElementById('clipPlayerTitle'),
  clipPlayerClose: document.getElementById('clipPlayerClose'),
  videoModalDownload: document.getElementById('videoModalDownload'),
  videoModalSubtitle: document.getElementById('videoModalSubtitle'),
  clipTimeline: document.getElementById('clipTimeline'),
  clipTimelineBar: document.getElementById('clipTimelineBar'),
  clipTimelineLegend: document.getElementById('clipTimelineLegend'),
  timelineNowBtn: document.getElementById('timelineNowBtn'),
  // Stats
  statClips: document.getElementById('statClips'),
  statClipsSub: document.getElementById('statClipsSub'),
  statCoverage: document.getElementById('statCoverage'),
  statTriggers: document.getElementById('statTriggers'),
  statCamera: document.getElementById('statCamera'),
  statCameraSub: document.getElementById('statCameraSub'),
};

// ── Filter state & pickers ────────────────────────────────────────────────
// The From/To mounts in the Timeline Controls form render through the shared
// `renderTimeSelect` / `setTimeSelectValue` pair (web/utils.js) so the time
// pickers follow the user's Profile > Time Format choice (12h + AM/PM vs.
// 24h), matching /recordings, /sounds and /zones. Re-rendered on init, on
// the "Now" shortcut, on URL deep-link, and whenever the cross-tab prefs
// hook fires so a profile change instantly swaps the picker style without
// a manual refresh.
const TIMELINE_FILTER_TIME_FROM_DEFAULT = '00:00';
// Minute resolution is 5 minutes (shared with /recordings, /sounds and
// /zones), so 23:55 is the latest value the picker offers. It stands for the
// end of the day: see getTimeRangeConfig().
const TIMELINE_FILTER_TIME_TO_DEFAULT = '23:55';

function renderTimelineTimeSelect(mountId, defaultValue) {
  const mount = document.getElementById(mountId);
  if (!mount) return null;
  const role = mount.dataset.timeRole || '';
  mount.innerHTML = renderTimeSelect(defaultValue, 'data-timeline-time-role', role);
  return mount.querySelector('.time-select-wrap');
}

function renderTimelineTimeSelects() {
  els.fromTime = renderTimelineTimeSelect('timelineFromTimeMount', TIMELINE_FILTER_TIME_FROM_DEFAULT);
  els.toTime = renderTimelineTimeSelect('timelineToTimeMount', TIMELINE_FILTER_TIME_TO_DEFAULT);
}

renderTimelineTimeSelects();

// ── Three-card timeline ──────────────────────────────────────────────────
// /timeline now renders three parallel cards: an Objects track, a
// motion-only track, and a Sounds track. All cards share the same Camera /
// Day / Filter / From / To selectors above so they always represent the
// same selected day in sync, and the page-level API call
// (/api/recordings/timeline) returns the union of both. initTimelineCards()
// binds each card's hours/grid/rows/status/statusChip to its data-*
// attributes once at script load so renderTimelineForCard() can write into
// one card without the other knowing about it.
const TIMELINE_CARDS = [
  { kind: 'object', root: null, hours: null, grid: null, rows: null, status: null, statusChip: null, key: null },
  { kind: 'motion', root: null, hours: null, grid: null, rows: null, status: null, statusChip: null, key: null },
  { kind: 'sound',  root: null, hours: null, grid: null, rows: null, status: null, statusChip: null, key: null },
  { kind: 'continuous', root: null, hours: null, grid: null, rows: null, status: null, statusChip: null, key: null },
];

function initTimelineCards() {
  TIMELINE_CARDS.forEach((card) => {
    const root = document.querySelector(`[data-timeline-card="${card.kind}"]`);
    if (!root) return;
    card.root = root;
    card.hours = root.querySelector('[data-timeline-card-hours]');
    card.grid = root.querySelector('[data-timeline-card-grid]');
    card.rows = root.querySelector('[data-timeline-card-rows]');
    card.status = root.querySelector('[data-timeline-card-status]');
    card.statusChip = root.querySelector('[data-timeline-card-status-chip]');
    card.key = root.querySelector('[data-timeline-card-key]');
  });
}

initTimelineCards();
// Enter in the day picker must not submit the form and reload the page.
document.getElementById('timelineFilterForm').addEventListener('submit', (event) => event.preventDefault());

// CSRF token and current user live on window.daygleAuth (loaded by
// web/utils.js) and are populated by each page's loadAuth() via
// setApiAuth(...). Page-local state below is timeline-specific.
const state = {
  payload: null,
  activeRecordingId: null,
};

let configuredLabels = null;
let activeRecording = null;

// TIMELINE_OVERLAY_TOGGLE_KEY (alongside RECORDINGS_OVERLAY_TOGGLE_KEY from
// recordings.js and LIVE_AI_TRACK_KEY from live.js) now lives in
// web/utils.js - exposed on window.daygleUi and visible as bare constants.
// Kept deliberately independent of RECORDINGS_OVERLAY_TOGGLE_KEY so toggling
// the overlay on /recordings doesn't flip the same preference on /timeline.
// On by default; users can turn it off per-browser via the toggle.
let overlayEnabled = true;
let overlayRafId = null;
let overlayVfcHandle = null;
let overlayResizeObserver;

const DAY_SECONDS = 24 * 60 * 60;
const TIMELINE_ROW_HEIGHT = 42;

function parseTimeInput(value, fallback) {
  if (!value) return fallback;
  const parts = value.split(':');
  const h = parseInt(parts[0], 10) || 0;
  const m = parseInt(parts[1], 10) || 0;
  return h * 3600 + m * 60;
}

function getTimeRangeConfig() {
  // Read via timeSelectValue() so the values reflect the hour+minute(/AM/PM)
  // the user sees in the picker rather than the browser-native
  // `<input type="time">` element which rendered in the viewer's locale
  // (often 12-hour even when 24h is preferred).
  const fromSeconds = parseTimeInput(timeSelectValue(els.fromTime) || TIMELINE_FILTER_TIME_FROM_DEFAULT, 0);
  const toValue = timeSelectValue(els.toTime) || TIMELINE_FILTER_TIME_TO_DEFAULT;
  // Taken literally, 23:55 would hide the last five minutes of every day.
  const toRaw = toValue === TIMELINE_FILTER_TIME_TO_DEFAULT ? DAY_SECONDS : parseTimeInput(toValue, DAY_SECONDS);
  const toSeconds = Math.min(toRaw <= fromSeconds ? fromSeconds + 3600 : toRaw, DAY_SECONDS);
  const totalSeconds = toSeconds - fromSeconds;
  const totalHours = totalSeconds / 3600;
  let tickIntervalSeconds;
  if (totalHours <= 1) tickIntervalSeconds = 900;
  else if (totalHours <= 2) tickIntervalSeconds = 1800;
  else if (totalHours <= 6) tickIntervalSeconds = 3600;
  else if (totalHours <= 12) tickIntervalSeconds = 7200;
  else tickIntervalSeconds = 10800;
  return { fromSeconds, toSeconds, totalSeconds, tickIntervalSeconds };
}

const SEGMENT_COLORS = [
  '#47d6ff',
  '#49e6a3',
  '#fbbf24',
  '#fb7185',
  '#38bdf8',
  '#f97316',
  '#a78bfa',
  '#22c55e',
  '#f43f5e',
  '#14b8a6',
];

// Generic trigger labels are shared with the rest of the app via
// web/utils.js (loaded before this script). The bare name
// `GENERIC_TRIGGER_LABELS` resolves to the same set the recordings list,
// the dashboard activity feed and the playback modal use so the
// motion-vs-object boundary lives in one place.

// DETECTION_EYE_ICON, SOUND_CLASS_IDS, isSoundLabel and detectionPill() all
// live in web/utils.js now (loaded before this script). Existing call sites
// call detectionPill() directly with the same (label, confidence, isSound)
// signature.

function filterByConfiguredLabels(detections) {
  if (!configuredLabels) return detections;
  return detections.filter((d) => {
    const label = String(d.label || '').trim().toLowerCase();
    return configuredLabels.has(label) || (configuredLabels.has('motion') && label === 'motion');
  });
}

function detectionAnchorSeconds(recording) {
  const startedAt = Date.parse(recording?.started_at || '');
  const eventAt = Date.parse(recording?.event?.created_at || '');
  if (!Number.isFinite(startedAt) || !Number.isFinite(eventAt)) return null;
  const seconds = (eventAt - startedAt) / 1000;
  return Number.isFinite(seconds) ? Math.max(0, seconds) : null;
}

function shouldRenderOverlayForTime(recording, playerTimeSeconds) {
  const anchorSeconds = detectionAnchorSeconds(recording);
  if (anchorSeconds === null) return true;
  return playerTimeSeconds >= anchorSeconds;
}

function clearClipOverlay() {
  if (!els.clipOverlay) return;
  const context = els.clipOverlay.getContext('2d');
  if (!context) return;
  context.setTransform(1, 0, 0, 1, 0, 0);
  context.clearRect(0, 0, els.clipOverlay.width, els.clipOverlay.height);
}

function recordingTrack() {
  return Array.isArray(activeRecording?.track) && activeRecording.track.length ? activeRecording.track : null;
}

function overlayShouldAnimate() {
  return overlayEnabled;
}

function startOverlayRaf() {
  const video = els.clipPlayer;
  if (!video) return;
  // Uses requestVideoFrameCallback for frame-accurate sync with the video
  // decoder. `mediaTime` is the PTS of the frame currently presented; do not
  // add a speculative one-frame lead here. A lead can make a moving object
  // appear ahead of the footage, while the actual compositor delay is already
  // represented by the callback timing. Falls back to currentTime when VFC is
  // unavailable (older browsers).
  const useVfc = typeof video.requestVideoFrameCallback === 'function';

  function onVfcFrame(now, metadata) {
    if (!els.clipPlayer || els.clipPlayer.paused || !overlayShouldAnimate()) {
      overlayRafId = null;
      overlayVfcHandle = null;
      return;
    }
    const mediaTime = metadata && typeof metadata.mediaTime === 'number' ? metadata.mediaTime : null;
    drawClipOverlay(mediaTime);
    overlayVfcHandle = video.requestVideoFrameCallback(onVfcFrame);
  }

  function onRafFrame() {
    if (!els.clipPlayer || els.clipPlayer.paused || !overlayShouldAnimate()) {
      overlayRafId = null;
      return;
    }
    drawClipOverlay();
    overlayRafId = requestAnimationFrame(onRafFrame);
  }

  if (useVfc) {
    if (overlayVfcHandle !== null) return; // already running
    overlayVfcHandle = video.requestVideoFrameCallback(onVfcFrame);
  } else {
    if (overlayRafId !== null) return; // already running
    overlayRafId = requestAnimationFrame(onRafFrame);
  }
}

function stopOverlayRaf() {
  if (overlayVfcHandle !== null && els.clipPlayer && typeof els.clipPlayer.cancelVideoFrameCallback === 'function') {
    els.clipPlayer.cancelVideoFrameCallback(overlayVfcHandle);
    overlayVfcHandle = null;
  }
  if (overlayRafId !== null) {
    cancelAnimationFrame(overlayRafId);
    overlayRafId = null;
  }
}

function drawClipOverlay(vfcMediaTime) {
  if (!els.clipOverlay || !els.clipPlayer) return;
  if (!overlayEnabled) {
    clearClipOverlay();
    return;
  }
  resizeOverlayCanvas(els.clipOverlay, els.clipPlayer);
  const context = els.clipOverlay.getContext('2d');
  if (!context) return;
  context.setTransform(1, 0, 0, 1, 0, 0);
  context.clearRect(0, 0, els.clipOverlay.width, els.clipOverlay.height);

  // Use the VFC-provided mediaTime (exact PTS of the displayed frame). When
  // VFC is unavailable, currentTime is the closest equivalent. Avoid adding a
  // synthetic frame duration: it shifts every moving box ahead of the footage.
  const playerTime = typeof vfcMediaTime === 'number' && Number.isFinite(vfcMediaTime)
    ? vfcMediaTime
    : Number(els.clipPlayer.currentTime || 0);

  // The saved detection track replays the boxes the live monitor computed
  // while the clip recorded, so playback never runs inference. Clips without
  // a track fall back to the event's static boxes.
  const track = recordingTrack();
  if (track && track.some((sample) => Array.isArray(sample?.detections) && sample.detections.length)) {
    const tracked = filterObjectPriorityDetections(
      filterByConfiguredLabels(sampleTrackAtTime(track, playerTime)),
    );
    if (tracked.length) drawDetectionBoxesOnCanvas(els.clipOverlay, tracked, els.clipPlayer);
    return;
  }

  // Static event boxes describe the trigger moment, which sits after the
  // clip's pre-roll; drawing them from time 0 puts a frozen box over footage
  // recorded before the detection existed.
  if (!shouldRenderOverlayForTime(activeRecording, playerTime)) return;
  const allEventDetections = Array.isArray(activeRecording?.detections) ? activeRecording.detections : [];
  const hasSpecificEvent = allEventDetections.some((d) => !GENERIC_TRIGGER_LABELS.has(String(d.label || '').toLowerCase()));
  const eventDetections = filterObjectPriorityDetections(filterByConfiguredLabels(
    hasSpecificEvent
      ? allEventDetections.filter((d) => !GENERIC_TRIGGER_LABELS.has(String(d.label || '').toLowerCase()))
      : allEventDetections
  ));
  if (!eventDetections.length) return;
  drawDetectionBoxesOnCanvas(els.clipOverlay, eventDetections, els.clipPlayer);
}

// Clip segment timeline: see web/clip_timeline.js (loaded before this script).

// api() is provided by web/utils.js (loaded before this script) - it reads
// the CSRF token from window.daygleAuth.csrfToken and handles 401 redirects
// so every page shares identical auth and error semantics.

function formatClock(seconds) {
  return formatUserClock(seconds);
}

function formatDuration(seconds) {
  const totalSeconds = Math.max(0, Math.round(Number(seconds || 0)));
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const remainder = totalSeconds % 60;
  if (hours) return `${hours}h ${minutes}m ${remainder}s`;
  if (minutes) return `${minutes}m ${remainder}s`;
  return `${remainder}s`;
}

function recordingDetectionLabels(recording) {
  const labels = new Set((recording.detections || [])
    .filter((d) => {
      const label = String(d.label || '').trim().toLowerCase();
      if (!label) return false;
      if (!configuredLabels) return true;
      return configuredLabels.has(label) && Number(d.confidence || 0) >= (configuredLabels.get(label) ?? 0);
    })
    .map((d) => String(d.label || '').trim().toLowerCase()));
  const triggerLabel = recordingTriggerLabel(recording);
  if (triggerLabel && (!configuredLabels || configuredLabels.has(triggerLabel))) labels.add(triggerLabel);

  const uniqueLabels = Array.from(labels);
  const specificLabels = uniqueLabels.filter((label) => !GENERIC_TRIGGER_LABELS.has(label));
  return specificLabels.length ? specificLabels : uniqueLabels;
}

function recordingTypeLabel(recording) {
  if (isSoundRecording(recording)) {
    const meta = recording.event?.metadata || {};
    return meta.class_label || titleCase((meta.label || recording.trigger_label || 'sound').replace(/_/g, ' '));
  }
  const triggerType = recordingTriggerType(recording);
  const triggerLabel = recordingTriggerLabel(recording);
  const detectionLabels = recordingDetectionLabels(recording);

  if (triggerType === 'motion' || triggerType === 'alert' || triggerType === 'human' || triggerType === 'object') {
    // Prefer concrete object labels for timeline chips/segments, fall back to generic motion.
    if (triggerLabel && !GENERIC_TRIGGER_LABELS.has(triggerLabel)) return triggerLabel;
    const firstSpecificDetection = detectionLabels.find((label) => !GENERIC_TRIGGER_LABELS.has(label));
    if (firstSpecificDetection) return firstSpecificDetection;
    return 'motion';
  }
  if (triggerType === 'continuous' || triggerType === 'none' || triggerType === 'off') {
    return triggerType;
  }
  if (triggerLabel && !GENERIC_TRIGGER_LABELS.has(triggerLabel)) return triggerLabel;
  return triggerLabel || triggerType;
}

function recordingColorKey(recording) {
  // Sound segments derive their colour from the actual sound class label
  // (Dog Bark, Car Alarm, Siren, ...) rather than a single reserved token -
  // this way the per-card Sound key and the day-track both show distinct
  // hues per sound class instead of every sound clip flattening onto one
  // purple. Falls back to the legacy reserved '__sound__' token (still
  // rendered as purple by colorForKey) when the recording's metadata
  // carries no class label - rare continuous-recording edge case.
  if (isSoundRecording(recording)) {
    const meta = recording.event?.metadata || {};
    const label = String(meta.class_label || '').trim().toLowerCase();
    return label || '__sound__';
  }
  // Motion-only clips keep the reserved teal accent regardless of palette
  // hash - every motion segment + chip uses the same fixed hue so the
  // motion chip in the per-card key instantly matches every motion
  // segment on the track.
  if (isMotionOnlyRecording(recording)) return '__motion__';
  // Always-on capture segments keep a reserved slate accent (matching the
  // Recordings list "Continuous" chip) so every continuous segment + its
  // per-card key chip share one fixed hue instead of hashing per label.
  if (isContinuousOnlyRecording(recording)) return '__continuous__';
  // Object clips and sound-class carrying object recordings (e.g. an
  // object source whose primary label is a sound class like Dog Bark)
  // both return the lowercased label verbatim so colorForKey routes them
  // through the SEGMENT_COLORS hash. The Dog-Bark-on-object-source
  // refinement from the earlier regression still keeps the chip in the
  // Sounds group via partitionRecordingsForKeys(); ONLY its colour key
  // is per-class here.
  const typeLabel = recordingTypeLabel(recording).toLowerCase();
  if (isSoundLabel(typeLabel)) return typeLabel;
  return typeLabel;
}

function recordingTriggerSummary(recording) {
  // Trigger summary shows the detected labels only - the confidence
  // percentages are intentionally omitted on the timeline page; users
  // review exact confidence in the detail pills below the player instead.
  const labelSummary = recordingDetectionSummary(recording)
    .filter((d) => d.confidence > 0 && !d.object)
    .map((d) => titleCase(d.label))
    .join(' / ');
  if (labelSummary) return labelSummary;
  if (isSoundRecording(recording)) {
    return `🔊 ${recordingTypeLabel(recording)}`;
  }
  const triggerType = recordingTriggerType(recording);
  const triggerLabel = recordingTriggerLabel(recording);
  const typeLabel = recordingTypeLabel(recording);
  if (!triggerLabel || triggerLabel === triggerType || triggerLabel === typeLabel) {
    return typeLabel;
  }
  if (triggerType === 'human' || triggerType === 'alert' || triggerType === 'motion') {
    return `${typeLabel} · motion`;
  }
  return `${typeLabel} · detected ${triggerLabel}`;
}

function recordingFilterTokens(recording) {
  const tokens = new Set([recordingTypeLabel(recording).toLowerCase()]);
  const triggerType = recordingTriggerType(recording);
  if (triggerType) tokens.add(triggerType);
  const triggerLabel = recordingTriggerLabel(recording);
  if (triggerLabel) tokens.add(triggerLabel);
  recordingDetectionLabels(recording).forEach((label) => tokens.add(label));
  return tokens;
}

// ── Filters (shared filter bar) ──────────────────────────────────────────
// The Timeline loads one camera's whole day, so the shared bar
// (web/library_filters.js) filters that loaded day here in the browser. The
// bar's own time range, camera and sort are switched off: the Timeline's
// camera, day and From/To pickers stay in charge of the window.
let filters = null;

function timelineQuery() {
  return filters ? filters.query() : libraryDefaultQuery();
}

function timelineFiltersActive(query = timelineQuery()) {
  return Boolean(query.q || query.type !== 'all' || query.label || query.ai_tag || query.face || query.alerted_only);
}

function recordingKind(recording) {
  if (isSoundRecording(recording)) return 'sound';
  if (isMotionOnlyRecording(recording)) return 'motion';
  if (isContinuousOnlyRecording(recording)) return 'continuous';
  return 'object';
}

// Everything a keyword can match on a clip, mirroring the server-side search
// on the list pages: camera, trigger, detection/AI labels, zones, and the
// linked events' camera name, sound class, AI write-up and tags, and faces.
function recordingSearchText(recording) {
  const parts = [recording.camera_id, cameraLabel(recording), recording.trigger_label, ...(recording.labels || []), ...(recording.ai_labels || [])];
  (recording.detections || []).forEach((d) => parts.push(d?.label, d?.zone_name));
  [recording.event, ...(recording.events || [])].forEach((event) => {
    const meta = event?.metadata || {};
    parts.push(meta.camera_name, meta.label, meta.class_label, meta.ai_description?.text, ...(meta.ai_description?.tags || []));
    (meta.face_identities?.people || []).forEach((person) => parts.push(person?.name));
    (event?.detections || []).forEach((d) => parts.push(d?.label, d?.zone_name));
  });
  return parts.filter(Boolean).join(' ').toLowerCase();
}

// The clip's own id or a linked event's, as the pages show it: 117582 or
// #117582. Exact, like the server-side search on the list pages.
function recordingHasId(recording, word) {
  const id = /^#?(\d+)$/.exec(word)?.[1];
  if (!id) return false;
  return [recording.id, recording.event_id, recording.event?.id, ...(recording.events || []).map((event) => event?.id)]
    .some((value) => value != null && Number(value) === Number(id));
}

// The operator's object groups (the Objects page), each with its members, as
// sent with the loaded day.
let timelineLabelGroups = {};

function recordingHasLabel(recording, label) {
  if (label.startsWith(LIBRARY_GROUP_PREFIX)) {
    const members = timelineLabelGroups[label.slice(LIBRARY_GROUP_PREFIX.length)];
    return Array.isArray(members) && members.some((member) => recordingHasLabel(recording, member));
  }
  if (label === 'motion') return !isSoundRecording(recording) && isMotionOnlyRecording(recording);
  if (recordingFilterTokens(recording).has(label)) return true;
  return (recording.labels || []).some((value) => String(value || '').trim().toLowerCase() === label);
}

// The tags the AI model gave a clip, by the same rule as the list pages: its
// own AI labels and every linked event's, including one that names an object
// the detector found too.
function recordingAiTags(recording) {
  const tags = [...(recording.ai_labels || [])];
  [recording.event, ...(recording.events || [])].forEach((event) => tags.push(...(event?.metadata?.ai_description?.tags || [])));
  return new Set(tags.map((tag) => String(tag || '').trim().toLowerCase()).filter(Boolean));
}

function matchesTimelineFilters(recording, query) {
  if (query.type && query.type !== 'all' && recordingKind(recording) !== query.type
    // A clip a sound started can hold an object too, as on the Recordings page.
    && !(query.type === 'object' && isSoundRecording(recording) && recordingObjectLabels(recording).length)) return false;
  if (query.label && !recordingHasLabel(recording, query.label)) return false;
  if (query.ai_tag && !recordingAiTags(recording).has(query.ai_tag)) return false;
  if (query.face && !matchesFaceFilter(collectRecordingFaceIdentities(recording), query.face)) return false;
  if (query.alerted_only && !recording.alerted) return false;
  if (query.q) {
    // Every word must match, as on the list pages.
    const text = recordingSearchText(recording);
    if (!query.q.toLowerCase().split(/\s+/).filter(Boolean).every((word) => text.includes(word) || recordingHasId(recording, word))) return false;
  }
  return true;
}

// Detected, group, AI Tag and Face options for the loaded day (the list pages ask
// /api/library/facets; the Timeline already holds every clip of the day).
function timelineFacets(recordings) {
  const labels = new Map();
  const aiTags = new Map();
  const people = new Map();
  let unknown = 0;
  recordings.forEach((recording) => {
    const detected = new Set(recordingDetectionLabels(recording).concat(recording.labels || [])
      .map((label) => String(label || '').trim().toLowerCase())
      .filter((label) => label && !GENERIC_TRIGGER_LABELS.has(label)));
    detected.forEach((label) => {
      const entry = labels.get(label) || { value: label, count: 0 };
      entry.count += 1;
      labels.set(label, entry);
    });
    recordingAiTags(recording).forEach((tag) => aiTags.set(tag, (aiTags.get(tag) || 0) + 1));
    const faces = collectRecordingFaceIdentities(recording);
    if (faces.unknown > 0) unknown += 1;
    faces.people.forEach((person, key) => {
      const entry = people.get(key) || { value: key, name: person.name, count: 0 };
      entry.count += 1;
      people.set(key, entry);
    });
  });
  return {
    labels: Array.from(labels.values()),
    groups: Object.keys(timelineLabelGroups).sort()
      .map((value) => ({ value, count: recordings.filter((recording) => recordingHasLabel(recording, LIBRARY_GROUP_PREFIX + value)).length }))
      .filter((group) => group.count),
    ai_tags: Array.from(aiTags, ([value, count]) => ({ value, count })).sort((a, b) => a.value.localeCompare(b.value)),
    faces: { people: Array.from(people.values()).sort((a, b) => a.name.localeCompare(b.name)), unknown },
  };
}

// Old deep links used ?filter=<type or label>; map them onto the bar's
// ?type= / ?label= before it reads the URL.
function migrateLegacyFilterParam() {
  const params = new URLSearchParams(window.location.search);
  const legacy = String(params.get('filter') || '').trim().toLowerCase();
  if (!legacy) return;
  params.delete('filter');
  const types = { __sound__: 'sound', __object__: 'object', __continuous__: 'continuous', motion: 'motion' };
  if (types[legacy]) params.set('type', types[legacy]);
  else params.set('label', legacy);
  const query = params.toString();
  window.history.replaceState({}, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
}

// Kept page-local (not hoisted to utils.js): utils.js exports a shared
// cameraLabel() with a different signature, and timeline.js loads after it, so
// this definition overrides the shared one on this page only. Everything else
// on the page keeps calling the shared helper through utils' export object.
function cameraLabel(recording) {
  const metadata = recording?.event?.metadata || {};
  return metadata.camera_name || recording.camera_id || recording.source || 'unknown';
}

function colorForKey(key) {
  if (key === '__sound__') return '#a855f7';
  if (key === '__motion__') return '#2dd4bf';
  if (key === '__continuous__') return '#94a3b8';
  const normalized = String(key || 'motion').trim().toLowerCase() || 'motion';
  let hash = 0;
  for (let index = 0; index < normalized.length; index += 1) {
    hash = ((hash << 5) - hash) + normalized.charCodeAt(index);
    hash |= 0;
  }
  return SEGMENT_COLORS[Math.abs(hash) % SEGMENT_COLORS.length];
}

// Single source of truth for sound palette resolution - the day-track
// segment writer (colorForRecording) and the per-card key chip writer
// (partitionRecordingsForKeys) both go through this so any future
// surface that wants the sound palette (recordings list, alerts
// timeline, live overlay) only needs to remember one function and one
// magic prefix. Salt the sound-class label with `snd:` so the hash
// never collides with a same-root object label (e.g. detected "dog"
// vs. sound "dog bark") - without the salt, both inputs would land
// on the same SEGMENT_COLORS index and the two-family distinction
// would visually disappear.
function colorForSoundLabel(label) {
  return colorForKey(`snd:${label}`);
}

// Segment + chip colour resolution for a single recording. Reserved
// tokens ('__motion__', '__sound__') map to fixed palette anchors so
// motion is always teal and the rare sound-without-class_label case
// keeps the legacy purple; everything else hashes through colorForKey
// with an `snd:` salt on sound-class labels so a detected "dog"
// object clip and a "dog bark" sound-clip cannot hash to the same
// SEGMENT_COLORS index just because their raw labels share a root
// word. Used by renderTimelineForCard() (segment colour) and by
// partitionRecordingsForKeys() (chip swatch colour) so a sound-class
// key chip and its matching segment render in the same hue across
// both surfaces.
function colorForRecording(recording) {
  const colorKey = recordingColorKey(recording);
  if (colorKey === '__motion__' || colorKey === '__sound__' || colorKey === '__continuous__') {
    return colorForKey(colorKey);
  }
  if (isSoundRecording(recording) || isSoundLabel(colorKey)) {
    return colorForSoundLabel(colorKey);
  }
  return colorForKey(colorKey);
}

function timelineParams(overrides = {}) {
  const cameraId = overrides.cameraId || els.cameraSelect.value || '';
  const day = overrides.day || els.timelineDate.value || libraryLocalDateString(new Date());
  return { cameraId, day };
}

function replaceUrl(recordingId = state.activeRecordingId) {
  // Start from the current query so the filter bar's own parameters (q, type,
  // label, face, alerted) survive; only the Timeline's keys are rewritten.
  const params = new URLSearchParams(window.location.search);
  ['camera_id', 'day', 'from_time', 'to_time', 'filter', 'recording_id'].forEach((key) => params.delete(key));
  const { cameraId, day } = timelineParams();
  const fromTime = timeSelectValue(els.fromTime) || '';
  const toTime = timeSelectValue(els.toTime) || '';
  if (cameraId) params.set('camera_id', cameraId);
  if (day) params.set('day', day);
  // Skip the URL params when the filter matches the picker's default so deep
  // links stay clean (and old `to_time=23:59` URLs no longer match the new
  // 23:55 end-of-day sentinel - treat them as "all day" via the constant).
  if (fromTime && fromTime !== TIMELINE_FILTER_TIME_FROM_DEFAULT) params.set('from_time', fromTime);
  if (toTime && toTime !== TIMELINE_FILTER_TIME_TO_DEFAULT) params.set('to_time', toTime);
  if (recordingId) params.set('recording_id', String(recordingId));
  const query = params.toString();
  window.history.replaceState({}, '', `${window.location.pathname}${query ? `?${query}` : ''}`);
}

function populateControls(payload) {
  const selectedCameraId = payload.camera?.id || '';
  const selectedDay = payload.day || libraryLocalDateString(new Date());
  els.cameraSelect.innerHTML = payload.cameras.map((camera) => (
    `<option value="${escapeHtml(camera.id)}" ${camera.id === selectedCameraId ? 'selected' : ''}>${escapeHtml(camera.name)}</option>`
  )).join('');
  els.timelineDate.value = selectedDay;
}

function filteredRecordings() {
  const recordings = state.payload?.recordings || [];
  const { fromSeconds, toSeconds } = getTimeRangeConfig();
  const query = timelineQuery();
  return recordings.filter((recording) => {
    if (!matchesTimelineFilters(recording, query)) return false;
    const start = Number(recording.timeline_start_seconds || 0);
    const end = Number(recording.timeline_end_seconds || start + 1);
    return start < toSeconds && end > fromSeconds;
  });
}

function renderSummary(payload, totalRecordingCount) {
  const recordings = payload.recordings || [];
  const totalSeconds = recordings.reduce((sum, recording) => sum + Number(recording.timeline_duration_seconds || recording.duration_seconds || 0), 0);

  // Separate object, motion-only and sound trigger counts.
  const objectTriggers = new Set();
  const motionTriggers = new Set();
  const soundTriggers = new Set();
  recordings.forEach((recording) => {
    const label = recordingTypeLabel(recording).toLowerCase();
    if (isSoundRecording(recording)) {
      soundTriggers.add(label);
    } else if (isMotionOnlyRecording(recording)) {
      motionTriggers.add(label);
    } else if (isContinuousOnlyRecording(recording)) {
      // Always-on capture has no trigger - it must not inflate the Objects
      // tally in the Triggers stat (it has its own card, not a trigger type).
    } else {
      objectTriggers.add(label);
    }
  });

  // The top stats grid (Clips / Coverage / Triggers / Camera) is the single
  // source of truth for these numbers; the inline summary panel that used to
  // repeat them here was removed to cut the duplication.
  // Also feed the top stats grid.
  if (els.statClips) {
    els.statClips.textContent = String(recordings.length);
    if (els.statClipsSub) {
      if (totalRecordingCount > recordings.length) {
        els.statClipsSub.textContent = `${recordings.length} of ${totalRecordingCount} clips match the filters`;
      } else {
        els.statClipsSub.textContent = timelineFiltersActive()
          ? 'Every clip matches the filters'
          : 'Matching the current filter';
      }
    }
  }
  if (els.statCoverage) {
    els.statCoverage.textContent = formatDuration(totalSeconds);
  }
  if (els.statTriggers) {
    els.statTriggers.textContent = `${objectTriggers.size}/${motionTriggers.size}/${soundTriggers.size}`;
  }
  if (els.statCamera) {
    els.statCamera.textContent = payload.camera?.name || payload.camera?.id || 'Unknown';
  }
  if (els.statCameraSub) {
    const day = formatUserDate(payload.day || '');
    els.statCameraSub.textContent = day ? `Showing ${day}` : 'Currently displayed timeline';
  }
}

function setTimelineStatusChip(card, chipState) {
  // chips used to be a single global element keyed off #timelineStatusChip;
  // the visualisation now has two cards, each with its own chip, so the
  // helper takes the card ref and writes into card.statusChip directly.
  if (!card || !card.statusChip) return;
  card.statusChip.textContent = chipState.label;
  card.statusChip.className = 'chip ' + (
    chipState.kind === 'empty' ? 'chip-warn' :
    chipState.kind === 'error' ? 'chip-warn' :
    chipState.kind === 'filtered' ? 'chip-info' :
    'chip-dim'
  );
}

// Fan-out error helper. Every error path used to write into one global
// #timelineStatus / #timelineStatusChip element, but the page now has two
// cards. reportTimelineError() mirrors the message onto both so each card's
// chip flips to "Error" and a status blurb appears below each header
// instead of silently blowing away only the first card.
function reportTimelineError(message) {
  TIMELINE_CARDS.forEach((card) => {
    if (card.status) card.status.textContent = message;
    setTimelineStatusChip(card, { kind: 'error', label: 'Error' });
  });
}

// Single source of truth for the timeline colour-key partition. The per-card
// renderCardKey() consumes this { objectChips, soundChips } data so any future regression
// fix (Dog Bark duplicates, motion vs object, sound-class labels on
// object recordings) lands in one place. Each chip carries
// { label, color, icon } so both renderers (grouped eyebrow + flat
// strip) consume the same shape without re-deriving the icon from a tag.
function partitionRecordingsForKeys(recordings) {
  const objectChips = [];
  const motionChips = [];
  const soundChips = [];
  const continuousChips = [];
  const seen = new Set();
  const add = (group, dedupKey, chip) => {
    if (seen.has(dedupKey)) return;
    seen.add(dedupKey);
    group.push(chip);
  };
  recordings.forEach((recording) => {
    if (isMotionOnlyRecording(recording)) {
      add(motionChips, '__motion__', { label: 'Motion', color: colorForKey('__motion__'), icon: DETECTION_MOTION_ICON });
      return;
    }
    // Always-on capture segments carry no concrete label - a single neutral
    // "Continuous" chip stands in for the whole track (partner of the Motion
    // chip above), so they don't leak into the object key as a "Continuous"
    // object chip.
    if (isContinuousOnlyRecording(recording)) {
      add(continuousChips, '__continuous__', { label: 'Continuous', color: colorForKey('__continuous__'), icon: DETECTION_CONTINUOUS_ICON });
      return;
    }
    const isSound = isSoundRecording(recording);
    // recordingDetectionSummary returns one entry per unique label already
    // (every sound and detected object in the clip),
    // with generic trigger words filtered out. Fall back to the type label
    // for the rare label-less clip (e.g. a continuous recording).
    const summary = recordingDetectionSummary(recording);
    const entries = summary.length ? summary : [{ label: recordingTypeLabel(recording) }];
    entries.forEach((entry) => {
      const label = String(entry.label || '').toLowerCase();
      if (!label) return;
      // Classify each label independently: a sound-class label (e.g. Dog
      // Bark, Car Alarm) is always a sound chip even when it rides on an
      // object recording, matching detectionPill()'s per-label icon rule.
      // Keying the whole chip off isSoundRecording() alone let a sound
      // label leak in as a second "object" chip - the recurring Dog Bark
      // legend duplicate.
      if ((isSound && !entry.object) || isSoundLabel(label)) {
        // Per-class colour key: Dog Bark, Car Alarm, Siren each get
        // their own hash-derived swatch colour instead of all sharing a
        // single reserved purple, so a user scanning the sounds day track
        // sees distinct hues per class. The `snd:` salt mirrors the
        // segment-rendering helper colorForRecording() so a sound chip
        // and its matching day-track segment render in the same hue -
        // and so 'dog' (object) and 'dog bark' (sound) hash to different
        // SEGMENT_COLORS index even though their raw labels share a root
        // word.
        add(soundChips, `__sound__:${label}`, { label: titleCase(label), color: colorForSoundLabel(label), icon: '🔊' });
      } else {
        add(objectChips, label, { label: titleCase(label), color: colorForKey(label), icon: DETECTION_EYE_ICON });
      }
    });
  });
  return { objectChips, motionChips, soundChips, continuousChips };
}

function buildTimelineLayout(recordings, preEventSeconds = 0) {
  const rowEnds = [];
  return recordings.map((recording) => {
    const start = Number(recording.timeline_start_seconds || 0);
    const end = Number(recording.timeline_end_seconds || start + 1);
    let rowIndex = rowEnds.findIndex((rowEnd) => rowEnd <= start + preEventSeconds);
    if (rowIndex === -1) {
      rowIndex = rowEnds.length;
      rowEnds.push(end);
    } else {
      rowEnds[rowIndex] = end;
    }
    return { ...recording, rowIndex };
  });
}

// Per-card "what exactly is on this track" key. Each card only carries
// recordings of one kind, so the key is a flat row of chips for the
// distinct categories that landed here today. The actual partitioning
// + dedup + icon selection lives in partitionRecordingsForKeys() so
// the per-card render keeps Dog Bark / motion / sound-class classification
// consistent - and a future regression fix lands in one place.
function renderCardKey(card, cardRecordings) {
  if (!card.key) return;
  // card.key is a stable landmark - initTimelineCards() binds it once at
  // load and subsequent renders only swap the chips inside via
  // innerHTML reassignment. The aria-hidden attribute therefore
  // persists across renders, so this function must flip it on every
  // pass (not just the first) to keep a populated card unhidden after a
  // brief filter-driven empty state.
  const { objectChips, motionChips, soundChips, continuousChips } = partitionRecordingsForKeys(cardRecordings);
  const chips = card.kind === 'motion' ? motionChips
    : card.kind === 'object' ? objectChips
    : card.kind === 'continuous' ? continuousChips
    : soundChips;
  if (!chips.length) {
    // Empty in-card key: clear chips AND mark the landmark aria-hidden so
    // screen readers don't announce "Objects colour key" on a filter that
    // already explains itself via the empty-state blurb below.
    card.key.innerHTML = '';
    card.key.setAttribute('aria-hidden', 'true');
    return;
  }
  card.key.removeAttribute('aria-hidden');
  card.key.innerHTML = chips.map((chip) => `
    <span class="timeline-legend-chip">
      <span class="timeline-legend-swatch" style="background:${chip.color}"></span>
      ${chip.icon} <span>${escapeHtml(chip.label)}</span>
    </span>
  `).join('');
}

function renderTimelineForCard(card, viewPayload, cardRecordings, totalRecordingCount) {
  // Refresh the per-card colour key before drawing the track so the chips
  // stay in sync with whatever subset of recordings the card is about to
  // render. Always runs (even on empty cards) so the key never lingers
  // out of date when a filter change wipes a kind.
  renderCardKey(card, cardRecordings);
  const { fromSeconds, toSeconds, totalSeconds, tickIntervalSeconds } = getTimeRangeConfig();

  // Clip this card's recordings to the visible [fromSeconds, toSeconds]
  // window and rebase positions so the existing left%/width% flow still
  // resolves against the shared hour scale. Identical math to the
  // pre-split renderTimeline() - we just slice the input set first.
  const windowRecordings = (cardRecordings || [])
    .filter((r) => {
      const start = Number(r.timeline_start_seconds || 0);
      const end = Number(r.timeline_end_seconds || start + 1);
      return start < toSeconds && end > fromSeconds;
    })
    .map((r) => {
      const rawStart = Number(r.timeline_start_seconds || 0);
      const rawEnd = Number(r.timeline_end_seconds || rawStart + 1);
      const visStart = Math.max(rawStart, fromSeconds) - fromSeconds;
      const visEnd = Math.min(rawEnd, toSeconds) - fromSeconds;
      return {
        ...r,
        _orig_start_seconds: rawStart,
        timeline_start_seconds: visStart,
        timeline_end_seconds: visEnd,
        timeline_duration_seconds: Math.max(1, visEnd - visStart),
      };
    });

  const recordings = buildTimelineLayout(windowRecordings, Number(viewPayload.pre_event_seconds || 0));
  const rowCount = Math.max(1, recordings.reduce((max, recording) => Math.max(max, recording.rowIndex + 1), 0));

  const ticks = [];
  for (let s = fromSeconds; s <= toSeconds; s += tickIntervalSeconds) ticks.push(s);
  if (ticks[ticks.length - 1] < toSeconds) ticks.push(toSeconds);

  const tickPos = (s) => ((s - fromSeconds) / totalSeconds) * 100;

  card.hours.innerHTML = ticks.map((s) => (
    `<span class="timeline-hour major" style="left:${tickPos(s)}%">${formatClock(Math.min(s, DAY_SECONDS - 1))}</span>`
  )).join('');
  card.grid.innerHTML = ticks.map((s) => `
    <span class="timeline-grid-line" style="left:${tickPos(s)}%"></span>
  `).join('');
  card.rows.style.height = `${Math.max(46, rowCount * TIMELINE_ROW_HEIGHT)}px`;

  const kindWord = card.kind === 'sound' ? 'sound'
    : card.kind === 'motion' ? 'motion-only'
    : card.kind === 'continuous' ? 'continuous'
    : 'object';
  const cameraName = viewPayload.camera?.name || viewPayload.camera?.id || 'this camera';
  const formattedDay = formatUserDate(viewPayload.day);

  // Per-card empty state. Three distinguishable reasons can leave a card
  // blank: "no recordings today at all", "filter narrowed this kind away"
  // (recordings exist elsewhere but none of this kind), and "recordings
  // exist for this kind but not in the current time window". We surface
  // each one so the user can tell which lever to adjust instead of seeing
  // a generic "no data" message regardless of cause.
  function emptyStateFor(reason) {
    // Different chip labels per kind ("No object matches" / "No sound
    // matches") so users glancing at the chip row can tell which card
    // ran out without reading the row text below it.
    const reasonPrefix = kindWord === 'sound' ? 'sound'
      : kindWord === 'motion-only' ? 'motion'
      : kindWord === 'continuous' ? 'continuous'
      : 'object';
    if (reason === 'no-data') {
      return {
        chipKind: 'empty',
        chipLabel: 'No Recordings',
        statusText: `No ${kindWord} recordings found for ${cameraName} on ${formattedDay}.`,
        rowHtml: `<div class="empty timeline-empty">No ${kindWord} recordings for ${escapeHtml(cameraName)} on ${escapeHtml(formattedDay)}.</div>`,
      };
    }
    if (reason === 'filtered') {
      return {
        chipKind: 'filtered',
        chipLabel: `No ${reasonPrefix} matches`,
        statusText: `No ${kindWord} recordings match the selected filter for ${cameraName} on ${formattedDay}.`,
        rowHtml: `<div class="empty timeline-empty">No ${kindWord} recordings match the selected filter for ${escapeHtml(cameraName)} on ${escapeHtml(formattedDay)}.</div>`,
      };
    }
    // reason === 'windowed' - cards have recordings but none visible in
    // [fromSeconds, toSeconds] for this kind.
    return {
      // The chip and the empty-state blurb already convey the time-range
      // situation ("Time Range" + "in the selected time window"), so
      // there's no need to repeat "{{kind}} Time Range" - the card
      // header above already names the kind (Objects / Motion / Sounds).
      chipKind: 'filtered',
      chipLabel: 'Time Range',
      statusText: `No ${kindWord} recordings in the visible time window.`,
      rowHtml: `<div class="empty timeline-empty">No ${kindWord} recordings in the selected time window.</div>`,
    };
  }

  if (!recordings.length) {
    const reason = cardRecordings.length === 0
      ? (totalRecordingCount > 0 ? 'filtered' : 'no-data')
      : 'windowed';
    const msg = emptyStateFor(reason);
    card.rows.innerHTML = msg.rowHtml;
    setTimelineStatusChip(card, { kind: msg.chipKind, label: msg.chipLabel });
    if (card.status) card.status.textContent = msg.statusText;
    return;
  }

  card.rows.innerHTML = recordings.map((recording) => {
    const visStart = Number(recording.timeline_start_seconds || 0);
    const origStart = Number(recording._orig_start_seconds ?? visStart + fromSeconds);
    const duration = Math.max(1, Number(recording.timeline_duration_seconds || 1));
    const left = (visStart / totalSeconds) * 100;
    const width = Math.max((duration / totalSeconds) * 100, 0.1);
    // Resolve segment colour through colorForRecording() so a sound
    // segment and its per-card key chip land on the same hash-derived
    // hue (snd:label salt vs. plain label for objects), with reserved
    // tokens kept as fixed palette anchors for motion and the rare
    // sound-without-class_label fallback.
    const color = colorForRecording(recording);
    const activeClass = Number(recording.id) === Number(state.activeRecordingId) ? ' active' : '';
    const tinyClass = width < 0.25 ? ' tiny' : '';
    return `
      <button
        class="timeline-segment${activeClass}${tinyClass}"
        type="button"
        data-recording-id="${escapeHtml(String(recording.id))}"
        title="${escapeHtml(`${recordingTriggerSummary(recording)} · ${formatClock(origStart)} · ${formatDuration(recording.duration_seconds)}`)}"
        style="left:${left}%;width:${width}%;top:${recording.rowIndex * TIMELINE_ROW_HEIGHT + 8}px;--segment-color:${color};"
      ></button>
    `;
  }).join('');
  scrollTrackToLatest(card, recordings, totalSeconds, `${cameraName}|${formattedDay}|${fromSeconds}|${toSeconds}`);

  // Success path: per-card "Ready / Filtered / Windowed" chip + a status
  // blurb that mirrors the global stats grid's clip count but for this
  // kind only, so an object-heavy day and a sound-heavy day each speak
  // for themselves regardless of how the other card is populated.
  const isFiltered = timelineFiltersActive();
  const isWindowed = fromSeconds > 0 || toSeconds < DAY_SECONDS;
  const chipKind = isFiltered || isWindowed ? 'filtered' : 'ready';
  const chipLabel = isFiltered ? 'Filtered' : isWindowed ? 'Time Range' : 'Ready';
  setTimelineStatusChip(card, { kind: chipKind, label: chipLabel });
  if (card.status) {
    const filterPart = isFiltered ? ' matching the filters' : '';
    const windowPart = isWindowed ? ` from ${formatUserClock(fromSeconds)} to ${formatUserClock(toSeconds)}` : '';
    card.status.textContent = `${cardRecordings.length} ${kindWord} clip${cardRecordings.length === 1 ? '' : 's'}${filterPart}${windowPart} for ${cameraName} on ${formattedDay}.`;
  }
}

// On a phone the day bar is wider than the screen and scrolls sideways,
// opening at 00:00 - so the day's clips were often off-screen. Bring the
// latest segment into view, once per camera/day/window so a background
// refresh never yanks a scroll position the user chose.
function scrollTrackToLatest(card, recordings, totalSeconds, viewKey) {
  const scroller = card.rows?.closest('.timeline-scroll');
  if (!scroller || card.autoScrollKey === viewKey) return;
  card.autoScrollKey = viewKey;
  if (scroller.scrollWidth <= scroller.clientWidth) return;
  const latest = Math.max(...recordings.map((recording) => Number(recording.timeline_start_seconds || 0)));
  const target = (latest / totalSeconds) * scroller.scrollWidth - scroller.clientWidth / 2;
  scroller.scrollLeft = Math.max(0, target);
}

function renderRecordingDetails(recording) {
  const isSound = isSoundRecording(recording);
  const isMotionOnly = isMotionOnlyRecording(recording);
  const detections = recordingDetectionSummary(recording);
  // The "Sound" / "Motion" / "Detections" label tracks the source the row
  // uses on the timeline + recordings list so opening a clip never
  // surprises users with a different category name. Motion-only clips
  // render the teal motion pill instead of the bare "none" placeholder.
  let detectionBadges;
  let detectionLabel;
  if (isMotionOnly) {
    detectionLabel = 'Motion';
    detectionBadges = motionPill(motionConfidenceFor(recording), motionFractionFor(recording));
  } else if (!isSound && isContinuousOnlyRecording(recording)) {
    detectionLabel = 'Recording';
    const motionBadge = recordingHasMotion(recording)
      ? motionPill(motionConfidenceFor(recording), motionFractionFor(recording))
      : '';
    detectionBadges = `${continuousPill()}${motionBadge}`;
  } else if (isSound) {
    detectionLabel = detections.some((d) => d.object) ? 'Sound & Detections' : 'Sound';
    detectionBadges = detections.map((d) => detectionPill(d.label, d.confidence, !d.object, d.count)).join(' ') || 'none';
  } else {
    detectionLabel = 'Detections';
    const motionBadge = recordingHasMotion(recording)
      ? motionPill(motionConfidenceFor(recording), motionFractionFor(recording))
      : '';
    const objectBadges = detections
      .map((d) => detectionPill(d.label, d.confidence, false, d.count)).join(' ');
    detectionBadges = `${motionBadge}${objectBadges}` || 'none';
  }
  const zones = recordingZoneNames(recording);
  const zoneRow = zones.length ? `<div><span>Zone</span><strong>${zones.map(escapeHtml).join(', ')}</strong></div>` : '';
  const triggerRow = `<div><span>Trigger</span><strong>${escapeHtml(recordingTriggerSummary(recording))}</strong></div>`;
  els.recordingDetails.innerHTML = `
    <div><span>Recording</span><strong><a href="/recordings?recording_id=${encodeURIComponent(recording.id)}" class="timeline-recording-link">#${escapeHtml(String(recording.id))} ↗</a></strong></div>
    <div><span>Camera</span><strong>${escapeHtml(cameraLabel(recording))}</strong></div>
    ${zoneRow}
    ${triggerRow}
    <div><span>Started</span><strong>${escapeHtml(formatDateTime(recording.started_at))}</strong></div>
    <div><span>Duration</span><strong>${escapeHtml(formatDuration(recording.duration_seconds))}</strong></div>
    <div class="wide"><span>${detectionLabel}</span><strong class="recording-detail-detections">${detectionBadges}</strong></div>
  `;
}

function highlightActiveRecording() {
  document.querySelectorAll('[data-recording-id]').forEach((node) => {
    const isActive = Number(node.dataset.recordingId) === Number(state.activeRecordingId);
    node.classList.toggle('active', isActive);
  });
}

function openVideoModal() {
  if (els.clipPlayerCard) {
    els.clipPlayerCard.hidden = false;
    els.clipPlayerCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
}

// Bumped per clip opened and on close; an answer that arrives after either is
// dropped instead of replacing the newer clip or reopening the player.
let playRequest = 0;

function unloadClip() {
  els.clipPlayer.pause();
  stopOverlayRaf();
  els.clipPlayer.removeAttribute('src');
  els.clipPlayer.load();
  if (els.videoModalDownload) {
    els.videoModalDownload.hidden = true;
    els.videoModalDownload.removeAttribute('href');
  }
}

function closeVideoModal() {
  playRequest += 1;
  if (els.clipPlayerCard) els.clipPlayerCard.hidden = true;
  if (els.clipPlayer) unloadClip();
  clearClipOverlay();
  resetClipTimeline();
  activeRecording = null;
}

async function playRecording(recordingId, updateHistory = true) {
  playRequest += 1;
  const request = playRequest;
  let recording;
  try {
    recording = await api(`/api/recordings/${recordingId}`);
  } catch (error) {
    if (request !== playRequest) return;
    throw error;
  }
  if (request !== playRequest) return;
  activeRecording = recording;
  state.activeRecordingId = Number(recording.id);
  renderRecordingDetails(recording);
  highlightActiveRecording();
  resetClipTimeline();
  if (updateHistory) replaceUrl(state.activeRecordingId);

  if (els.clipPlayerTitle) els.clipPlayerTitle.textContent = `Recording #${recording.id}`;
  if (els.videoModalSubtitle) {
    const started = formatDateTime(recording.started_at);
    els.videoModalSubtitle.textContent = started ? `Recording captured ${started}.` : 'Watch a recording and review its detection details.';
  }

  openVideoModal();

  if (recording.media_ready === false) {
    unloadClip();
    clearClipOverlay();
    window.showToast?.(`Recording #${recording.id} is still being prepared.`);
    return;
  }

  els.videoModalDownload.href = `/api/recordings/${recording.id}/download`;
  els.videoModalDownload.hidden = false;
  els.clipPlayer.pause();
  els.clipPlayer.src = `/api/recordings/${recording.id}/stream?t=${Date.now()}`;
  drawClipOverlay();
  window.showToast?.(`Loading recording #${recording.id}...`);
  try {
    els.clipPlayer.load();
    await els.clipPlayer.play();
  } catch (error) {
    // <video>.play() media error (never an api() throw) - redirect guard skipped by design.
    if (request !== playRequest) return;
    if (['AbortError', 'NotAllowedError'].includes(error?.name)) {
      window.showToast?.(`Recording #${recording.id} loaded.`);
      return;
    }
    window.showToast?.(`Unable to play recording #${recording.id}: ${error?.message || 'media playback failed'}.`, true);
  }
}

function clearPlayback(updateHistory = true) {
  state.activeRecordingId = null;
  closeVideoModal();
  if (els.recordingDetails) els.recordingDetails.innerHTML = '';
  highlightActiveRecording();
  if (updateHistory) replaceUrl(null);
}

async function renderFilteredTimeline({ preserveSelection = true } = {}) {
  const allRecordings = state.payload?.recordings || [];
  const recordings = filteredRecordings();
  const viewPayload = { ...(state.payload || {}), recordings };
  renderSummary(viewPayload, allRecordings.length);
  filters?.setCount(`${recordings.length} of ${allRecordings.length} clip${allRecordings.length === 1 ? '' : 's'}`);

  // Partition the filtered set so each card sees only its own slice.
  // Sound clips route to Sounds, motion-only clips route to Motion, and
  // mixed motion/object clips remain on Objects so one recording is not
  // duplicated across timeline tracks. No standalone legend is rendered:
  // the cards themselves split the day visually.
  // Always-on capture segments get their own Continuous track so they don't
  // pad out the Objects card (they carry no detection). isContinuousOnlyRecording
  // already excludes sounds, and motion-only excludes the continuous trigger
  // types, so the four buckets stay mutually exclusive - no clip is duplicated.
  const continuousRecordings = recordings.filter((r) => isContinuousOnlyRecording(r));
  const motionRecordings = recordings.filter((r) => !isSoundRecording(r) && isMotionOnlyRecording(r));
  const objectRecordings = recordings.filter((r) => !isSoundRecording(r) && !isMotionOnlyRecording(r) && !isContinuousOnlyRecording(r));
  const soundRecordings = recordings.filter((r) => isSoundRecording(r));

  TIMELINE_CARDS.forEach((card) => {
    const cardRecordings = card.kind === 'motion' ? motionRecordings
      : card.kind === 'object' ? objectRecordings
      : card.kind === 'continuous' ? continuousRecordings
      : soundRecordings;
    renderTimelineForCard(card, viewPayload, cardRecordings, allRecordings.length);
  });

  // Playback selection: still keyed off the global filtered set so an
  // existing play state survives a filter that hides one card.
  const querySelection = Number(new URLSearchParams(window.location.search).get('recording_id')) || null;
  const requestedSelection = preserveSelection ? (state.activeRecordingId || querySelection) : null;
  const selectedRecording = recordings.find((recording) => Number(recording.id) === Number(requestedSelection));
  if (selectedRecording) {
    await playRecording(selectedRecording.id, false);
  } else {
    clearPlayback(false);
  }
  replaceUrl(state.activeRecordingId);
}

// Bumped per loadTimeline call; a response that returns after a newer request
// started (camera/day switched quickly) is dropped instead of overwriting it.
let timelineLoadSession = 0;

async function loadTimeline({ preserveSelection = true } = {}) {
  timelineLoadSession += 1;
  const session = timelineLoadSession;
  const { cameraId, day } = timelineParams();
  TIMELINE_CARDS.forEach((card) => {
    if (card.status) card.status.textContent = 'Loading timeline…';
    setTimelineStatusChip(card, { kind: 'idle', label: 'Loading' });
  });
  const timezoneOffsetMinutes = new Date().getTimezoneOffset();
  let payload;
  try {
    payload = await api(
      `/api/recordings/timeline?camera_id=${encodeURIComponent(cameraId)}&day=${encodeURIComponent(day)}&tz_offset_minutes=${timezoneOffsetMinutes}`,
    );
  } catch (err) {
    if (session !== timelineLoadSession) return;
    // Special-cases benign 'No cameras configured' inline; re-throws to outer guarded .catch().
    if (err.message === 'No cameras configured') {
      const msg = 'No cameras configured. Add a camera on the Cameras page to use the timeline.';
      TIMELINE_CARDS.forEach((card) => {
        if (card.status) card.status.textContent = msg;
        setTimelineStatusChip(card, { kind: 'empty', label: 'No Cameras' });
      });
      return;
    }
    throw err;
  }
  if (session !== timelineLoadSession) return;
  state.payload = payload;
  timelineLabelGroups = payload.label_groups || {};
  populateControls(payload);
  filters?.setFacets(timelineFacets(payload.recordings || []));
  await renderFilteredTimeline({ preserveSelection });
}

async function loadAuth() {
  // nav.js kicks off the shared /api/auth/me at script load; awaiting the
  // shared daygleAuthReady promise here means this page never issues its
  // own duplicate /api/auth/me on bootstrap. Date/time display preferences
  // are also set globally by nav.js from that response.
  await window.daygleAuthReady;
}

async function loadConfiguredLabels() {
  try {
    // Detection-zone rules are viewer-visible; avoid the admin-gated
    // /api/settings/system (403 for non-admin roles).
    const settings = await api('/api/config');
    configuredLabels = configuredOverlayLabels(settings?.cameras, settings?.label_groups);
  } catch {
    // Show all labels if settings are unavailable.
  }
}

els.timelineLoadBtn.addEventListener('click', () => {
  loadTimeline({ preserveSelection: false }).catch((error) => {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    reportTimelineError(error.message);
  });
});

// "Now" shortcut: set Day=today, From=00:00, To=current local time, then reload.
// setTimeSelectValue (utils.js) snaps minutes to the nearest 5-min step
// on assignment, so passing the live "now" clock value (e.g. 14:23) still
// lands on a value the picker can represent (14:25).
els.timelineNowBtn?.addEventListener('click', () => {
  const now = new Date();
  els.timelineDate.value = libraryLocalDateString(now);
  setTimeSelectValue(els.fromTime, '00:00');
  const hh = String(now.getHours()).padStart(2, '0');
  const mm = String(now.getMinutes()).padStart(2, '0');
  setTimeSelectValue(els.toTime, `${hh}:${mm}`);
  loadTimeline({ preserveSelection: false }).catch((error) => {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    reportTimelineError(error.message);
  });
});

els.cameraSelect.addEventListener('change', () => {
  loadTimeline({ preserveSelection: false }).catch((error) => {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    reportTimelineError(error.message);
  });
});

els.timelineDate.addEventListener('change', () => {
  loadTimeline({ preserveSelection: false }).catch((error) => {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    reportTimelineError(error.message);
  });
});

// Debounce the From/To time-picker change handler. The picker renders as
// three separate <select> elements (hour / minute / AM/PM in 12h mode),
// each firing its own change event - so a user who adjusts both hour and
// minute triggers two roundtrips if we re-fire the timeline fetch on every
// event. Coalesce consecutive edits within a 150ms window into a single
// /api/recordings/timeline refresh; still reactive enough to feel instant
// while editing one field at a time.
//
// Attach the listeners to the outer mount spans (not the inner
// .time-select-wrap). renderTimelineTimeSelect replaces innerHTML on
// every re-render - including the daygleDatePrefsChanged 24h <-> 12h+AM/PM
// format-swap path - so a listener attached to the wrap dies with the
// old wrap. The mount spans aren't recreated, so they reliably catch
// change events from inner <select>s (via DOM bubbling) on every render.
let timelineTimeChangeTimer = null;
function scheduleTimelineTimeRefresh() {
  if (timelineTimeChangeTimer !== null) clearTimeout(timelineTimeChangeTimer);
  timelineTimeChangeTimer = setTimeout(() => {
    timelineTimeChangeTimer = null;
    renderFilteredTimeline({ preserveSelection: true }).catch((error) => {
      // Skip UI updates if api() triggered a 401 redirect
      if (window.daygleAuth?.redirecting) return;
      reportTimelineError(error.message);
    });
  }, 150);
}

document.getElementById('timelineFromTimeMount').addEventListener('change', scheduleTimelineTimeRefresh);

document.getElementById('timelineToTimeMount').addEventListener('change', scheduleTimelineTimeRefresh);

// Row-level click delegation, fanned out across both .timeline-rows
// elements. A single delegated handler per card is enough because the
// segment markup (data-recording-id) stays the same on each card - the
// only thing that changes is which recordings live on which track.
TIMELINE_CARDS.forEach((card) => {
  if (!card.rows) return;
  card.rows.addEventListener('click', (event) => {
    const button = event.target.closest('[data-recording-id]');
    if (!button) return;
    playRecording(button.dataset.recordingId).catch((error) => {
      // Skip UI updates if api() triggered a 401 redirect
      if (window.daygleAuth?.redirecting) return;
      window.showToast?.(error.message, true);
    });
  });
});

els.clipPlayerClose?.addEventListener('click', () => clearPlayback());


document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && !els.clipPlayerCard?.hidden) clearPlayback();
});

els.clipPlayer.addEventListener('error', () => {
  const error = els.clipPlayer.error;
  const messages = {
    1: 'Playback was aborted.',
    2: 'The recording could not be downloaded.',
    3: 'The recording could not be decoded by this browser.',
    4: 'The recording format is not supported by this browser.',
  };
  clearClipOverlay();
  window.showToast?.(messages[error?.code] || 'Unable to play this recording.', true);
});

// timeupdate is intentionally omitted - the requestVideoFrameCallback/rAF loop
// already draws the overlay on every frame during playback, making it redundant.
['loadedmetadata', 'loadeddata', 'pause', 'seeked'].forEach((eventName) => {
  els.clipPlayer.addEventListener(eventName, () => {
    drawClipOverlay();
  });
});

// Build the segment bar once the duration is known; keep its playhead synced.
els.clipPlayer.addEventListener('loadedmetadata', renderClipTimeline);
['timeupdate', 'seeked', 'play'].forEach((eventName) => {
  els.clipPlayer.addEventListener(eventName, updateClipTimelinePlayhead);
});
if (els.clipTimelineBar) {
  els.clipTimelineBar.addEventListener('click', (event) => seekClipFromClientX(event.clientX));
  els.clipTimelineBar.addEventListener('keydown', (event) => {
    const step = event.shiftKey ? 5 : 1;
    if (event.key === 'ArrowRight') {
      nudgeClipTime(step);
      event.preventDefault();
    } else if (event.key === 'ArrowLeft') {
      nudgeClipTime(-step);
      event.preventDefault();
    }
  });
}

els.clipPlayer.addEventListener('play', () => {
  if (overlayShouldAnimate()) startOverlayRaf();
  drawClipOverlay();

});

els.clipPlayer.addEventListener('pause', () => {
  stopOverlayRaf();
  drawClipOverlay();
});

window.addEventListener('resize', drawClipOverlay);

if ('ResizeObserver' in window && els.clipPlayer) {
  overlayResizeObserver = new ResizeObserver(drawClipOverlay);
  overlayResizeObserver.observe(els.clipPlayer);
}

if (els.clipOverlayToggle) {
  // Storage access can throw (privacy modes, sandboxed frames); fall back to
  // the default instead of aborting the rest of the page wiring (the codebase
  // convention: every localStorage access is guarded).
  let savedValue = null;
  try { savedValue = localStorage.getItem(TIMELINE_OVERLAY_TOGGLE_KEY); } catch (_err) { /* storage disabled - keep default */ }
  overlayEnabled = savedValue !== '0';
  els.clipOverlayToggle.checked = overlayEnabled;
  els.clipOverlayToggle.addEventListener('change', () => {
    overlayEnabled = Boolean(els.clipOverlayToggle.checked);
    try { localStorage.setItem(TIMELINE_OVERLAY_TOGGLE_KEY, overlayEnabled ? '1' : '0'); } catch (_err) { /* storage disabled / quota - silently no-op */ }
    if (els.clipPlayer && !els.clipPlayer.paused && overlayShouldAnimate()) {
      startOverlayRaf();
    } else if (!overlayEnabled) {
      stopOverlayRaf();
    }
    drawClipOverlay();
  });
}

loadAuth().then(async () => {
  const params = new URLSearchParams(window.location.search);
  const queryDay = params.get('day');
  const queryCameraId = params.get('camera_id');
  const queryFromTime = params.get('from_time');
  const queryToTime = params.get('to_time');
  els.timelineDate.value = queryDay || libraryLocalDateString(new Date());
  if (queryCameraId) els.cameraSelect.innerHTML = `<option value="${escapeHtml(queryCameraId)}" selected>${escapeHtml(queryCameraId)}</option>`;
  if (queryFromTime) setTimeSelectValue(els.fromTime, queryFromTime);
  if (queryToTime) setTimeSelectValue(els.toTime, queryToTime);
  TIMELINE_CARDS.forEach((card) => setTimelineStatusChip(card, { kind: 'idle', label: 'Loading' }));
  if (els.filterMount) {
    migrateLegacyFilterParam();
    filters = createLibraryFilters({
      mount: els.filterMount,
      kind: 'timeline',
      noun: 'clips',
      types: ['all', 'object', 'motion', 'sound', 'continuous'],
      extraLabels: [{ value: 'motion', label: 'Motion' }],
      showRange: false,
      showCamera: false,
      showSort: false,
      facets: 'manual',
      searchPlaceholder: 'Search this day: person, driveway, red car, a face name…',
      onChange: () => {
        renderFilteredTimeline({ preserveSelection: true }).catch((error) => {
          // Skip UI updates if api() triggered a 401 redirect
          if (window.daygleAuth?.redirecting) return;
          reportTimelineError(error.message);
        });
      },
    });
  }
  await loadConfiguredLabels();
  await loadTimeline({ preserveSelection: true });
}).catch((error) => {
  // Skip UI updates if api() triggered a 401 redirect
  if (window.daygleAuth?.redirecting) return;
  window.showToast?.(error.message, true);
  reportTimelineError(error.message);
});

// Re-render the timeline (ticks, segments, list, modal) when the user's
// date_format / time_format changes in another tab. Preserves the
// currently selected camera / day / filter / time range so the user keeps
// what they were looking at - only the rendered formatting changes. The
// From/To time pickers also need to swap between 24h and 12h+AM/PM, so
// they're re-rendered here too (translation handled by renderTimeSelect
// reading selH/selM so a 14:30 selection in 24h mode becomes "2:30 PM"
// in 12h mode instead of snapping back to the defaults).
window.daygleDatePrefsChanged = function daygleDatePrefsChanged() {
  const preservedFrom = els.fromTime ? timeSelectValue(els.fromTime) : TIMELINE_FILTER_TIME_FROM_DEFAULT;
  const preservedTo = els.toTime ? timeSelectValue(els.toTime) : TIMELINE_FILTER_TIME_TO_DEFAULT;
  els.fromTime = renderTimelineTimeSelect('timelineFromTimeMount', preservedFrom || TIMELINE_FILTER_TIME_FROM_DEFAULT);
  els.toTime = renderTimelineTimeSelect('timelineToTimeMount', preservedTo || TIMELINE_FILTER_TIME_TO_DEFAULT);
  if (typeof loadTimeline !== 'function' || !state || !state.payload) return;
  loadTimeline({ preserveSelection: true }).catch((error) => {
    // Skip UI updates if api() triggered a 401 redirect
    if (window.daygleAuth?.redirecting) return;
    reportTimelineError(error.message);
  });
};
