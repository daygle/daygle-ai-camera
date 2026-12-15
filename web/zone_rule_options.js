// The rule option lists for the Zones page, split out of web/zones.js: the
// umbrella group labels from the Objects page, and the Add Object list of
// object classes and groups.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after web/live.js and
// before web/zone_rules_panel.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs). The
// rule cards call it at render time, so their load order does not matter.
// It shares its names through the page globals, exactly as before the
// split. Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// objectGroupLabels runs from the rule cards, objectRuleOptions from the
// rules panel. Both read the group and label lists live.js loaded, so a
// renamed or new group shows up on the next render.

// Umbrella group labels: a single rule that matches ANY member class. The
// groups are managed on the Objects page (app/label_groups.py) and loaded by
// live.js into labelGroupNames, so renamed or new groups show up here as-is.
// Useful when a subject is easily mislabeled between related classes (e.g. an
// IR-lit cat read as a dog).
function objectGroupLabels() {
  return (labelGroupNames || []).map((name) => ({ value: name, label: titleCase(name) }));
}

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function objectRuleOptions(selectedLabel) {
  const groupLabels = objectGroupLabels();
  const groupValues = new Set(groupLabels.map((group) => group.value));
  // Group names are rendered as dedicated options below, so keep them out of the
  // per-class list even when one is the currently selected value.
  const labels = [...new Set([...availableLabels, selectedLabel].filter((l) => Boolean(l) && l !== 'motion' && l !== 'face' && !groupValues.has(l)))];
  // Display labels in title case for readability; the value attribute stays
  // raw lowercase because rule.label is the canonical lookup key used by
  // defaultObjectRule, normalizeObjectRules, and backend filters.
  const coco = labels.map((label) => `<option value="${escapeHtml(label)}" ${label === selectedLabel ? 'selected' : ''}>${escapeHtml(titleCase(label))}</option>`).join('');
  const groups = groupLabels.map((group) => `<option value="${escapeHtml(group.value)}" ${group.value === selectedLabel ? 'selected' : ''}>${escapeHtml(group.label)}</option>`).join('');
  // Motion is not an object class: it gets its own dedicated per-zone card
  // (renderMotionCard) with a single toggle, so it stays out of this list.
  return `<option value="">Add Object...</option><optgroup label="Groups">${groups}</optgroup>${coco}`;
}
