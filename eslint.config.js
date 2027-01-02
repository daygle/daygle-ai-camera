// ESLint flat config for the Daygle AI Camera dashboard (web/) and its
// node:test suites (tests/*.test.js).
//
// The dashboard is browser-vanilla ES2021 (no bundler, no framework): scripts
// share state through `window` globals and are loaded in a fixed order per
// page. The tests run under Node's test runner in ESM. Language options are
// therefore split per-directory rather than set once globally.
//
// Style rules are kept to the recommended set of correctness-only checks (no
// formatting/pedantic rules) - ruff already gates app/ and this config is not
// trying to reformat a 15k-line codebase on introduction. HTML-string
// construction in web/ consistently pairs with the escapeHtml/safeHtml
// helpers in web/utils.js; treat any lint finding there as review feedback,
// not an automatic fix.
//
// web/ scripts are classic (non-module) scripts that share state through
// `window` globals: every page loads a fixed script order (e.g. nav.js →
// utils.js → icons.js → overlay.js → live.js → <page>.js), so page scripts
// legitimately reference helpers and element handles defined in earlier
// scripts. Single-file analysis cannot see those bindings.
//
// The cross-script bindings are therefore declared EXPLICITLY in
// WEB_SHARED_GLOBALS below (each name verified to be defined by the listed
// source script). Both no-undef and no-unused-vars are ERRORS for web/:
// helpers consumed by other scripts carry an explicit
// "ESLint: exported for later/earlier scripts" marker at their definition
// (see utils.js timeAgo, overlay.js playback helpers, live.js page
// hooks), and deliberately-ignored catch bindings follow the `_err`
// convention. A warning here is therefore never expected - fix the code or
// add a justified marker, never bump a count.

import js from '@eslint/js';
import globals from 'globals';

// Cross-script (window) globals between the page scripts: every name here is
// defined by an earlier-loaded script and consumed by later ones. Entries are
// grouped by their defining file (script order per page: nav.js → utils.js →
// icons.js → overlay.js → live.js → <page>.js) so a future editor can see
// where the binding comes from. Names are unique (no-dupe-keys); a name
// defined in several files (e.g. page-local `cameras`/`selectedZoneIndex`
// state) gets ONE entry from its canonical home. When a new cross-script
// binding is introduced, add it here in the same PR; a missing entry fails
// lint as a no-undef error.
const WEB_SHARED_GLOBALS = {
  // web/nav.js - auth bootstrap shared with every page.
  setApiAuth: 'readonly',

  // web/utils.js - shared foundation loaded on every page (API helper,
  // formatters, detection-pill/summary builders, auth/CSRF plumbing, DOM
  // utilities).
  api: 'readonly',
  // web/utils.js - "Ignore small light changes" picker over the motion pixel
  // threshold (Settings and per-camera profiles).
  bindPixelThresholdPresets: 'readonly',
  pixelThresholdPresetHtml: 'readonly',
  syncPixelThresholdPresets: 'readonly',
  // web/utils.js - incremental list rendering and media lifecycle (Item 15).
  // Long lists (activity feed, events, snapshots, recordings) paint their first
  // screen synchronously and append the rest across frames; offscreen <video>
  // and lazy images are released and restored by a shared observer.
  observeMediaLifecycle: 'readonly',
  releaseMediaLifecycle: 'readonly',
  renderIncrementally: 'readonly',
  cameraLabel: 'readonly',
  collectRecordingFaceIdentities: 'readonly',
  continuousPill: 'readonly',
  // web/utils.js - streaming server-side pagination (events, recordings):
  // createCursorPager consumes { items, next_cursor } pages lazily and
  // setLoadMoreSentinel drives "next page" from a scroll sentinel + button.
  createCursorPager: 'readonly',
  daygleSinceParamForRange: 'readonly',
  DETECTION_CONTINUOUS_ICON: 'readonly',
  DETECTION_EYE_ICON: 'readonly',
  DETECTION_MOTION_ICON: 'readonly',
  detectionPill: 'readonly',
  // Shared with overlay.js so object pills match the configured box colours.
  setDetectionPillColors: 'readonly',
  // web/utils.js - sound class ids, listed on the Objects page colour pickers.
  SOUND_CLASS_IDS: 'readonly',
  aiTagPills: 'readonly',
  aiDescriptionTip: 'readonly',
  // web/utils.js - the Play action on an Events or Snapshots row.
  eventPlayAction: 'readonly',
  // web/utils.js - false-positive badge and admin toggle (events, snapshots,
  // recordings; app/false_positives.py).
  eventFalsePositive: 'readonly',
  falsePositiveBadge: 'readonly',
  falsePositiveButton: 'readonly',
  bindFalsePositiveButtons: 'readonly',
  aiDetectionMark: 'readonly',
  recordingLabelVerdict: 'readonly',
  escapeHtml: 'readonly',
  eventFaceIdentities: 'readonly',
  faceIdentityPills: 'readonly',
  formatDate: 'readonly',
  formatDateTime: 'readonly',
  formatTemperature: 'readonly',
  daygleTemperatureSymbol: 'readonly',
  daygleTemperatureInUnit: 'readonly',
  daygleTemperatureFromUnit: 'readonly',
  getDaygleTempUnit: 'readonly',
  formatLogTime: 'readonly',
  formatUserClock: 'readonly',
  formatUserDate: 'readonly',
  GENERIC_TRIGGER_LABELS: 'readonly',
  initDaygleTabs: 'readonly',
  isContinuousOnlyRecording: 'readonly',
  isMotionOnlyRecording: 'readonly',
  isSoundLabel: 'readonly',
  isSoundRecording: 'readonly',
  LIVE_AI_TRACK_KEY: 'readonly',
  LOG_PAGE_SIZE: 'readonly',
  matchesFaceFilter: 'readonly',
  motionConfidenceFor: 'readonly',
  formatMotionFraction: 'readonly',
  motionFractionFor: 'readonly',
  motionFractionOf: 'readonly',
  motionPill: 'readonly',
  normalizeEmailList: 'readonly',
  recordingDetectionSummary: 'readonly',
  recordingHasMotion: 'readonly',
  recordingObjectLabels: 'readonly',
  recordingTriggerLabel: 'readonly',
  recordingTriggerType: 'readonly',
  recordingZoneNames: 'readonly',
  renderTimeSelect: 'readonly',
  requireElements: 'readonly',
  safeHtml: 'readonly',
  setLoadMoreSentinel: 'readonly',
  stopPageInterval: 'readonly',
  setTimeSelectValue: 'readonly',
  showToast: 'readonly',
  startPageInterval: 'readonly',
  stillAlertBadge: 'readonly',
  timeAgo: 'readonly',
  timeSelectValue: 'readonly',
  titleCase: 'readonly',
  logLabel: 'readonly',
  setFieldInactive: 'readonly',
  RECORDINGS_OVERLAY_TOGGLE_KEY: 'readonly',
  TIMELINE_OVERLAY_TOGGLE_KEY: 'readonly',
  // web/utils.js - email recipient picker (Alerts page, Settings > camera
  // offline alerts): users are stored as ``user:<id>`` references.
  toRecipientRefs: 'readonly',
  renderRecipientPicker: 'readonly',
  pickedRecipients: 'readonly',
  // web/utils.js - behavioural tripwire geometry/normalisation (Zones canvas).
  tripwireDefaultLine: 'readonly',
  normalizeTripwire: 'readonly',
  normalizeCoPresence: 'readonly',
  tripwirePoint: 'readonly',
  tripwireForwardNormal: 'readonly',
  tripwireMidpoint: 'readonly',
  normalizeLoiter: 'readonly',
  normalizeTime: 'readonly',
  normalizeActivity: 'readonly',

  // web/zone_rule_shapes.js - per-zone behaviour rule shapes for the Zones
  // page (tripwire, co-presence, AI tag alert, loiter, unusual time, activity)
  // and the shared On/Off pill. Loaded after utils.js, before zone_page_events.js.
  tripwireOf: 'readonly',
  ensureTripwire: 'readonly',
  coPresenceOf: 'readonly',
  ensureCoPresence: 'readonly',
  aiTagsOf: 'readonly',
  ensureAiTags: 'readonly',
  normalizeAiTagInput: 'readonly',
  renderAiTagsCard: 'readonly',
  loiterOf: 'readonly',
  ensureLoiter: 'readonly',
  timeOf: 'readonly',
  ensureTime: 'readonly',
  activityOf: 'readonly',
  ensureActivity: 'readonly',
  normalizeAlertSchedules: 'readonly',
  ruleToggleCell: 'readonly',

  // web/zone_rule_options.js - the group labels and the Add Object list.
  // Loaded after live.js, before zone_rules_panel.js and zone_page_events.js.
  objectGroupLabels: 'readonly',
  objectRuleOptions: 'readonly',

  // web/zone_rule_cards.js - the per-zone rule card markup for the Zones
  // page (line crossing, co-presence, loitering, unusual time, activity
  // spike). Loaded after zone_rule_shapes.js, before zone_page_events.js.
  tripwireToggleField: 'readonly',
  renderTripwireCard: 'readonly',
  renderCoPresenceCard: 'readonly',
  renderLoiterCard: 'readonly',
  renderTimeCard: 'readonly',
  renderActivityCard: 'readonly',

  // web/zone_rule_helpers.js - the per-zone rule state helpers: motion
  // trigger presets, the object/face rule lookup and defaults, the size and
  // shape limits, and normalizeObjectRules. Loaded after zone_rule_cards.js,
  // before the card renderers and zone_page_events.js.
  defaultObjectRule: 'readonly',
  optionalFraction: 'readonly',
  BOX_AREA_MIN: 'readonly',
  BOX_AREA_MAX: 'readonly',
  motionRuleOf: 'readonly',
  ensureMotionRule: 'readonly',
  setMotionTrigger: 'readonly',
  motionTriggerPreset: 'readonly',
  effectiveMotionTrigger: 'readonly',
  motionConfirmCycles: 'readonly',
  MOTION_TRIGGER_PRESETS: 'readonly',
  MOTION_TRIGGER_MIN: 'readonly',
  MOTION_TRIGGER_MAX: 'readonly',
  DEFAULT_MOTION_TRIGGER: 'readonly',
  faceRuleOf: 'readonly',
  ensureFaceRule: 'readonly',
  objectBoxLimits: 'readonly',
  objectBoxLimitCount: 'readonly',
  openObjectLimitPanels: 'readonly',
  BOX_ASPECT_MIN: 'readonly',
  BOX_ASPECT_MAX: 'readonly',
  normalizeObjectRules: 'readonly',

  // web/icons.js - SVG icon registry consumed across pages.
  ICONS: 'readonly',

  // web/overlay.js - canvas overlay helpers (recordings/timeline playback).
  configuredOverlayLabels: 'readonly',
  overlayBoxColorsReady: 'readonly',
  setOverlayBoxColors: 'readonly',
  overlayColorForDetection: 'readonly',
  drawDetectionBoxesOnCanvas: 'readonly',
  filterObjectPriorityDetections: 'readonly',
  projectDetections: 'readonly',
  resizeOverlayCanvas: 'readonly',
  sampleTrackAtTime: 'readonly',

  // web/library_filters.js - the filter bar shared by the Events, Recordings
  // and Snapshots pages (loaded after utils.js, before the page script).
  createLibraryFilters: 'readonly',
  libraryDefaultQuery: 'readonly',
  LIBRARY_GROUP_PREFIX: 'readonly',
  // Also used by timeline.js (which loads library_filters.js) for today's
  // local YYYY-MM-DD.
  libraryLocalDateString: 'readonly',

  // web/detection_log.js - the recording detection log (kept + dropped
  // detections per check) and its dropped-box overlay, used by recordings.js.
  detectionLogHtml: 'readonly',
  detectionLogSummary: 'readonly',
  detectionLogText: 'readonly',
  drawDroppedBoxesOnCanvas: 'readonly',
  droppedDetectionsAtTime: 'readonly',

  // web/clip_timeline.js - clip segment timeline shared by the recordings and
  // timeline playback pages (loaded after overlay.js, before the page script).
  nudgeClipTime: 'readonly',
  renderClipTimeline: 'readonly',
  resetClipTimeline: 'readonly',
  seekClipFromClientX: 'readonly',
  updateClipTimelinePlayhead: 'readonly',

  // web/live.js - live-view page frame: shared element handles and page
// state; page scripts loaded after live.js reference these. The four mutable
// page-state names are 'writable' (declared with `let` in their defining
// script and reassigned by consumer scripts).
  CLOSE_DRAFT_DISTANCE_PX: 'readonly',
  cameraDetection: 'readonly',
  clamp: 'readonly',
  formatMotionShare: 'readonly',
  liveEls: 'readonly',
  normalizePoint: 'readonly',
  refreshDetectionStatus: 'readonly',
  refreshFrame: 'readonly',
  roundCoord: 'readonly',
  selectedCamera: 'writable',
  selectedZoneIndex: 'writable',
  setSelectedCamera: 'readonly',
  availableLabels: 'writable',
  labelGroupNames: 'writable',

  // web/profile-fields.js - camera Day/Night profile field definitions and
  // summary, shared by Settings > Camera Profiles and the Cameras page.
  PROFILE_FIELD_GROUPS: 'readonly',
  parseProfileField: 'readonly',
  profileSummary: 'readonly',

  // web/cameras.js - camera list state referenced by later page scripts.
  cameras: 'writable',

  // web/zone_canvas.js - canvas draw and drag for the Zones page (polygon
  // drafting, zone/point/tripwire dragging, the full-frame shortcut).
  // Loaded after live.js, before zone_page_events.js.
  bindZoneDrawing: 'readonly',
  renderDraftPolygon: 'readonly',
  draftPolygon: 'writable',

  // web/zone_canvas_markup.js - the frame-overlay markup for one zone: its
  // polygon and label, corner and mid-edge handles, ignore-area boxes and the
  // tripwire line. Loaded after zone_canvas.js, before zone_page_events.js.
  renderZoneBox: 'readonly',
  updateZoneOverlayGeometry: 'readonly',
  renderTripwireOverlay: 'readonly',
  renderIgnoreAreaList: 'readonly',
  // Read by web/zone_row_bindings.js's remove-spot handler on the zone row.
  zoneIgnoreAreas: 'readonly',

  // web/zone_detect_window.js - the Detect From and Detect Until selects for
  // a zone rule. Loaded after utils.js, before the card renderers.
  detectWindowFields: 'readonly',

  // web/zone_detection_cards.js - the object, motion and face cards for one
  // zone, built on every render. Loaded after zone_rule_cards.js, before
  // zone_page_events.js.
  renderObjectRules: 'readonly',
  renderMotionCard: 'readonly',
  renderFaceCard: 'readonly',
  percentValue: 'readonly',

  // web/zone_rule_bindings.js - the event wiring for every per-area rule card
  // on the Zones page. Loaded after zone_detection_cards.js, before zone_page_events.js.
  bindObjectRuleControls: 'readonly',

  // web/zone_geometry.js - the zone polygon shape helpers: the full-frame
  // test, the in-session undo of a shape conversion, rectangle points and the
  // stored bounds. Loaded after zone_rule_cards.js, before zone_page_events.js.
  isFullFrameZone: 'readonly',
  convertZoneToFullFrame: 'readonly',
  restorePreviousZoneShape: 'readonly',
  undoLastShapeConversion: 'readonly',
  rectanglePoints: 'readonly',
  updateZoneBounds: 'readonly',

  // web/zone_frame_view.js - the camera-frame and overlay view helpers: the
  // visible image rectangle, the overlay sync, the area counter and the
  // selection classes. Loaded after zone_geometry.js, before zone_page_events.js.
  syncZoneOverlayToImage: 'readonly',
  updateZonesStats: 'readonly',
  updateSelectionStyles: 'readonly',

  // web/zone_card_colors.js - the card accent colours: the group colours
  // from the Objects settings, the shared palette fallback and the first
  // paint. Loaded after overlay.js and live.js.
  applyZoneCardColors: 'readonly',

  // web/zone_rules_panel.js - the per-area rules panel: the area header, the
  // Add Object picker and the card list. Loaded after the card scripts,
  // before zone_list.js and zone_page_events.js.
  renderObjectDetectionRules: 'readonly',

  // web/zone_row_bindings.js - the event wiring for the zone rows: name,
  // enabled, ignore areas, per-area save, shape switch, delete and row
  // select. Loaded after zone_rules_panel.js, before zone_list.js.
  bindZoneControls: 'readonly',

  // web/zone_rule_field_bindings.js - the field bindings for the rule
  // controls: rule On and Record, detect window, min confidence, size and
  // shape limits and their panel toggle. Loaded after zone_row_bindings.js.
  bindRuleFields: 'readonly',

  // web/zone_save_state.js - the dirty flag and the save controls: the
  // unsaved banner, the per-area Save reveal and the busy state. Loaded
  // after zone_rule_field_bindings.js, before zone_list.js.
  hasUnsavedZoneChanges: 'writable',
  markZoneUnsaved: 'readonly',
  markZoneSaved: 'readonly',
  setZoneSaving: 'readonly',

  // web/zone_normalize.js - the zone normalization shared by the save path,
  // the shape helpers and the zone list. Loaded after zone_geometry.js,
  // before zone_list.js.
  normalizeZone: 'readonly',

  // web/zone_save_path.js - the rule key lookup and the save request.
  // Loaded after zone_save_state.js, before zone_list.js.
  parseZoneRuleKey: 'readonly',
  saveZones: 'readonly',

  // web/zone_list.js - the zone list rows for the Zones page, built from the
  // current zones on every render. Loaded after zone_canvas_markup.js, before
  // zone_page_events.js.
  renderZones: 'readonly',

  // web/zone_add_label.js - the label text on the Add Zone Draw polygon
  // button, so the icon beside it survives. Loaded after live.js, before
  // zone_canvas.js.
  setAddZoneLabel: 'readonly',

  // web/zone_editor_state.js - the page state for the Zones editor: the
  // selected area index, the polygon drawing flag and the set of expanded rule
  // cards. Loaded after live.js, before zone_canvas.js. drawingMode is declared
  // with `let` here and reassigned by the canvas script; draftPolygon and
  // zoneDrag live in zone_canvas.js with the pointer code.
  drawingMode: 'writable',
  // Read by web/zone_rule_bindings.js when it wires the rule cards.
  expandedZoneRules: 'readonly',
};

export default [
  {
    // web/zones.bundle.js is generated from the web/zone_*.js sources, which
    // are linted themselves (scripts/build_zones_bundle.mjs).
    ignores: ['node_modules/', 'coverage/', 'data/', 'models/', '.venv/', '.audit-*/', 'app/', 'web/zones.bundle.js'],
  },
  js.configs.recommended,
  {
    files: ['web/**/*.js'],
    languageOptions: {
      ecmaVersion: 2021,
      sourceType: 'script',
      globals: {
        ...globals.browser,
        ...WEB_SHARED_GLOBALS,
      },
    },
    rules: {
      // Strict: unused vars are bugs or stale code. Cross-script exports
      // carry a documented "ESLint: exported ..." disable marker at their
      // definition; deliberately-ignored catches are named (_err) via
      // caughtErrorsIgnorePattern. Any failure here is actionable.
      'no-unused-vars': ['error', { caughtErrorsIgnorePattern: '^_' }],
      // WEB_SHARED_GLOBALS names are declared with top-level const/let/function
      // in their defining scripts (that lexical binding IS the cross-script
      // sharing mechanism), so this rule fires a false positive in every
      // defining file. Its protection is redundant for classic scripts: a
      // duplicate lexical declaration is a SyntaxError at parse/load time
      // (same file) or when the second script loads (cross-file).
      'no-redeclare': 'off',
    },
  },
  {
    // The shared clip timeline reads the playback page's own element handles
    // and current recording, declared at top level by BOTH recordings.js and
    // timeline.js (whichever page loaded it). Scoped to this file so other
    // scripts cannot silently rely on a page-local name.
    files: ['web/clip_timeline.js'],
    languageOptions: {
      globals: {
        els: 'readonly',
        activeRecording: 'readonly',
      },
    },
  },
  {
    files: ['tests/**/*.js', 'tests/**/*.mjs', 'scripts/**/*.mjs'],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: {
        ...globals.node,
      },
    },
  },
];
