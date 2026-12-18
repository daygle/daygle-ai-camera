"""Live face-identity annotation for the detection loop (Stage 2c-2b).

Bridges the recognition service to the per-camera detection hot path: given the
tracked detections and the current frame, it recognises each ``face`` detection
and annotates the detection dict in place with the matched person (or marks it
unknown). Downstream code carries those annotations through to the stored event
metadata and the live overlay without any further changes.

Recognition inference is amortised across the object tracker's stable
``track_id``: a face that has already been identified on a track is not
re-embedded every ~4 Hz cycle. Faces that come back unknown are retried (a later
frame may be clearer), so cost stays bounded to "one embed per known face, plus
retries while a face is still unknown".

The whole module is a no-op unless recognition is enabled with a loaded model
(``service.available``) and the frame is a numpy array, so a camera running a
plain COCO detector -- which emits no ``face`` label -- pays nothing.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

from app.diagnostics import log_ai_diagnostic
from app.face_detection_rules import (
    _coerce_bool,
    _coerce_optional_float,
    effective_face_detection_rules,
    is_unknown_rule,
    rule_scope_matches,
)
from app.face_recognition_service import get_face_recognition_service
from app.object_tracking import live_track_ids

logger = logging.getLogger('daygle.ai.faces')

_FACE_LABEL = 'face'

# Per-camera identity cache: camera_id -> {track_id: MatchResult | None}.
# ``None`` means "recognised as unknown so far" and is retried each cycle; a
# MatchResult is cached and reused for the life of the track.
_cache: dict[str, dict[Any, Any]] = {}
# Per-camera set of unknown-face track ids already captured for review.
_captured_unknown: dict[str, set[Any]] = {}
# Per-camera set of track ids already enriched, to avoid re-enriching the
# same face on every cycle. Keyed by camera (like the caches above) so the
# set can be pruned to the tracks still present each cycle; track ids are
# per-camera counters, so a returning face gets a fresh id and enriches again.
_enriched_tracks: dict[str, set[Any]] = {}
# Cache entries are tied to the service + matcher generation. This prevents a
# face identified before a model switch or person deletion from being reused
# after the matcher has been rebuilt.
_cache_generation: dict[str, tuple[int, int]] = {}
_lock = threading.Lock()

# Auto-enrichment: store new embeddings for recognized faces to improve match
# accuracy over time. Opt-in (``service.auto_enrich_enabled``) and deliberately
# conservative, because an unsupervised enrolment of a *wrong* match permanently
# widens that person's acceptance region. Only a high-confidence, unambiguous
# match enriches: at/above ``_ENRICH_MIN_SCORE`` AND clearing the runner-up
# person by at least ``_ENRICH_MIN_MARGIN``.
_ENRICH_MIN_SCORE = 0.85  # minimum identity score to trigger enrichment
_ENRICH_MIN_MARGIN = 0.1  # required margin of the match over the runner-up person
_ENRICH_MAX_PER_PERSON = 20  # max auto-enriched embeddings per person (per model)


def _maybe_enrich_person(
    camera_id: str,
    track_id: Any,
    detection: dict[str, Any],
    crop_bgr: Any,
    result: Any,
    service: Any,
) -> None:
    """Store a new embedding for a recognized person to improve accuracy.

    Only triggers when:
    - The match confidence is above _ENRICH_MIN_SCORE
    - This track hasn't already been enriched this session
    - The person doesn't already have too many embeddings for this model
    """
    if result is None or track_id is None or crop_bgr is None:
        return
    # Opt-in only: unsupervised enrolment stays off unless the operator turns it
    # on, so a confident mis-match can never silently poison an identity.
    if not getattr(service, 'auto_enrich_enabled', False):
        return
    person_id = result.person_id
    if not person_id:
        return
    score = float(result.score or 0)
    if score < _ENRICH_MIN_SCORE:
        return
    # Margin guard: abstain when the match nearly fit a second person -- an
    # ambiguous crop enrolled onto the winner would blur the two identities.
    runner_up = float(getattr(result, 'runner_up_score', 0.0) or 0.0)
    if score - runner_up < _ENRICH_MIN_MARGIN:
        return
    # One enrichment per (camera, track) to avoid flooding. Keyed by camera so
    # the set can be pruned to the tracks still present each cycle.
    with _lock:
        enriched = _enriched_tracks.setdefault(camera_id, set())
        if track_id in enriched:
            return
        enriched.add(track_id)
    # Offload to the bounded post-process pool to avoid blocking the hot path
    # (Item 12). This used to be a thread per enriched track; each job re-embeds
    # a face crop, so a busy scene with many new tracks could spawn an unbounded
    # number of them, all competing for the same cores as detection. block=False
    # because this runs on the detection path and must never park: an
    # enrichment that cannot be queued is simply not written, and the next
    # cycle re-offers the same track.
    from app.postprocess_pool import PRIORITY_BACKGROUND, enrichment_pool

    queued = enrichment_pool().submit(
        _store_enriched_embedding,
        # Copy the crop: a view would pin the whole frame in memory while the
        # job waits and read whatever the frame buffer holds when it runs.
        person_id, camera_id, track_id, _detached(crop_bgr), service,
        priority=PRIORITY_BACKGROUND,
        label=f'enriched-embedding-{camera_id}',
        block=False,
    )
    if not queued:
        # The queue was full or shut down, so nothing was written: forget the
        # track so a later cycle offers it again. The mark above is written
        # BEFORE the submit (to keep one enrichment per track under concurrent
        # cameras), so leaving it in place made this the only attempt the track
        # ever got -- a single rejected job silently skipped that face's
        # enrichment for the rest of its life. The capture path already cleared
        # its own marker on a rejected job for the same reason.
        with _lock:
            _enriched_tracks.get(camera_id, set()).discard(track_id)


def _store_enriched_embedding(
    person_id: int,
    camera_id: str,
    track_id: Any,
    crop_bgr: Any,
    service: Any,
) -> None:
    """Background: embed the face and store it for the recognized person."""
    try:
        import app.state as _state
        from app.face_recognition import embedding_to_bytes, encode_face_thumbnail
        if _state.database is None or crop_bgr is None:
            return
        model = str(service.model_id)
        faces = _state.database.list_person_faces(int(person_id))
        if len(faces) >= _ENRICH_MAX_PER_PERSON:
            return
        embedding = service.embed_face(crop_bgr)
        if embedding is None:
            return
        emb_bytes = embedding_to_bytes(embedding)
        dim = int(embedding.shape[0])
        _state.database.add_person_face(
            int(person_id),
            embedding=emb_bytes,
            dim=dim,
            model=model,
            source_snapshot=f'auto-enrich:cam={camera_id},track={track_id}',
            # Keep the crop it learned from, so the person's face list shows
            # what was added and a wrong match can be spotted and removed.
            thumbnail=encode_face_thumbnail(crop_bgr),
        )
        # Refresh the matcher so the new embedding is active immediately.
        from app.face_recognition_service import refresh_face_recognition_matcher
        refresh_face_recognition_matcher()
        logger.debug('Enriched person %s with new face embedding from track %s', person_id, track_id)
    except Exception as exc:  # noqa: BLE001 - enrichment is optional and runs off the detection path
        logger.debug('Failed to enrich face for person %s: %s', person_id, exc)


def _detached(crop_bgr: Any) -> Any:
    """Own copy of a crop that is handed to a background worker."""
    copy = getattr(crop_bgr, 'copy', None)
    return copy() if callable(copy) else crop_bgr


def _is_face(detection: dict[str, Any]) -> bool:
    return str(detection.get('label') or '').strip().lower() == _FACE_LABEL


def _crop_from_box(frame: Any, box: dict[str, Any]) -> Any:
    """Crop a normalised ``{x, y, width, height}`` box to pixels; None if empty."""
    height, width = frame.shape[:2]
    try:
        x0 = int(float(box.get('x', 0.0)) * width)
        y0 = int(float(box.get('y', 0.0)) * height)
        x1 = int((float(box.get('x', 0.0)) + float(box.get('width', 0.0))) * width)
        y1 = int((float(box.get('y', 0.0)) + float(box.get('height', 0.0))) * height)
    except (TypeError, ValueError):
        return None
    x0 = max(0, min(x0, width))
    y0 = max(0, min(y0, height))
    x1 = max(x0, min(x1, width))
    y1 = max(y0, min(y1, height))
    if x1 <= x0 or y1 <= y0:
        return None
    return frame[y0:y1, x0:x1]


def _apply(detection: dict[str, Any], result: Any) -> None:
    detection['recognized'] = True
    if result is None:
        detection['identity'] = 'unknown'
        detection['person_id'] = None
        detection['person_name'] = None
    else:
        detection['identity'] = result.name
        detection['person_id'] = result.person_id
        detection['person_name'] = result.name
        detection['identity_score'] = round(float(result.score), 4)


# Maximum pending unknown-face captures (across all cameras) held for review
# before new captures are dropped, so the review queue and its stored
# embeddings/thumbnails cannot grow without bound. Global rather than
# per-camera because ``count_unknown_faces`` counts the whole pending queue.
_MAX_PENDING_CAPTURES = 200
# Once the queue is seen full, skip the pending-count query for this long. A
# full queue releases the per-track marker (so the track is retried later),
# which would otherwise run a database COUNT for every unknown face on every
# annotation cycle until someone reviews the queue.
_PENDING_CAP_RECHECK_SECONDS = 10.0
_pending_cap_full_until = 0.0


def _maybe_capture_unknown(
    camera_id: str,
    track_id: Any,
    detection: dict[str, Any],
    crop_bgr: Any,
    service: Any,
) -> None:
    """Capture an unknown face for the Review workflow (first time per track)."""
    global _pending_cap_full_until
    # Only capture the first unknown appearance per track.
    with _lock:
        if time.monotonic() < _pending_cap_full_until:
            # The review queue was full moments ago; leave the track unmarked
            # so a sighting after the cool-down offers it again.
            return
        captured = _captured_unknown.setdefault(camera_id, set())
        if track_id in captured:
            return
        captured.add(track_id)
    # Enforce the global pending-review cap to prevent unbounded growth.
    try:
        import app.state as _state
        if _state.database is not None:
            count = _state.database.count_unknown_faces(status='pending')
            if count >= _MAX_PENDING_CAPTURES:
                # Nothing was stored for this track: release the per-track
                # marker so a later sighting offers it again once the queue
                # has room (matching the DB-error and queue-full paths below).
                with _lock:
                    _captured_unknown.get(camera_id, set()).discard(track_id)
                    _pending_cap_full_until = time.monotonic() + _PENDING_CAP_RECHECK_SECONDS
                return
    except Exception as exc:  # noqa: BLE001 - skip this capture; a later sighting retries
        # The cap cannot be checked and the store would fail the same way:
        # skip this capture, but forget the track so a later sighting retries.
        logger.debug('Unknown-face capture skipped for %s: database unavailable (%s)', camera_id, exc)
        with _lock:
            _captured_unknown.get(camera_id, set()).discard(track_id)
        return
    # Embed + thumbnail off the hot path (already computed by recognize, but
    # the embedding isn't stored by the matcher). We re-embed here only once
    # per track since the first unknown appearance is the only capture.
    # Bounded, non-blocking submission for the same reason as the enrichment
    # path above (Item 12); a dropped capture costs one review candidate, and
    # the per-track guard means it is re-offered on the next sighting.
    from app.postprocess_pool import PRIORITY_BACKGROUND, enrichment_pool

    queued = enrichment_pool().submit(
        _store_unknown_face,
        camera_id, track_id, dict(detection), _detached(crop_bgr), service,
        priority=PRIORITY_BACKGROUND,
        label=f'unknown-face-{camera_id}',
        block=False,
    )
    if not queued:
        # The background queue was full: forget the track so its next sighting
        # offers the capture again, instead of the visit never reaching Review.
        with _lock:
            _captured_unknown.get(camera_id, set()).discard(track_id)


def _store_unknown_face(
    camera_id: str,
    track_id: Any,
    detection: dict[str, Any],
    crop_bgr: Any,
    service: Any,
) -> None:
    """Background: embed the face, generate a thumbnail, and store to DB."""
    try:
        import app.state as _state
        from app.face_recognition import embedding_to_bytes, encode_face_thumbnail
        if _state.database is None or crop_bgr is None:
            return
        embedding = service.embed_face(crop_bgr)
        if embedding is None:
            log_ai_diagnostic(
                'face_capture_skipped',
                f'Unknown face on camera {camera_id} not captured for Review: the face could not be embedded',
                camera_id=camera_id,
                details={'camera_id': camera_id, 'track_id': str(track_id) if track_id is not None else None},
            )
            return
        emb_bytes = embedding_to_bytes(embedding)
        dim = int(embedding.shape[0])
        thumbnail = encode_face_thumbnail(crop_bgr)
        box = detection.get('box') or {}
        _state.database.store_unknown_face(
            camera_id=camera_id,
            zone_id=detection.get('zone_id'),
            track_id=str(track_id) if track_id is not None else None,
            embedding=emb_bytes,
            dim=dim,
            model=str(service.model_id),
            thumbnail=thumbnail,
            confidence=float(detection.get('confidence') or 0),
            box_x=float(box.get('x', 0)),
            box_y=float(box.get('y', 0)),
            box_width=float(box.get('width', 0)),
            box_height=float(box.get('height', 0)),
        )
        logger.debug('Captured unknown face track %s on camera %s', track_id, camera_id)
    except Exception as exc:  # noqa: BLE001 - runs off the detection path; the failure is recorded in the AI Log
        # Warning, not debug: a failing capture is why Review stays empty, and
        # it must show in the AI Log.
        log_ai_diagnostic(
            'face_capture_failed',
            f'Failed to capture unknown face on camera {camera_id} for Review: {exc}',
            severity='warning', camera_id=camera_id,
            details={'camera_id': camera_id},
        )


def _clear_camera_identity_state(camera_id: str, *, clear_generation: bool = False) -> None:
    """Clear all transient identity state for one camera.

    Callers must hold ``_lock``. Keeping this in one helper avoids leaving one
    of the bounded-but-transient caches behind when recognition is disabled or
    a camera produces a cycle without faces.
    """
    _cache.pop(camera_id, None)
    _captured_unknown.pop(camera_id, None)
    _enriched_tracks.pop(camera_id, None)
    if clear_generation:
        _cache_generation.pop(camera_id, None)


def _prune_camera_identity_state(camera_id: str, live: set[Any]) -> None:
    """Drop per-track identity state for tracks the tracker no longer holds.

    Callers must hold ``_lock``.
    """
    entries = _cache.get(camera_id)
    if entries is not None:
        _cache[camera_id] = {tid: value for tid, value in entries.items() if tid in live}
    for store in (_captured_unknown, _enriched_tracks):
        entries = store.get(camera_id)
        if entries is not None:
            store[camera_id] = entries & live


def annotate_face_identities(camera_id: str, detections: list[dict[str, Any]], frame: Any) -> list[dict[str, Any]]:
    """Annotate ``face`` detections in ``detections`` with recognised identities.

    Mutates and returns the same list. A no-op (returns unchanged) when
    recognition is unavailable, numpy/frame is missing, or there are no faces.
    """
    service = get_face_recognition_service()
    if not service.available:
        with _lock:
            _clear_camera_identity_state(camera_id, clear_generation=True)
        return detections
    if frame is None or not getattr(frame, 'shape', None):
        return detections

    # Matcher refreshes happen after enrolment/deletion and service replacement
    # happens after settings/model changes. In either case cached identities are
    # no longer authoritative, even if the tracker reuses the same track id.
    generation = (id(service), int(getattr(service, 'matcher_generation', 0)))
    # Only the recognition results go stale: which stranger tracks already
    # alerted or were captured for Review still holds, so keep those -- else
    # any enrolment (or auto-enrich on another camera) re-alerted every
    # stranger still on screen.
    with _lock:
        if _cache_generation.get(camera_id) != generation:
            _cache.pop(camera_id, None)
            _cache_generation[camera_id] = generation

    faces = [d for d in detections if _is_face(d)]
    # Per-track state is kept for every face track the tracker still holds,
    # not just the faces seen this cycle: the face model runs on its own,
    # slower clock (and misses the odd frame), so most cycles carry no face
    # even while one is on screen. Clearing on those cycles re-alerted a
    # lingering stranger, re-captured them for Review and re-embedded every
    # known face on each face pass.
    live = live_track_ids(camera_id, _FACE_LABEL)
    if not faces:
        with _lock:
            _prune_camera_identity_state(camera_id, live)
        return detections

    # Phase 1 (under lock): consult the per-track cache and collect the faces
    # that actually need an embedding pass. Cached positive matches are reused
    # for the life of the track; ``None`` ("recognised as unknown so far")
    # retries, since a later frame is often clearer.
    pending: list[tuple[dict[str, Any], Any, Any]] = []  # (detection, track_id, crop)
    with _lock:
        cam_cache = _cache.setdefault(camera_id, {})
        for detection in faces:
            track_id = detection.get('track_id')
            cached = cam_cache.get(track_id, 'miss')
            if track_id is not None and cached != 'miss' and cached is not None:
                _apply(detection, cached)
                continue
            pending.append((detection, track_id, _crop_from_box(frame, detection.get('box') or {})))

    # Phase 2 (NO lock): recognition is a neural-network embedding pass (tens
    # of ms per face). Running it inside the module lock serialised every
    # camera's annotation cycle behind one camera's inference -- with N
    # cameras the per-cycle lock hold time grew roughly N x embed-time.
    results_by_track: dict[Any, Any] = {}
    for detection, track_id, crop in pending:
        # A face too small to embed reliably (below ``min_face_pixels``) or with
        # no usable crop is *indeterminate*, not a stranger: leave it un-annotated
        # so it neither fires an unknown-person alert nor gets captured for
        # review. It is intentionally NOT cached, so a later, larger frame of the
        # same track can still be recognised.
        if crop is None or not service.recognizable(crop):
            continue
        result = service.recognize(crop)
        _apply(detection, result)
        if track_id is not None:
            results_by_track[track_id] = result
        # Capture the first unknown face per track for the Review workflow.
        if result is None and track_id is not None:
            _maybe_capture_unknown(camera_id, track_id, detection, crop, service)
        # Auto-enrich: store a new embedding for high-confidence matches.
        if result is not None and track_id is not None:
            _maybe_enrich_person(camera_id, track_id, detection, crop, result, service)

    # Phase 3 (under lock): write the fresh results back and prune tracks no
    # longer present so the cache cannot grow unbounded.
    if results_by_track:
        with _lock:
            _cache.setdefault(camera_id, {}).update(results_by_track)
    seen: set[Any] = {d.get('track_id') for d in faces} | live
    with _lock:
        cam_cache = _cache.get(camera_id)
        if cam_cache is not None:
            _cache[camera_id] = {tid: res for tid, res in cam_cache.items() if tid in seen}
        # Prune the captured-unknown set to the tracks still present, mirroring
        # the _cache / _enriched_tracks pruning above. Keep tracks that are
        # still on screen so a lingering stranger stays captured exactly once;
        # drop tracks that have left so the set cannot grow unbounded. A
        # returning person gets a fresh track id, so they are captured again
        # without needing to forget a track that is still present. The previous
        # ``cap_set - seen`` did the inverse: it forgot every still-present
        # track each cycle, so a stranger who lingered was re-captured at the
        # full ~4 Hz cycle rate. That flooded the pending queue up to
        # _MAX_PENDING_CAPTURES with duplicates of one face, after which
        # genuinely new unknown faces were dropped and never reached review.
        cap_set = _captured_unknown.get(camera_id)
        if cap_set is not None:
            _captured_unknown[camera_id] = cap_set & seen
        # Prune the per-camera enriched-track set to the tracks still present
        # so it cannot grow unbounded (mirrors the _cache / _captured_unknown
        # pruning above). The previous per-person pruning both leaked the sets
        # of people who had left the frame and, for people still present,
        # dropped exactly the tracks that WERE still seen -- the inverse of
        # "prune tracks no longer seen", which quietly defeated the
        # one-enrichment-per-track guard for a lingering face.
        enr_set = _enriched_tracks.get(camera_id)
        if enr_set is not None:
            _enriched_tracks[camera_id] = enr_set & seen
    return detections


def face_identity_metadata(detections: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarise recognised identities for storage on the event metadata.

    Returns ``{'face_identities': [...]}`` (recognised people + an unknown
    count) or ``{}`` when no face was run through recognition, so the base event
    metadata is untouched on non-face cameras.
    """
    recognized: list[dict[str, Any]] = []
    unknown = 0
    saw_face = False
    for detection in detections:
        if not detection.get('recognized'):
            continue
        saw_face = True
        if detection.get('person_id') is not None:
            recognized.append({
                'person_id': detection.get('person_id'),
                'name': detection.get('person_name'),
                'track_id': detection.get('track_id'),
                'score': detection.get('identity_score'),
            })
        else:
            unknown += 1
    if not saw_face:
        return {}
    return {'face_identities': {'people': recognized, 'unknown': unknown}}


def unknown_face_alerts(camera_id: str, detections: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return this cycle's unknown faces, each with the unknown rules it matches.

    A no-op (``[]``) unless recognition is available AND an ``_unknown``
    system face-detection rule is enabled (the Face Rules tab is where
    unknown-person alerting is configured). Only faces already annotated as
    unknown (``recognized`` with no ``person_id``) count; each is returned with
    ``face_rule_ids`` naming the rules it matches (scope + confidence).

    This decides only *which* faces match. Whether one is a NEW alert is the
    live pipeline's presence gate (:mod:`app.event_presence`): one alert per
    rule when a stranger appears, another only when more strangers are in view
    together than before -- never per cycle, and without a cooldown.

    Must be called after :func:`annotate_face_identities` (it reads the identity
    annotations).
    """
    service = get_face_recognition_service()
    if not service.available:
        return []
    rules = effective_face_detection_rules().get('rules') or []
    if not any(is_unknown_rule(rule) for rule in rules):
        return []
    matches: list[dict[str, Any]] = []
    for detection in detections:
        if not _is_face(detection) or not detection.get('recognized'):
            continue
        if detection.get('person_id') is not None:
            continue
        # Zone-scoped stranger alerts: the live pipeline stamps faces with
        # their containing zone; ``_unknown`` matches everywhere while an
        # ``_unknown:<zone>`` variant only fires inside its own zone.
        det_zone = str(detection.get('zone_id') or '')
        try:
            det_conf = float(detection.get('confidence') or 0)
        except (TypeError, ValueError):
            det_conf = 0.0
        rule_ids: list[str] = []
        for rule in rules:
            if not (is_unknown_rule(rule)
                    and _coerce_bool(rule.get('enabled'), False)
                    and rule_scope_matches(rule, camera_id, det_zone)):
                continue
            # Per-rule confidence gate: only faces at/above the rule's
            # ``min_confidence`` fire it. Blank = any detected face.
            # Coerce the way the known-person path does: a stored rule can
            # hold a non-numeric ``min_confidence`` (a hand-edited settings row,
            # a restored backup), and a bare ``float()`` here would raise out of
            # the camera's alert pass every cycle instead of treating the value
            # as "no per-rule gate".
            rule_min_conf = _coerce_optional_float(rule.get('min_confidence'))
            if rule_min_conf is not None and det_conf < rule_min_conf:
                continue
            rule_ids.append(str(rule.get('id') or ''))
        if rule_ids:
            matches.append({**detection, 'face_rule_ids': rule_ids, 'zone_id': det_zone})
    return matches


def reset_camera_identities(camera_id: str) -> None:
    """Drop the identity + unknown-alert caches for a camera (stop/reconfigure)."""
    with _lock:
        _cache.pop(camera_id, None)
        _captured_unknown.pop(camera_id, None)
        _enriched_tracks.pop(camera_id, None)
        _cache_generation.pop(camera_id, None)
