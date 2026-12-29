"""Runtime face-recognition service: embedder + live matcher over enrolments.

Ties the Stage 2a engine (:mod:`app.face_recognition`) to the persisted
settings and the enrolment database. One process-wide singleton holds:

- the loaded :class:`~app.face_recognition.FaceEmbedder` (or an unavailable
  placeholder when recognition is off / no model / runtime missing), and
- a cached :class:`~app.face_recognition.FaceMatcher` rebuilt from the
  ``person_faces`` rows for the active ``model_id``.

:meth:`FaceRecognitionService.recognize` turns a cropped face into an identity
(or ``None`` for unknown). The service is dormant until an admin enables
recognition and selects a model; :meth:`recognize` returns ``None`` in every
not-ready state so callers never have to special-case it.

This module wires the capability but does not itself call it on the detection
hot path -- that live-loop integration is a later slice.
"""
from __future__ import annotations

import logging
import math
import threading
from typing import Any

from app.face_recognition import (
    INPUT_SCALING_NORMALIZED,
    FaceEmbedder,
    FaceMatcher,
    MatchResult,
    decode_bgr_image,
    embedding_to_bytes,
)
from app.diagnostics import log_ai_diagnostic
from app.utils import normalize_bool_setting as _coerce_bool

logger = logging.getLogger('daygle.ai.faces')

# app_settings key: {model_id: input scaling} the stored embeddings were made with.
INPUT_SCALING_SETTING = 'face_embedding_input_scaling'


class FaceRecognitionService:
    """Holds the embedding model and the matcher built from enrolled faces."""

    def __init__(self, config: dict[str, Any], database: Any) -> None:
        self._database = database
        self.enabled = _coerce_bool(config.get('enabled', False), False)
        self.model_id = str(config.get('model_id') or 'arcface')
        self.model_path = str(config.get('model_path') or '')
        try:
            self.threshold = float(config.get('match_threshold', 0.5))
        except (TypeError, ValueError, OverflowError):
            self.threshold = 0.5
        if not math.isfinite(self.threshold):
            self.threshold = 0.5
        try:
            self.min_face_pixels = max(0, int(config.get('min_face_pixels', 0) or 0))
        except (TypeError, ValueError):
            self.min_face_pixels = 0
        # Opt-in unsupervised enrolment from high-confidence live matches. Off by
        # default; when on, ``_maybe_enrich_person`` still gates on a high score
        # plus a clear margin over the runner-up person.
        self.auto_enrich_enabled = _coerce_bool(config.get('auto_enrich_enabled', False), False)

        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._matcher_generation = 0
        self.embedder: FaceEmbedder | None = None
        self.unavailable_reason: str | None = None

        if not self.enabled:
            self.unavailable_reason = 'Face recognition is disabled.'
        elif not self.model_path:
            self.unavailable_reason = 'No embedding model configured.'
        else:
            self.embedder = FaceEmbedder(self.model_path, model_id=self.model_id)
            if not self.embedder.available:
                self.unavailable_reason = self.embedder.unavailable_reason
            else:
                self._sync_stored_embeddings()

        self._matcher: FaceMatcher | None = None
        self.refresh_matcher()

    # -- availability ----------------------------------------------------
    @property
    def available(self) -> bool:
        """True when recognition is enabled and the embedding model is loaded."""
        return bool(self.enabled and self.embedder is not None and self.embedder.available)

    @property
    def embedding_dim(self) -> int | None:
        return self.embedder.embedding_dim if self.embedder is not None else None

    @property
    def matcher_generation(self) -> int:
        """Monotonic generation used to invalidate live identity caches."""
        with self._lock:
            return self._matcher_generation

    # -- matcher lifecycle ----------------------------------------------
    def refresh_matcher(self) -> None:
        """Rebuild the matcher from the enrolled faces for the active model.

        Called at construction and whenever enrolments change. Cheap at
        household scale (a few hundred vectors); the rebuilt matcher is swapped
        in under the lock so an in-flight :meth:`recognize` always sees a
        consistent matrix. If the faces cannot be loaded, the current matcher
        stays: an empty one would turn everybody into a stranger until the next
        enrolment change.
        """
        # Serialize the complete read/build/swap sequence. Without this, two
        # concurrent enrolment changes can load different snapshots and the
        # older snapshot can be swapped in last, silently losing the newer face.
        with self._refresh_lock:
            rows: list[dict[str, Any]] = []
            if self._database is not None:
                try:
                    rows = self._database.load_face_embeddings(self.model_id)
                except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive DB guard
                    log_ai_diagnostic(
                        'ai_face_service',
                        f'Face matcher refresh failed to load embeddings: {exc}',
                        severity='warning',
                        details={'step': 'matcher_refresh', 'model_id': self.model_id, 'error': str(exc)},
                    )
                    return
            try:
                matcher = FaceMatcher(rows)
            except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive (numpy missing)
                log_ai_diagnostic(
                    'ai_face_service',
                    f'Face matcher rebuild failed: {exc}',
                    severity='warning',
                    details={'step': 'matcher_refresh', 'model_id': self.model_id, 'error': str(exc)},
                )
                matcher = None
            with self._lock:
                self._matcher = matcher
                self._matcher_generation += 1

    def _sync_stored_embeddings(self) -> None:
        """Re-embed stored faces when the model's input scaling changed.

        Embeddings made with the wrong pixel scaling are near-identical, so
        they must not be compared with correctly made ones. Enrolled photos,
        Review assignments and pending Review captures are re-embedded from
        their pictures. Auto-learned faces are dropped instead: the matcher
        that accepted them could not tell faces apart, so they may be someone
        else entirely.
        """
        if self._database is None or self.embedder is None:
            return
        scaling = self.embedder.input_scaling
        try:
            recorded = self._database.get_setting(INPUT_SCALING_SETTING)
            recorded = dict(recorded) if isinstance(recorded, dict) else {}
            if recorded.get(self.model_id, INPUT_SCALING_NORMALIZED) == scaling:
                return
            rows = self._database.stored_face_embeddings_for_refresh(self.model_id)
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive DB guard
            log_ai_diagnostic(
                'ai_face_service',
                f'Could not check stored face embeddings against the model input scaling: {exc}',
                severity='warning',
                details={'step': 'scaling_sync', 'model_id': self.model_id, 'error': str(exc)},
            )
            return
        redone = removed = left = failed = 0
        for row in rows:
            try:
                if row['source'] == 'auto' and row['table'] == 'person_faces':
                    removed += int(self._database.delete_person_face(row['id']))
                    continue
                if not row['thumbnail']:
                    left += 1
                    continue
                vector = self.embedder.embed(decode_bgr_image(row['thumbnail']))
                self._database.replace_face_embedding(
                    row['table'], row['id'], embedding=embedding_to_bytes(vector), dim=int(vector.shape[0]),
                )
                redone += 1
            except Exception as exc:  # noqa: BLE001 - one bad stored face must not stop the re-embed
                failed += 1
                log_ai_diagnostic(
                    'ai_face_service',
                    f'Could not re-embed stored face {row["table"]}/{row["id"]}: {exc}',
                    severity='warning',
                    details={'step': 'scaling_sync', 'model_id': self.model_id,
                             'table': row['table'], 'row_id': row['id'], 'error': str(exc)},
                )
        recorded[self.model_id] = scaling
        try:
            from app.auth import utc_now

            self._database.set_setting(INPUT_SCALING_SETTING, recorded, utc_now())
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive DB guard
            log_ai_diagnostic(
                'ai_face_service',
                f'Could not record the face embedding input scaling: {exc}',
                severity='warning',
                details={'step': 'scaling_sync', 'model_id': self.model_id, 'error': str(exc)},
            )
        log_ai_diagnostic(
            'ai_face_service',
            f'Face embedding input scaling is now {scaling}: re-embedded {redone} stored face(s) from their '
            f'pictures and removed {removed} auto-learned face(s) learned under the old scaling.',
            details={'step': 'scaling_sync', 'model_id': self.model_id, 'scaling': scaling,
                     're_embedded': redone, 'removed': removed, 'left': left, 'failed': failed},
        )
        if left:
            log_ai_diagnostic(
                'ai_face_service',
                f'{left} stored face(s) have no picture to re-embed from and will not match reliably; '
                'delete them on the People card and add a new photo.',
                severity='warning',
                details={'step': 'scaling_sync', 'model_id': self.model_id, 'left': left},
            )
        if failed:
            # A failed re-embed is a different problem from a missing picture:
            # the face has one, it just could not be processed. Counting these
            # as "no picture" told the operator to look for photos that are
            # already there. The per-row warning above names the row and the
            # reason; either way the row keeps its old-scaling embedding, so it
            # will not match reliably until it is re-added.
            log_ai_diagnostic(
                'ai_face_service',
                f'{failed} stored face(s) could not be re-embedded from their picture and will not match '
                'reliably; see the failure(s) above for the row and reason.',
                severity='warning',
                details={'step': 'scaling_sync', 'model_id': self.model_id, 'failed': failed},
            )

    # -- recognition -----------------------------------------------------
    def recognize(self, face_bgr: Any) -> MatchResult | None:
        """Return the identity for a cropped BGR face, or ``None`` (unknown).

        Returns ``None`` -- never raises -- in every not-ready state: disabled,
        no model, a face below ``min_face_pixels``, an empty enrolment store, or
        a best score under the threshold. Callers treat ``None`` as "no known
        person" (unknown-person alerting is configured via the Face Rules tab).
        """
        if not self.available:
            return None
        if self._below_min_size(face_bgr):
            return None
        matcher = self._matcher
        if matcher is None or matcher.is_empty:
            return None
        try:
            embedding = self.embedder.embed(face_bgr)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - an embedding failure means "unknown", not a failed cycle
            logger.debug('Face embedding failed; treating as unknown: %s', exc)
            return None
        return matcher.match(embedding, threshold=self.threshold)

    def embed_face(self, face_bgr: Any) -> Any:
        """Embed a cropped BGR face for enrolment. Returns the vector or ``None``.

        ``None`` means recognition is not available or the crop is below the
        configured minimum size -- the caller surfaces that as a 400 rather than
        storing a useless embedding. Unlike :meth:`recognize`, this does not
        consult the matcher; it only produces the vector to store.
        """
        if not self.available:
            return None
        if self._below_min_size(face_bgr):
            return None
        try:
            return self.embedder.embed(face_bgr)  # type: ignore[union-attr]
        except Exception as exc:  # noqa: BLE001 - an embedding failure is reported to the caller as None
            logger.warning('Face enrolment embedding failed: %s', exc)
            return None

    def recognizable(self, face_bgr: Any) -> bool:
        """True when ``face_bgr`` is large enough to embed reliably.

        A face below ``min_face_pixels`` (or when recognition is unavailable) is
        *indeterminate*, not a stranger: the live pipeline leaves such faces
        un-annotated so they neither fire an unknown-person alert nor get
        captured for review, rather than being mislabelled "unknown".
        """
        if not self.available:
            return False
        return not self._below_min_size(face_bgr)

    def _below_min_size(self, face_bgr: Any) -> bool:
        if self.min_face_pixels <= 0:
            return False
        shape = getattr(face_bgr, 'shape', None)
        if not shape or len(shape) < 2:
            return False
        return min(int(shape[0]), int(shape[1])) < self.min_face_pixels


# ---------------------------------------------------------------------------
# Process-wide singleton
# ---------------------------------------------------------------------------
_service: FaceRecognitionService | None = None
_singleton_lock = threading.Lock()


def _build_service() -> FaceRecognitionService:
    from app.config_facades import effective_face_recognition_config
    import app.state as _state

    return FaceRecognitionService(effective_face_recognition_config(), _state.database)


def get_face_recognition_service() -> FaceRecognitionService:
    """Return the recognition service, building it lazily on first use."""
    global _service
    if _service is None:
        with _singleton_lock:
            if _service is None:
                _service = _build_service()
    return _service


def reload_face_recognition_service(config: dict[str, Any] | None = None) -> tuple[bool, str | None]:
    """Rebuild the service (after a settings change). Returns ``(ok, error)``.

    ``ok`` reports whether recognition ended up *available* (enabled + model
    loaded); a disabled or model-less configuration reloads successfully but
    returns ``ok=False`` with the reason, mirroring ``reload_detector``.
    """
    global _service
    import app.state as _state
    if config is None:
        from app.config_facades import effective_face_recognition_config
        config = effective_face_recognition_config()
    try:
        service = FaceRecognitionService(config, _state.database)
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - construction is defensive already
        # Keep the returned reason generic: it flows to the settings API
        # response, and raw exception text can leak internal details.
        log_ai_diagnostic(
            'ai_face_service',
            f'Face recognition reload failed: {exc}',
            severity='warning',
            details={'step': 'reload', 'error': str(exc)},
        )
        return False, 'Face recognition failed to load.'
    with _singleton_lock:
        _service = service
    return service.available, service.unavailable_reason


def refresh_face_recognition_matcher() -> None:
    """Rebuild the live matcher after an enrolment change (no model reload)."""
    service = _service
    if service is not None:
        service.refresh_matcher()
