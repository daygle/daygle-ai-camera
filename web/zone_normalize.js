// Zone normalization for the Zones page, split out of web/zones.js: one
// zone in, the same zone with its points, rule list, derived motion and face
// flags, optional tripwire, co-presence, loiter, time and activity rules and
// its bounds brought to the shape the backend stores.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_rule_helpers.js and web/zone_geometry.js, and before
// web/zone_list.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). It shares its
// names through the page globals, exactly as before the split. Those names
// are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// normalizeZone runs before every save and after every shape edit, from the
// canvas script, the shape helpers and the zone list. An optional rule that
// normalizes away is deleted, not set to null, so a zone without one keeps
// its canonical shape.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function normalizeZone(zone) {
  const sourcePoints = Array.isArray(zone.points) && zone.points.length >= 3 ? zone.points : rectanglePoints(zone);
  zone.points = sourcePoints.map(normalizePoint);
  zone.object_rules = normalizeObjectRules(zone);
  zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((rule) => rule.label);
  // Derive the `monitor_motion` flag from the rule list, matching what the
  // backend's normalize_monitoring_zones() stores, so the live page reads the
  // same value before the next reload.
  zone.monitor_motion = zone.object_rules.some(
    (rule) => String(rule.label || '').trim().toLowerCase() === 'motion'
      && rule.enabled !== false
  );
  // Same derived flag for the Faces axis.
  zone.monitor_faces = zone.object_rules.some(
    (rule) => String(rule.label || '').trim().toLowerCase() === 'face'
      && rule.enabled !== false
  );
  // Normalise (or drop) the optional line-crossing tripwire so the in-memory
  // shape matches what the backend stores: a valid line is clamped/rounded, an
  // absent or degenerate one is removed so the zone keeps its canonical shape.
  const tripwire = normalizeTripwire(zone.tripwire);
  if (tripwire) zone.tripwire = tripwire;
  else if ('tripwire' in zone) delete zone.tripwire;
  // Same for the optional multi-object co-presence rule.
  const coPresence = normalizeCoPresence(zone.co_presence);
  if (coPresence) zone.co_presence = coPresence;
  else if ('co_presence' in zone) delete zone.co_presence;
  // Same for the optional loiter rule (Tier 2): normalise when present, drop
  // otherwise so a zone without one keeps its canonical shape.
  const loiter = normalizeLoiter(zone.loiter);
  if (loiter) zone.loiter = loiter;
  else if ('loiter' in zone) delete zone.loiter;
  // And the optional unusual time-of-day rule (Tier 2).
  const timeRule = normalizeTime(zone.time_of_day);
  if (timeRule) zone.time_of_day = timeRule;
  else if ('time_of_day' in zone) delete zone.time_of_day;
  // And the optional activity-spike rule (Tier 2).
  const activity = normalizeActivity(zone.activity_spike);
  if (activity) zone.activity_spike = activity;
  else if ('activity_spike' in zone) delete zone.activity_spike;
  updateZoneBounds(zone);
  return zone;
}
