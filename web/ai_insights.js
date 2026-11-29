// ai_insights.js - the AI Insights card on Intelligence > AI (ai.html).
// Admin-only. Reads GET /api/settings/ai-insights (app/ai_insights.py):
// minimum-confidence suggestions from the AI's per-detection verdicts, with
// an Apply button, and AI tags named often that no rule watches yet. Uses
// api() / escapeHtml / titleCase / showToast from utils.js.

const aiTuningList = document.getElementById('aiTuning');
const aiFrequentTagsList = document.getElementById('aiFrequentTags');
const aiIgnoreAreasList = document.getElementById('aiIgnoreAreas');

// Icon-only row actions, laid out like the Events / Recordings row buttons
// (web/styles.css .activity-item-action-icon). Each control carries its name
// in title and aria-label because the text is not shown.
const AI_ICON_APPLY = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';
const AI_ICON_DISMISS = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-2 14a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>';
const AI_ICON_IGNORE = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/><path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/><path d="M14.12 14.12a3 3 0 1 1-4.24-4.24"/><line x1="1" y1="1" x2="23" y2="23"/></svg>';
const AI_ICON_RESTORE = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 4v6h6"/><path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/></svg>';
const AI_ICON_TAG_ALERT = '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.59 13.41l-7.17 7.17a2 2 0 0 1-2.83 0L2 12V2h10l8.59 8.59a2 2 0 0 1 0 2.82z"/><line x1="7" y1="7" x2="7.01" y2="7"/></svg>';

function aiCameraFrameUrl(cameraId) {
  return cameraId ? `/api/live/snapshot?camera_id=${encodeURIComponent(cameraId)}&width=320` : '';
}

// A preview whose event snapshot is gone (purged, or retention) falls back
// to the camera's current frame, then to the bare outline.
function aiPreviewFallback(img) {
  const fallback = img.dataset.fallback;
  if (fallback && img.getAttribute('src') !== fallback) {
    img.src = fallback;
  } else {
    img.remove();
  }
}

// The area drawn over the latest snapshot the AI rejected there, or over
// the camera's current frame when there is none.
function aiAreaPreview(item) {
  const area = item.area || {};
  const box = `left:${area.x * 100}%;top:${area.y * 100}%;width:${area.width * 100}%;height:${area.height * 100}%`;
  const live = aiCameraFrameUrl(item.camera_id);
  const src = item.sample_event_id != null ? `/api/events/${encodeURIComponent(item.sample_event_id)}/snapshot?thumb=1` : live;
  const alt = item.sample_event_id != null ? 'Latest snapshot the AI rejected there' : 'Current camera view';
  return `<div class="ai-area-preview">${src ? `<img src="${escapeHtml(src)}" data-fallback="${escapeHtml(live)}" alt="${alt}" loading="lazy" />` : ''}<span class="ai-area-box" style="${box}"></span></div>`;
}

function aiIgnoreAreaRow(item) {
  const label = titleCase(String(item.label || '').replace(/_/g, ' '));
  const body = JSON.stringify({ camera_id: item.camera_id, label: item.label, area: item.area });
  return `
    <div class="ai-insight-row">
      ${aiAreaPreview(item)}
      <div class="ai-insight-text">
        <strong>${escapeHtml(item.camera_name || item.camera_id)} (${(item.zones || []).map(escapeHtml).join(', ')}): ${escapeHtml(label)}</strong>
        <p class="muted">The AI rejected ${Number(item.rejected)} ${escapeHtml(label)} detections in the outlined area${item.confirmed ? ` and confirmed ${Number(item.confirmed)}` : ''}. Ignore ${escapeHtml(label)} there?</p>
      </div>
      <div class="ai-insight-actions">
        <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-delete" data-ai-dismiss="${escapeHtml(body)}" title="Dismiss this suggestion" aria-label="Dismiss the ${escapeHtml(label)} ignore-area suggestion for ${escapeHtml(item.camera_name || item.camera_id)}">${AI_ICON_DISMISS}</button>
        <button type="button" class="secondary activity-item-action activity-item-action-icon" data-ai-ignore="${escapeHtml(body)}" title="Ignore ${escapeHtml(label)} in this area" aria-label="Ignore ${escapeHtml(label)} in this area on ${escapeHtml(item.camera_name || item.camera_id)}">${AI_ICON_IGNORE}</button>
      </div>
    </div>`;
}

function aiIgnoredRow(item) {
  const label = titleCase(String(item.label || '').replace(/_/g, ' '));
  const body = JSON.stringify({ camera_id: item.camera_id, zone_id: item.zone_id, index: item.index });
  return `
    <div class="ai-insight-row">
      ${aiAreaPreview({ area: item, camera_id: item.camera_id })}
      <div class="ai-insight-text">
        <strong>${escapeHtml(item.camera_name)} (${escapeHtml(item.zone_name)}): ${escapeHtml(label)} ignored</strong>
        <p class="muted">${item.in_zone === false
          ? `This spot is now outside the ${escapeHtml(item.zone_name)} area, so it has no effect.`
          : `${escapeHtml(label)} is not detected inside the outlined spot.`} Also shown on the <a href="/zones">Zones</a> page.</p>
      </div>
      <button type="button" class="secondary activity-item-action activity-item-action-icon" data-ai-unignore="${escapeHtml(body)}" title="Stop ignoring this area" aria-label="Stop ignoring ${escapeHtml(label)} in ${escapeHtml(item.camera_name)} ${escapeHtml(item.zone_name)}">${AI_ICON_RESTORE}</button>
    </div>`;
}

function aiPercent(value) {
  return `${Math.round(Number(value) * 100)}%`;
}

function aiTuningRow(item) {
  const label = titleCase(String(item.label || '').replace(/_/g, ' '));
  const zones = (item.zones || []).length ? ` (${item.zones.map(escapeHtml).join(', ')})` : '';
  const lost = Number(item.confirmed_lost || 0);
  const detail = `The AI rejected ${item.rejected_below} of ${item.judged_below} ${escapeHtml(label)} detections below ${aiPercent(item.min_confidence)}`
    + `${lost ? `; ${lost} of ${item.confirmed_total} confirmed ones would be dropped too` : ''}.`;
  const body = JSON.stringify({ camera_id: item.camera_id, label: item.label, min_confidence: item.min_confidence });
  return `
    <div class="ai-insight-row">
      <div>
        <strong>${escapeHtml(item.camera_name || item.camera_id)}${zones}: ${escapeHtml(label)}</strong>
        <p class="muted">Raise the minimum confidence from ${aiPercent(item.current_min_confidence)} to ${aiPercent(item.min_confidence)}. ${detail}</p>
      </div>
      <div class="ai-insight-actions">
        <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-delete" data-ai-dismiss-tuning="${escapeHtml(body)}" title="Dismiss this suggestion" aria-label="Dismiss the ${escapeHtml(label)} minimum-confidence suggestion for ${escapeHtml(item.camera_name || item.camera_id)}">${AI_ICON_DISMISS}</button>
        <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-apply" data-ai-apply="${escapeHtml(body)}" title="Apply: raise the minimum confidence for ${escapeHtml(label)}" aria-label="Apply the suggestion to raise the minimum confidence for ${escapeHtml(label)} on ${escapeHtml(item.camera_name || item.camera_id)} to ${aiPercent(item.min_confidence)}">${AI_ICON_APPLY}</button>
      </div>
    </div>`;
}

function aiTagsRow(item) {
  const chips = (item.tags || []).map((tag) => `<span class="detection detection-ai-tag">🤖 ${escapeHtml(titleCase(tag.tag))} · ${Number(tag.count)}</span>`).join('');
  const body = JSON.stringify({ camera_id: item.camera_id, tags: (item.tags || []).map((tag) => tag.tag) });
  return `
    <div class="ai-insight-row">
      <div>
        <strong>${escapeHtml(item.camera_name || item.camera_id)}</strong>
        <div class="ai-insight-tags">${chips}</div>
      </div>
      <div class="ai-insight-actions">
        <button type="button" class="secondary activity-item-action activity-item-action-icon activity-item-action-delete" data-ai-dismiss-tags="${escapeHtml(body)}" title="Dismiss this suggestion" aria-label="Dismiss the frequent-tag suggestion for ${escapeHtml(item.camera_name || item.camera_id)}">${AI_ICON_DISMISS}</button>
        <a class="secondary activity-item-action activity-item-action-icon" href="/zones" title="Set up an AI tag alert" aria-label="Set up an AI tag alert for these tags on the Zones page">${AI_ICON_TAG_ALERT}</a>
      </div>
    </div>`;
}

function renderAiInsights(data) {
  if (aiTuningList) {
    const tuning = data?.tuning || [];
    aiTuningList.innerHTML = tuning.length
      ? tuning.map(aiTuningRow).join('')
      : `<span class="muted">No changes suggested. Suggestions appear once the AI has judged enough detections (last ${Number(data?.tuning_window_days || 14)} days).</span>`;
  }
  if (aiIgnoreAreasList) {
    const suggested = data?.ignore_areas || [];
    const active = data?.ignored_areas || [];
    aiIgnoreAreasList.innerHTML = (suggested.map(aiIgnoreAreaRow).join('') + active.map(aiIgnoredRow).join(''))
      || '<span class="muted">No areas suggested and none ignored.</span>';
  }
  if (aiFrequentTagsList) {
    const tags = data?.frequent_tags || [];
    aiFrequentTagsList.innerHTML = tags.length
      ? tags.map(aiTagsRow).join('')
      : `<span class="muted">No frequent AI tags without an alert in the last ${Number(data?.tags_window_days || 7)} days.</span>`;
  }
}

function loadAiInsights() {
  if (!aiTuningList && !aiFrequentTagsList && !aiIgnoreAreasList) return Promise.resolve();
  return api('/api/settings/ai-insights').then(renderAiInsights).catch(() => {
    if (aiTuningList) aiTuningList.innerHTML = '<span class="muted">Could not load AI insights.</span>';
    if (aiFrequentTagsList) aiFrequentTagsList.innerHTML = '';
    if (aiIgnoreAreasList) aiIgnoreAreasList.innerHTML = '';
  });
}

aiTuningList?.addEventListener('click', async (clickEvent) => {
  const apply = clickEvent.target.closest('[data-ai-apply]');
  const dismiss = clickEvent.target.closest('[data-ai-dismiss-tuning]');
  const button = apply || dismiss;
  if (!button) return;
  let body;
  try { body = JSON.parse(apply ? button.dataset.aiApply : button.dataset.aiDismissTuning); } catch (_err) { return; }
  const label = titleCase(String(body.label || '').replace(/_/g, ' '));
  if (apply && !confirm(`Raise the minimum confidence for ${label} on this camera to ${aiPercent(body.min_confidence)}? Detections below it will no longer alert or record.`)) return;
  button.disabled = true;
  try {
    if (dismiss) {
      await api('/api/settings/ai-insights/tuning/dismiss', { method: 'POST', body: JSON.stringify(body) });
      window.showToast?.('Recommendation removed.');
    } else {
      const result = await api('/api/settings/ai-insights/apply', { method: 'POST', body: JSON.stringify(body) });
      const changed = Number(result?.rules_changed || 0);
      window.showToast?.(changed ? `Updated ${changed} rule${changed === 1 ? '' : 's'}.` : 'Already at or above that confidence.');
    }
    await loadAiInsights();
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    window.showToast?.(`Could not ${apply ? 'apply' : 'remove'}: ${error.message}`, true);
    button.disabled = false;
  }
});

// Image errors do not bubble, so listen in the capture phase.
aiIgnoreAreasList?.addEventListener('error', (errorEvent) => {
  if (errorEvent.target instanceof HTMLImageElement) aiPreviewFallback(errorEvent.target);
}, true);

aiFrequentTagsList?.addEventListener('click', async (clickEvent) => {
  const button = clickEvent.target.closest('[data-ai-dismiss-tags]');
  if (!button) return;
  let body;
  try { body = JSON.parse(button.dataset.aiDismissTags); } catch (_err) { return; }
  button.disabled = true;
  try {
    await api('/api/settings/ai-insights/tags/dismiss', { method: 'POST', body: JSON.stringify(body) });
    window.showToast?.('Recommendation removed.');
    await loadAiInsights();
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    window.showToast?.(`Could not remove: ${error.message}`, true);
    button.disabled = false;
  }
});

aiIgnoreAreasList?.addEventListener('click', async (clickEvent) => {
  const ignore = clickEvent.target.closest('[data-ai-ignore]');
  const unignore = clickEvent.target.closest('[data-ai-unignore]');
  const dismiss = clickEvent.target.closest('[data-ai-dismiss]');
  const button = ignore || unignore || dismiss;
  if (!button) return;
  let body;
  try { body = JSON.parse(dismiss ? button.dataset.aiDismiss : ignore ? button.dataset.aiIgnore : button.dataset.aiUnignore); } catch (_err) { return; }
  const label = titleCase(String(body.label || '').replace(/_/g, ' '));
  if (ignore && !confirm(`Ignore ${label} detections inside the outlined area? A real ${label} there will not be detected.`)) return;
  button.disabled = true;
  try {
    if (dismiss) {
      await api('/api/settings/ai-insights/ignore-area/dismiss', { method: 'POST', body: JSON.stringify(body) });
      window.showToast?.('Recommendation removed.');
    } else if (ignore) {
      const result = await api('/api/settings/ai-insights/ignore-area', { method: 'POST', body: JSON.stringify(body) });
      const zones = Number(result?.zones_changed || 0);
      window.showToast?.(zones ? `Ignoring ${label} there in ${zones} zone${zones === 1 ? '' : 's'}.` : 'No zone with that rule covers the area.');
    } else {
      await api('/api/settings/ai-insights/ignore-area/remove', { method: 'POST', body: JSON.stringify(body) });
      window.showToast?.('Area no longer ignored.');
    }
    await loadAiInsights();
  } catch (error) {
    if (window.daygleAuth?.redirecting) return;
    window.showToast?.(`Could not update: ${error.message}`, true);
    button.disabled = false;
  }
});

(async () => {
  await window.daygleAuthReady;
  await loadAiInsights();
})();
