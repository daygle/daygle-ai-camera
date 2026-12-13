from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np

from app.diagnostics import log_ai_diagnostic
from app.utils import normalize_bool_setting

logger = logging.getLogger('daygle.ai.detection')


class DetectorUnavailableError(RuntimeError):
    """Raised when a configured detector backend cannot run inference."""


# Noise floor for the effective inference threshold. The detector is run at the
# *lowest* confidence across a camera's alert rules (see
# ``compute_minimum_rule_confidence``) so a rule with a low threshold can still
# fire; that raw list is also what gets stored on the event and drawn on the
# overlay. A rule -- or the global AI confidence -- set at (or effectively at)
# zero collapses that floor to ~0, at which point the model's abundant
# background predictions leak through. On low-light / IR frames those weak
# activations overwhelmingly land on a single COCO class (typically ``bird``),
# flooding every event card and overlay with dozens of "bird 0%" boxes that
# clear no alert rule.
#
# A prediction below this floor carries no usable signal -- it renders as 0% and
# is indistinguishable from noise -- so it is never surfaced regardless of the
# configured threshold. The clamp only bites when the requested threshold is
# already degenerate (<1%): any genuine detection scores far above it (a real
# cat/dog is tens of percent), and any deliberate positive threshold at or above
# 1% is passed through unchanged.
_MIN_DETECTION_CONFIDENCE = 0.01


_BASE_DIR = Path(__file__).resolve().parent.parent


def _resolve_project_path(path: str | Path) -> Path:
    candidate = Path(path)
    return candidate if candidate.is_absolute() else _BASE_DIR / candidate


def load_labels(labels_path: str | Path | None, fallback: list[str] | None = None) -> list[str]:
    if labels_path:
        path = _resolve_project_path(labels_path)
        if path.is_file():
            labels = [line.strip() for line in path.read_text(encoding="utf-8-sig").splitlines() if line.strip()]
            if labels:
                return labels
    return fallback or []


# A lower-confidence same-class box with at least this fraction of its own
# area inside a stronger box is treated as a duplicate of it, whatever the IoU.
# Plain IoU cannot see a part-of-body box nested inside a full-body box: a
# "legs" box covering a third of the "person" box has IoU ~0.33 and survives a
# 0.45 IoU threshold, so one person renders as several stacked "Person" boxes.
# 0.8 leaves room for two genuinely distinct same-class objects that merely
# overlap (people walking side by side, cars in a row) to stay separate.
CONTAINMENT_THRESHOLD = 0.8

# Stacked-split duplicates: the head can also split one object into an upper
# and a lower box (head-to-waist plus chest-to-feet on a person in a doorway).
# Neither box is nested in the other (~60% containment) and the IoU is ~0.4,
# so both rules above miss it. Such a pair shares one column: the boxes cover
# nearly the same horizontal span, have similar widths and overlap heavily top
# to bottom. Two people side by side fail the column test; a second person
# standing further back fails it unless at least half of them is hidden
# behind the first, in which case one box is all an operator can act on.
STACKED_COLUMN_THRESHOLD = 0.85   # x-overlap / narrower width
STACKED_WIDTH_RATIO = 0.75        # narrower width / wider width
STACKED_VERTICAL_THRESHOLD = 0.5  # y-overlap / shorter height


def is_stacked_split(
    inter_w: Any, inter_h: Any, w_a: Any, h_a: Any, w_b: Any, h_b: Any,
) -> Any:
    """True where two same-class boxes look like one object split top/bottom.

    Works on scalars or numpy arrays (elementwise). ``inter_w`` / ``inter_h``
    are the clipped (non-negative) intersection extents.
    """
    narrower = np.minimum(w_a, w_b)
    wider = np.maximum(w_a, w_b)
    shorter = np.minimum(h_a, h_b)
    return (
        (inter_w >= STACKED_COLUMN_THRESHOLD * narrower)
        & (narrower >= STACKED_WIDTH_RATIO * wider)
        & (inter_h >= STACKED_VERTICAL_THRESHOLD * shorter)
        & (narrower > 0)
        & (shorter > 0)
    )


# Column-part duplicates: a narrow part-of-body box (legs, torso) that sits
# entirely within a wider box's left-right span but pokes out above or below
# it. The reported night-IR frame: a wide head-to-knee box (it takes in a
# backpack) plus a narrow knee-to-feet "legs" box whose feet hang below it.
# Containment is only ~0.75 because the feet stick out, so the 0.8 rule
# misses it, and the widths differ too much (~0.45) for the stacked rule.
# When the smaller box's whole width is inside the other box, a lower
# containment bar is safe: two people side by side, or a child beside an
# adult, only partly share a column; a person further back in the same
# column shows mostly above the nearer one, so little of their box is inside.
COLUMN_PART_COLUMN_THRESHOLD = 0.85       # x-overlap / smaller box's width
COLUMN_PART_CONTAINMENT_THRESHOLD = 0.6   # intersection / smaller box's area


def is_column_part(
    inter_w: Any, intersection: Any, w_a: Any, area_a: Any, w_b: Any, area_b: Any,
) -> Any:
    """True where the smaller of two same-class boxes is a part of the other
    that lies within its column (see ``COLUMN_PART_*``).

    Works on scalars or numpy arrays (elementwise).
    """
    a_smaller = area_a <= area_b
    small_w = np.where(a_smaller, w_a, w_b)
    small_area = np.minimum(area_a, area_b)
    return (
        (small_w > 0)
        & (small_area > 0)
        & (inter_w >= COLUMN_PART_COLUMN_THRESHOLD * small_w)
        & (intersection >= COLUMN_PART_CONTAINMENT_THRESHOLD * small_area)
    )


# Small-part duplicates: a box a fraction of the size of a stronger same-class
# box, mostly inside it but poking out of its side - a person's hands and the
# leaf blower they hold, boxed as a second "person" (the blower sticks out past
# the body, so containment is ~0.76 and the box is too wide a share of the
# column for the column-part rule). Two real people that overlap this much,
# with one this much smaller, means one is mostly hidden behind the other.
# A second box like that also raised a "second person" alert.
SMALL_PART_CONTAINMENT_THRESHOLD = 0.6   # intersection / smaller box's area
SMALL_PART_AREA_RATIO = 0.25             # smaller area / larger area


def is_small_part(intersection: Any, area_a: Any, area_b: Any) -> Any:
    """True where the smaller of two same-class boxes is a small part of the
    larger (see ``SMALL_PART_*``). Works on scalars or numpy arrays."""
    small_area = np.minimum(area_a, area_b)
    large_area = np.maximum(area_a, area_b)
    return (
        (small_area > 0)
        & (small_area <= SMALL_PART_AREA_RATIO * large_area)
        & (intersection >= SMALL_PART_CONTAINMENT_THRESHOLD * small_area)
    )


def non_max_suppression(
    boxes: np.ndarray,
    scores: np.ndarray,
    classes: np.ndarray,
    iou_threshold: float,
    containment_threshold: float = CONTAINMENT_THRESHOLD,
    suppress_stacked: bool = True,
    suppress_column_parts: bool = True,
) -> list[int]:
    """Class-aware greedy NMS with nested- and stacked-box suppression.

    Keeps the highest-scoring box of each class and drops any remaining box of
    that class that either overlaps it by more than ``iou_threshold`` (IoU),
    lies mostly inside it / mostly contains it -- intersection over the
    smaller of the two areas >= ``containment_threshold`` -- or is the other
    half of a top/bottom split of the same object (see ``is_stacked_split``),
    or is a narrow part of it poking out of its top or bottom (see
    ``is_column_part``), or a small part of it poking out of a side (see
    ``is_small_part``). Pass a ``containment_threshold`` above 1 to disable
    the containment rule, ``suppress_stacked=False`` to disable the stacked
    rule and ``suppress_column_parts=False`` to disable both part rules.
    """
    if boxes.size == 0:
        return []

    # Precompute each candidate's area once. The previous implementation
    # called ``box_iou`` per greedy step, which recomputed every remaining
    # box's area on every iteration -- O(n^2) area work for what is a few
    # multiplications when hoisted out of the loop.
    widths = np.maximum(0, boxes[:, 2] - boxes[:, 0]).astype(np.float32)
    heights = np.maximum(0, boxes[:, 3] - boxes[:, 1]).astype(np.float32)
    areas = widths * heights

    keep: list[int] = []
    for class_id in np.unique(classes):
        indexes = np.where(classes == class_id)[0]
        ordered = indexes[np.argsort(scores[indexes])[::-1]]
        class_areas = areas[ordered]
        while ordered.size > 0:
            current = int(ordered[0])
            keep.append(current)
            if ordered.size == 1:
                break
            rest = ordered[1:]
            rest_areas = class_areas[1:]
            xx1 = np.maximum(boxes[current, 0], boxes[rest, 0])
            yy1 = np.maximum(boxes[current, 1], boxes[rest, 1])
            xx2 = np.minimum(boxes[current, 2], boxes[rest, 2])
            yy2 = np.minimum(boxes[current, 3], boxes[rest, 3])
            inter_w = np.maximum(0, xx2 - xx1)
            inter_h = np.maximum(0, yy2 - yy1)
            intersection = inter_w * inter_h
            current_area = max(0.0, float(areas[current]))
            union = current_area + rest_areas - intersection
            ious = intersection / np.maximum(union, 1e-9)
            smaller_area = np.minimum(current_area, rest_areas)
            containment = intersection / np.maximum(smaller_area, 1e-9)
            survivors = (ious <= iou_threshold) & (containment < containment_threshold)
            if suppress_stacked:
                survivors &= ~is_stacked_split(
                    inter_w, inter_h,
                    widths[current], heights[current], widths[rest], heights[rest],
                )
            if suppress_column_parts:
                survivors &= ~is_column_part(
                    inter_w, intersection,
                    widths[current], current_area, widths[rest], rest_areas,
                )
                survivors &= ~is_small_part(intersection, current_area, rest_areas)
            ordered = rest[survivors]
            class_areas = rest_areas[survivors]
    return keep


class OnnxYoloDetector:
    """YOLO ONNX detector backed by ONNX Runtime.

    Supports:
    - YOLOv8/YOLO11: Traditional NMS-based detection (output shape: [1, 4+nc, 8400])
    - YOLO26: NMS-free end-to-end detection (output shape: [1, 300, 6])
    """

    backend = "onnx"

    # Per-call preprocess / session / postprocess milliseconds, refreshed by
    # every ``_run_inference``. The sample is kept PER THREAD: this one detector
    # instance is shared by the live inference scheduler's workers (when
    # ``max_concurrent_inferences`` > 1), and a caller samples ``last_timing``
    # right after its own ``detect_frame`` returns to fold the breakdown into
    # that cycle's pipeline timing. With a plain attribute, an inference that
    # completed on another camera's thread in that window overwrote the value,
    # so the cycle reported another camera's preprocess/session/postprocess
    # split. A reader outside an inference thread (benchmark, tests) still gets
    # the most recent sample from any thread. Duck-typed detectors elsewhere are
    # still sampled with a plain ``getattr(detector, 'last_timing', None)``.
    @property
    def last_timing(self) -> dict[str, float]:
        sample = getattr(self._timing_local, 'last', None)
        return sample if sample is not None else self._last_timing

    _head_mismatch_logged = False

    def __init__(
        self,
        model_path: str | Path,
        labels_path: str | Path | None = None,
        confidence: float = 0.45,
        iou_threshold: float = 0.45,
        categories: list[str] | None = None,
        num_threads: int | None = None,
        max_concurrency: int | None = None,
        device: str = "auto",
        gpu_mem_limit: int | None = None,
        nms_free: bool = False,
        execution_mode: str = "parallel",
        confidence_only_nms: bool = False,
        precision: str = "fp32",
        use_io_binding: bool = False,
        input_size: int = 640,
        keypoint_count: int = 0,
    ) -> None:
        # Settings store project-relative paths (for example,
        # ``models/yolo11n.onnx``). Resolve those against the application root,
        # not the process cwd: systemd has an explicit WorkingDirectory, but
        # CLI invocations, tests, and service wrappers do not necessarily share
        # it.
        self.model_path = _resolve_project_path(model_path)
        self.labels = load_labels(labels_path, categories)
        # The requested size is used for dynamic-input exports and as the
        # initial letterbox size. Fixed-shape ONNX models are corrected below
        # from the session's real input shape.
        try:
            configured_size = int(input_size)
        except (TypeError, ValueError):
            configured_size = 640
        if not 32 <= configured_size <= 2048:
            configured_size = 640
        self.input_width = configured_size
        self.input_height = configured_size
        self.confidence = float(confidence)
        self.iou_threshold = float(iou_threshold)
        # ``keypoint_count`` marks a pose/keypoint detection head (e.g. a
        # YOLO-face export, which is a YOLOv8-pose model with a 5-point facial
        # landmark head). Such a model emits ``4 bbox + nc class scores +
        # keypoint_count*3`` columns per anchor; the trailing landmark columns
        # must not be read as class scores, or a single-class ``face`` model
        # would argmax across keypoint coordinates and mislabel every box (see
        # ``_postprocess_nms``). ``0`` (the default) preserves the plain
        # detection-head behavior for every COCO/YOLO model.
        try:
            self._keypoint_count = max(0, int(keypoint_count))
        except (TypeError, ValueError):
            self._keypoint_count = 0
        self.session: Any | None = None
        self.input_name: str | None = None
        self.output_names: list[str] = []
        self.output_shape: tuple[Any, ...] | None = None
        self.model_type = "unknown"
        self.active_providers: list[str] = []
        self._gpu_mem_limit = gpu_mem_limit
        self.unavailable_reason: str | None = None
        self._device = device.lower() if device else "auto"
        # Keep the safety decision conservative even when a caller constructs
        # the detector directly instead of going through ``create_detector``.
        # YOLO26 exports are NMS-free by definition, and allowing a filename
        # such as ``yolo26l-768.onnx`` to enter the INT8 PTQ path would recreate
        # the silent no-detection failure this guard is meant to prevent.
        self._nms_free = bool(nms_free) or _detect_model_type(self.model_path)
        # ``execution_mode`` selects ORT's ``ORT_SEQUENTIAL`` vs ``ORT_PARALLEL``
        # model-level executor. ``parallel`` matches the ORT default and the
        # prior behavior of this codebase; ``sequential`` is an A/B lever --
        # for small per-inference hot paths the per-op thread pool already
        # covers parallelism and the model-level parallel executor can add
        # overhead. CPU-only (CUDA EP manages its own parallelism).
        self._execution_mode = (execution_mode or "parallel").lower()
        # ``confidence_only_nms`` lets a YOLO26 (NMS-free) deployment drop the
        # class-aware NMS dedupe pass entirely and rely on the model head's
        # one-to-one label assignment + the confidence threshold. Only read
        # on the NMS-free output path; ``create_detector`` resolves the
        # Automatic setting to False so the dedupe still runs (the head does
        # emit stacked duplicates on hard frames) -- only an explicit "Skip"
        # sets it.
        self._confidence_only_nms = bool(confidence_only_nms)
        # ``precision`` selects the on-disk / runtime model layout.
        # ``fp32`` (default -- prior behavior) loads the source ONNX.
        # ``fp16`` assumes the export already produced a half-precision
        # ONNX (handled by ``model_management._export_kwargs``). ``int8``
        # runs ``quantize_int8`` once at constructor time and
        # swaps in the cached quantized copy; on failure we silently
        # fall back to FP32 with a warning.
        self._precision = (precision or "fp32").strip().lower()
        # ``use_io_binding`` activates ORT's direct CUDA memory path. A
        # preflight check after session construction will flip this off
        # when CUDA isn't actually available, so the per-inference
        # branch only ever fires when the session is CUDA-bound.
        self._use_io_binding = bool(use_io_binding)
        # The numpy dtype the model's input tensor expects. Resolved from the
        # loaded session below; a GPU FP16 (``quantize=16``) export declares a
        # ``tensor(float16)`` input and rejects a float32 array, so the
        # preprocess step casts to whatever the model actually wants. Stays
        # None until the session loads; ``_preprocess`` falls back to float32.
        self._input_dtype: Any = None
        # True when the export recorded FP16 weights behind float32 I/O
        # (Ultralytics 8.4.x CPU ``quantize=16`` exports keep their I/O types),
        # so ``active_precision`` can report fp16 for such a model.
        self._fp16_weights = False

        cpu_count = os.cpu_count() or 1
        # Let each inference use multiple cores so it finishes fast, then cap how
        # many inferences run at once. Running many single-threaded inferences in
        # parallel (one per camera + the live overlay) thrashed the CPU and made
        # every detection slow; serialising fast inferences keeps latency low.
        self._num_threads = num_threads if (num_threads and num_threads > 0) else max(1, min(4, cpu_count))
        self._max_concurrency = max_concurrency if (max_concurrency and max_concurrency > 0) else 1
        self._inference_semaphore = threading.Semaphore(self._max_concurrency)
        # Backing store for the ``last_timing`` property: one slot per inference
        # thread plus the last sample completed anywhere (see the property).
        self._timing_local = threading.local()
        self._last_timing: dict[str, float] = {}

        if not self.model_path.exists():
            self.unavailable_reason = f"ONNX model not found: {self.model_path}"
            return

        try:
            import onnxruntime as ort
        except ImportError:
            self.unavailable_reason = "onnxruntime is not installed. Install requirements.txt or run pip install onnxruntime."
            return

        # Lazy import keeps ``quantization`` off the hot import path of
        # callers that never use INT8 (most CPU deployments default to
        # ``precision='fp32'`` and never touch this branch).
        try:
            from app.quantization import invalidate_int8_cache, quantize_int8
        except ImportError:
            quantize_int8 = None  # type: ignore[assignment]
            invalidate_int8_cache = None  # type: ignore[assignment]

        # Resolve the runtime model path. INT8 quantization runs once at
        # construct time and caches the result; FP16 just loads
        # whatever the export produced (no runtime conversion).
        session_model_path = self.model_path
        int8_runtime_model = False
        if self._precision == 'int8':
            if not _int8_precision_supported_for_detector(self._nms_free):
                # YOLO26's end-to-end/NMS-free head is highly sensitive to
                # post-training activation quantization. A QDQ graph can load
                # and warm up successfully while its confidence values collapse
                # on real frames, yielding no detections. Keep this model on
                # FP32 until a representative/QAT path exists; silently losing
                # object recordings is worse than the speed trade-off.
                log_ai_diagnostic(
                    'ai_detector_startup',
                    f'precision=int8 is not supported for NMS-free YOLO output; '
                    f'forcing FP32 for {self.model_path}.',
                    severity='warning',
                    details={'model_path': str(self.model_path)},
                )
                self._precision = 'fp32'
            else:
                quantized = quantize_int8(self.model_path) if quantize_int8 else None
                if quantized is not None:
                    session_model_path = Path(quantized)
                    int8_runtime_model = True
                    log_ai_diagnostic(
                        'ai_detector_startup',
                        f'INT8 QDQ quantization ready for {self.model_path} -> {session_model_path}',
                        details={'model_path': str(self.model_path)},
                    )
                else:
                    log_ai_diagnostic(
                        'ai_detector_startup',
                        f'precision=int8 requested but quantization is unavailable or failed; '
                        f'falling back to FP32 model {self.model_path}.',
                        severity='warning',
                        details={'model_path': str(self.model_path)},
                    )
                    self._precision = 'fp32'
        elif self._precision == 'fp16':
            # The exported ONNX is already FP16 -- nothing to convert.
            log_ai_diagnostic(
                'ai_detector_startup',
                f'precision=fp16: loading pre-exported half-precision model {self.model_path}',
                details={'model_path': str(self.model_path)},
            )
        elif self._precision != 'fp32':
            # Unknown precision silently normalises to fp32 so a stale
            # config setting can't break the detector.
            log_ai_diagnostic(
                'ai_detector_startup',
                f'Unknown precision={self._precision!r}; defaulting to fp32 for {self.model_path}.',
                severity='warning',
                details={'model_path': str(self.model_path)},
            )
            self._precision = 'fp32'

        try:
            available_providers = ort.get_available_providers()
            requested_use_cuda = (
                self._device == "cuda"
                or (self._device == "auto" and "CUDAExecutionProvider" in available_providers)
            )
            # ORT dynamic quantization emits CPU-oriented integer operators.
            # Do not create a CUDA session for that graph: mixed CUDA/CPU EP
            # partitioning can silently move tensors between devices, and it
            # is incompatible with the direct CUDA io-binding path. INT8 is
            # explicitly documented as CPU precision in the UI, so a CUDA
            # device request is safely honored as CPU for this runtime model.
            if int8_runtime_model:
                use_cuda = False
                if self._device in {"cuda", "auto"}:
                    log_ai_diagnostic(
                        'ai_detector_startup',
                        f'INT8 dynamic model is CPU-bound; using CPUExecutionProvider '
                        f'instead of requested device={self._device}.',
                        details={'model_path': str(self.model_path)},
                    )
                self._use_io_binding = False
            else:
                use_cuda = requested_use_cuda
            if use_cuda and "CUDAExecutionProvider" not in available_providers:
                self.unavailable_reason = (
                    "device=cuda requested but CUDAExecutionProvider is not available. "
                    "Install onnxruntime-gpu and ensure CUDA drivers are present."
                )
                return
            if use_cuda:
                providers = self._build_providers(use_cuda=True)
            else:
                providers = ["CPUExecutionProvider"]
            session_options = ort.SessionOptions()
            session_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            if not use_cuda:
                # Thread tuning only relevant for CPU execution.
                session_options.intra_op_num_threads = self._num_threads
                # ORT's parallel executor fans graph nodes out across the
                # inter-op pool. Pinning it to 1 made the parallel/sequential
                # toggle a no-op (both ran one inter-op thread); give the
                # parallel mode a real (small) inter-op pool so it actually
                # parallelizes independent nodes, while sequential stays on a
                # single thread. Cap it modestly: intra-op threads already
                # cover per-operator parallelism, and a large inter-op pool
                # can add overhead on small graphs.
                if self._execution_mode == "sequential":
                    session_options.inter_op_num_threads = 1
                    session_options.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                else:
                    session_options.inter_op_num_threads = min(2, cpu_count)
                    session_options.execution_mode = ort.ExecutionMode.ORT_PARALLEL
            try:
                self.session = ort.InferenceSession(
                    str(session_model_path),
                    sess_options=session_options,
                    providers=providers,
                )
            except Exception as int8_load_exc:
                # Quantization can succeed while a particular ORT build still
                # rejects the rewritten graph (unsupported op or provider
                # kernel). Do not turn that into an unavailable detector: retry
                # the original FP32 model on the already-selected CPU path.
                if not int8_runtime_model:
                    raise
                logger.warning(
                    'INT8 model could not be loaded (%s); falling back to FP32 model %s.',
                    int8_load_exc,
                    self.model_path,
                )
                # The cached INT8 artifact cannot run on this ORT build. Drop
                # it so the next reload re-quantizes instead of reusing a
                # known-bad cache and falling back to FP32 on every restart.
                # Cache cleanup must never block the FP32 fallback below, so
                # failures here are logged and swallowed.
                if invalidate_int8_cache is not None:
                    try:
                        invalidate_int8_cache(self.model_path)
                    except Exception as invalidate_exc:  # noqa: BLE001  # pragma: no cover - filesystem/lock issue
                        logger.debug('Could not invalidate INT8 cache for %s: %s', self.model_path, invalidate_exc)
                self._precision = 'fp32'
                int8_runtime_model = False
                self._use_io_binding = False
                session_model_path = self.model_path
                self.session = ort.InferenceSession(
                    str(session_model_path),
                    sess_options=session_options,
                    providers=self._build_providers(requested_use_cuda),
                )
            self.input_name = self.session.get_inputs()[0].name
            session_outputs = self.session.get_outputs()
            self.output_names = [output.name for output in session_outputs]
            self.output_shape = tuple(getattr(session_outputs[0], "shape", ())) if session_outputs else None
            self.model_type = self._model_type_from_output_shape(self.output_shape)
            self.active_providers = self.session.get_providers()
            # Surface a silent GPU->CPU fallback prominently. When CUDA was
            # requested (``device=cuda``, or ``auto`` on a host where ORT
            # advertises ``CUDAExecutionProvider``) but the session landed on
            # CPU, ONNX Runtime has already emitted its own multi-line
            # ``EP Error`` block and quietly completed the session on
            # ``CPUExecutionProvider``. That reads like harmless noise, so a
            # configured GPU that drops out at runtime -- e.g. the NVIDIA
            # driver failing to load after a kernel upgrade -- looks fine while
            # inference silently runs slow on CPU. Emit one explicit WARNING so
            # "requested GPU, running on CPU" is obvious in the log. INT8
            # models set ``use_cuda=False`` deliberately (logged separately) so
            # they never trip this.
            if use_cuda and 'CUDAExecutionProvider' not in self.active_providers:
                log_ai_diagnostic(
                    'ai_detector_startup',
                    f'GPU acceleration was requested (device={self._device}) but the model is '
                    f'running on CPU (active_providers={self.active_providers}). ONNX Runtime could not '
                    'initialize CUDA -- verify the NVIDIA driver is loaded '
                    '(nvidia-smi) and built for the running kernel, and that '
                    'the CUDA/cuDNN libraries it names above are installed '
                    '(on a Pascal GPU such as the Tesla P4, re-running '
                    'scripts/update.sh repairs them; see '
                    'docs/tesla-p4-gpu-setup.md). Inference will fall back to '
                    'CPU and run slowly until this is resolved.',
                    severity='warning',
                    details={'model_path': str(self.model_path), 'device': str(self._device)},
                )
            # Preflight: ``io_binding`` is a CUDA-only ORT API. If the session
            # ended up CPU-bound (e.g. user toggled the setting on a host
            # without ``onnxruntime-gpu``, or the version ORT providers list
            # didn't include CUDA), disable + log so the per-call branch
            # never has to handle a runtime-binding explosion.
            if self._use_io_binding and 'CUDAExecutionProvider' not in self.active_providers:
                log_ai_diagnostic(
                    'ai_detector_startup',
                    f'use_io_binding=True requested but CUDAExecutionProvider is not '
                    f'active (active_providers={self.active_providers}); falling back to session.run.',
                    severity='warning',
                    details={'model_path': str(self.model_path)},
                )
                self._use_io_binding = False
            # Read the model's actual input shape and override configured
            # input_size if it doesn't match.  This prevents the user from
            # accidentally setting a size that mismatches the exported model
            # (e.g. 768 when the model expects 640x640).
            model_input = self.session.get_inputs()[0]
            model_shape = model_input.shape  # e.g. [1, 3, 640, 640]
            if len(model_shape) == 4:
                model_h = model_shape[2]
                model_w = model_shape[3]
                if isinstance(model_h, int) and isinstance(model_w, int):
                    if (model_h, model_w) != (self.input_height, self.input_width):
                        log_ai_diagnostic(
                            'ai_detector_startup',
                            f'ONNX model input shape ({model_w}x{model_h}) differs from configured '
                            f'input_size ({self.input_width}x{self.input_height}). Using model shape.',
                            severity='warning',
                            details={'model_path': str(self.model_path)},
                        )
                        self.input_width = model_w
                        self.input_height = model_h
            # Resolve the model's expected input dtype. An FP16 export declares
            # a ``tensor(float16)`` input; feeding it the default float32 tensor
            # raises an ORT type-mismatch, so ``_preprocess`` casts to match.
            input_type = getattr(model_input, 'type', None)
            self._input_dtype = np.float16 if input_type == 'tensor(float16)' else np.float32
            self._fp16_weights = _export_quantize_scheme(self.session) == '16'
            log_ai_diagnostic(
                'ai_detector_startup',
                "Detector startup diagnostics: model_path={} model_type={} "
                "active_providers={} precision={} nms_free={} "
                "output_shape={}".format(
                    self.model_path,
                    self.model_type,
                    self.active_providers,
                    self.active_precision,
                    self.model_type == "nms_free" if self.model_type != "unknown" else self._nms_free,
                    self.output_shape,
                ),
                details={'model_path': str(self.model_path)},
            )
            # Warm-up: ORT lazily builds kernels + allocations on the first
            # ``run``, spiking latency on the first live frame after every
            # (re)load. Run one throwaway inference on a zero tensor so the hot
            # path starts warm. Best-effort and self-contained: a warm-up
            # failure must never mark an otherwise-loaded detector unavailable.
            try:
                warm = np.zeros(
                    (1, 3, self.input_height, self.input_width),
                    dtype=self._input_dtype,
                )
                if self._use_io_binding:
                    self._run_inference_io_bound(np.ascontiguousarray(warm))
                elif self.session is not None:
                    self.session.run(self.output_names, {self.input_name: warm})
            except Exception as warm_exc:  # noqa: BLE001 - ONNX Runtime raises its own error types
                if int8_runtime_model:
                    # A quantized graph can parse successfully but still fail
                    # its first real execution because an integer kernel is
                    # unavailable in the installed ORT build. Do not leave a
                    # detector marked available while reporting INT8: retry
                    # the original FP32 graph on CPU instead.
                    log_ai_diagnostic(
                        'ai_detector_startup',
                        f'INT8 warm-up failed ({warm_exc}); falling back to FP32 model {self.model_path}.',
                        severity='warning',
                        details={'model_path': str(self.model_path)},
                    )
                    # Same cache hygiene as the session-construction path: a
                    # quantized graph that parses but fails its first run
                    # should not be reused on every restart. Cleanup failures
                    # are logged, never allowed to block the FP32 fallback.
                    if invalidate_int8_cache is not None:
                        try:
                            invalidate_int8_cache(self.model_path)
                        except Exception as invalidate_exc:  # noqa: BLE001  # pragma: no cover - filesystem/lock issue
                            logger.debug('Could not invalidate INT8 cache for %s: %s', self.model_path, invalidate_exc)
                    try:
                        self._precision = 'fp32'
                        self._use_io_binding = False
                        self.session = ort.InferenceSession(
                            str(self.model_path),
                            sess_options=session_options,
                            providers=self._build_providers(requested_use_cuda),
                        )
                        self.input_name = self.session.get_inputs()[0].name
                        self.output_names = [output.name for output in self.session.get_outputs()]
                        self.active_providers = self.session.get_providers()
                        self._input_dtype = np.float32
                        self.session.run(
                            self.output_names,
                            {
                                self.input_name: np.zeros(
                                    (1, 3, self.input_height, self.input_width),
                                    dtype=np.float32,
                                )
                            },
                        )
                    except Exception as fallback_exc:  # noqa: BLE001 - ONNX Runtime raises its own error types
                        self.session = None
                        self.input_name = None
                        self.unavailable_reason = (
                            f'INT8 warm-up failed and FP32 fallback could not load: {fallback_exc}'
                        )
                elif self._use_io_binding:
                    # The warm-up ran the io_binding path and it failed. Leaving
                    # io_binding on would make every live frame fail the same way
                    # (the per-call path has no runtime fallback), degrading the
                    # detector to per-frame errors while still reporting
                    # available. Disable io_binding and retry the standard
                    # session.run warm-up so detection falls back to the plain
                    # (still-GPU) path instead. Same graceful-degradation
                    # philosophy as the CUDA preflight and INT8->FP32 fallbacks.
                    log_ai_diagnostic(
                        'ai_detector_startup',
                        f'io_binding warm-up failed ({warm_exc}); disabling io_binding and '
                        f'falling back to session.run for {self.model_path}.',
                        severity='warning',
                        details={'model_path': str(self.model_path)},
                    )
                    self._use_io_binding = False
                    try:
                        self.session.run(
                            self.output_names,
                            {self.input_name: np.zeros(
                                (1, 3, self.input_height, self.input_width),
                                dtype=self._input_dtype,
                            )},
                        )
                    except Exception as rerun_exc:  # noqa: BLE001 - warm-up is optional
                        logger.debug('Detector warm-up inference skipped: %s', rerun_exc)
                else:
                    logger.debug('Detector warm-up inference skipped: %s', warm_exc)
        except Exception as exc:  # noqa: BLE001  # pragma: no cover - depends on runtime/model internals
            self.unavailable_reason = f"Failed to load ONNX model {self.model_path}: {exc}"

    def _build_providers(self, use_cuda: bool) -> list[Any]:
        """Build the ORT provider list for a CUDA or CPU session.

        Shared by initial session construction and both INT8→FP32 fallbacks so
        the CUDA options (device id, on-demand arena, memory limit) stay
        identical everywhere.
        """
        if not use_cuda:
            return ["CPUExecutionProvider"]
        cuda_options: dict[str, Any] = {
            "device_id": 0,
            # Allocate on demand rather than greedily pre-allocating all
            # available VRAM - prevents the BFC arena from consuming the
            # entire GPU and leaving nothing for cuBLAS or other ops.
            "arena_extend_strategy": "kSameAsRequested",
        }
        if self._gpu_mem_limit:
            cuda_options["gpu_mem_limit"] = self._gpu_mem_limit
        return [("CUDAExecutionProvider", cuda_options), "CPUExecutionProvider"]

    @property
    def available(self) -> bool:
        return self.session is not None and self.input_name is not None

    @property
    def active_precision(self) -> str:
        """The precision the detector is *actually* running, not the request.

        Reflects the runtime reality after any fallback:
        - INT8 stays ``'int8'`` only when quantization succeeded (``__init__``
          rewrites ``self._precision`` to ``'fp32'`` when it can't quantize).
        - FP16 is reported only when the loaded model genuinely declares a
          ``float16`` input; an FP16 request that produced an FP32 export (a
          CPU host that dropped ``quantize=16``) correctly reads back as fp32.
          A CPU-side Ultralytics ``quantize=16`` export keeps float32 I/O
          around FP16 weights; its recorded export args mark it fp16.
        - Everything else is fp32.
        """
        if self._precision == 'int8':
            return 'int8'
        if self._input_dtype is not None and np.dtype(self._input_dtype) == np.float16:
            return 'fp16'
        if self._fp16_weights:
            return 'fp16'
        return 'fp32'

    def detect_frame(self, image: Any, confidence: float | None = None) -> list[dict[str, Any]]:
        """Run inference on a pre-decoded numpy BGR frame (H×W×3 uint8).

        Skipping the JPEG encode→decode round-trip that ``detect_image``
        performs saves ~30-90 ms per detection cycle on the hot path.
        """
        if not self.available:
            raise DetectorUnavailableError(self.unavailable_reason or "ONNX detector is not available")
        return self._run_inference(image, confidence)

    def detect_image(self, image_bytes: bytes, confidence: float | None = None) -> list[dict[str, Any]]:
        if not self.available:
            raise DetectorUnavailableError(self.unavailable_reason or "ONNX detector is not available")
        return self._run_inference(self._decode_image(image_bytes), confidence)

    def _run_inference(self, image: Any, confidence: float | None) -> list[dict[str, Any]]:
        """Preprocess, run the session, postprocess -- timing each step.

        ``last_timing`` is refreshed on every call with the millisecond cost of
        each of the three steps. Each sample is a fresh dict published in one
        rebind per slot (see ``_publish_timing`` and the ``last_timing``
        property: one slot per inference thread plus a most-recent fallback),
        so a concurrent reader always sees a self-consistent snapshot of one
        inference rather than a torn mix of two. Callers that do not care pay
        one dict construction and a few ``perf_counter`` reads per cycle.
        """
        # Pin the session before any awaitable work: a concurrent
        # ``reload_detector`` nulls ``self.session`` as part of its swap, and
        # this call must either run to completion on the session it started
        # with or fail the documented way -- never ``NoneType.run``.
        session = self.session
        if session is None:
            raise DetectorUnavailableError(self.unavailable_reason or "ONNX detector is not available")
        started = time.perf_counter()
        effective_confidence = confidence if confidence is not None else self.confidence
        # Never run inference below the noise floor: a near-zero threshold
        # (a rule or the global AI confidence set at ~0) would otherwise let
        # the model's background predictions flood the event/overlay with
        # meaningless "0%" detections. This only raises a degenerate <1%
        # request; any real positive threshold passes through untouched.
        if effective_confidence < _MIN_DETECTION_CONFIDENCE:
            effective_confidence = _MIN_DETECTION_CONFIDENCE
        input_tensor, scale, pad_x, pad_y, original_width, original_height = self._preprocess(image)
        preprocess_seconds = time.perf_counter() - started
        # Cap concurrent inferences so parallel callers (per-camera background
        # detection + live overlay) don't oversubscribe the CPU and slow each other.
        with self._inference_semaphore:
            # The preflight check in ``__init__`` guarantees this branch
            # only fires when CUDAExecutionProvider is the active provider,
            # so ``_run_inference_io_bound`` doesn't need to handle a
            # CPU-bound fallback at call time.
            if self._use_io_binding:
                outputs = self._run_inference_io_bound(input_tensor, session)
            else:
                outputs = session.run(self.output_names, {self.input_name: input_tensor})
        # The session call above also waited on the inference semaphore, so this
        # number includes the wait a contended camera actually experienced --
        # which is the cost a cycle budget should be charged for.
        inference_seconds = time.perf_counter() - started - preprocess_seconds
        detections = self._postprocess(
            outputs[0], scale, pad_x, pad_y, original_width, original_height,
            effective_confidence,
        )
        self._publish_timing({
            'preprocess_ms': round(preprocess_seconds * 1000.0, 3),
            'inference_ms': round(inference_seconds * 1000.0, 3),
            'postprocess_ms': round((time.perf_counter() - started - preprocess_seconds - inference_seconds) * 1000.0, 3),
        })
        return detections

    def _publish_timing(self, timing: dict[str, float]) -> None:
        """Publish one inference's breakdown to its thread and to the fallback.

        The single place the per-thread ``last_timing`` contract is maintained,
        so a second inference path cannot forget one half of it.
        """
        self._timing_local.last = timing
        self._last_timing = timing

    def _run_inference_io_bound(self, input_tensor: np.ndarray, session: Any = None) -> list[np.ndarray]:
        """Run inference via ORT's ``io_binding`` API (CUDA-only path).

        Avoids the host-side input copy + output round-trip that the
        default ``session.run`` performs when the inputs/outputs live on
        a CUDA EP. The API requires a fresh ``io_binding`` per call
        because it owns its bound-tensor lifetime and the per-camera
        detection threads share this singleton detector -- sharing a
        binding would lead to a cross-thread write race on the bound
        ``OrtValue`` objects.
        """
        from onnxruntime import OrtValue  # type: ignore[import-untyped]
        # ``session`` is passed in by the caller so a concurrent detector
        # reload cannot null this reference mid-inference; the default keeps
        # the historical internal call sites (the warm-up) working.
        session = session if session is not None else self.session
        if session is None:
            raise DetectorUnavailableError(self.unavailable_reason or "ONNX detector is not available")
        # ``io_binding()`` allocates a fresh binding; bound tensors are
        # released when ``io`` is garbage-collected (no explicit close).
        io = session.io_binding()
        # Input: numpy on host -> OrtValue on CUDA, device_id 0.
        io.bind_ortvalue_input(
            self.input_name,  # type: ignore[arg-type]
            OrtValue.ortvalue_from_numpy(input_tensor, 'cuda', 0),
        )
        # Output: let ORT allocate each output on CUDA (device_id 0) and
        # fill it during the run. ``bind_output(name, device_type, device_id)``
        # is the device-allocation API; ``bind_ortvalue_output`` is a
        # different method that takes a pre-allocated OrtValue, not a device.
        for name in self.output_names:
            io.bind_output(name, 'cuda', 0)
        session.run_with_iobinding(io)
        # ``io.get_outputs()`` returns a list in the order outputs were
        # bound; we convert each OrtValue back to host numpy for the
        # existing post-process pipeline (which only knows numpy).
        return [ort_value.numpy() for ort_value in io.get_outputs()]

    def _decode_image(self, image_bytes: bytes) -> np.ndarray:
        import cv2

        data = np.frombuffer(image_bytes, dtype=np.uint8)
        image = cv2.imdecode(data, cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("Uploaded file is not a readable image")
        return image

    def _preprocess(self, image: np.ndarray) -> tuple[np.ndarray, float, float, float, int, int]:
        import cv2

        if image.ndim != 3 or image.shape[2] != 3:
            raise ValueError(f"Expected a color image with shape HxWx3, got {getattr(image, 'shape', None)}")
        original_height, original_width = image.shape[:2]
        if original_height <= 0 or original_width <= 0:
            raise ValueError("Image dimensions must be greater than zero")
        scale = min(self.input_width / original_width, self.input_height / original_height)
        resized_width = max(1, int(round(original_width * scale)))
        resized_height = max(1, int(round(original_height * scale)))
        resized = cv2.resize(image, (resized_width, resized_height), interpolation=cv2.INTER_LINEAR)

        # np.empty() + fill(114) avoids the constant-broadcast pass that np.full()
        # does; functionally identical output. Each frame allocates a fresh local
        # buffer because live_monitor.py's per-camera daemon threads all call
        # detect_frame() on the SAME detector singleton - sharing the canvas on
        # `self` would create a cross-thread write race on the resize slice.
        canvas = np.empty((self.input_height, self.input_width, 3), dtype=np.uint8)
        canvas.fill(114)
        pad_x = (self.input_width - resized_width) / 2
        pad_y = (self.input_height - resized_height) / 2
        left = int(round(pad_x - 0.1))
        top = int(round(pad_y - 0.1))
        canvas[top : top + resized_height, left : left + resized_width] = resized

        # Transpose the uint8 (3 bytes per pixel permuted) BEFORE casting to float32
        # so we move the smaller dtype through NumPy's permutation loop. The
        # downstream /255.0 and astype(float32) operate on the same per-pixel
        # values either way - bit-equivalent output, ~4x less memory bandwidth on
        # the transpose pass.
        # OpenCV frames are BGR; Ultralytics YOLO exports expect RGB.
        chw = np.transpose(canvas[:, :, ::-1], (2, 0, 1))
        # Scale the float32 copy in place: one allocation instead of two, with the
        # same arithmetic (bit-identical output).
        tensor = chw.astype(np.float32)
        tensor /= 255.0
        tensor = tensor[None, ...]
        # Normalise in float32 (better precision than dividing in half) then
        # cast to the model's declared input dtype so FP16 models get a
        # tensor(float16) input instead of an ORT type-mismatch error.
        model_dtype = self._input_dtype or np.float32
        if model_dtype != np.float32:
            tensor = tensor.astype(model_dtype)
        return np.ascontiguousarray(tensor), scale, float(left), float(top), original_width, original_height

    @staticmethod
    def _model_type_from_output_shape(output_shape: Any) -> str:
        """Classify a loaded ONNX output shape without consulting its filename."""
        if not output_shape:
            return "unknown"
        try:
            dims = tuple(int(dim) for dim in output_shape)
        except (TypeError, ValueError):
            return "unknown"
        if any(dim <= 0 for dim in dims):
            return "unknown"
        shape_nms_free = OnnxYoloDetector._shape_looks_nms_free(dims)
        if shape_nms_free is True:
            return "nms_free"
        if shape_nms_free is False:
            return "grid_nms"
        return "unknown"

    @staticmethod
    def _looks_nms_free(output: np.ndarray) -> bool | None:
        """Infer the detection-head format from the raw output tensor shape.

        Returns ``True`` for an end-to-end / NMS-free head (``[num_det, 6]``
        with ``[x1, y1, x2, y2, conf, class]``), ``False`` for a grid head
        (``[4+nc, num_anchors]``), or ``None`` when the shape is too
        ambiguous to classify (caller falls back to the configured flag).

        Deriving the format from the actual output makes inference correct
        regardless of how the model was exported or named: for the shipped
        COCO-80 model set the two layouts never collide (a grid head's
        feature dim is 84, never 6; a grid head's anchor count is >=2100
        even at the smallest supported input, never <=300), so the shape is
        an authoritative discriminator that does not depend on the
        filename heuristic in ``_detect_model_type`` being right.
        """
        return OnnxYoloDetector._shape_looks_nms_free(np.asarray(output).shape)

    @staticmethod
    def _shape_looks_nms_free(shape: tuple[int, ...]) -> bool | None:
        dims = shape[1:] if len(shape) == 3 and shape[0] == 1 else shape
        if len(dims) == 1:
            # A single end-to-end detection can squeeze down to [6].
            return dims[0] == 6
        if len(dims) != 2:
            return None
        hi = max(dims)
        # NMS-free heads emit ``[N, 6]``: the 6-feature row is the LAST
        # axis. A grid head always emits ``[4+nc, anchors]`` with the anchor
        # count last, so requiring ``dims[-1] == 6`` (rather than merely
        # ``lo == 6``) prevents a tiny custom 2-class grid export -- e.g.
        # ``[1, 6, 567]`` at 96px input, where the anchor count dips below
        # 1000 -- from being misread as an end-to-end head and decoded as
        # garbage. ``hi < 1000`` stays as a second bound for the model's
        # NMS-free detection cap (YOLO26 emits at most 300).
        if dims[-1] == 6 and hi < 1000:
            return True
        return False

    def _postprocess(
        self,
        output: np.ndarray,
        scale: float,
        pad_x: float,
        pad_y: float,
        original_width: int,
        original_height: int,
        confidence: float | None = None,
    ) -> list[dict[str, Any]]:
        if confidence is None:
            confidence = self.confidence

        # Prefer the format implied by the real output shape over the
        # configured/auto-detected ``nms_free`` flag. This keeps detection
        # correct even if the flag (or the filename heuristic that seeds it)
        # disagrees with what the exported model actually produces.
        shape_nms_free = self._looks_nms_free(output)
        if shape_nms_free is None:
            use_nms_free = self._nms_free
        else:
            if shape_nms_free != self._nms_free and not self._head_mismatch_logged:
                # Once per detector: the mismatch is a property of the loaded
                # model, so logging it on every frame only floods the log.
                self._head_mismatch_logged = True
                log_ai_diagnostic(
                    'ai_detector_startup',
                    f'ONNX output shape {tuple(int(d) for d in np.asarray(output).shape)} indicates a '
                    f"{'NMS-free' if shape_nms_free else 'grid/NMS'} head, but nms_free={self._nms_free} "
                    'was configured; using the format implied by the output shape.',
                    severity='warning',
                    details={'model_path': str(self.model_path)},
                )
            use_nms_free = shape_nms_free

        # YOLO26 NMS-free format: output shape [1, 300, 6] with [x1, y1, x2, y2, confidence, class_id]
        if use_nms_free:
            return self._postprocess_nms_free(output, scale, pad_x, pad_y, original_width, original_height, confidence)

        # Traditional YOLOv8/YOLO11 format: output shape [1, 4+nc, 8400]
        return self._postprocess_nms(output, scale, pad_x, pad_y, original_width, original_height, confidence)

    def _postprocess_nms_free(
        self,
        output: np.ndarray,
        scale: float,
        pad_x: float,
        pad_y: float,
        original_width: int,
        original_height: int,
        confidence: float | None = None,
    ) -> list[dict[str, Any]]:
        """Postprocess YOLO26 NMS-free output (shape: [1, 300, 6]).

        Output format: [x1, y1, x2, y2, confidence, class_id]
        Coordinates are in input-space (relative to model input size, e.g. 640x640)
        and need to be transformed to original image coordinates.
        """
        predictions = np.asarray(output)
        # Collapse a leading batch axis of 1 (``[1, 300, 6] -> [300, 6]``)
        # while tolerating the degenerate single-detection case
        # (``[1, 1, 6] -> [1, 6]``) that a plain ``np.squeeze`` would flatten
        # to 1-D and then reject.
        if predictions.ndim == 3 and predictions.shape[0] == 1:
            predictions = predictions[0]
        if predictions.ndim == 1 and predictions.shape[0] == 6:
            predictions = predictions.reshape(1, 6)
        if predictions.ndim != 2 or predictions.shape[1] != 6:
            raise ValueError(
                f"Unexpected NMS-free output shape: {tuple(np.asarray(output).shape)}. Expected [1, N, 6]."
            )
        # Check scores and class ids before casting. An invalid class value
        # such as 0.8 would otherwise silently become class 0 (person on COCO).
        scores = predictions[:, 4]
        class_ids = predictions[:, 5].astype(np.float64, copy=False)
        valid = (
            np.isfinite(predictions).all(axis=1)
            & (scores >= confidence) & (scores <= 1.0)
            & (class_ids >= 0) & (class_ids < 2**31) & (class_ids == np.trunc(class_ids))
        )
        if not np.any(valid):
            return []
        filtered = predictions[valid]
        filtered_boxes = filtered[:, :4]
        filtered_scores = filtered[:, 4]
        filtered_class_ids = class_ids[valid].astype(np.int32)
        # Cast to float32 before NMS. FP16 model output can carry subnormal
        # values that underflow the IoU union guard (``1e-9`` -> 0 in half
        # precision), yielding NaN IoU for degenerate zero-area pairs and
        # suppressing nothing; the grid path already normalises to float32
        # before ``non_max_suppression``, so keep both heads symmetric.
        # Coordinates are transformed and rounded to 4 decimals downstream
        # regardless of the working dtype.
        if filtered_boxes.dtype != np.float32:
            filtered_boxes = filtered_boxes.astype(np.float32)
            filtered_scores = filtered_scores.astype(np.float32)
        # YOLO26 is NMS-free at train time, but its one-to-one head still
        # emits stacked same-class boxes on hard frames (motion blur,
        # occlusion, a person framed by a doorway), which render as several
        # "Person" boxes on one person. The dedupe runs by default
        # (Automatic / "Force Class-Aware NMS"); only an explicit "Skip"
        # sets ``confidence_only_nms`` to trust the head alone. With at most
        # 300 candidates the pass is cheap.
        if filtered_boxes.shape[0] > 0 and not self._confidence_only_nms:
            keep = non_max_suppression(
                filtered_boxes, filtered_scores, filtered_class_ids, self.iou_threshold
            )
            filtered_boxes = filtered_boxes[keep]
            filtered_scores = filtered_scores[keep]
            filtered_class_ids = filtered_class_ids[keep]

        if filtered_boxes.shape[0] == 0:
            return []

        # Vectorised coord transform: subtract letterbox padding, undo the
        # scale factor, then clip to the original frame. Equivalent to
        # ``(x - pad) / scale`` followed by scalar ``max(0, min(w, …))`` but
        # runs entirely in NumPy and avoids Python-list construction per box
        # - this is the per-frame bottleneck for the YOLO26 hot path.
        ow = float(original_width)
        oh = float(original_height)
        orig_x1 = np.clip((filtered_boxes[:, 0] - pad_x) / scale, 0.0, ow)
        orig_y1 = np.clip((filtered_boxes[:, 1] - pad_y) / scale, 0.0, oh)
        orig_x2 = np.clip((filtered_boxes[:, 2] - pad_x) / scale, 0.0, ow)
        orig_y2 = np.clip((filtered_boxes[:, 3] - pad_y) / scale, 0.0, oh)

        valid = (orig_x2 > orig_x1) & (orig_y2 > orig_y1)
        if not np.any(valid):
            return []

        # Round normalized coords together and keep boxes inside the frame
        # even when a rounded origin and size add up to more than one.
        safe_ow = ow if ow > 0 else 1.0
        safe_oh = oh if oh > 0 else 1.0
        inv_ow = 1.0 / safe_ow
        inv_oh = 1.0 / safe_oh
        v_scores = filtered_scores[valid]
        order = np.argsort(-v_scores, kind='stable')
        s_x1 = orig_x1[valid][order]
        s_y1 = orig_y1[valid][order]
        s_x2 = orig_x2[valid][order]
        s_y2 = orig_y2[valid][order]
        s_classes = filtered_class_ids[valid][order]
        s_scores = v_scores[order]
        bx = np.round(s_x1 * inv_ow, 4)
        by = np.round(s_y1 * inv_oh, 4)
        bw = np.minimum(np.round((s_x2 - s_x1) * inv_ow, 4), np.round(1.0 - bx, 4))
        bh = np.minimum(np.round((s_y2 - s_y1) * inv_oh, 4), np.round(1.0 - by, 4))

        n = s_x1.shape[0]
        labels = self.labels
        n_labels = len(labels)
        return [
            {
                'label': labels[int(s_classes[i])] if 0 <= int(s_classes[i]) < n_labels else f"class_{int(s_classes[i])}",
                'confidence': round(float(s_scores[i]), 3),
                'box': {
                    'x': float(bx[i]),
                    'y': float(by[i]),
                    'width': float(bw[i]),
                    'height': float(bh[i]),
                },
            }
            for i in range(n)
        ]

    def _postprocess_nms(
        self,
        output: np.ndarray,
        scale: float,
        pad_x: float,
        pad_y: float,
        original_width: int,
        original_height: int,
        confidence: float | None = None,
    ) -> list[dict[str, Any]]:
        """Postprocess YOLOv8/YOLO11 output (shape: [1, 4+nc, 8400]) with NMS."""
        predictions = np.asarray(output)
        # Remove only the optional batch dimension. ``np.squeeze`` also removes
        # the anchor dimension when a fixed/exported model returns exactly one
        # candidate (e.g. ``[1, 5, 1]``), turning a valid detection into a
        # one-dimensional array that the old path rejected. Normalize that
        # degenerate case to one row before applying the usual orientation
        # check.
        if predictions.ndim == 3 and predictions.shape[0] == 1:
            predictions = predictions[0]
        if predictions.ndim == 1:
            predictions = predictions.reshape(1, -1)
        if predictions.ndim != 2:
            raise ValueError(f"Unsupported YOLO output shape: {output.shape}")
        n_labels = len(self.labels)
        keypoint_count = getattr(self, '_keypoint_count', 0)
        feature_count = 4 + n_labels + 3 * keypoint_count
        rows, cols = predictions.shape
        if (rows == feature_count) != (cols == feature_count):
            transpose = rows == feature_count
        else:
            # Preserve the legacy heuristic where labels do not identify the
            # feature axis. A square tensor has no shape-based orientation.
            transpose = rows < cols or (cols < 5 <= rows)
        if transpose:
            predictions = predictions.T

        n_cols = predictions.shape[1]
        if n_cols < 5:
            return []

        # Pose/keypoint head (e.g. a YOLO-face export): columns are
        # ``4 bbox + nc class scores + keypoint_count*3`` landmark values. The
        # trailing landmark columns carry pixel
        # coordinates, not class logits, so they must be sliced off the class
        # block explicitly -- otherwise a single-class ``face`` model would
        # argmax across keypoint coordinates and mislabel (and mis-score) every
        # detection. Only take this path when the output width is consistent
        # with the declared head (``>= 4 + nc``); a mismatch (wrong labels file
        # for the model) falls through to the plain-detection heuristic below.
        if keypoint_count > 0 and n_labels > 0 and n_cols >= 4 + n_labels:
            class_scores = predictions[:, 4:4 + n_labels]
        else:
            # YOLOv8 / YOLO11 grid head: 4 bbox columns, then one score per class.
            class_scores = predictions[:, 4:]

        # Reject malformed model rows before argmax/scaling. NaN/Inf values can
        # otherwise survive vectorized post-processing and leak into normalized
        # boxes or event JSON. This is fail-closed: an invalid prediction is not
        # evidence of an object.
        class_ids = np.argmax(class_scores, axis=1)
        scores = class_scores[np.arange(len(class_ids)), class_ids]

        # Threshold first (a NaN score compares False, so it never passes),
        # then run the finite check on the few surviving rows only: checking
        # the whole ``[anchors, 4+nc]`` tensor every frame scanned ~700k values
        # on a COCO grid head to reject what is almost always nothing.
        conf_mask = scores >= confidence
        if not np.any(conf_mask):
            return []
        pred_f = predictions[conf_mask]
        finite = np.isfinite(pred_f).all(axis=1)
        if not np.any(finite):
            return []
        pred_f = pred_f[finite]
        scores_f = scores[conf_mask][finite].astype(np.float32)
        class_ids_f = class_ids[conf_mask][finite].astype(np.int32)

        cx = pred_f[:, 0]
        cy = pred_f[:, 1]
        w = pred_f[:, 2]
        h = pred_f[:, 3]
        x1 = np.clip((cx - w / 2 - pad_x) / scale, 0.0, float(original_width))
        y1 = np.clip((cy - h / 2 - pad_y) / scale, 0.0, float(original_height))
        x2 = np.clip((cx + w / 2 - pad_x) / scale, 0.0, float(original_width))
        y2 = np.clip((cy + h / 2 - pad_y) / scale, 0.0, float(original_height))

        valid = (x2 > x1) & (y2 > y1)
        if not np.any(valid):
            return []

        box_array = np.stack([x1[valid], y1[valid], x2[valid], y2[valid]], axis=1).astype(np.float32)
        score_array = scores_f[valid]
        class_array = class_ids_f[valid]

        keep = non_max_suppression(box_array, score_array, class_array, self.iou_threshold)

        ow = float(original_width)
        oh = float(original_height)
        result: list[dict[str, Any]] = []
        for index in sorted(keep, key=lambda idx: float(score_array[idx]), reverse=True):
            x1v, y1v, x2v, y2v = box_array[index]
            class_id = int(class_array[index])
            label = self.labels[class_id] if 0 <= class_id < len(self.labels) else f"class_{class_id}"
            box_x = round(max(0.0, min(1.0, float(x1v) / ow)), 4)
            box_y = round(max(0.0, min(1.0, float(y1v) / oh)), 4)
            result.append({
                'label': label,
                'confidence': round(float(score_array[index]), 3),
                'box': {
                    'x': box_x,
                    'y': box_y,
                    'width': round(max(0.0, min(1.0 - box_x, float(x2v - x1v) / ow)), 4),
                    'height': round(max(0.0, min(1.0 - box_y, float(y2v - y1v) / oh)), 4),
                },
            })
        return result


def _int8_precision_supported_for_detector(nms_free: bool) -> bool:
    """Return whether runtime INT8 PTQ is safe for this detector head.

    NMS-free YOLO26 exports use a sensitive end-to-end head whose confidence
    distribution is not preserved reliably by the current static QDQ PTQ
    pipeline. They must remain FP32 rather than appearing healthy while
    silently returning zero detections.
    """
    return not bool(nms_free)


def _export_quantize_scheme(session: Any) -> str | None:
    """Return the ``quantize`` arg an Ultralytics export recorded, as a string.

    Ultralytics 8.4.x writes its export args into the ONNX metadata as a
    Python dict literal (e.g. ``"{'quantize': 16, 'nms': None, ...}"``).
    Returns ``None`` when the model carries no such record (older exports,
    hand-built or quantized-at-runtime graphs) or it cannot be parsed.
    """
    import ast

    try:
        raw = session.get_modelmeta().custom_metadata_map.get('args')
        args = ast.literal_eval(raw) if raw else None
    except Exception:  # noqa: BLE001 - export metadata is optional
        return None
    if not isinstance(args, dict) or args.get('quantize') is None:
        return None
    return str(args['quantize'])


def _optional_int_setting(config: dict[str, Any], key: str) -> int | None:
    """Read an optional integer setting; ``None`` when absent or malformed."""
    value = config.get(key)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError, OverflowError):
        # int(inf) raises OverflowError (YAML ``.inf`` in a hand-edited
        # config); the docstring promises None for any malformed value.
        return None


def _float_setting(config: dict[str, Any], key: str, default: float) -> float:
    """Read a float setting, falling back to ``default`` when it is absent,
    blank or malformed (a ``null`` YAML value used to crash detector build)."""
    value = config.get(key)
    if value is None or value == '':
        return default
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        # OverflowError: an integer too large for a float is malformed too.
        return default


def _detect_model_type(model_path: str | Path) -> bool:
    """Detect if a model uses NMS-free format based on filename.

    YOLO26 models use NMS-free end-to-end detection.
    """
    filename = Path(model_path).name.lower()
    # YOLO26 models follow the pattern: yolo26{n,s,m,l,x}.onnx
    return filename.startswith('yolo26')


def create_face_detector(ai_config: dict[str, Any]) -> OnnxYoloDetector | None:
    """Build the optional secondary face detector, or ``None`` when unused.

    Runs alongside the primary object detector so a COCO model (person, car, …)
    and a face-detection model can both produce detections in the same cycle.
    Returns ``None`` -- rather than an unavailable detector -- when the feature
    is disabled or no face model is configured/installed; the live pipeline
    simply skips the extra pass. A genuinely broken configuration (file exists
    but fails to load) returns the detector with ``available=False`` and an
    ``unavailable_reason`` so status surfaces can show why.
    """
    if not normalize_bool_setting(ai_config.get('face_enabled'), False):
        return None
    raw_model_path = str(ai_config.get('face_model_path') or '').strip()
    if not raw_model_path:
        return None
    resolved = _resolve_project_path(raw_model_path)
    # Never build a second session for the same file the primary detector is
    # already running (e.g. the operator made a face model the active primary).
    primary = ai_config.get('model_path')
    if primary and _resolve_project_path(str(primary)).resolve() == resolved.resolve():
        return None
    if not resolved.is_file():
        return None
    def _optional_int(key: str) -> int | None:
        return _optional_int_setting(ai_config, key)
    face_confidence = _float_setting(
        ai_config, 'face_confidence', _float_setting(ai_config, 'confidence', 0.45),
    )
    # Only the face model's own filename decides its head format here; the
    # primary detector's ``nms_free`` flag describes a different model (the
    # output shape remains the decisive check at inference time).
    nms_free = _detect_model_type(raw_model_path)
    keypoint_count_setting = _optional_int('face_keypoint_count')
    return OnnxYoloDetector(
        model_path=raw_model_path,
        labels_path=str(ai_config.get('face_labels_path') or 'models/face.names'),
        confidence=face_confidence,
        iou_threshold=_float_setting(ai_config, 'iou_threshold', 0.45),
        input_size=_optional_int('input_size') or 640,
        categories=[],
        num_threads=_optional_int('inference_threads'),
        max_concurrency=_optional_int('max_concurrent_inferences'),
        device=str(ai_config.get('device', 'auto')),
        gpu_mem_limit=_optional_int('gpu_mem_limit'),
        nms_free=nms_free,
        execution_mode=str(ai_config.get('execution_mode', 'parallel') or 'parallel').lower(),
        confidence_only_nms=_resolve_confidence_only_nms(ai_config.get('confidence_only_nms')),
        precision=str(ai_config.get('precision', 'fp32') or 'fp32').strip().lower(),
        use_io_binding=normalize_bool_setting(ai_config.get('use_io_binding'), False),
        # YOLO-face exports are YOLOv8-pose models with a 5-point facial
        # landmark head; an explicit setting overrides the default.
        keypoint_count=keypoint_count_setting if keypoint_count_setting is not None else 5,
    )


def create_detector(ai_config: dict[str, Any]) -> OnnxYoloDetector:
    backend = str(ai_config.get("backend", "onnx")).lower()
    if backend != "onnx":
        raise ValueError(f"Unsupported ai.backend '{backend}'. Expected 'onnx'.")

    def _optional_int(key: str) -> int | None:
        return _optional_int_setting(ai_config, key)

    model_path = ai_config.get("model_path", "models/model.onnx")

    # Auto-detect NMS-free mode for YOLO26 models
    nms_free = ai_config.get("nms_free")
    if nms_free is None:
        nms_free = _detect_model_type(model_path)
    else:
        # A YAML/env value can arrive as the string "false", which ``bool()``
        # would read as True.
        nms_free = normalize_bool_setting(nms_free, False)

    return OnnxYoloDetector(
        model_path=model_path,
        labels_path=ai_config.get("labels_path", "models/coco.names"),
        confidence=_float_setting(ai_config, "confidence", 0.45),
        iou_threshold=_float_setting(ai_config, "iou_threshold", 0.45),
        input_size=ai_config.get("input_size", 640),
        categories=ai_config.get("categories", []),
        num_threads=_optional_int("inference_threads"),
        max_concurrency=_optional_int("max_concurrent_inferences"),
        device=str(ai_config.get("device", "auto")),
        gpu_mem_limit=_optional_int("gpu_mem_limit"),
        nms_free=bool(nms_free),
        execution_mode=str(ai_config.get("execution_mode", "parallel") or "parallel").lower(),
        confidence_only_nms=_resolve_confidence_only_nms(ai_config.get("confidence_only_nms")),
        precision=str(ai_config.get("precision", "fp32") or "fp32").strip().lower(),
        use_io_binding=normalize_bool_setting(ai_config.get("use_io_binding"), False),
        keypoint_count=_optional_int("keypoint_count") or 0,
    )


def _resolve_confidence_only_nms(value: Any) -> bool:
    """Resolve the tri-state ``confidence_only_nms`` setting to a bool.

    NMS-free heads (YOLO26) perform one-to-one label assignment in the model,
    but in practice still emit stacked same-class duplicates on hard frames
    (several "Person" boxes nested on one person), so the class-aware dedupe
    runs unless explicitly skipped. The flag is only consulted on the NMS-free
    postprocess path, which ``_postprocess`` picks from the model's actual
    output shape -- grid heads (YOLOv8/YOLO11) always run NMS. The setting is
    tri-state:

    - ``'auto'`` / ``None`` (default): run the dedupe (same effect as off).
    - ``'on'`` / truthy: skip the NMS pass and trust the model head alone.
    - ``'off'`` / falsy: always run the class-aware NMS dedupe.

    A bool is also accepted (``True`` -> skip, ``False`` -> run).
    """
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {'on', '1', 'true', 'yes'}:
        return True
    return False  # 'auto', 'off' or any unknown value
