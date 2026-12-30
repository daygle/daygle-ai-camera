"""Face recognition engine (Stage 2): embeddings + matching.

This module is the dependency-light core of "recognise *which* person a face
belongs to". It is deliberately decoupled from the detection pipeline and the
web layer:

- :class:`FaceEmbedder` wraps an ArcFace-style ONNX model that turns an aligned
  face crop into a fixed-length, L2-normalised embedding vector.
- :func:`embedding_to_bytes` / :func:`embedding_from_bytes` serialise those
  vectors for the ``person_faces`` BLOB column.
- :class:`FaceMatcher` compares a query embedding against the enrolled vectors
  (loaded from the database) using cosine similarity and returns the best
  matching person, or ``None`` when nothing clears the threshold ("unknown").

Recognising a face is not the same as detecting one: detection (Stage 1) finds
*where* faces are; this module decides *who* they are, and only for people an
operator has explicitly enrolled.
"""
from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

import numpy as np

from app.diagnostics import log_ai_diagnostic
from app.gpu_libraries import load_cuda_libraries

logger = logging.getLogger('daygle.ai.faces')


# ArcFace / InsightFace recognition models take a 112x112 aligned RGB crop. A
# model that differs is honoured via the constructor; the embedding size always
# comes from the model's real output.
_DEFAULT_INPUT_SIZE = 112
# Pixel normalisation used by ArcFace: map [0, 255] -> [-1, 1].
_PIXEL_MEAN = 127.5
_PIXEL_SCALE = 127.5
# How a model wants its pixels. Most ArcFace exports take the [-1, 1] input
# above, but the mxnet-converted ONNX Model Zoo models (arcfaceresnet100-8 and
# its INT8 build) subtract 127.5 and scale inside the graph and expect raw
# 0-255 pixels. Normalising those twice squeezes every face into an almost
# uniform image, so every face embeds alike and strangers "match" whoever is
# enrolled. ``choose_input_scaling`` measures which one the loaded model wants.
INPUT_SCALING_NORMALIZED = 'normalized'
INPUT_SCALING_RAW = 'raw'
# Calibration: the scaling a model expects tells visibly different test images
# apart far better than the wrong one. Measured on the catalog models, the
# mean similarity of the test images is 0.89 (fp32) / 0.81 (INT8) normalised
# twice against 0.29 with raw pixels, and the mirror image (0.29 against 0.77)
# for a model that wants [-1, 1]. Switch to raw only on a gap this clear.
_REQUIRED_SEPARATION = 0.25
# Default cosine-similarity acceptance threshold. ArcFace cosine scores for the
# same identity are typically well above this; different identities fall below.
# Exposed as a parameter so a deployment can tune precision/recall.
_DEFAULT_MATCH_THRESHOLD = 0.5

_BASE_DIR = Path(__file__).resolve().parent.parent


class FaceEmbedderUnavailableError(RuntimeError):
    """Raised when the configured embedding model cannot run inference."""


def _resolve_project_path(path: str | Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else _BASE_DIR / candidate


def decode_bgr_image(image_bytes: bytes) -> Any:
    """Decode raw image bytes to an OpenCV BGR array for enrollment.

    Raises ``ValueError`` on empty input or an undecodable image so the caller
    can return a clean 400 rather than passing garbage to the embedder.
    """
    import cv2

    if not image_bytes:
        raise ValueError("image is empty")
    array = np.frombuffer(image_bytes, dtype=np.uint8)
    image = cv2.imdecode(array, cv2.IMREAD_COLOR)
    if image is None:
        raise ValueError("uploaded file is not a readable image")
    return image


def crop_face_region(image_bgr: Any, box: dict[str, int] | None) -> Any:
    """Crop ``image_bgr`` to a pixel box ``{x, y, width, height}``.

    Returns the whole image when ``box`` is falsy. The box is clamped to the
    image bounds; a zero-area result raises ``ValueError`` so an out-of-frame
    box cannot silently enrol an empty crop.
    """
    if not box:
        return image_bgr
    height, width = image_bgr.shape[:2]
    x = max(0, min(int(box.get('x', 0)), width))
    y = max(0, min(int(box.get('y', 0)), height))
    x2 = max(x, min(x + int(box.get('width', 0)), width))
    y2 = max(y, min(y + int(box.get('height', 0)), height))
    if x2 <= x or y2 <= y:
        raise ValueError("crop box has zero area")
    return image_bgr[y:y2, x:x2]


def encode_face_thumbnail(image_bgr: Any, *, max_size: int = 160, quality: int = 82) -> bytes | None:
    """Encode a BGR crop to a small JPEG thumbnail for the enrolment UI.

    The crop is downscaled so its longest side is at most ``max_size`` (never
    upscaled, so a tiny crop stays crisp rather than blurred) and JPEG-encoded.
    Returns ``None`` -- never raises -- on an empty crop or any encode failure,
    so enrolment still succeeds without a thumbnail rather than aborting on a
    cosmetic step.
    """
    if image_bgr is None or getattr(image_bgr, 'size', 0) == 0:
        return None
    import cv2

    try:
        height, width = image_bgr.shape[:2]
        if height <= 0 or width <= 0:
            return None
        scale = min(1.0, float(max_size) / float(max(height, width)))
        if scale < 1.0:
            new_size = (max(1, int(round(width * scale))), max(1, int(round(height * scale))))
            image_bgr = cv2.resize(image_bgr, new_size, interpolation=cv2.INTER_AREA)
        ok, buffer = cv2.imencode('.jpg', image_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
        if not ok:
            return None
        return bytes(buffer.tobytes())
    except Exception as exc:  # noqa: BLE001  # pragma: no cover - defensive: never fail enrolment on the thumbnail
        logger.debug('Face thumbnail encode failed; enrolling without a thumbnail: %s', exc)
        return None


def normalize_embedding(vector: Any) -> Any:
    """Return the L2-normalised copy of ``vector`` (float32).

    Cosine similarity between two unit vectors is a plain dot product, so every
    stored and queried embedding is normalised once here. A zero (or numerically
    tiny) vector is returned unchanged rather than divided by ~0.
    """
    vec = np.asarray(vector, dtype=np.float32).reshape(-1)
    norm = float(np.linalg.norm(vec))
    if norm <= 1e-10:
        return vec
    return (vec / norm).astype(np.float32)


def embedding_to_bytes(vector: Any) -> bytes:
    """Serialise an embedding to little-endian float32 bytes for storage.

    The vector is L2-normalised first so every row in ``person_faces`` is stored
    ready-to-compare and the matcher never has to re-normalise enrolled data.
    """
    vec = normalize_embedding(vector)
    return np.ascontiguousarray(vec, dtype='<f4').tobytes()


def embedding_from_bytes(data: bytes, dim: int) -> Any:
    """Rebuild a ``dim``-length float32 embedding from stored bytes.

    Raises ``ValueError`` if the byte length does not match ``dim`` float32s, so
    a truncated/corrupt BLOB fails loudly instead of yielding a mis-shaped
    vector that would silently corrupt the match matrix.
    """
    vec = np.frombuffer(data, dtype='<f4')
    if vec.shape[0] != int(dim):
        raise ValueError(
            f"embedding byte length {vec.shape[0]} does not match declared dim {dim}"
        )
    return np.array(vec, dtype=np.float32)


class MatchResult:
    """One recognition outcome: the winning person and its cosine score."""

    __slots__ = ('person_id', 'name', 'score', 'face_id', 'runner_up_score')

    def __init__(
        self, person_id: int, name: str, score: float, face_id: int,
        runner_up_score: float = 0.0,
    ) -> None:
        self.person_id = person_id
        self.name = name
        self.score = score
        self.face_id = face_id
        # Best cosine score among enrolled faces belonging to a DIFFERENT person.
        # ``score - runner_up_score`` is the match's margin: a small margin means
        # the query nearly fit a second person, so auto-enrolment should abstain.
        self.runner_up_score = runner_up_score


class FaceMatcher:
    """Nearest-neighbour identity matcher over enrolled face embeddings.

    Built from the rows returned by ``PersonsMixin.load_face_embeddings`` (each
    carrying ``person_id``, ``person_name``, ``embedding`` bytes and ``dim``).
    All enrolled vectors are stacked into one normalised matrix so a query is
    matched with a single matrix-vector product; the highest-scoring enrolled
    face wins its owner the match when the cosine score clears the threshold.

    Rows whose ``dim`` disagrees with the matrix are skipped defensively -- the
    caller already filters by model (and model implies a fixed dim), so a
    mismatch means mixed/legacy data that must not corrupt the comparison.
    """

    def __init__(self, rows: list[dict[str, Any]]):
        vectors: list[Any] = []
        self.person_ids: list[int] = []
        self.names: list[str] = []
        self.face_ids: list[int] = []
        expected_dim: int | None = None
        for row in rows:
            dim = int(row['dim'])
            if expected_dim is None:
                expected_dim = dim
            if dim != expected_dim:
                logger.warning(
                    'FaceMatcher skipping enrolled face %s: dim %s != matrix dim %s',
                    row.get('face_id'), dim, expected_dim,
                )
                continue
            try:
                vec = embedding_from_bytes(row['embedding'], dim)
            except ValueError as exc:
                logger.warning('FaceMatcher skipping corrupt embedding %s: %s', row.get('face_id'), exc)
                continue
            if not np.isfinite(vec).all():
                # One NaN score wins argmax and passes ``score < threshold``, so
                # a single such row would be "recognised" in every face.
                logger.warning('FaceMatcher skipping corrupt embedding %s: not finite', row.get('face_id'))
                continue
            vectors.append(normalize_embedding(vec))
            self.person_ids.append(int(row['person_id']))
            self.names.append(str(row['person_name']))
            self.face_ids.append(int(row.get('face_id', -1)))
        self.dim = expected_dim or 0
        if vectors:
            self.matrix = np.vstack(vectors).astype(np.float32)
        else:
            self.matrix = np.zeros((0, self.dim), dtype=np.float32)
        # Precomputed once so the per-query runner-up masking in ``match`` does
        # not rebuild this array on every recognition (the hot path embeds and
        # matches each uncached face every cycle).
        self._person_id_array = np.asarray(self.person_ids, dtype=np.int64)

    def __len__(self) -> int:
        return int(self.matrix.shape[0])

    @property
    def is_empty(self) -> bool:
        return self.matrix.shape[0] == 0

    def match(self, query: Any, *, threshold: float = _DEFAULT_MATCH_THRESHOLD) -> MatchResult | None:
        """Return the best matching person for ``query``, or ``None`` (unknown).

        ``query`` is any embedding vector (it is normalised here, so callers may
        pass a raw model output). Returns ``None`` when the store is empty, when
        the query dimensionality does not match the enrolled vectors, when the
        query holds a value that is not a number, or when the best cosine
        score is below ``threshold``.
        """
        if self.is_empty:
            return None
        vec = normalize_embedding(query)
        if vec.shape[0] != self.matrix.shape[1] or not np.isfinite(vec).all():
            return None
        scores = self.matrix @ vec
        best_index = int(np.argmax(scores))
        best_score = float(scores[best_index])
        if best_score < threshold:
            return None
        winner_person = self.person_ids[best_index]
        # Runner-up = the best score among faces of a DIFFERENT person, so the
        # margin reflects identity separation (not just a second face of the
        # same person). 0.0 when the winner is the only enrolled person.
        other_scores = scores[self._person_id_array != winner_person]
        runner_up_score = float(other_scores.max()) if other_scores.size else 0.0
        return MatchResult(
            person_id=winner_person,
            name=self.names[best_index],
            score=best_score,
            face_id=self.face_ids[best_index],
            runner_up_score=runner_up_score,
        )


def _calibration_images(size: int) -> list[Any]:
    """Visibly different BGR test images for :func:`choose_input_scaling`."""
    ramp = np.linspace(0, 255, size, dtype=np.float32)
    horizontal = np.repeat(np.tile(ramp, (size, 1))[:, :, None], 3, axis=2)
    vertical = np.transpose(horizontal, (1, 0, 2))
    cells = (np.indices((size, size)) // max(1, size // 8)).sum(axis=0) % 2
    checker = np.repeat((40 + 175 * cells)[:, :, None], 3, axis=2)
    noise = np.random.default_rng(112).integers(0, 256, (size, size, 3))
    return [image.astype(np.uint8) for image in (horizontal, vertical, checker, noise)]


def _mean_pairwise_similarity(vectors: list[Any]) -> float:
    total = 0.0
    pairs = 0
    for index, first in enumerate(vectors):
        for second in vectors[index + 1:]:
            total += float(first @ second)
            pairs += 1
    return total / pairs if pairs else 1.0


def choose_input_scaling(embeddings: dict[str, list[Any]]) -> tuple[str, dict[str, float]]:
    """Choose ``'normalized'`` or ``'raw'`` input from test-image embeddings.

    ``embeddings`` maps each scaling to the L2-normalised embeddings of the
    same set of different test images. A model fed the scaling it expects
    tells the images apart; one fed pixels it normalises a second time sees
    low-contrast images and embeds them much more alike. Returns the choice
    and the mean pairwise similarity under each scaling.
    """
    similarity = {scaling: _mean_pairwise_similarity(vectors) for scaling, vectors in embeddings.items()}
    normalized = similarity.get(INPUT_SCALING_NORMALIZED, 0.0)
    raw = similarity.get(INPUT_SCALING_RAW, 1.0)
    if raw <= normalized - _REQUIRED_SEPARATION:
        return INPUT_SCALING_RAW, similarity
    return INPUT_SCALING_NORMALIZED, similarity


class FaceEmbedder:
    """ArcFace-style ONNX face embedding model wrapped for the app.

    Mirrors the availability/lazy-import conventions of ``OnnxYoloDetector``:
    construction never raises on a missing model or missing runtime -- it sets
    :attr:`unavailable_reason` and reports :attr:`available` ``False`` so the
    rest of the app can degrade gracefully. Given an aligned face crop (BGR, as
    produced by OpenCV / the detector), :meth:`embed` returns a single
    L2-normalised embedding ready to store or match.
    """

    def __init__(
        self,
        model_path: str | Path,
        *,
        input_size: int = _DEFAULT_INPUT_SIZE,
        device: str = 'auto',
        model_id: str = 'arcface',
        max_concurrency: int = 1,
    ) -> None:
        self.model_path = _resolve_project_path(model_path)
        self.model_id = model_id
        try:
            self.input_size = int(input_size)
        except (TypeError, ValueError):
            self.input_size = _DEFAULT_INPUT_SIZE
        if not 16 <= self.input_size <= 1024:
            self.input_size = _DEFAULT_INPUT_SIZE
        self._device = (device or 'auto').lower()
        self.session: Any | None = None
        self.input_name: str | None = None
        self.output_names: list[str] = []
        self.unavailable_reason: str | None = None
        self._embedding_dim: int | None = None
        self._inference_semaphore = threading.Semaphore(max(1, int(max_concurrency)))
        self.input_scaling = INPUT_SCALING_NORMALIZED

        if not self.model_path.exists():
            self.unavailable_reason = f"Face embedding model not found: {self.model_path}"
            return
        try:
            import onnxruntime as ort
        except ImportError:
            self.unavailable_reason = "onnxruntime is not installed. Install requirements.txt or run pip install onnxruntime."
            return
        try:
            providers = self._resolve_providers(ort)
            # Session options keep the default graph optimizations but raise
            # ORT's log threshold to errors only. On CUDA the ArcFace graph
            # (internally "mxnet_converted_model") gets hundreds of Memcpy
            # nodes inserted for CPU<->GPU tensor transfers; ORT logs a noisy
            # per-load WARNING about them. It is a benign performance hint,
            # not a fault, so silence it instead of flooding the app log.
            sess_options = ort.SessionOptions()
            sess_options.log_severity_level = 3  # ORT_LOGGING_LEVEL_ERROR
            # Face matching runs beside the object detector and is a small,
            # short-lived CPU workload. Keep ORT from creating an unbounded
            # pool for every embedder session; the inference semaphore above
            # bounds concurrent calls, while these settings bound each call.
            sess_options.intra_op_num_threads = 1
            sess_options.inter_op_num_threads = 1
            self.session = ort.InferenceSession(
                str(self.model_path), sess_options=sess_options, providers=providers
            )
            self.input_name = self.session.get_inputs()[0].name
            self.output_names = [output.name for output in self.session.get_outputs()]
            output_shape = self.session.get_outputs()[0].shape
            # Trailing dim is the embedding width when the model declares it
            # statically (ArcFace exports usually do: [1, 512]).
            if output_shape and isinstance(output_shape[-1], int):
                self._embedding_dim = int(output_shape[-1])
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - onnxruntime load failure path
            # Log the underlying error for operators but keep the surfaced
            # reason generic: it flows to the settings API response, and raw
            # exception text can leak internal paths / stack details.
            # The model-load outcome is AI engineering: it lands in the AI Log
            # beside the detector-backend records, not the application logger.
            log_ai_diagnostic(
                'ai_face_embedder',
                f'Failed to load face embedding model {self.model_path}: {exc}',
                severity='warning',
                details={'step': 'load', 'file': self.model_path.name, 'error': str(exc)},
            )
            self.unavailable_reason = "Failed to load the face embedding model."
            self.session = None
            return
        self.calibrate_input_scaling()

    @property
    def available(self) -> bool:
        return self.session is not None and self.unavailable_reason is None

    @property
    def embedding_dim(self) -> int | None:
        return self._embedding_dim

    def _resolve_providers(self, ort: Any) -> list[str]:
        available = set(ort.get_available_providers())
        if self._device in ('auto', 'cuda') and 'CUDAExecutionProvider' in available:
            load_cuda_libraries(ort)
            return ['CUDAExecutionProvider', 'CPUExecutionProvider']
        return ['CPUExecutionProvider']

    def preprocess(self, face_bgr: Any, *, scaling: str | None = None) -> Any:
        """Turn an OpenCV BGR face crop into the model's input tensor.

        Resizes to ``input_size`` square, converts BGR->RGB, scales pixels to
        [-1, 1] the ArcFace way (or leaves them 0-255 for a model that
        normalises inside its graph, see ``input_scaling``), and returns an
        ``[1, 3, H, W]`` float32 tensor.
        """
        import cv2

        if face_bgr is None or getattr(face_bgr, 'size', 0) == 0:
            raise ValueError("face crop is empty")
        resized = cv2.resize(face_bgr, (self.input_size, self.input_size), interpolation=cv2.INTER_LINEAR)
        rgb = cv2.cvtColor(resized, cv2.COLOR_BGR2RGB)
        chw = np.transpose(rgb, (2, 0, 1)).astype(np.float32)
        if (scaling or self.input_scaling) != INPUT_SCALING_RAW:
            chw = (chw - _PIXEL_MEAN) / _PIXEL_SCALE
        return np.ascontiguousarray(chw[None, ...], dtype=np.float32)

    def _embed_tensor(self, tensor: Any) -> Any:
        with self._inference_semaphore:
            outputs = self.session.run(self.output_names, {self.input_name: tensor})  # type: ignore[union-attr]
        return normalize_embedding(outputs[0])

    def calibrate_input_scaling(self) -> str:
        """Pick the pixel scaling the loaded model expects; see
        :func:`choose_input_scaling`. Keeps the ArcFace default if the probe
        itself fails."""
        try:
            images = _calibration_images(self.input_size)
            embeddings = {
                scaling: [self._embed_tensor(self.preprocess(image, scaling=scaling)) for image in images]
                for scaling in (INPUT_SCALING_NORMALIZED, INPUT_SCALING_RAW)
            }
            scaling, similarity = choose_input_scaling(embeddings)
        except Exception as exc:  # noqa: BLE001 - ONNX Runtime raises its own error types; fall back to [-1, 1]
            log_ai_diagnostic(
                'ai_face_embedder',
                f'Could not check the face embedding model input scaling; using [-1, 1]: {exc}',
                severity='warning',
                details={'step': 'scaling', 'file': self.model_path.name, 'error': str(exc)},
            )
            return self.input_scaling
        self.input_scaling = scaling
        measured = (
            f'test images {similarity[INPUT_SCALING_NORMALIZED]:.0%} alike at [-1, 1], '
            f'{similarity[INPUT_SCALING_RAW]:.0%} alike at 0-255'
        )
        if scaling == INPUT_SCALING_RAW:
            log_ai_diagnostic(
                'ai_face_embedder',
                f'Face embedding model {self.model_path.name} normalises pixels itself ({measured}); feeding it raw 0-255 pixels.',
                details={'step': 'scaling', 'file': self.model_path.name, 'scaling': 'raw', 'measured': measured},
            )
        else:
            log_ai_diagnostic(
                'ai_face_embedder',
                f'Face embedding model {self.model_path.name} takes [-1, 1] pixels ({measured}).',
                details={'step': 'scaling', 'file': self.model_path.name, 'scaling': 'normalized', 'measured': measured},
            )
        return scaling

    def embed(self, face_bgr: Any) -> Any:
        """Return the L2-normalised embedding for a single BGR face crop."""
        if not self.available:
            raise FaceEmbedderUnavailableError(
                self.unavailable_reason or "Face embedding model is not available"
            )
        tensor = self.preprocess(face_bgr)
        vector = self._embed_tensor(tensor)
        if not np.isfinite(vector).all():
            raise ValueError('The face embedding model returned a result that is not a number')
        if self._embedding_dim is None:
            self._embedding_dim = int(vector.shape[0])
        return vector
