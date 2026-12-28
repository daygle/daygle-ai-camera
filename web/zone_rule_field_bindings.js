// The field bindings for the rule controls on the Zones page, split out of
// web/zones.js: the rule On and Record checkboxes, the Detect From and
// Detect Until selects, the min-confidence input, the Size and Shape number
// inputs, and the Size and Shape panel toggle.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_row_bindings.js and before web/zone_list.js (see ZONE_SCRIPTS in
// scripts/build_zones_bundle.mjs). It shares its names through the page globals, exactly as
// before the split. Those names are listed in WEB_SHARED_GLOBALS in
// eslint.config.js.
//
// bindRuleFields runs after the rules panel is rendered, from the card
// binders in web/zone_rule_bindings.js. Every handler finds its rule through
// parseZoneRuleKey at change time, so a re-render never leaves it bound to a
// stale rule.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindRuleFields() {
  const checkboxBindings = [
    ['zoneRuleEnabled', 'enabled'],
    ['zoneRuleRecord', 'record_on_detect'],
  ];
  checkboxBindings.forEach(([datasetKey, ruleKey]) => {
    document.querySelectorAll(`input[type="checkbox"][data-${datasetKey.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`)}]`).forEach((cb) => {
      cb.addEventListener('change', () => {
        const { zoneIndex, rule } = parseZoneRuleKey(cb.dataset[datasetKey]);
        if (!rule) return;
        rule[ruleKey] = cb.checked;
        cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
        // Re-render so the row's On/Off pill and enabled styling update live.
        renderObjectDetectionRules();
        markZoneUnsaved();
      });
    });
  });
  document.querySelectorAll('select[data-zone-detect-window]').forEach((select) => {
    select.addEventListener('change', () => {
      const { rule } = parseZoneRuleKey(select.dataset.zoneDetectWindow);
      if (!rule) return;
      rule[select.dataset.windowField] = select.value || null;
      markZoneUnsaved();
    });
  });
  // Min-confidence control: number input with clamping (0.01-1).
  const MIN_CONF = 0.01;
  document.querySelectorAll('input[data-zone-rule-confidence-value]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const key = inp.dataset.zoneRuleConfidenceValue;
      const { zoneIndex, rule } = parseZoneRuleKey(key);
      if (!rule) return;
      const value = clamp(Number(inp.value) || MIN_CONF, MIN_CONF, 1);
      rule.min_confidence = value;
      inp.value = value;
      cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
      markZoneUnsaved();
    });
  });
  // Size & Shape limits: blank clears a limit; areas are typed as a percentage
  // of the frame and stored as a fraction.
  const percentToFraction = (value) => {
    const percent = optionalFraction(value, BOX_AREA_MIN * 100, BOX_AREA_MAX * 100);
    return percent == null ? null : Math.round(percent * 1e4) / 1e6;
  };
  const aspectValue = (value) => optionalFraction(value, BOX_ASPECT_MIN, BOX_ASPECT_MAX);
  const numberBindings = [
    ['zoneRuleMinArea', 'min_box_area', percentToFraction],
    ['zoneRuleMaxArea', 'max_box_area', percentToFraction],
    ['zoneRuleMinAspect', 'min_aspect_ratio', aspectValue],
    ['zoneRuleMaxAspect', 'max_aspect_ratio', aspectValue],
  ];
  // Note: ``max_confidence`` is intentionally not exposed in the GUI -- the
  // frontend always writes the 1.0 (no upper limit) default so rules keep
  // their legacy behavior. The backend still normalizes and honors the field
  // (and the AlertEngine gates on it) for any config that sets it via API.
  numberBindings.forEach(([datasetKey, ruleKey, transform]) => {
    document.querySelectorAll(`input[type="number"][data-${datasetKey.replace(/[A-Z]/g, (m) => `-${m.toLowerCase()}`)}]`).forEach((inp) => {
      inp.addEventListener('change', () => {
        const { zoneIndex, rule } = parseZoneRuleKey(inp.dataset[datasetKey]);
        if (!rule) return;
        rule[ruleKey] = transform(inp.value);
        Object.assign(rule, objectBoxLimits(rule));
        cameraDetection().zones[zoneIndex].object_labels = normalizeObjectRules(cameraDetection().zones[zoneIndex]).filter((item) => item.label !== 'motion' && item.label !== 'face').map((item) => item.label);
        // Show the clamped value and refresh the toggle's limit count in place
        // (a full re-render would steal focus while tabbing between fields).
        const shown = rule[ruleKey];
        inp.value = shown == null ? '' : (ruleKey.endsWith('_box_area') ? percentValue(shown) : shown);
        const badge = document.querySelector(`[data-zone-rule-limits-toggle="${inp.dataset[datasetKey]}"] .zone-rule-limits-count`);
        const count = objectBoxLimitCount(rule);
        if (badge) {
          badge.textContent = count;
          badge.hidden = !count;
        }
        markZoneUnsaved();
      });
    });
  });
  document.querySelectorAll('[data-zone-rule-limits-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const panel = document.querySelector(`[data-zone-rule-limits-for="${btn.dataset.zoneRuleLimitsToggle}"]`);
      if (!panel) return;
      const show = panel.hasAttribute('hidden');
      if (show) panel.removeAttribute('hidden'); else panel.setAttribute('hidden', '');
      btn.setAttribute('aria-expanded', String(show));
      btn.classList.toggle('is-open', show);
      if (show) openObjectLimitPanels.add(btn.dataset.limitsPanel); else openObjectLimitPanels.delete(btn.dataset.limitsPanel);
    });
  });
}
