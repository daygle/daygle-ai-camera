// The card binders for the Zones page, split out of web/zones.js: the event
// wiring for every per-area rule card - object classes, motion, face, line
// crossing, co-presence, loitering, AI tag alerts, unusual time and the
// activity spike - plus bindObjectRuleControls, which the renderer calls.
//
// This is a classic script, concatenated unchanged into web/zones.bundle.js: it loads after
// web/zone_detection_cards.js and before web/zone_page_events.js (see ZONE_SCRIPTS in scripts/build_zones_bundle.mjs).
// It shares its names through the page globals, exactly as before the split.
// Those names are listed in WEB_SHARED_GLOBALS in eslint.config.js.
//
// Each binder finds its card by the data attributes that
// web/zone_detection_cards.js (object, motion, face) and
// web/zone_rule_cards.js (line crossing, co-presence, loitering, AI tags,
// time, activity) build. A rename on either side drops the handler instead
// of throwing, so the card looks fine but does nothing. Every change marks
// the page unsaved and re-renders through renderZones or
// renderObjectDetectionRules in web/zone_rules_panel.js.

// eslint-disable-next-line no-unused-vars -- ESLint: exported for the other zone scripts
function bindObjectRuleControls() {
  document.querySelectorAll('[data-add-zone-rule]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = select.value;
      if (!label) return;
      const zones = cameraDetection().zones;
      const zone = zones[Number(select.dataset.addZoneRule)];
      zone.object_rules = normalizeObjectRules(zone);
      zone.object_rules.push({ ...defaultObjectRule(label), id: `${label}-${Date.now()}-${Math.random().toString(36).slice(2, 7)}` });
      zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((rule) => rule.label);
      renderZones();
      markZoneUnsaved();
    });
  });
  bindMotionControls();
  bindFaceControls();
  bindTripwireControls();
  bindCoPresenceControls();
  bindLoiterControls();
  bindTimeControls();
  bindActivityControls();
  bindAiTagsControls();
  document.querySelectorAll('[data-delete-zone-rule]').forEach((button) => {
    button.addEventListener('click', () => {
      const zones = cameraDetection().zones;
      const { zoneIndex, ruleIndex } = parseZoneRuleKey(button.dataset.deleteZoneRule);
      const removedRule = zones[zoneIndex]?.object_rules?.[ruleIndex];
      if (!removedRule) return;
      const displayLabel = titleCase(removedRule.label || '');
      const enabledFlip = [];
      if (removedRule.enabled !== false) enabledFlip.push('detection');
      if (removedRule.record_on_detect !== false) enabledFlip.push('recording');
      if (removedRule.email_enabled === true) enabledFlip.push('email alerts');
      if (removedRule.push_enabled === true) enabledFlip.push('push notifications');
      const activeHint = enabledFlip.length
        ? ` This rule currently has ${enabledFlip.join(' and ')} enabled.`
        : '';
      if (!window.confirm(`Delete the ${displayLabel} rule from this zone?${activeHint}`)) return;
      expandedZoneRules.delete(button.dataset.deleteZoneRule);
      const removedLabel = String(removedRule.label || '').trim().toLowerCase();
      zones[zoneIndex].object_rules.splice(ruleIndex, 1);
      if (removedLabel === 'motion') {
        // Keep the derived flag consistent before the next renderZones().
        zones[zoneIndex].monitor_motion = false;
      }
      zones[zoneIndex].object_labels = zones[zoneIndex].object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((r) => r.label);
      renderZones();
      markZoneUnsaved();
    });
  });
  bindRuleFields();
}

// Motion card controls are limited to the trigger (preset or custom %), how
// long motion must last, and the Record toggle. Alert delivery,
// schedules, and cooldowns are edited on Alerts. Data attributes carry the
// bare zone index; the motion rule itself is looked up by label so reordering
// object rules never breaks these bindings.
function bindMotionControls() {
  document.querySelectorAll('[data-zone-motion-toggle]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = cameraDetection().zones[Number(cb.dataset.zoneMotionToggle)];
      if (!zone) return;
      const rule = motionRuleOf(zone);
      if (cb.checked) ensureMotionRule(zone).enabled = true;
      else if (rule) rule.enabled = false;
      // Keep the derived flag in sync immediately; normalizeZone() also
      // derives it from the enabled motion rule on every render/save.
      zone.monitor_motion = cb.checked;
      zone.object_labels = zone.object_rules.filter((r) => r.label !== 'motion' && r.label !== 'face').map((r) => r.label);
      // Re-render so the sensitivity/gate body appears or collapses with the toggle.
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = motionRuleOf(cameraDetection().zones[Number(cb.dataset.zoneMotionRecord)]);
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      markZoneUnsaved();
    });
  });
  // Trigger preset: picking one stores it; "Custom" opens the Advanced row
  // so the percentage can be typed.
  document.querySelectorAll('[data-zone-motion-trigger]').forEach((select) => {
    select.addEventListener('change', () => {
      const zoneIndex = Number(select.dataset.zoneMotionTrigger);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      if (select.value === 'custom') {
        setMotionTrigger(rule, effectiveMotionTrigger(rule));
        const row = document.querySelector(`[data-zone-motion-advanced-for="${zoneIndex}"]`);
        row?.removeAttribute('hidden');
        document.querySelector(`[data-zone-motion-advanced-toggle="${zoneIndex}"]`)?.setAttribute('aria-expanded', 'true');
        document.querySelector(`[data-zone-motion-trigger-custom="${zoneIndex}"]`)?.focus();
      } else {
        setMotionTrigger(rule, Number(select.value));
        const custom = document.querySelector(`[data-zone-motion-trigger-custom="${zoneIndex}"]`);
        if (custom) custom.value = Number((rule.trigger_fraction * 100).toFixed(3));
      }
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-trigger-custom]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const zoneIndex = Number(inp.dataset.zoneMotionTriggerCustom);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      const percent = Number(inp.value);
      setMotionTrigger(rule, Number.isFinite(percent) ? percent / 100 : DEFAULT_MOTION_TRIGGER);
      inp.value = Number((rule.trigger_fraction * 100).toFixed(3));
      const select = document.querySelector(`[data-zone-motion-trigger="${zoneIndex}"]`);
      if (select) {
        const preset = motionTriggerPreset(rule.trigger_fraction);
        select.value = preset ? String(preset.value) : 'custom';
        const customOption = select.querySelector('option[value="custom"]');
        if (customOption) customOption.textContent = preset ? 'Custom...' : `Custom · ${formatMotionShare(rule.trigger_fraction)}`;
      }
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-motion-cycles]').forEach((select) => {
    select.addEventListener('change', () => {
      const zoneIndex = Number(select.dataset.zoneMotionCycles);
      const rule = motionRuleOf(cameraDetection().zones[zoneIndex]);
      if (!rule) return;
      rule.confirm_cycles = motionConfirmCycles({ confirm_cycles: select.value });
      markZoneUnsaved();
    });
  });
  // "Advanced" expander per motion row: toggles the hidden gate/scale row.
  document.querySelectorAll('[data-zone-motion-advanced-toggle]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const row = document.querySelector(`[data-zone-motion-advanced-for="${btn.dataset.zoneMotionAdvancedToggle}"]`);
      if (!row) return;
      const show = row.hasAttribute('hidden');
      if (show) row.removeAttribute('hidden'); else row.setAttribute('hidden', '');
      btn.setAttribute('aria-expanded', String(show));
      btn.classList.toggle('is-open', show);
    });
  });
}


// Face-card bindings edit face detection scope, sensitivity, and the Record
// toggle. Alert delivery, schedules, and cooldowns are edited on Alerts.
function bindFaceControls() {
  document.querySelectorAll('[data-zone-face-toggle]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = cameraDetection().zones[Number(cb.dataset.zoneFaceToggle)];
      if (!zone) return;
      if (cb.checked) ensureFaceRule(zone).enabled = true;
      else {
        const rule = faceRuleOf(zone);
        if (rule) rule.enabled = false;
      }
      // Re-render so the confidence body appears or collapses with the toggle.
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-face-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = faceRuleOf(cameraDetection().zones[Number(cb.dataset.zoneFaceRecord)]);
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      markZoneUnsaved();
    });
  });
  document.querySelectorAll('[data-zone-face-confidence]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = faceRuleOf(cameraDetection().zones[Number(inp.dataset.zoneFaceConfidence)]);
      if (!rule) return;
      rule.min_confidence = clamp(Number(inp.value || 0.45), 0, 1);
      inp.value = rule.min_confidence;
      markZoneUnsaved();
    });
  });
}

// Line-crossing (tripwire) card bindings. The enable toggle, direction, and
// label edits re-render (so the canvas line/arrow and the card body update
// together); the text/number inputs mutate in place without a re-render so an
// open field keeps focus while typing. The tripwire itself is looked up by
// zone, mirroring the motion/face card pattern.
function bindTripwireControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-tripwire-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.tripwireEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.tripwireEnabled);
      if (cb.checked) {
        ensureTripwire(zone);
        liveEls.status.textContent = 'Line added - drag its two dots on the footage to position it, then Save Zones.';
      } else if (tripwireOf(zone)) {
        zone.tripwire.enabled = false;
      }
      renderZones();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-direction-set]').forEach((button) => {
    button.addEventListener('click', () => {
      const group = button.closest('[data-tripwire-direction-for]');
      const zone = group ? zoneAt(group.dataset.tripwireDirectionFor) : null;
      const wire = zone && tripwireOf(zone);
      if (!wire) return;
      wire.direction = button.dataset.tripwireDirectionSet;
      selectedZoneIndex = Number(group.dataset.tripwireDirectionFor);
      renderZones();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const wire = tripwireOf(zoneAt(select.dataset.tripwireLabelAdd));
      if (!wire) return;
      wire.labels = Array.isArray(wire.labels) ? wire.labels : [];
      if (!wire.labels.includes(label)) wire.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.tripwireLabelRemove).split(':').map(Number);
      const wire = tripwireOf(zoneAt(zoneIndex));
      if (!wire || !Array.isArray(wire.labels)) return;
      wire.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-tripwire-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const wire = tripwireOf(zoneAt(inp.dataset.tripwireName));
      if (!wire) return;
      wire.name = inp.value;
      markZoneUnsaved();
    });
  });

  // Record is the only delivery-adjacent toggle kept on the Zones card
  // (recording is a detection concern, like the object/sound rows); email,
  // push, recipients and quiet-hours are configured on the Alerts page.
  document.querySelectorAll('[data-tripwire-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const wire = tripwireOf(zoneAt(cb.dataset.tripwireRecord));
      if (!wire) return;
      wire.record_on_detect = cb.checked;
      // Flip the pill's On/Off label live without a full re-render.
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Co-presence card bindings. Enable and label edits re-render (so both lists
// and their pickers update) while text/number inputs mutate in place to keep
// focus; delivery lives on the Alerts page.
function bindCoPresenceControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-co-presence-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.coPresenceEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.coPresenceEnabled);
      if (cb.checked) {
        ensureCoPresence(zone);
        liveEls.status.textContent = 'Co-presence enabled - pick the objects that must be seen together, then Save Zones and set email / push on the Alerts page.';
      } else if (coPresenceOf(zone)) {
        zone.co_presence.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const [zoneIndex, field] = String(select.dataset.coPresenceAdd).split(':');
      const rule = coPresenceOf(zoneAt(zoneIndex));
      if (!rule || (field !== 'all_of' && field !== 'any_of')) return;
      rule[field] = Array.isArray(rule[field]) ? rule[field] : [];
      if (!rule[field].includes(label)) rule[field].push(label);
      // A label is either required or an alternative, never both.
      const other = field === 'all_of' ? 'any_of' : 'all_of';
      rule[other] = (Array.isArray(rule[other]) ? rule[other] : []).filter((entry) => entry !== label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, field, labelIndex] = String(button.dataset.coPresenceRemove).split(':');
      const rule = coPresenceOf(zoneAt(zoneIndex));
      if (!rule || (field !== 'all_of' && field !== 'any_of') || !Array.isArray(rule[field])) return;
      rule[field].splice(Number(labelIndex), 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = coPresenceOf(zoneAt(inp.dataset.coPresenceName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-window]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = coPresenceOf(zoneAt(inp.dataset.coPresenceWindow));
      if (!rule) return;
      const value = Math.max(1, Math.min(300, Number.parseInt(inp.value, 10) || 15));
      rule.window_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-co-presence-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = coPresenceOf(zoneAt(cb.dataset.coPresenceRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Loitering card bindings. Like the tripwire card, the enable toggle and label
// edits re-render (so the card body updates) while the text/number inputs
// mutate in place to keep focus; delivery lives on the Alerts page.
// AI tag alert card bindings, mirroring the loiter card: enable and tag
// edits re-render; name/match/cooldown mutate in place; delivery on Alerts.
function bindAiTagsControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-ai-tags-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.aiTagsEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.aiTagsEnabled);
      if (cb.checked) {
        ensureAiTags(zone);
        liveEls.status.textContent = 'AI Tag Alert enabled - add what to watch for, then Save Zones and set email / push on the Alerts page.';
      } else if (aiTagsOf(zone)) {
        zone.ai_tags.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-add]').forEach((inp) => {
    const add = () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsAdd));
      if (!rule) return;
      rule.tags = Array.isArray(rule.tags) ? rule.tags : [];
      let added = false;
      inp.value.split(',').map(normalizeAiTagInput).forEach((tag) => {
        if (tag && tag.length <= 30 && tag.split(' ').length <= 3 && /^[a-z][a-z0-9\- ]+$/.test(tag) && !rule.tags.includes(tag)) {
          rule.tags.push(tag);
          added = true;
        }
      });
      if (!added) return;
      renderObjectDetectionRules();
      markZoneUnsaved();
    };
    inp.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        event.preventDefault();
        add();
      }
    });
    inp.addEventListener('change', add);
  });

  document.querySelectorAll('[data-ai-tags-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, tagIndex] = String(button.dataset.aiTagsRemove).split(':').map(Number);
      const rule = aiTagsOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.tags)) return;
      rule.tags.splice(tagIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-match]').forEach((select) => {
    select.addEventListener('change', () => {
      const rule = aiTagsOf(zoneAt(select.dataset.aiTagsMatch));
      if (!rule) return;
      rule.match = select.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-ai-tags-cooldown]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = aiTagsOf(zoneAt(inp.dataset.aiTagsCooldown));
      if (!rule) return;
      const value = Math.max(0, Math.min(86400, Number.parseInt(inp.value, 10) || 0));
      rule.cooldown_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });
}

function bindLoiterControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-loiter-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.loiterEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.loiterEnabled);
      if (cb.checked) {
        ensureLoiter(zone);
        liveEls.status.textContent = 'Loitering enabled - it will learn this area\'s normal dwell, then Save Zones.';
      } else if (loiterOf(zone)) {
        zone.loiter.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = loiterOf(zoneAt(select.dataset.loiterLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.loiterLabelRemove).split(':').map(Number);
      const rule = loiterOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-min-dwell]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterMinDwell));
      if (!rule) return;
      const value = Math.max(1, Number.parseInt(inp.value, 10) || 1);
      rule.min_dwell_seconds = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-sensitivity]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(inp.dataset.loiterSensitivity));
      if (!rule) return;
      const raw = Number(inp.value);
      const value = Number.isFinite(raw) ? Math.max(0, Math.min(10, raw)) : 3;
      rule.sensitivity = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-loiter-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = loiterOf(zoneAt(cb.dataset.loiterRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Unusual time-of-day card bindings, mirroring the loiter card: enable + label
// edits re-render; text/number inputs mutate in place; delivery on Alerts.
function bindTimeControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-time-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.timeEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.timeEnabled);
      if (cb.checked) {
        ensureTime(zone);
        liveEls.status.textContent = 'Unusual Time enabled - it will learn this area\'s normal hours (about a week), then Save Zones.';
      } else if (timeOf(zone)) {
        zone.time_of_day.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = timeOf(zoneAt(select.dataset.timeLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.timeLabelRemove).split(':').map(Number);
      const rule = timeOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = timeOf(zoneAt(inp.dataset.timeName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-threshold]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = timeOf(zoneAt(inp.dataset.timeThreshold));
      if (!rule) return;
      // Shown as a percentage; stored as a 0..1 fraction.
      const percent = Number(inp.value);
      const clamped = Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 15;
      rule.threshold = Math.round(clamped) / 100;
      inp.value = Math.round(clamped);
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-time-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = timeOf(zoneAt(cb.dataset.timeRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}

// Activity-spike card bindings, mirroring the loiter card.
function bindActivityControls() {
  const zoneAt = (index) => cameraDetection().zones[Number(index)];

  document.querySelectorAll('[data-activity-enabled]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const zone = zoneAt(cb.dataset.activityEnabled);
      if (!zone) return;
      selectedZoneIndex = Number(cb.dataset.activityEnabled);
      if (cb.checked) {
        ensureActivity(zone);
        liveEls.status.textContent = 'Activity Spike enabled - it will learn how busy this area normally is (about a week), then Save Zones.';
      } else if (activityOf(zone)) {
        zone.activity_spike.enabled = false;
      }
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-label-add]').forEach((select) => {
    select.addEventListener('change', () => {
      const label = String(select.value || '').trim().toLowerCase();
      if (!label) return;
      const rule = activityOf(zoneAt(select.dataset.activityLabelAdd));
      if (!rule) return;
      rule.labels = Array.isArray(rule.labels) ? rule.labels : [];
      if (!rule.labels.includes(label)) rule.labels.push(label);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-label-remove]').forEach((button) => {
    button.addEventListener('click', () => {
      const [zoneIndex, labelIndex] = String(button.dataset.activityLabelRemove).split(':').map(Number);
      const rule = activityOf(zoneAt(zoneIndex));
      if (!rule || !Array.isArray(rule.labels)) return;
      rule.labels.splice(labelIndex, 1);
      renderObjectDetectionRules();
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-name]').forEach((inp) => {
    inp.addEventListener('input', () => {
      const rule = activityOf(zoneAt(inp.dataset.activityName));
      if (!rule) return;
      rule.name = inp.value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-min-count]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = activityOf(zoneAt(inp.dataset.activityMinCount));
      if (!rule) return;
      const value = Math.max(1, Number.parseInt(inp.value, 10) || 1);
      rule.min_count = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-sensitivity]').forEach((inp) => {
    inp.addEventListener('change', () => {
      const rule = activityOf(zoneAt(inp.dataset.activitySensitivity));
      if (!rule) return;
      const raw = Number(inp.value);
      const value = Number.isFinite(raw) ? Math.max(0, Math.min(10, raw)) : 3;
      rule.sensitivity = value;
      inp.value = value;
      markZoneUnsaved();
    });
  });

  document.querySelectorAll('[data-activity-record]').forEach((cb) => {
    cb.addEventListener('change', () => {
      const rule = activityOf(zoneAt(cb.dataset.activityRecord));
      if (!rule) return;
      rule.record_on_detect = cb.checked;
      const pill = cb.parentElement?.querySelector('span');
      if (pill) pill.textContent = cb.checked ? 'On' : 'Off';
      markZoneUnsaved();
    });
  });
}
