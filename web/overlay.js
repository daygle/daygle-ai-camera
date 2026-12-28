// Shared canvas overlay utilities used by live.js, recordings.js, and timeline.js.

// ── Performance caches ─────────────────────────────────────────────────────
// Caches the 2D context so getContext('2d') is called only once per canvas.
const _ctxCache = new WeakMap();
// Tracks which contexts have had their font/textBaseline/lineWidth set up.
// Invalidated when the canvas is resized (which resets context state).
const _fontSetupCache = new WeakSet();
// Cache of measureText widths keyed by the display label string.
// Labels like "Person 85%" are repeated across frames, so measuring once
// avoids the expensive text-layout pass on every single frame.
const _textWidthCache = new Map();
// Do not interpolate between same-label boxes that are too far apart. When
// the detector misses an object and later re-acquires it elsewhere, treating
// those as the same physical object creates a "box grows out from the middle"
// effect during playback. A quarter-frame center jump is generous enough for
// normal movement between samples but rejects unrelated/reacquired boxes.
const MAX_MATCH_CENTER_DISTANCE = 0.25;
const MAX_MATCH_CENTER_DISTANCE_SQ = MAX_MATCH_CENTER_DISTANCE * MAX_MATCH_CENTER_DISTANCE;
const MOTION_OVERLAY_COLOR = '#49e6a3';
const OBJECT_OVERLAY_COLOR = '#47d6ff';
const OVERLAY_BOX_ALPHA = 0.78;
const OVERLAY_LABEL_BACKGROUND = 'rgba(7, 11, 19, 0.58)';
// Per-detection moving/still tag colors (tag text next to the box label).
// Teal reuses the motion accent; amber matches the app's warning palette.
const MOTION_STATE_COLORS = { moving: MOTION_OVERLAY_COLOR, still: '#fbbf24' };

// The labels the playback pages draw, label -> lowest minimum confidence:
// motion, plus every object an enabled zone rule alerts on or records. A rule
// can name one of the Objects page's groups (``animal``); the detector only
// reports members (``cat``), so those are listed too or the box a rule is for
// would be hidden.
// eslint-disable-next-line no-unused-vars -- used by recordings.js and timeline.js
function configuredOverlayLabels(cameras, labelGroups) {
  const labels = new Map([['motion', 0.45]]);
  const setMin = (label, confidence) => {
    if (!labels.has(label) || confidence < labels.get(label)) labels.set(label, confidence);
  };
  for (const camera of (cameras || [])) {
    for (const zone of (camera?.detection?.zones || [])) {
      for (const rule of (zone?.object_rules || [])) {
        // Delivery lives on the rule's alert schedules; the rule-level flags
        // are the legacy shape, still honoured for older saved configs.
        const delivers = [rule, ...(rule.alert_schedules || [])]
          .some((item) => item?.email_enabled === true || item?.push_enabled === true);
        const label = String(rule.label || '').trim().toLowerCase();
        if (!label || rule.enabled === false || !(delivers || rule.record_on_detect !== false)) continue;
        const confidence = Number(rule.min_confidence ?? 0.5);
        for (const name of [label, ...(labelGroups?.[label] || [])]) setMin(name, confidence);
      }
    }
  }
  return labels;
}

// Operator-chosen per-label box colours (Objects page), label -> '#rrggbb'.
// Loaded once per page by loadOverlayBoxColors(); until it resolves (or if it
// fails) every object keeps OBJECT_OVERLAY_COLOR, so drawing never waits.
let _overlayBoxColors = Object.create(null);
const _OVERLAY_HEX_COLOR_RE = /^#[0-9a-f]{6}$/i;

// Exported for tests and future callers that already hold the colour map.
function setOverlayBoxColors(colors) {
  const next = Object.create(null);
  if (colors && typeof colors === 'object') {
    for (const [label, color] of Object.entries(colors)) {
      const key = String(label || '').trim().toLowerCase();
      if (key && _OVERLAY_HEX_COLOR_RE.test(String(color || ''))) next[key] = String(color).toLowerCase();
    }
  }
  _overlayBoxColors = next;
  // Keep the object pills (detectionPill, utils.js) on the same colour map,
  // so a pill matches the box colour set on the Objects page.
  if (typeof setDetectionPillColors === 'function') setDetectionPillColors(next);
}

function loadOverlayBoxColors() {
  if (typeof api !== 'function') return Promise.resolve();
  const ready = window.daygleAuthReady || Promise.resolve();
  return Promise.resolve(ready)
    .then(() => api('/api/overlay/box_colors'))
    .then((payload) => setOverlayBoxColors(payload?.box_colors))
    .catch(() => { /* keep the default colours */ });
}

function overlayColorForDetection(detection) {
  const label = String(detection?.label || '').trim().toLowerCase();
  // Motion boxes use the reserved 'motion' entry (Objects page, Motion Box Colour).
  if (detection?.motion_event === true || label === 'motion') return _overlayBoxColors.motion || MOTION_OVERLAY_COLOR;
  return _overlayBoxColors[label] || OBJECT_OVERLAY_COLOR;
}

const OVERLAY_GENERIC_LABELS = new Set(['', 'motion', 'alert', 'human', 'object', 'none', 'off', 'continuous']);

// Keep playback tracks consistent with saved snapshots: a concrete object
// explains an overlapping generic motion box, so motion must not become the
// visually dominant/duplicate subject. Unrelated motion remains visible.
// eslint-disable-next-line no-unused-vars -- exported for recordings/timeline/live playback
function filterObjectPriorityDetections(detections, minMotionOverlap = 0.15) {
  if (!Array.isArray(detections) || !detections.length) return detections || [];
  const threshold = Number.isFinite(Number(minMotionOverlap))
    ? Math.min(1, Math.max(0, Number(minMotionOverlap)))
    : 0.15;
  const overlapRatio = (outer, inner) => {
    if (!outer || !inner) return 0;
    const ox = Number(outer.x) || 0;
    const oy = Number(outer.y) || 0;
    const ow = Math.max(0, Number(outer.width) || 0);
    const oh = Math.max(0, Number(outer.height) || 0);
    const ix = Number(inner.x) || 0;
    const iy = Number(inner.y) || 0;
    const iw = Math.max(0, Number(inner.width) || 0);
    const ih = Math.max(0, Number(inner.height) || 0);
    const outerArea = ow * oh;
    if (!(outerArea > 0) || !(iw > 0) || !(ih > 0)) return 0;
    const intersection = Math.max(0, Math.min(ox + ow, ix + iw) - Math.max(ox, ix))
      * Math.max(0, Math.min(oy + oh, iy + ih) - Math.max(oy, iy));
    return intersection / outerArea;
  };
  const objectBoxes = detections
    .filter((detection) => {
      const label = String(detection?.label || '').trim().toLowerCase();
      // A parked car or a resting animal does not explain what moves across it.
      return detection?.box
        && !detection.track_continued
        && detection.motion_state !== 'still'
        && !OVERLAY_GENERIC_LABELS.has(label)
        && detection?.motion_event !== true;
    })
    .map((detection) => detection.box);
  if (!objectBoxes.length) return detections;
  return detections.filter((detection) => {
    const label = String(detection?.label || '').trim().toLowerCase();
    const isMotion = detection?.motion_event === true || label === 'motion';
    return !isMotion || !objectBoxes.some((box) => {
      const overlap = overlapRatio(detection.box, box);
      return overlap > 0 && overlap >= threshold;
    });
  });
}

// The moving/still tag shown beside an object's box label. The classification
// is computed server-side (app/object_settings.py) from the Layer-1 motion
// diff mask and the tracker's net box displacement: a stationary track is
// "still" even when background change inside its box reads moving, and a
// traversing track is "moving" even when the mask is quiet. Returns null for
// motion-zone boxes and for any detection that has no classification (e.g.
// legacy events), which draw the label alone.
function overlayMotionStateTag(detection) {
  const state = detection?.motion_state;
  if (state !== 'moving' && state !== 'still') return null;
  return { text: state[0].toUpperCase() + state.slice(1), color: MOTION_STATE_COLORS[state] };
}

// The stable tracker identity tag ("#12") shown after the state tag. The id is
// assigned server-side (app/object_tracking.py) and persists across cycles for
// the same physical object, so an operator can verify that two same-label
// objects keep separate identities (and that a parked car is not "the same
// car" as the one driving past it). Returns null when the detection carries
// no usable id (legacy events, motion-zone boxes, pre-tracker samples).
function overlayTrackIdTag(detection) {
  const trackId = detection?.track_id;
  if (!Number.isInteger(trackId) || trackId <= 0) return null;
  return { text: '#' + trackId, color: MOTION_STATE_COLORS.moving };
}

function _getCachedContext(canvas) {
  let ctx = _ctxCache.get(canvas);
  if (!ctx) {
    ctx = canvas.getContext('2d');
    if (ctx) _ctxCache.set(canvas, ctx);
  }
  return ctx;
}

function _ensureFontSetup(ctx) {
  if (!_fontSetupCache.has(ctx)) {
    ctx.font = '12px Inter, ui-sans-serif, system-ui, sans-serif';
    ctx.textBaseline = 'middle';
    ctx.lineWidth = 2;
    _fontSetupCache.add(ctx);
  }
}

function _measureTextWidth(ctx, text) {
  let w = _textWidthCache.get(text);
  if (w === undefined) {
    w = ctx.measureText(text).width;
    // Track-id tags ('#231') are unique per id, so the cache needs a hard cap
    // to stay bounded on tracks that churn ids over a long clip.
    if (_textWidthCache.size >= 256) _textWidthCache.clear();
    _textWidthCache.set(text, w);
  }
  return w;
}
// ── End caches ─────────────────────────────────────────────────────────────

function normalizeDetectionBox(box, frameWidth, frameHeight) {
  const rawX = Number(box?.x ?? 0);
  const rawY = Number(box?.y ?? 0);
  const rawWidth = Number(box?.width ?? 0);
  const rawHeight = Number(box?.height ?? 0);
  if (!Number.isFinite(rawX) || !Number.isFinite(rawY) || !Number.isFinite(rawWidth) || !Number.isFinite(rawHeight)) {
    return null;
  }
  if (rawWidth <= 0 || rawHeight <= 0) return null;
  // Detector returns [0,1] normalized coords; only divide if clearly pixel-space.
  if (rawX <= 1 && rawY <= 1 && rawWidth <= 1 && rawHeight <= 1) {
    return { x: rawX, y: rawY, width: rawWidth, height: rawHeight };
  }
  if (frameWidth <= 0 || frameHeight <= 0) return null;
  return {
    x: rawX / frameWidth,
    y: rawY / frameHeight,
    width: rawWidth / frameWidth,
    height: rawHeight / frameHeight,
  };
}

// Intersection-over-union of two normalized boxes. Returns 0 when they don't
// overlap. Used to correspond detections across samples by actual overlap
// rather than center proximity, which is more stable when boxes change size.
function boxIoU(a, b) {
  if (!a || !b) return 0;
  const ax2 = a.x + a.width;
  const ay2 = a.y + a.height;
  const bx2 = b.x + b.width;
  const by2 = b.y + b.height;
  const ix = Math.max(0, Math.min(ax2, bx2) - Math.max(a.x, b.x));
  const iy = Math.max(0, Math.min(ay2, by2) - Math.max(a.y, b.y));
  const inter = ix * iy;
  if (inter <= 0) return 0;
  const union = a.width * a.height + b.width * b.height - inter;
  return union > 0 ? inter / union : 0;
}

// Finds the detection in `candidates` that best corresponds to `target`:
// same label, then highest box overlap (IoU). When nothing overlaps - e.g. a
// fast-moving object whose boxes don't intersect between samples - it falls
// back to the nearest box center, but only within a conservative distance.
// If the nearest same-label box is too far away, it is probably a reacquired
// detection rather than the same physical object, so interpolation/projection
// should snap to the new box instead of animating from the wrong location.
function matchDetection(candidates, target) {
  if (!Array.isArray(candidates) || !candidates.length) return null;
  const targetLabel = String(target?.label || '').toLowerCase();
  const targetTrackId = Number.isInteger(target?.track_id) && target.track_id > 0 ? target.track_id : null;
  const targetBox = target?.box;
  let best = null;
  let bestIoU = 0;
  let bestHasTrackMatch = false;
  let nearest = null;
  let nearestDist = Infinity;
  // The id guard below only applies when the target's own id is among the
  // candidates. If it is absent, the tracker re-identified the object between
  // samples (older tracks churned a new id whenever a subject outran its own
  // box), so a differing id proves nothing and geometry has to decide;
  // otherwise every churned sample snapped to its own box instead of
  // interpolating.
  const targetIdPresent = Boolean(targetTrackId) && candidates.some(
    (candidate) => String(candidate?.label || '').toLowerCase() === targetLabel
      && Number.isInteger(candidate?.track_id) && candidate.track_id === targetTrackId,
  );
  for (const candidate of candidates) {
    if (String(candidate?.label || '').toLowerCase() !== targetLabel) continue;
    // Motion boxes have no identity, but one zone's movement never becomes
    // another zone's: gliding between them would cross empty ground.
    if (candidate?.zone_id && target?.zone_id && candidate.zone_id !== target.zone_id) continue;
    const candidateTrackId = Number.isInteger(candidate?.track_id) && candidate.track_id > 0 ? candidate.track_id : null;
    // A stable tracker id is stronger evidence than label/overlap when two
    // same-class objects cross. Without this guard interpolation can jump a
    // box from one person/car to the other, which looks like a delayed or
    // drifting overlay even when the timestamps are correct.
    if (targetIdPresent && candidateTrackId && targetTrackId !== candidateTrackId) continue;
    const hasTrackMatch = targetTrackId && candidateTrackId === targetTrackId;
    // A box-less pair cannot be compared geometrically. (It never matched:
    // the nearest-centre fallback below requires a finite distance.)
    if (!candidate?.box || !targetBox) continue;
    const iou = boxIoU(candidate.box, targetBox);
    // Track match outranks overlap entirely: without this ordering a same-label
    // detection that carries no id but overlaps better can steal the match from
    // the target's own track, which is exactly the cross-object jump the id
    // guard exists to prevent. Ties break on IoU within each class.
    if (hasTrackMatch && !bestHasTrackMatch) {
      bestIoU = iou;
      best = candidate;
      bestHasTrackMatch = true;
    } else if ((hasTrackMatch || !bestHasTrackMatch) && iou > bestIoU) {
      bestIoU = iou;
      best = candidate;
      bestHasTrackMatch = hasTrackMatch;
    }
    const dx = (candidate.box.x + candidate.box.width / 2) - (targetBox.x + targetBox.width / 2);
    const dy = (candidate.box.y + candidate.box.height / 2) - (targetBox.y + targetBox.height / 2);
    const dist = dx * dx + dy * dy;
    if (dist < nearestDist) {
      nearestDist = dist;
      nearest = candidate;
    }
  }
  if (best) return best;
  return nearestDist <= MAX_MATCH_CENTER_DISTANCE_SQ ? nearest : null;
}

// Reserve exact track identities first, then use geometry only for unmatched
// detections. A previous box must never be reused for two current objects.
function matchDetectionPairs(previous, current) {
  const remaining = previous.slice();
  const matches = new Array(current.length).fill(null);
  for (let i = 0; i < current.length; i++) {
    const target = current[i];
    if (!Number.isInteger(target?.track_id) || target.track_id <= 0) continue;
    const index = remaining.findIndex((candidate) => candidate?.track_id === target.track_id
      && String(candidate?.label || '').toLowerCase() === String(target?.label || '').toLowerCase());
    if (index !== -1) matches[i] = remaining.splice(index, 1)[0];
  }
  for (let i = 0; i < current.length; i++) {
    if (matches[i]) continue;
    const match = matchDetection(remaining, current[i]);
    if (match) {
      matches[i] = match;
      remaining.splice(remaining.indexOf(match), 1);
    }
  }
  return matches;
}

// Projects detections from where they were observed (`curTime`) to a target
// time, using the per-unit velocity measured between the two most recent
// samples. All three time arguments must share one clock: the video's
// currentTime (seconds) for recorded playback, or a monotonic wall clock
// (milliseconds) for the live snapshot stream.
//
// Unlike interpolateDetections, this is anchored to *when each sample was
// captured* rather than when it arrived, so it compensates for inference
// latency: the box is placed where the object should be on the frame that is
// actually on screen right now, not where it was when the detector last ran.
// `maxLead` caps how far past the latest sample we extrapolate so a stale box
// (object gone, video paused/seeked) does not drift away.
// A `targetTime` between the two samples interpolates between them instead.
function projectDetections(prevDetections, curDetections, prevTime, curTime, targetTime, maxLead) {
  if (!Array.isArray(curDetections) || !curDetections.length) return curDetections;
  if (!Array.isArray(prevDetections) || !prevDetections.length) return curDetections;
  if (![prevTime, curTime, targetTime].every((value) => Number.isFinite(value))) return curDetections;
  const interval = curTime - prevTime;
  if (!(interval > 0)) return curDetections;
  let lead = targetTime - curTime;
  // A target between the two samples (the frame on screen is older than the
  // newest detection, e.g. a live snapshot that has not refreshed yet) is
  // interpolated back along the same pair; one before both is not projected.
  if (lead === 0 || lead < -interval) return curDetections;
  const cap = Number.isFinite(maxLead) ? Math.max(0, maxLead) : interval;
  if (lead > cap) lead = cap;
  const factor = lead / interval;
  const matches = matchDetectionPairs(prevDetections, curDetections);
  return curDetections.map((curDet, index) => {
    const prevDet = matches[index];
    if (!prevDet?.box || !curDet?.box) return curDet;
    const project = (key) => curDet.box[key] + (curDet.box[key] - prevDet.box[key]) * factor;
    // Clip the edges, not the position and size separately: an object leaving
    // the left or top of the picture gets narrower, it does not stay whole.
    const x = Math.max(0, Math.min(1, project('x')));
    const y = Math.max(0, Math.min(1, project('y')));
    const width = Math.min(1, project('x') + project('width')) - x;
    const height = Math.min(1, project('y') + project('height')) - y;
    if (!(width > 0 && height > 0)) return { ...curDet, box: { x, y, width: 0, height: 0 } };
    return { ...curDet, box: { x, y, width, height } };
  });
}

// Hold/bridge windows scale with sample spacing so a slow cadence still gets
// a sensible hold, but are capped absolutely: spacing can reach 10s (an
// operator-set detection interval; adaptive cadence alone tops out at 4x the
// 0.5s default, i.e. 2s), and 3x that would keep a stale box on screen for 30s.
// The bridge cap is 4s so one missed cycle at that 2s adaptive ceiling (next
// detection 4s after the last) still bridges; slower configured cadences fall
// back to clearing the box rather than gliding it across a long blind gap.
const TRACK_MAX_HOLD_CAP_SECONDS = 3;
const TRACK_BRIDGE_CAP_SECONDS = 4;
// How long a box the next sample does not continue stays up (at most until
// that next sample).
const TRACK_LONE_HOLD_SECONDS = 1;

function trackHoldWindow(localSpacing) {
  return Math.min(TRACK_MAX_HOLD_CAP_SECONDS, Math.max(1, localSpacing * 3));
}

// Playback tracks are immutable once loaded. Index the observations once so
// filling a gap for one object does not depend on what else was detected.
const _playbackTracksWithBridges = new WeakMap();

function bridgeTrackedPlaybackGaps(track) {
  const cached = _playbackTracksWithBridges.get(track);
  if (cached) return cached;

  const lastSeen = new Map();
  const bridged = track.slice();
  for (let index = 0; index < track.length; index++) {
    const sample = track[index];
    for (const det of sample.detections || []) {
      if (!Number.isInteger(det?.track_id) || det.track_id <= 0 || !det.box) continue;
      const key = JSON.stringify([det.track_id, String(det.label || '').toLowerCase()]);
      const previous = lastSeen.get(key);
      lastSeen.set(key, { index, det });
      if (!previous || index - previous.index < 2) continue;

      const start = track[previous.index].t;
      const spacing = Math.max(track[previous.index + 1].t - start, sample.t - track[index - 1].t);
      const window = Math.min(TRACK_BRIDGE_CAP_SECONDS, Math.max(1.2, spacing * 3));
      if (sample.t - start > window || sample.t <= start) continue;

      for (let gap = previous.index + 1; gap < index; gap++) {
        const missed = bridged[gap];
        const [projected] = projectDetections(
          [previous.det], [det], start, sample.t, missed.t, 0,
        );
        bridged[gap] = { ...missed, detections: (missed.detections || []).concat(projected) };
      }
    }
  }
  _playbackTracksWithBridges.set(track, bridged);
  return bridged;
}

// Returns the detections for a baked detection track at playback time `t`
// (seconds), linearly interpolating box positions between the two surrounding
// samples so the overlay follows objects smoothly. `track` is the array
// produced server-side: [{ t, detections: [{ label, confidence, box }] }],
// assumed sorted ascending by t.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for playback pages (app/recordings/timeline/live)
function sampleTrackAtTime(track, t) {
  if (!Array.isArray(track) || !track.length) return [];
  track = bridgeTrackedPlaybackGaps(track);
  const time = Number.isFinite(t) ? t : 0;
  const last = track[track.length - 1];
  // A truncated track (decode stopped before the end of the clip) must not
  // freeze its final box on screen for the rest of playback: hold the last
  // sample for ~a few sample intervals only, then stop drawing. Spacing is the
  // local interval at that end, not the track mean: one long gap elsewhere
  // (monitor stall, slow cycle) must not stretch the hold everywhere.
  const tailSpacing = track.length > 1 ? last.t - track[track.length - 2].t : 0;
  if (time > last.t + trackHoldWindow(tailSpacing)) return [];
  // No observation exists before the track starts. Holding a future box
  // backward paints an object into pre-roll frames that were never analyzed.
  if (time < track[0].t) return [];
  if (time === track[0].t) return track[0].detections || [];
  if (time >= last.t) {
    const prev = track.length > 1 ? track[track.length - 2] : null;
    return projectDetections(
      prev?.detections || [],
      last.detections || [],
      Number(prev?.t),
      Number(last.t),
      time,
      Math.max(0.25, tailSpacing * 1.5)
    ) || [];
  }
  let lo = 0;
  let hi = track.length - 1;
  while (lo + 1 < hi) {
    const mid = (lo + hi) >> 1;
    if (track[mid].t <= time) lo = mid; else hi = mid;
  }
  let prev = track[lo];
  let next = track[hi];
  // Detectors routinely miss an object for a single cycle. Without bridging,
  // each empty sample blinks the box off and back on, which reads as the
  // overlay "not following" the object. Bridge short gaps by interpolating
  // straight across to the next sample that has detections again. The window
  // scales off the interval being bridged, capped (see TRACK_BRIDGE_CAP_SECONDS).
  const bridgeWindow = Math.min(TRACK_BRIDGE_CAP_SECONDS, Math.max(1.2, (next.t - prev.t) * 3));
  if (!(next.detections || []).length && (prev.detections || []).length) {
    for (let k = hi + 1; k < track.length && track[k].t - prev.t <= bridgeWindow; k++) {
      if ((track[k].detections || []).length) { next = track[k]; break; }
    }
  } else if (!(prev.detections || []).length && (next.detections || []).length) {
    for (let k = lo - 1; k >= 0 && next.t - track[k].t <= bridgeWindow; k--) {
      if ((track[k].detections || []).length) { prev = track[k]; break; }
    }
  } else if (!(prev.detections || []).length && !(next.detections || []).length) {
    // Two or more consecutive misses: `time` sits between two empty samples.
    // Bridge only when the full detection-to-detection gap fits the window.
    let before = null;
    for (let k = lo - 1; k >= 0 && next.t - track[k].t <= bridgeWindow; k--) {
      if ((track[k].detections || []).length) { before = track[k]; break; }
    }
    if (before) {
      for (let k = hi + 1; k < track.length && track[k].t - before.t <= bridgeWindow; k++) {
        if ((track[k].detections || []).length) { prev = before; next = track[k]; break; }
      }
    }
  }
  const span = next.t - prev.t;
  if (!(span > 0)) return next.detections || [];
  const factor = (time - prev.t) / span;
  if (factor <= 0) return prev.detections || [];
  if (factor >= 1) return next.detections || [];
  const matchedPrev = new Set();
  const nextDetections = next.detections || [];
  const matches = matchDetectionPairs(prev.detections || [], nextDetections);
  const interpolated = nextDetections.flatMap((nextDet, index) => {
    const prevDet = matches[index];
    // Interpolate only observed pairs. A new object must wait for its own
    // sample rather than snap to a future position throughout the interval.
    if (!prevDet) return [];
    matchedPrev.add(prevDet);
    if (!prevDet.box || !nextDet?.box) return [prevDet];
    const lerp = (a, b) => Math.max(0, Math.min(1, a + (b - a) * factor));
    return [{
      ...nextDet,
      box: {
        x: lerp(prevDet.box.x, nextDet.box.x),
        y: lerp(prevDet.box.y, nextDet.box.y),
        width: lerp(prevDet.box.width, nextDet.box.width),
        height: lerp(prevDet.box.height, nextDet.box.height),
      },
    }];
  });
  // Briefly keep an unmatched box up to the next check. If the preceding
  // sample saw the same object, keep it moving along its last observed path.
  if (time - prev.t > Math.min(span, TRACK_LONE_HOLD_SECONDS)) return interpolated;
  const unmatched = (prev.detections || []).filter((det) => !matchedPrev.has(det));
  const earlier = prev === track[lo] ? track[lo - 1] : null;
  const predicted = earlier && prev.t - earlier.t <= TRACK_BRIDGE_CAP_SECONDS
    ? projectDetections(earlier.detections || [], prev.detections || [], earlier.t, prev.t, time, prev.t - earlier.t)
      .filter((_det, index) => !matchedPrev.has(prev.detections[index]))
    : unmatched;
  return interpolated.concat(predicted);
}

// Dimensions are read once per frame by resizeOverlayCanvas and reused by
// drawDetectionBoxesOnCanvas to avoid triggering forced layout twice.
const _lastKnownDims = new WeakMap();

// eslint-disable-next-line no-unused-vars -- ESLint: exported for playback pages (app/recordings/timeline/live)
function resizeOverlayCanvas(canvas, referenceEl) {
  if (!canvas || !referenceEl) return;
  const dpr = window.devicePixelRatio || 1;
  const cssWidth = Math.max(1, canvas.clientWidth || referenceEl.clientWidth);
  const cssHeight = Math.max(1, canvas.clientHeight || referenceEl.clientHeight);
  _lastKnownDims.set(canvas, { referenceEl, cssWidth, cssHeight, dpr });
  const w = Math.max(1, Math.round(cssWidth * dpr));
  const h = Math.max(1, Math.round(cssHeight * dpr));
  if (canvas.width !== w || canvas.height !== h) {
    canvas.width = w;
    canvas.height = h;
    // Canvas resize resets context state (font, transform, etc.), so mark
    // the font setup as needing re-application on the next draw.
    const ctx = _getCachedContext(canvas);
    if (ctx) _fontSetupCache.delete(ctx);
  }
}

function _readElementDims(canvas, referenceEl) {
  // Consume dimensions only for the canvas and reference that produced them.
  const dims = _lastKnownDims.get(canvas);
  _lastKnownDims.delete(canvas);
  if (dims?.referenceEl === referenceEl) return dims;
  // Fallback when drawDetectionBoxesOnCanvas runs without a preceding
  // resizeOverlayCanvas (or twice in one frame). Mirror resizeOverlayCanvas's
  // own size source, canvas first: reading only the reference element mapped
  // boxes to the wrong scale whenever the canvas and media sizes differ.
  return {
    cssWidth: Math.max(1, canvas.clientWidth || referenceEl.clientWidth),
    cssHeight: Math.max(1, canvas.clientHeight || referenceEl.clientHeight),
    dpr: window.devicePixelRatio || 1,
  };
}

// Draw order for labels: the largest box first, so the outer object (a person)
// keeps the usual spot above its box and a box drawn inside it (a bag, a
// misread head) is the one that moves. Drawing order is otherwise unchanged.
// Returns { detection, box } entries with each box normalized exactly once, so
// the draw loop does not repeat the per-detection normalization; detections
// whose box cannot be normalized are dropped here (they were never drawn).
function labelOrder(detections, srcW, srcH) {
  const entries = [];
  detections.forEach((detection, index) => {
    const box = normalizeDetectionBox(detection?.box || detection || {}, srcW, srcH);
    if (box) entries.push({ detection, box, index, area: box.width * box.height });
  });
  return entries.sort((a, b) => b.area - a.area || a.index - b.index);
}

// Where a box's label pills go: above the box when there is room, otherwise
// just inside its top. When that spot would cover a label already drawn (two
// boxes sharing a top-left corner hid one label under the other), the next of
// inside-top and below-the-box that is free is used instead.
function placeLabel(placed, x, boxTop, boxHeight, width, height, canvasHeight) {
  const usual = boxTop > height + 4 ? boxTop - height - 4 : boxTop + 4;
  const candidates = [usual, boxTop + 4, boxTop + boxHeight + 4]
    .filter((y) => y >= 0 && y + height <= canvasHeight);
  const clear = (y) => !placed.some((rect) => x < rect.x + rect.width && rect.x < x + width
    && y < rect.y + rect.height && rect.y < y + height);
  const y = candidates.find(clear) ?? usual;
  placed.push({ x, y, width, height });
  return y;
}

// Draws detection bounding boxes onto canvas. referenceEl is the <video> or <img>
// whose display size and intrinsic dimensions are used for coordinate mapping.
// Assumes the canvas has already been cleared by the caller.
// eslint-disable-next-line no-unused-vars -- ESLint: exported for playback pages (app/recordings/timeline/live)
function drawDetectionBoxesOnCanvas(canvas, detections, referenceEl) {
  if (!canvas || !referenceEl || !detections?.length) return;
  const ctx = _getCachedContext(canvas);
  if (!ctx) return;
  // Font is set once per context lifetime (resized canvases re-trigger it via
  // _fontSetupCache invalidation in resizeOverlayCanvas).
  _ensureFontSetup(ctx);

  // Reuse dimensions cached by resizeOverlayCanvas (called earlier in the
  // same frame) instead of reading clientWidth/clientHeight again.
  const { cssWidth, cssHeight, dpr } = _readElementDims(canvas, referenceEl);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const srcW = Math.max(1, Number(referenceEl.videoWidth || referenceEl.naturalWidth || cssWidth));
  const srcH = Math.max(1, Number(referenceEl.videoHeight || referenceEl.naturalHeight || cssHeight));
  const scale = Math.min(cssWidth / srcW, cssHeight / srcH);
  const renderWidth = srcW * scale;
  const renderHeight = srcH * scale;
  const offsetX = (cssWidth - renderWidth) / 2;
  const offsetY = (cssHeight - renderHeight) / 2;

  // Labels already drawn this frame, so a later one can move off them.
  const placedLabels = [];
  for (const { detection, box } of labelOrder(detections, srcW, srcH)) {
    const x = Math.min(Math.max(Number(box.x ?? 0), 0), 1);
    const y = Math.min(Math.max(Number(box.y ?? 0), 0), 1);
    const w = Math.min(Math.max(Number(box.x) + Number(box.width) - x, 0), 1 - x);
    const h = Math.min(Math.max(Number(box.y) + Number(box.height) - y, 0), 1 - y);
    if (w <= 0 || h <= 0) continue;
    const dx = offsetX + x * renderWidth;
    const dy = offsetY + y * renderHeight;
    const dw = w * renderWidth;
    const dh = h * renderHeight;
    if (dw < 2 || dh < 2) continue;

    const overlayColor = overlayColorForDetection(detection);
    const previousAlpha = ctx.globalAlpha;
    ctx.globalAlpha = OVERLAY_BOX_ALPHA;
    ctx.strokeStyle = overlayColor;
    ctx.strokeRect(dx, dy, dw, dh);
    ctx.globalAlpha = previousAlpha;

    // A malformed confidence ('junk', NaN) must not print "NaN%"; clamp to
    // the plausible [0,1] range like normalizeDetectionBox does for boxes.
    const rawConfidence = Number(detection.confidence);
    const confidence = Math.round(
      (Number.isFinite(rawConfidence) ? Math.min(1, Math.max(0, rawConfidence)) : 0) * 100,
    );
    // Labels are stored lowercase (e.g. "person", "traffic light") for matching;
    // title-case them for display so the overlay reads "Person 79%", consistent
    // with the detection pills and label filter. Reuses the shared titleCase
    // helper (utils.js loads before overlay.js on every page that draws the
    // overlay), with a raw fallback if this file is ever used standalone.
    const rawLabel = String(detection.label || 'object');
    const displayLabel = typeof titleCase === 'function' ? titleCase(rawLabel) : rawLabel;
    const label = `${displayLabel} ${confidence}%`;
    // measureText is cached per unique label string - it's the most expensive
    // per-frame canvas operation. Labels like "Person 85%" repeat across
    // frames, so we measure once and reuse.
    const textWidth = _measureTextWidth(ctx, label);
    const labelHeight = 20;
    const labelWidth = textWidth + 12;
    // Second pill: how the still/moving classifier classified this object.
    // Third pill (when the tracker stamped an id): the object's stable
    // identity, so same-label objects are visibly distinct. Both use the
    // same dark backing as the label pill; colored text tells them apart.
    const stateTag = overlayMotionStateTag(detection);
    const trackTag = overlayTrackIdTag(detection);
    const groupWidth = labelWidth
      + (stateTag ? _measureTextWidth(ctx, stateTag.text) + 16 : 0)
      + (trackTag ? _measureTextWidth(ctx, trackTag.text) + 16 : 0);
    // Keep the pill group on the canvas: a box hugging the right edge used to
    // push its label (and tags) past the edge, where they were clipped away.
    const labelX = Math.max(0, Math.min(dx, cssWidth - groupWidth));
    const labelY = placeLabel(placedLabels, labelX, dy, dh, groupWidth, labelHeight, cssHeight);
    ctx.fillStyle = OVERLAY_LABEL_BACKGROUND;
    ctx.fillRect(labelX, labelY, labelWidth, labelHeight);
    ctx.fillStyle = overlayColor;
    ctx.fillText(label, labelX + 6, labelY + labelHeight / 2);
    let pillX = labelX + labelWidth + 4;
    if (stateTag) {
      const statePillWidth = _measureTextWidth(ctx, stateTag.text) + 12;
      ctx.fillStyle = OVERLAY_LABEL_BACKGROUND;
      ctx.fillRect(pillX, labelY, statePillWidth, labelHeight);
      ctx.fillStyle = stateTag.color;
      ctx.fillText(stateTag.text, pillX + 6, labelY + labelHeight / 2);
      pillX += statePillWidth + 4;
    }
    if (trackTag) {
      const trackPillWidth = _measureTextWidth(ctx, trackTag.text) + 12;
      ctx.fillStyle = OVERLAY_LABEL_BACKGROUND;
      ctx.fillRect(pillX, labelY, trackPillWidth, labelHeight);
      ctx.fillStyle = trackTag.color;
      ctx.fillText(trackTag.text, pillX + 6, labelY + labelHeight / 2);
    }
  }
}

// eslint-disable-next-line no-unused-vars -- Zones refreshes its card accents when the palette arrives
const overlayBoxColorsReady = loadOverlayBoxColors();
