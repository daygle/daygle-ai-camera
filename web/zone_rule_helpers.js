// The per-zone rule state helpers for the Zones page, split out of
// web/zones.js: the motion trigger presets and their clamping, the object
// and face rule lookup and defaults, the optional object size/shape limits
// and normalizeObjectRules.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_cards.js and before the card renderers and web/zone_page_events.js
// (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its names through the page globals,
// exactly as before the split. Those names are listed in
// WEB_SHARED_GLOBALS in eslint.config.js.
//
// The rules are plain object rules on the backend (label motion or face,
// plus one rule per object class): these helpers locate or materialize
// them, and normalizeObjectRules rebuilds the full rule shape that the card
// renderers, the binders and the save path all send back.

// Coerce a per-zone motion override to a clamped number, or null ("inherit").
// Blank/empty/non-numeric all become null so clearing the field drops the
// override rather than sending 0. Mirrors the backend _optional_fraction.
function optionalFraction(value, min, max) {
  if (value == null || value === '') return null;
  const number = Number(value);
  if (!Number.isFinite(number)) return null;
  return Math.round(Math.max(min, Math.min(max, number)) * 1e6) / 1e6;
}

// "Trigger when X% of this zone moves" presets. Mirrors the backend bounds in
// app/zone_schema.py (MOTION_TRIGGER_MIN / MOTION_TRIGGER_MAX).
const MOTION_TRIGGER_PRESETS = [
  { value: 0.005, label: 'Very Sensitive' },
  { value: 0.01, label: 'Sensitive' },
  { value: 0.02, label: 'Normal' },
  { value: 0.04, label: 'Relaxed' },
];
const MOTION_TRIGGER_MIN = 0.0005;
const MOTION_TRIGGER_MAX = 0.5;
const DEFAULT_MOTION_TRIGGER = 0.02;
const MAX_MOTION_CONFIRM_CYCLES = 5;
const DEFAULT_MOTION_CONFIRM_CYCLES = 2;

// The share of the zone's pixels that must change for its motion to count.
// A motion rule without one runs at the default (matches app/zone_schema.py).
function effectiveMotionTrigger(rule) {
  return optionalFraction(rule?.trigger_fraction, MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX) ?? DEFAULT_MOTION_TRIGGER;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function motionTriggerPreset(trigger) {
  return MOTION_TRIGGER_PRESETS.find((preset) => Math.abs(preset.value - trigger) < 1e-6) || null;
}

function motionConfirmCycles(rule) {
  const cycles = Number.parseInt(rule?.confirm_cycles ?? DEFAULT_MOTION_CONFIRM_CYCLES, 10);
  if (!Number.isFinite(cycles)) return DEFAULT_MOTION_CONFIRM_CYCLES;
  return Math.max(1, Math.min(MAX_MOTION_CONFIRM_CYCLES, cycles));
}

// Store a trigger on the rule. Motion fires on the trigger alone, so the
// backend opens the confidence window to match (app/zone_schema.py).
// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function setMotionTrigger(rule, trigger) {
  rule.trigger_fraction = optionalFraction(trigger, MOTION_TRIGGER_MIN, MOTION_TRIGGER_MAX) ?? DEFAULT_MOTION_TRIGGER;
  rule.min_confidence = 0;
  rule.max_confidence = 1;
}

function defaultObjectRule(label = '') {
  const normalized = String(label || '').trim().toLowerCase();
  // Motion and faces are non-object-class axes with a 0.45 canonical default
  // (matching zone_motion_min_confidence and the global Face Confidence
  // setting); object classes default to 0.5.
  const baseConfidence = normalized === 'motion' ? 0 : (normalized === 'face' ? 0.45 : 0.5);
  return {
    label: normalized,
    enabled: true,
    record_on_detect: true,
    min_confidence: baseConfidence,
    max_confidence: 1,
    // "Trigger when X% of this zone moves" and "Must last: N checks" (motion
    // rule only). A new motion rule starts on Normal.
    trigger_fraction: normalized === 'motion' ? DEFAULT_MOTION_TRIGGER : null,
    confirm_cycles: normalized === 'motion' ? DEFAULT_MOTION_CONFIRM_CYCLES : null,
    email_enabled: false,
    email_recipients: [],
    push_enabled: false,
    active_start: null,
    active_end: null,
    notify_start: null,
    notify_end: null,
  };
}

// Motion is stored as a plain object rule (label 'motion') on the backend so
// the runtime gating (confidence window, record, cooldown, alerts, schedule)
// stays identical, but the GUI presents it as its own card with a single
// toggle instead of a row in the object table. These helpers locate or
// materialize the underlying rule.
function motionRuleOf(zone) {
  if (!zone || !Array.isArray(zone.object_rules)) return null;
  return zone.object_rules.find((rule) => String(rule.label || '').trim().toLowerCase() === 'motion') || null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function ensureMotionRule(zone) {
  const existing = motionRuleOf(zone);
  if (existing) return existing;
  const rule = defaultObjectRule('motion');
  zone.object_rules.push(rule);
  return rule;
}

// Canonical per-axis confidence defaults shared by every normalization path.
function baseConfidenceFor(label) {
  const normalized = String(label || '').trim().toLowerCase();
  return (normalized === 'motion' || normalized === 'face') ? 0.45 : 0.5;
}

// Faces follow the exact motion pattern: stored as a plain object rule
// (label 'face') so backend gating (confidence window, record, alerts,
// schedule) stays identical, presented as its own card. A camera
// with at least one enabled Face rule scopes ALL face processing to those
// zones -- faces detected elsewhere are dropped before recognition runs.
function faceRuleOf(zone) {
  if (!zone || !Array.isArray(zone.object_rules)) return null;
  return zone.object_rules.find((rule) => String(rule.label || '').trim().toLowerCase() === 'face') || null;
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for zone_rule_bindings.js
function ensureFaceRule(zone) {
  const existing = faceRuleOf(zone);
  if (existing) return existing;
  const rule = defaultObjectRule('face');
  zone.object_rules.push(rule);
  return rule;
}

// Optional object size / shape limits (object rules only). Mirrors
// app/zone_schema.py::_object_box_limits: area is the box's share of the frame,
// aspect is width / height in real pixels, null = no limit, and a max below its
// min is raised to the min.
const BOX_AREA_MIN = 0.0001;
const BOX_AREA_MAX = 1;
const BOX_ASPECT_MIN = 0.05;
const BOX_ASPECT_MAX = 20;

function objectBoxLimits(rule) {
  const label = String(rule?.label || '').trim().toLowerCase();
  if (label === 'motion' || label === 'face') {
    return { min_box_area: null, max_box_area: null, min_aspect_ratio: null, max_aspect_ratio: null };
  }
  const minArea = optionalFraction(rule.min_box_area, BOX_AREA_MIN, BOX_AREA_MAX);
  let maxArea = optionalFraction(rule.max_box_area, BOX_AREA_MIN, BOX_AREA_MAX);
  if (minArea != null && maxArea != null) maxArea = Math.max(minArea, maxArea);
  const minAspect = optionalFraction(rule.min_aspect_ratio, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  let maxAspect = optionalFraction(rule.max_aspect_ratio, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  if (minAspect != null && maxAspect != null) maxAspect = Math.max(minAspect, maxAspect);
  return { min_box_area: minArea, max_box_area: maxArea, min_aspect_ratio: minAspect, max_aspect_ratio: maxAspect };
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
function objectBoxLimitCount(rule) {
  return ['min_box_area', 'max_box_area', 'min_aspect_ratio', 'max_aspect_ratio'].filter((key) => rule[key] != null).length;
}

// Size & Shape panels the operator has open, keyed by "zoneIndex:rule id", so a
// re-render (toggling Detect, editing a value) does not snap them shut.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
const openObjectLimitPanels = new Set();

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts and the card scripts
function normalizeObjectRules(zone) {
  if (Array.isArray(zone.object_rules) && zone.object_rules.length) {
    return zone.object_rules.map((rule, ruleIndex) => ({ ...defaultObjectRule(rule?.label), ...rule, id: rule?.id || `${String(rule?.label || 'rule').trim().toLowerCase()}-${ruleIndex + 1}` }))
      .map((rule) => ({
        ...rule,
        label: String(rule.label || '').trim().toLowerCase(),
        enabled: rule.enabled !== false,
        record_on_detect: rule.record_on_detect !== false,
        // The detect window (rule-level) gates recording and alerts.
        active_start: rule.active_start || null,
        active_end: rule.active_end || null,
        min_confidence: clamp(Number(rule.min_confidence ?? baseConfidenceFor(rule.label)), 0, 1),
        // Upper bound of the confidence window. Defaults to 1 (no cap) and is
        // never allowed below min_confidence so the [min, max] band is valid.
        max_confidence: Math.max(
          clamp(Number(rule.min_confidence ?? baseConfidenceFor(rule.label)), 0, 1),
          clamp(Number(rule.max_confidence ?? 1), 0, 1),
        ),
        trigger_fraction: String(rule.label || '').trim().toLowerCase() === 'motion'
          ? effectiveMotionTrigger(rule) : null,
        confirm_cycles: String(rule.label || '').trim().toLowerCase() === 'motion'
          ? motionConfirmCycles(rule) : null,
        ...objectBoxLimits(rule),
      }))
      .map((rule) => {
        // Schedules are the source of truth; this also sets the rule-level
        // email/push/window summary the editor shows.
        normalizeAlertSchedules(rule);
        return rule;
      })
      .filter((rule) => Boolean(rule.label));
  }
  return [];
}
