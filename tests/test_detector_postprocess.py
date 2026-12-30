"""Unit tests for the ONNX YOLO detector post-processing paths.

These cover the pure-numpy coordinate transforms and format dispatch that
turn raw model output into normalized detection boxes, for both the
traditional grid/NMS head (YOLOv8 / YOLO11) and the end-to-end NMS-free
head (YOLO26). They do not require ``onnxruntime`` or a model file: the
detector is constructed against a non-existent path (so it marks itself
unavailable) and the post-process helpers are exercised directly.
"""
from __future__ import annotations

import sys
import types

import numpy as np
import pytest

from app.detector import (
    OnnxYoloDetector,
    _int8_precision_supported_for_detector,
    _resolve_confidence_only_nms,
    load_labels,
)

# Frame + letterbox geometry shared by the tests: a 1280x720 frame scaled
# into a 640x640 square input. scale = min(640/1280, 640/720) = 0.5;
# horizontal padding is 0, vertical padding is (640 - 360) / 2 = 140.
OW, OH = 1280, 720
SCALE = min(640 / OW, 640 / OH)
PAD_X = (640 - OW * SCALE) / 2
PAD_Y = (640 - OH * SCALE) / 2

LABELS = [f"c{i}" for i in range(80)]
LABELS[0] = "person"


def _detector(nms_free: bool) -> OnnxYoloDetector:
    det = OnnxYoloDetector(
        model_path="/does-not-exist.onnx",
        categories=LABELS,
        confidence=0.45,
        iou_threshold=0.45,
        nms_free=nms_free,
    )
    det.input_width = 640
    det.input_height = 640
    return det


def _grid_output(cx, cy, w, h, cls, score, extra=None):
    """Build a YOLOv8-style ``[1, 84, 8400]`` output with one strong box."""
    out = np.zeros((1, 84, 8400), dtype=np.float32)
    out[0, 0, 0], out[0, 1, 0], out[0, 2, 0], out[0, 3, 0] = cx, cy, w, h
    out[0, 4 + cls, 0] = score
    if extra is not None:
        ecx, ecy, ew, eh, ecls, escore = extra
        out[0, 0, 1], out[0, 1, 1], out[0, 2, 1], out[0, 3, 1] = ecx, ecy, ew, eh
        out[0, 4 + ecls, 1] = escore
    return out


def test_custom_labels_file_accepts_a_utf8_bom(tmp_path):
    labels = tmp_path / 'custom.names'
    labels.write_text('person\ncat\n', encoding='utf-8-sig')
    assert load_labels(labels) == ['person', 'cat']


def test_grid_nms_coordinate_transform():
    det = _detector(nms_free=False)
    # Box centred at input (320, 320), 100x100 px -> input xyxy (270,270,370,370)
    out = _grid_output(320, 320, 100, 100, cls=0, score=0.9)
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    box = res[0]["box"]
    assert res[0]["label"] == "person"
    # x1 = (270 - pad_x)/scale = 540; y1 = (270 - 140)/scale = 260
    assert box["x"] == pytest.approx(540 / OW, abs=0.01)
    assert box["y"] == pytest.approx(260 / OH, abs=0.01)
    assert box["width"] == pytest.approx(200 / OW, abs=0.01)
    assert box["height"] == pytest.approx(200 / OH, abs=0.01)


def test_grid_nms_deduplicates_overlapping_boxes():
    det = _detector(nms_free=False)
    out = _grid_output(320, 320, 100, 100, cls=0, score=0.9,
                       extra=(325, 325, 100, 100, 0, 0.8))
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    # Two heavily overlapping same-class boxes collapse to one after NMS.
    assert len(res) == 1
    assert res[0]["confidence"] == pytest.approx(0.9, abs=1e-3)


def test_grid_nms_confidence_filter():
    det = _detector(nms_free=False)
    out = _grid_output(320, 320, 100, 100, cls=0, score=0.2)
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert res == []


@pytest.mark.parametrize('features_first', [True, False])
def test_sparse_grid_detects_with_fewer_candidates_than_features(features_first):
    detector = _detector(nms_free=False)
    output = _grid_output(320, 320, 100, 100, cls=0, score=0.9)[0, :, :8]
    if not features_first:
        output = output.T
    detections = detector._postprocess(output[None], SCALE, PAD_X, PAD_Y, OW, OH)
    assert [detection['label'] for detection in detections] == ['person']


def _nms_free_output(rows):
    out = np.zeros((1, 300, 6), dtype=np.float32)
    for i, row in enumerate(rows):
        out[0, i] = row
    return out


def test_nms_free_coordinate_transform():
    det = _detector(nms_free=True)
    # xyxy in input space (270,180,370,280), conf 0.9, class 0
    out = _nms_free_output([[270, 180, 370, 280, 0.9, 0],
                            [0, 0, 10, 10, 0.01, 0]])  # low-conf filler
    res = det._postprocess_nms_free(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    box = res[0]["box"]
    assert res[0]["label"] == "person"
    assert box["x"] == pytest.approx(540 / OW, abs=0.01)
    assert box["y"] == pytest.approx(80 / OH, abs=0.01)   # (180-140)/0.5 = 80
    assert box["width"] == pytest.approx(200 / OW, abs=0.01)
    assert box["height"] == pytest.approx(200 / OH, abs=0.01)


def test_nms_free_single_detection_does_not_crash():
    """A single surviving detection squeezes to 1-D; must not raise."""
    det = _detector(nms_free=True)
    out = np.zeros((1, 1, 6), dtype=np.float32)
    out[0, 0] = [270, 180, 370, 280, 0.9, 0]
    res = det._postprocess_nms_free(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["label"] == "person"


def test_nms_free_rejects_invalid_class_ids_and_scores():
    detector = _detector(nms_free=True)
    output = np.array([
        [270, 180, 370, 280, score, class_id]
        for score, class_id in [(0.9, 0.8), (0.9, -0.8), (0.9, 2**31), (1.1, 0), (0.8, 1)]
    ], dtype=np.float32)
    detections = detector._postprocess(output, SCALE, PAD_X, PAD_Y, OW, OH)
    assert [detection['label'] for detection in detections] == ['c1']


@pytest.mark.parametrize("shape,expected", [
    ((1, 300, 6), True),      # end-to-end / NMS-free
    ((300, 6), True),
    ((1, 6), True),           # single end-to-end detection
    ((6,), True),
    ((1, 84, 8400), False),   # YOLOv8/11 COCO-80 grid head
    ((84, 8400), False),
    ((1, 84, 2100), False),   # grid head at 320px input
    # 2-class grid exports: the 6-feature dim is a MIN class count, not the
    # NMS-free row. At tiny inputs the anchor count can dip below 1000
    # (e.g. 567 at 96px), which must not be mistaken for an end-to-end head.
    ((1, 6, 567), False),
    ((6, 567), False),
    ((1, 6, 1), False),       # one candidate with two class scores
    ((2, 1, 6), None),       # multiple batches, even with one candidate each
    ((2, 300, 6), None),      # >2 real dims: can't classify, fall back to flag
])
def test_looks_nms_free_shape_dispatch(shape, expected):
    assert OnnxYoloDetector._looks_nms_free(np.zeros(shape, dtype=np.float32)) is expected


def test_dispatch_prefers_shape_over_flag():
    """A grid model mislabelled nms_free=True is still decoded correctly."""
    det = _detector(nms_free=True)  # WRONG flag on purpose
    out = _grid_output(320, 320, 100, 100, cls=0, score=0.9)
    res = det._postprocess(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["label"] == "person"
    assert res[0]["box"]["x"] == pytest.approx(540 / OW, abs=0.01)


def test_dispatch_handles_nms_free_when_flag_false():
    """An end-to-end model mislabelled nms_free=False is still decoded."""
    det = _detector(nms_free=False)  # WRONG flag on purpose
    out = _nms_free_output([[270, 180, 370, 280, 0.9, 0]])
    res = det._postprocess(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["label"] == "person"
    assert res[0]["box"]["y"] == pytest.approx(80 / OH, abs=0.01)


# -- noise floor: a near-zero threshold must not flood with 0% detections ---

def _stub_inference(det, output):
    """Wire a detector so ``_run_inference`` reaches ``_postprocess`` against
    ``output`` without a real ONNX session or image decode."""
    det.input_width = det.input_height = 640
    det._use_io_binding = False
    det.input_name = "images"
    det.output_names = ["output0"]
    det.session = types.SimpleNamespace(run=lambda names, feed: [output])
    det._preprocess = lambda image: (None, SCALE, PAD_X, PAD_Y, OW, OH)


def test_run_inference_floors_zero_threshold_to_drop_noise():
    """A caller-supplied threshold of ~0 must not surface background noise.

    Reproduces the reported flood: one genuine object plus a spray of
    essentially-zero-confidence boxes that render as "0%". The noise floor
    drops the sub-1% predictions while keeping the real detection.
    """
    det = _detector(nms_free=True)
    rows = [[270, 180, 370, 280, 0.90, 0]]  # genuine person @ 90%
    # Background predictions well under 1% (render as 0%): pure noise.
    for i in range(20):
        rows.append([10 * i, 5 * i, 10 * i + 30, 5 * i + 30, 0.0009, 14])
    _stub_inference(det, _nms_free_output(rows))

    res = det._run_inference(object(), 0.0)

    assert len(res) == 1
    assert res[0]["label"] == "person"
    assert res[0]["confidence"] == pytest.approx(0.90, abs=1e-3)


def test_run_inference_preserves_real_low_threshold():
    """A deliberate positive threshold (>=1%) is passed through untouched:
    the floor only clamps a degenerate near-zero request."""
    det = _detector(nms_free=True)
    # Two non-overlapping boxes at 6% and 3% (both inside the letterbox
    # content area, y>=pad) -- above the 1% floor and above a 2% request.
    out = _nms_free_output([[270, 180, 370, 280, 0.06, 0],
                            [80, 400, 180, 480, 0.03, 0]])
    _stub_inference(det, out)

    res = det._run_inference(object(), 0.02)

    assert len(res) == 2


# -- confidence_only_nms tri-state resolution ------------------------------

@pytest.mark.parametrize("value,expected", [
    (None, False),       # auto -> run the dedupe, even on NMS-free output
    ("auto", False),
    ("on", True),        # explicit skip trusts the NMS-free head alone
    ("off", False),      # explicit off always runs the dedupe
    (True, True),        # legacy persisted bool
    (False, False),      # legacy persisted bool
    ("garbage", False),  # unknown -> auto
])
def test_resolve_confidence_only_nms(value, expected):
    assert _resolve_confidence_only_nms(value) is expected


# -- confidence_only_nms actually gates the NMS-free dedupe ----------------

def _nms_free_overlapping_output():
    """Two heavily-overlapping same-class boxes (IoU ~0.68)."""
    out = np.zeros((1, 300, 6), dtype=np.float32)
    out[0, 0] = [270, 180, 370, 280, 0.9, 0]
    out[0, 1] = [280, 190, 380, 290, 0.8, 0]
    return out


def test_nms_free_runs_dedupe_when_disabled():
    """confidence_only_nms=False -> the class-aware NMS collapses the pair."""
    det = OnnxYoloDetector(model_path="/does-not-exist.onnx", categories=LABELS,
                           iou_threshold=0.45, nms_free=True, confidence_only_nms=False)
    det.input_width = det.input_height = 640
    res = det._postprocess_nms_free(_nms_free_overlapping_output()[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1


def test_nms_free_skips_dedupe_when_enabled():
    """confidence_only_nms=True -> both overlapping detections are kept
    (the modern NMS-free path trusts the head's assignment)."""
    det = OnnxYoloDetector(model_path="/does-not-exist.onnx", categories=LABELS,
                           iou_threshold=0.45, nms_free=True, confidence_only_nms=True)
    det.input_width = det.input_height = 640
    res = det._postprocess_nms_free(_nms_free_overlapping_output()[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 2


@pytest.mark.parametrize("setting,expected", [("auto", 1), ("off", 1), ("on", 2)])
def test_nms_free_dedupe_setting_via_create_detector(setting, expected):
    """A renamed NMS-free model (file name not ``yolo26*``) still takes the
    NMS-free path from its output shape; Automatic and Force run the
    dedupe there, only an explicit Skip keeps the stacked duplicate."""
    import app.detector as detector_mod

    det = detector_mod.create_detector({
        "model_path": "/does-not-exist/custom-detector.onnx",
        "confidence_only_nms": setting,
        "categories": LABELS,
    })
    assert det._nms_free is False  # the file-name heuristic says "grid"
    _stub_inference(det, _nms_free_overlapping_output())
    assert len(det._run_inference(object(), 0.45)) == expected


def test_grid_output_always_runs_nms_on_auto():
    """Automatic never skips NMS for a grid head: its raw boxes overlap."""
    det = OnnxYoloDetector(model_path="/does-not-exist.onnx", categories=LABELS,
                           iou_threshold=0.45, nms_free=False, confidence_only_nms=True)
    out = _grid_output(320, 240, 100, 100, 0, 0.9, extra=(325, 245, 100, 100, 0, 0.8))
    _stub_inference(det, out)
    assert len(det._run_inference(object(), 0.45)) == 1


def test_nms_free_fp16_output_cast_before_nms():
    """FP16 model output must flow through the class-aware NMS dedupe
    without subnormal/NaN IoU: the NMS-free path casts boxes and scores to
    float32 before ``non_max_suppression``, mirroring the grid head."""
    det = _detector(nms_free=True)
    out = _nms_free_overlapping_output().astype(np.float16)
    res = det._postprocess_nms_free(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1  # overlapping pair collapses, as in float32
    assert res[0]["confidence"] == pytest.approx(0.9, abs=1e-3)


# -- INT8 precision support --------------------------------------------------

@pytest.mark.parametrize('nms_free,expected', [
    (False, True),
    (True, False),
])
def test_int8_precision_support_excludes_nms_free_heads(nms_free, expected):
    """The current static QDQ PTQ path must not run on YOLO26-style heads:
    they can load successfully while returning confidence scores too damaged
    to produce object detections. Traditional grid heads retain INT8 support.
    """
    assert _int8_precision_supported_for_detector(nms_free) is expected


def test_nms_free_int8_request_loads_fp32_without_quantizing(monkeypatch, tmp_path):
    """An INT8 request for a YOLO26-style detector must bypass PTQ entirely.

    This exercises the constructor path that previously published a healthy
    QDQ session while returning no real detections. The fallback is observable
    through both the source model path and ``active_precision``.
    """
    model_path = tmp_path / "yolo26l-768.onnx"
    model_path.write_bytes(b"fake model")
    quantize_calls = []

    def _unexpected_quantize(path):
        quantize_calls.append(path)
        raise AssertionError("NMS-free models must not be INT8-quantized")

    import app.quantization as quantization
    monkeypatch.setattr(quantization, "quantize_int8", _unexpected_quantize)

    class _Input:
        name = "images"
        shape = [1, 3, 64, 64]
        type = "tensor(float)"

    class _Output:
        name = "output"

    class _SessionOptions:
        graph_optimization_level = None
        intra_op_num_threads = 0
        inter_op_num_threads = 0
        execution_mode = None

    class _Session:
        last_path = None

        def __init__(self, path, *, sess_options, providers):
            self.last_path = path
            self._providers = ["CPUExecutionProvider"]

        def get_inputs(self):
            return [_Input()]

        def get_outputs(self):
            return [_Output()]

        def get_providers(self):
            return self._providers

        def run(self, output_names, feeds):
            return [np.array([[[8, 8, 56, 56, 0.9, 0]]], dtype=np.float32)]

    fake_ort = types.ModuleType("onnxruntime")
    fake_ort.get_available_providers = lambda: ["CPUExecutionProvider"]
    fake_ort.SessionOptions = _SessionOptions
    fake_ort.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=1)
    fake_ort.ExecutionMode = types.SimpleNamespace(ORT_PARALLEL=1, ORT_SEQUENTIAL=2)
    fake_ort.InferenceSession = _Session
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)

    detector = OnnxYoloDetector(
        model_path=model_path,
        categories=LABELS,
        # Omit nms_free deliberately: direct callers must still get the
        # filename-based safety guard used by create_detector().
        precision="int8",
        input_size=64,
    )

    assert quantize_calls == []
    assert detector.available
    assert detector.active_precision == "fp32"
    assert detector.session.last_path == str(model_path)
    detections = detector.detect_frame(np.zeros((64, 64, 3), dtype=np.uint8))
    assert detections and detections[0]["label"] == "person"
    assert detections[0]["confidence"] == pytest.approx(0.9, abs=1e-3)


# -- input dtype default ---------------------------------------------------

def test_preprocess_converts_bgr_to_rgb_and_handles_extreme_aspect_ratio():
    pytest.importorskip("cv2")
    det = _detector(nms_free=False)
    frame = np.zeros((1, 2000, 3), dtype=np.uint8)
    frame[:] = (10, 20, 30)
    tensor, *_ = det._preprocess(frame)
    np.testing.assert_allclose(tensor[0, :, 319, 0], np.array([30, 20, 10]) / 255, atol=1e-7)


def test_preprocess_defaults_to_float32_when_dtype_unresolved():
    """With no loaded session the input dtype is unresolved (None); the
    preprocess step must still produce a float32 tensor."""
    pytest.importorskip("cv2")  # _preprocess needs opencv; skip on minimal installs
    det = _detector(nms_free=False)  # unavailable (no model) -> _input_dtype None
    assert det._input_dtype is None
    frame = np.zeros((OH, OW, 3), dtype=np.uint8)
    tensor, *_ = det._preprocess(frame)
    assert tensor.dtype == np.float32


def test_configured_input_size_controls_dynamic_preprocess_geometry():
    """The AI ``input_size`` setting must reach the detector instead of being
    accepted and then silently ignored at the default 640-pixel canvas."""
    pytest.importorskip("cv2")
    from app.detector import create_detector

    det = create_detector({
        "backend": "onnx",
        "model_path": "/does-not-exist.onnx",
        "labels_path": "models/coco.names",
        "input_size": 768,
    })
    assert det.input_width == 768
    assert det.input_height == 768
    frame = np.zeros((OH, OW, 3), dtype=np.uint8)
    tensor, *_ = det._preprocess(frame)
    assert tensor.shape == (1, 3, 768, 768)


# -- active_precision reflects the running precision after fallback ---------

def test_active_precision_reports_int8_when_quantized():
    det = _detector(nms_free=False)
    det._precision = 'int8'  # __init__ only keeps 'int8' when quantization worked
    assert det.active_precision == 'int8'


def test_active_precision_reports_fp16_from_model_input_dtype():
    det = _detector(nms_free=False)
    det._precision = 'fp16'
    det._input_dtype = np.float16
    assert det.active_precision == 'fp16'


def test_active_precision_fp16_request_but_fp32_model_reads_fp32():
    """FP16 requested but the loaded model has a float32 input (a CPU export
    that dropped quantize=16) reports fp32 -- the truth, not the request."""
    det = _detector(nms_free=False)
    det._precision = 'fp16'
    det._input_dtype = np.float32
    assert det.active_precision == 'fp32'


def test_active_precision_reports_fp16_for_fp32_io_fp16_weights():
    """Ultralytics 8.4.x CPU ``quantize=16`` exports keep float32 I/O around
    FP16 weights; the recorded export args still mark them fp16."""
    det = _detector(nms_free=False)
    det._precision = 'fp16'
    det._input_dtype = np.float32
    det._fp16_weights = True
    assert det.active_precision == 'fp16'


class _MetaSession:
    def __init__(self, args):
        self._meta = type('Meta', (), {'custom_metadata_map': {} if args is None else {'args': args}})()

    def get_modelmeta(self):
        return self._meta


@pytest.mark.parametrize('args, expected', [
    ("{'batch': 1, 'quantize': 16, 'nms': None, 'simplify': True, 'opset': 13}", '16'),
    ("{'batch': 1, 'quantize': None, 'nms': False}", None),
    ("{'batch': 1, 'half': False}", None),
    (None, None),
    ('not a dict literal', None),
])
def test_export_quantize_scheme_reads_ultralytics_args(args, expected):
    from app.detector import _export_quantize_scheme

    assert _export_quantize_scheme(_MetaSession(args)) == expected


def test_active_precision_defaults_fp32():
    det = _detector(nms_free=False)
    assert det.active_precision == 'fp32'


# -- CUDA io_binding inference path ----------------------------------------

def test_run_inference_io_bound_binds_outputs_by_device(monkeypatch):
    """Regression: the CUDA io_binding path must allocate outputs with
    ``bind_output(name, device_type, device_id)``. The earlier code called
    ``bind_ortvalue_output(name, 'cuda', 0)`` -- that method takes a
    pre-allocated OrtValue, not a device, and raised at runtime with
    'IOBinding.bind_ortvalue_output() takes 3 positional arguments but 4
    were given'. The fake binding below mirrors the real ORT signatures so
    a reintroduced 4-arg call would fail here."""
    calls = {'bind_output': [], 'bind_input': 0, 'ran': False}
    out_arr = np.zeros((1, 84, 8400), dtype=np.float32)

    class _FakeOrtValue:
        def __init__(self, arr):
            self._arr = arr

        @staticmethod
        def ortvalue_from_numpy(arr, device_type, device_id):
            return _FakeOrtValue(arr)

        def numpy(self):
            return self._arr

    class _FakeIOBinding:
        def bind_ortvalue_input(self, name, ortvalue):  # (self, name, ortvalue)
            calls['bind_input'] += 1

        def bind_output(self, name, device_type='cpu', device_id=0):
            calls['bind_output'].append((name, device_type, device_id))

        def bind_ortvalue_output(self, name, ortvalue):  # real ORT signature
            raise AssertionError(
                'device-allocated outputs must use bind_output, not '
                'bind_ortvalue_output'
            )

        def get_outputs(self):
            return [_FakeOrtValue(out_arr)]

    fake_io = _FakeIOBinding()

    class _FakeSession:
        def io_binding(self):
            return fake_io

        def run_with_iobinding(self, io):
            calls['ran'] = True

    fake_ort = types.ModuleType('onnxruntime')
    fake_ort.OrtValue = _FakeOrtValue

    det = _detector(nms_free=False)
    det.session = _FakeSession()
    det.input_name = 'images'
    det.output_names = ['output0', 'output1']

    # ``_run_inference_io_bound`` does ``from onnxruntime import OrtValue`` at
    # call time, so swapping the module in sys.modules is enough.
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake_ort)
    result = det._run_inference_io_bound(np.zeros((1, 3, 640, 640), dtype=np.float32))

    assert calls['ran'] is True
    assert calls['bind_input'] == 1
    assert calls['bind_output'] == [('output0', 'cuda', 0), ('output1', 'cuda', 0)]
    assert [r.shape for r in result] == [(1, 84, 8400)]


def test_io_binding_warmup_failure_falls_back_to_session_run(monkeypatch, tmp_path):
    """A failing io_binding warm-up must disable io_binding and keep the
    detector available on the plain session.run path -- not leave it 'available'
    with io_binding on, which would fail on every live frame (the exact symptom
    the original bind_output bug produced). Graceful degradation mirrors the
    CUDA preflight and INT8->FP32 fallbacks."""
    model_path = tmp_path / 'yolo11n.onnx'
    model_path.write_bytes(b'fake model')

    run_feeds: list = []

    class _Input:
        name = 'images'
        shape = [1, 3, 64, 64]
        type = 'tensor(float)'

    class _Output:
        name = 'output'

    class _SessionOptions:
        graph_optimization_level = None
        intra_op_num_threads = 0
        inter_op_num_threads = 0
        execution_mode = None

    class _Session:
        def __init__(self, path, *, sess_options, providers):
            # Report CUDA active so the io_binding preflight keeps it enabled and
            # the warm-up actually exercises the io_binding path.
            self._providers = ['CUDAExecutionProvider', 'CPUExecutionProvider']

        def get_inputs(self):
            return [_Input()]

        def get_outputs(self):
            return [_Output()]

        def get_providers(self):
            return self._providers

        def io_binding(self):
            # Simulate any io_binding-path failure at warm-up time.
            raise RuntimeError('simulated io_binding failure')

        def run(self, output_names, feeds):
            run_feeds.append(feeds)
            return [np.zeros((1, 84, 8400), dtype=np.float32)]

    fake_ort = types.ModuleType('onnxruntime')
    fake_ort.get_available_providers = lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider']
    fake_ort.SessionOptions = _SessionOptions
    fake_ort.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=1)
    fake_ort.ExecutionMode = types.SimpleNamespace(ORT_PARALLEL=1, ORT_SEQUENTIAL=2)
    fake_ort.InferenceSession = _Session
    fake_ort.OrtValue = types.SimpleNamespace(
        ortvalue_from_numpy=lambda *a, **k: (_ for _ in ()).throw(AssertionError('unreached')),
    )
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake_ort)

    det = OnnxYoloDetector(
        model_path=str(model_path),
        categories=LABELS,
        device='cuda',
        use_io_binding=True,
    )

    # Detector still usable, io_binding disabled, and the fallback warm-up ran
    # through the standard session.run path.
    assert det.available is True
    assert det._use_io_binding is False
    assert len(run_feeds) == 1


def test_requested_gpu_running_on_cpu_warns(monkeypatch, tmp_path, caplog):
    """When CUDA is requested but the session silently lands on CPU -- the
    exact symptom of a dropped NVIDIA driver, where ORT emits its own EP-error
    block and quietly completes on CPUExecutionProvider -- the detector must
    log one explicit "requested GPU, running on CPU" WARNING while staying
    available on the CPU path."""
    model_path = tmp_path / 'yolo11n.onnx'
    model_path.write_bytes(b'fake model')

    class _Input:
        name = 'images'
        shape = [1, 3, 64, 64]
        type = 'tensor(float)'

    class _Output:
        name = 'output'
        shape = [1, 84, 8400]

    class _SessionOptions:
        graph_optimization_level = None
        intra_op_num_threads = 0
        inter_op_num_threads = 0
        execution_mode = None

    class _Session:
        def __init__(self, path, *, sess_options, providers):
            # onnxruntime-gpu is installed (CUDA advertised) so a CUDA provider
            # list is built, but at runtime cudaGetDeviceCount fails and ORT
            # falls back, so the live session reports only CPU.
            self._providers = ['CPUExecutionProvider']

        def get_inputs(self):
            return [_Input()]

        def get_outputs(self):
            return [_Output()]

        def get_providers(self):
            return self._providers

        def run(self, output_names, feeds):
            return [np.zeros((1, 84, 8400), dtype=np.float32)]

    fake_ort = types.ModuleType('onnxruntime')
    # ORT advertises CUDA (onnxruntime-gpu present) so device=auto/cuda both
    # request it; the session itself is what falls back to CPU.
    fake_ort.get_available_providers = lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider']
    fake_ort.SessionOptions = _SessionOptions
    fake_ort.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=1)
    fake_ort.ExecutionMode = types.SimpleNamespace(ORT_PARALLEL=1, ORT_SEQUENTIAL=2)
    fake_ort.InferenceSession = _Session
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake_ort)

    import app.detector as detector

    # Bind the class from the same module object the recorder patches: earlier
    # tests in the run (tests that ``_load_app``) reload app.detector, so the
    # module-level ``from app.detector import OnnxYoloDetector`` may hold a
    # stale class whose globals no longer match this module reference.
    recorder = _ai_diagnostic_recorder(monkeypatch, detector)
    with caplog.at_level('INFO', logger='daygle.ai'):
        det = detector.OnnxYoloDetector(
            model_path=str(model_path),
            categories=LABELS,
            device='cuda',
        )

    assert det.available is True
    assert det.model_type == 'grid_nms'
    diagnostics = [e['message'] for e in recorder if e['event_type'] == 'ai_detector_startup'
                   and 'Detector startup diagnostics:' in e['message']]
    assert diagnostics and 'model_path=' in diagnostics[0]
    assert 'model_type=grid_nms' in diagnostics[0]
    assert 'active_providers=' in diagnostics[0]
    assert 'precision=fp32' in diagnostics[0]
    assert 'nms_free=False' in diagnostics[0]
    assert det.active_providers == ['CPUExecutionProvider']
    gpu_warnings = [
        e['message'] for e in recorder
        if e['event_type'] == 'ai_detector_startup'
        and 'running on CPU' in e['message'] and 'GPU acceleration was requested' in e['message']
    ]
    assert len(gpu_warnings) == 1, diagnostics
    assert all(e['severity'] == 'warning' and e['details'].get('model_path') for e in recorder
               if e['event_type'] == 'ai_detector_startup' and 'running on CPU' in e['message'])
    assert not [r for r in caplog.records
                if 'Detector startup diagnostics' in r.getMessage() or 'GPU acceleration was requested' in r.getMessage()]


@pytest.mark.parametrize(('filename', 'output_shape', 'expected'), [
    ('yolo26m-768x448.onnx', ['batch', 'Concatoutput0_dim_1', 'anchors'],
     'model_type=nms_free (expected, flexible-size model) '),
    ('yolo11m-768x448.onnx', ['batch', 84, None],
     'model_type=grid_nms (expected, flexible-size model) '),
    ('yolo26m.onnx', [1, 300, 6], 'model_type=nms_free '),
    # A fixed shape that matches neither head is still a real unknown.
    ('yolo26m.onnx', [1, 3, 80, 80], 'model_type=unknown '),
])
def test_startup_log_names_the_expected_head_of_a_flexible_size_model(
        tmp_path, monkeypatch, filename, output_shape, expected):
    """Flexible-size exports name their output dimensions, so the shape alone
    logged ``model_type=unknown`` beside the GPU providers and read as a fault."""
    model_path = tmp_path / filename
    model_path.write_bytes(b'fake')
    model_input = types.SimpleNamespace(name='images', shape=['batch', 3, 'height', 'width'], type='tensor(float)')
    session = types.SimpleNamespace(
        get_inputs=lambda: [model_input],
        get_outputs=lambda: [types.SimpleNamespace(name='output0', shape=output_shape)],
        get_providers=lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider'],
        get_modelmeta=lambda: types.SimpleNamespace(custom_metadata_map={}),
        run=lambda output_names, feeds: [np.zeros((1, 300, 6), dtype=np.float32)],
    )
    fake_ort = types.ModuleType('onnxruntime')
    fake_ort.get_available_providers = lambda: ['CUDAExecutionProvider', 'CPUExecutionProvider']
    fake_ort.SessionOptions = types.SimpleNamespace
    fake_ort.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=1)
    fake_ort.ExecutionMode = types.SimpleNamespace(ORT_PARALLEL=1, ORT_SEQUENTIAL=2)
    fake_ort.InferenceSession = lambda *args, **kwargs: session
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake_ort)

    import app.detector as detector

    recorder = _ai_diagnostic_recorder(monkeypatch, detector)
    det = detector.OnnxYoloDetector(model_path=str(model_path), categories=LABELS, device='cuda')

    assert det.available is True, det.unavailable_reason
    messages = [e['message'] for e in recorder if 'Detector startup diagnostics:' in e['message']]
    assert len(messages) == 1
    assert expected in messages[0]
    assert "active_providers=['CUDAExecutionProvider', 'CPUExecutionProvider']" in messages[0]


def _ai_diagnostic_recorder(monkeypatch, detector):
    """Capture detector.log_ai_diagnostic calls (startup lines land in the AI log now)."""
    entries = []

    def log_ai_diagnostic(event_type, message='', *, severity='info', details=None,
                          camera_id=None, camera_name=None):
        entries.append({'event_type': event_type, 'message': message, 'severity': severity, 'details': details or {}})

    monkeypatch.setattr(detector, 'log_ai_diagnostic', log_ai_diagnostic)
    return entries


def test_cpu_only_host_does_not_warn_about_gpu(monkeypatch, tmp_path, caplog):
    """A host with no CUDA provider at all (CPU-only onnxruntime, or device=cpu)
    is not a fallback and must stay silent -- the GPU warning fires only when
    CUDA was actually requested and then lost."""
    model_path = tmp_path / 'yolo11n.onnx'
    model_path.write_bytes(b'fake model')

    class _Input:
        name = 'images'
        shape = [1, 3, 64, 64]
        type = 'tensor(float)'

    class _Output:
        name = 'output'

    class _SessionOptions:
        graph_optimization_level = None
        intra_op_num_threads = 0
        inter_op_num_threads = 0
        execution_mode = None

    class _Session:
        def __init__(self, path, *, sess_options, providers):
            self._providers = ['CPUExecutionProvider']

        def get_inputs(self):
            return [_Input()]

        def get_outputs(self):
            return [_Output()]

        def get_providers(self):
            return self._providers

        def run(self, output_names, feeds):
            return [np.zeros((1, 84, 8400), dtype=np.float32)]

    fake_ort = types.ModuleType('onnxruntime')
    fake_ort.get_available_providers = lambda: ['CPUExecutionProvider']
    fake_ort.SessionOptions = _SessionOptions
    fake_ort.GraphOptimizationLevel = types.SimpleNamespace(ORT_ENABLE_ALL=1)
    fake_ort.ExecutionMode = types.SimpleNamespace(ORT_PARALLEL=1, ORT_SEQUENTIAL=2)
    fake_ort.InferenceSession = _Session
    monkeypatch.setitem(sys.modules, 'onnxruntime', fake_ort)

    import app.detector as detector

    # Same module-binding guard as the GPU-fallback test above.
    recorder = _ai_diagnostic_recorder(monkeypatch, detector)
    with caplog.at_level('WARNING', logger='daygle.ai'):
        det = detector.OnnxYoloDetector(
            model_path=str(model_path),
            categories=LABELS,
            device='auto',
        )

    assert det.available is True
    assert not [e for e in recorder if 'GPU acceleration was requested' in e['message']]
    assert not [r for r in caplog.records if 'GPU acceleration was requested' in r.getMessage()]


# ---------------------------------------------------------------------------
# Pose / keypoint head (YOLO-face)
# ---------------------------------------------------------------------------
# A YOLO-face export is a YOLOv8-pose model with a single ``face`` class and a
# 5-point facial-landmark head, so each anchor emits
# ``4 bbox + 1 class score + 5*3 keypoint`` = 20 columns. The trailing 15
# keypoint columns hold pixel coordinates, not class logits; the detector must
# read the class score from column 4 only (``keypoint_count > 0``) instead of
# argmax-ing across the landmark values.

FACE_LABELS = ["face"]
KPT = 5
FACE_COLS = 4 + len(FACE_LABELS) + KPT * 3  # 4 + 1 + 15 = 20


def _face_detector(keypoint_count: int) -> OnnxYoloDetector:
    det = OnnxYoloDetector(
        model_path="/does-not-exist.onnx",
        categories=FACE_LABELS,
        confidence=0.45,
        iou_threshold=0.45,
        keypoint_count=keypoint_count,
    )
    det.input_width = 640
    det.input_height = 640
    return det


def _face_pose_output(cx, cy, w, h, score, landmark_value=999.0):
    """Build a YOLOv8-pose face output ``[1, 20, 8400]`` with one strong box.

    The keypoint columns are filled with a large sentinel value so that a
    decoder which wrongly treated them as class scores would argmax onto a
    keypoint column and either mislabel or wildly mis-score the detection.
    """
    out = np.zeros((1, FACE_COLS, 8400), dtype=np.float32)
    out[0, 0, 0], out[0, 1, 0], out[0, 2, 0], out[0, 3, 0] = cx, cy, w, h
    out[0, 4, 0] = score  # single "face" class score
    out[0, 5:, 0] = landmark_value  # keypoint coords must be ignored
    return out


def test_face_pose_head_decodes_class_from_column_four():
    det = _face_detector(keypoint_count=KPT)
    out = _face_pose_output(320, 320, 100, 100, score=0.9)
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["label"] == "face"
    # Score comes from the class column, not the sentinel-filled landmarks.
    assert res[0]["confidence"] == pytest.approx(0.9, abs=1e-3)
    box = res[0]["box"]
    assert box["x"] == pytest.approx(540 / OW, abs=0.01)
    assert box["y"] == pytest.approx(260 / OH, abs=0.01)
    assert box["width"] == pytest.approx(200 / OW, abs=0.01)
    assert box["height"] == pytest.approx(200 / OH, abs=0.01)


def test_face_pose_head_respects_confidence_filter():
    det = _face_detector(keypoint_count=KPT)
    out = _face_pose_output(320, 320, 100, 100, score=0.2)
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert res == []


def test_pose_head_without_keypoint_count_mislabels_regression():
    """Same pose output, but keypoint_count=0: the trailing landmark columns
    are read as class scores, so the detection does NOT come back as a clean
    single "face" box. This documents exactly the failure keypoint_count fixes.
    """
    det = _face_detector(keypoint_count=0)
    out = _face_pose_output(320, 320, 100, 100, score=0.9)
    res = det._postprocess_nms(out[0], SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    # A single label ("face") is the only valid class, yet the argmax lands on
    # a keypoint column, so either nothing survives as "face" at 0.9 or the box
    # is labelled from an out-of-range class index. Assert it is NOT the clean
    # result the keypoint-aware path produces.
    assert not (len(res) == 1 and res[0]["label"] == "face"
                and res[0]["confidence"] == pytest.approx(0.9, abs=1e-3))


# -- nested (contained) same-class boxes ----------------------------------

def test_nms_drops_box_nested_inside_stronger_box_despite_low_iou():
    """A partial "legs" box inside a full-body box has IoU ~0.33 (< 0.45),
    so plain IoU NMS keeps it; containment suppression must drop it."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 100, 200, 400],   # full body, area 30000
        [110, 250, 190, 375],   # legs, area 10000, fully inside
    ], dtype=np.float32)
    scores = np.array([0.92, 0.79], dtype=np.float32)
    classes = np.array([0, 0])
    assert non_max_suppression(boxes, scores, classes, 0.45) == [0]


def test_nms_drops_weaker_box_that_contains_stronger_box():
    """Containment is symmetric: a weaker box wrapped around a stronger
    one is the same object too."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [110, 250, 190, 375],
        [100, 100, 200, 400],
    ], dtype=np.float32)
    scores = np.array([0.9, 0.6], dtype=np.float32)
    classes = np.array([0, 0])
    assert non_max_suppression(boxes, scores, classes, 0.45) == [0]


def test_nms_keeps_side_by_side_same_class_boxes():
    """Two people walking side by side overlap a little but neither is
    nested in the other, so both survive."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 100, 200, 400],
        [170, 110, 270, 410],   # 30% horizontal overlap
    ], dtype=np.float32)
    scores = np.array([0.9, 0.85], dtype=np.float32)
    classes = np.array([0, 0])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_containment_is_class_aware():
    """A bag held in front of a person is nested in the person's box but is
    a different class, so it is kept."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 100, 200, 400],
        [120, 250, 160, 300],
    ], dtype=np.float32)
    scores = np.array([0.9, 0.7], dtype=np.float32)
    classes = np.array([0, 24])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_free_auto_collapses_stacked_person_boxes():
    """The reported case: a YOLO26 head emits several nested "person"
    boxes on one person; Automatic keeps only the strongest."""
    det = OnnxYoloDetector(model_path="/does-not-exist.onnx", categories=LABELS,
                           iou_threshold=0.45, nms_free=True,
                           confidence_only_nms=_resolve_confidence_only_nms("auto"))
    det.input_width = det.input_height = 640
    out = np.zeros((300, 6), dtype=np.float32)
    out[0] = [300, 200, 400, 380, 0.92, 0]   # full body
    out[1] = [301, 220, 360, 380, 0.90, 0]   # left two-thirds
    out[2] = [320, 260, 360, 380, 0.79, 0]   # legs
    out[3] = [300, 210, 400, 380, 0.63, 0]   # near-identical
    res = det._postprocess_nms_free(out, SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["confidence"] == pytest.approx(0.92)


# -- stacked (top/bottom split) same-class boxes ----------------------------

def test_nms_drops_top_bottom_split_of_one_person():
    """The reported doorway frame: one person drawn as a head-to-waist box
    (88%) and a chest-to-feet box (92%). IoU ~0.40 and containment ~0.59 slip
    past both earlier rules; the stacked rule keeps only the stronger box."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [304, 108, 460, 312],   # upper body
        [320, 178, 462, 420],   # lower body
    ], dtype=np.float32)
    scores = np.array([0.88, 0.92], dtype=np.float32)
    classes = np.array([0, 0])
    assert non_max_suppression(boxes, scores, classes, 0.45) == [1]


def test_nms_stacked_rule_can_be_disabled():
    from app.detector import non_max_suppression

    boxes = np.array([
        [304, 108, 460, 312],
        [320, 178, 462, 420],
    ], dtype=np.float32)
    scores = np.array([0.88, 0.92], dtype=np.float32)
    classes = np.array([0, 0])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45, suppress_stacked=False)) == [0, 1]


def test_nms_keeps_person_standing_further_back_in_same_column():
    """A second person further back shares the column but mostly shows above
    the nearer one (vertical overlap < half the shorter box): both kept."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 200, 220, 500],   # near person
        [110, 60, 210, 260],    # far person, 60px of 200px hidden
    ], dtype=np.float32)
    scores = np.array([0.9, 0.8], dtype=np.float32)
    classes = np.array([0, 0])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_keeps_much_narrower_box_in_same_column():
    """A child beside an adult: heavy vertical overlap, but the narrower box
    only partly shares the column and the widths differ too much to be one
    object split in two."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 100, 220, 500],   # adult, width 120
        [190, 300, 245, 500],   # child, width 55, x-overlap 30 of 55
    ], dtype=np.float32)
    scores = np.array([0.9, 0.8], dtype=np.float32)
    classes = np.array([0, 0])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_stacked_rule_is_class_aware():
    from app.detector import non_max_suppression

    boxes = np.array([
        [304, 108, 460, 312],
        [320, 178, 462, 420],
    ], dtype=np.float32)
    scores = np.array([0.88, 0.92], dtype=np.float32)
    classes = np.array([0, 1])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_free_auto_collapses_top_bottom_split_person():
    """End to end on the NMS-free path with Automatic dedupe."""
    det = OnnxYoloDetector(model_path="/does-not-exist.onnx", categories=LABELS,
                           iou_threshold=0.45, nms_free=True,
                           confidence_only_nms=_resolve_confidence_only_nms("auto"))
    det.input_width = det.input_height = 640
    out = np.zeros((300, 6), dtype=np.float32)
    out[0] = [304, 108, 460, 312, 0.88, 0]
    out[1] = [320, 178, 462, 420, 0.92, 0]
    res = det._postprocess_nms_free(out, SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(res) == 1
    assert res[0]["confidence"] == pytest.approx(0.92)


# -- column-part (narrow part poking out of a wider box) --------------------

def test_nms_drops_legs_box_hanging_below_wide_person_box():
    """The reported night-IR frame (800x448): a wide head-to-knee box that
    takes in a backpack (95%) and a narrow knee-to-feet "legs" box (78%)
    whose feet hang below it. IoU ~0.20, containment ~0.75 and a width ratio
    of ~0.45 slip past the IoU, containment and stacked rules; the legs box
    lies wholly inside the wide box's column, so the column-part rule drops
    it."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [250, 45, 380, 310],    # head-to-knee, wide (backpack)
        [320, 180, 378, 352],   # knee-to-feet, narrow
    ], dtype=np.float32)
    scores = np.array([0.95, 0.78], dtype=np.float32)
    classes = np.array([0, 0])
    assert non_max_suppression(boxes, scores, classes, 0.45) == [0]
    assert sorted(non_max_suppression(
        boxes, scores, classes, 0.45, suppress_column_parts=False,
    )) == [0, 1]


def test_nms_column_part_rule_keeps_person_partly_behind_another():
    """A second person in the same column whose box is mostly outside the
    nearer person's box (containment well under 0.6) is kept."""
    from app.detector import non_max_suppression

    boxes = np.array([
        [100, 200, 260, 500],   # near person
        [150, 80, 220, 300],    # far person: 100 of 220px inside
    ], dtype=np.float32)
    scores = np.array([0.9, 0.8], dtype=np.float32)
    classes = np.array([0, 0])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_nms_column_part_rule_is_class_aware():
    from app.detector import non_max_suppression

    boxes = np.array([
        [250, 45, 380, 310],
        [320, 180, 378, 352],
    ], dtype=np.float32)
    scores = np.array([0.95, 0.78], dtype=np.float32)
    classes = np.array([0, 24])
    assert sorted(non_max_suppression(boxes, scores, classes, 0.45)) == [0, 1]


def test_region_dedup_drops_legs_box_hanging_below_wide_person_box():
    """The region-boost crop merge uses the same column-part rule."""
    from app.region_detection import _dedup_by_iou

    wide = {"label": "person", "confidence": 0.95,
            "box": {"x": 250 / 800, "y": 45 / 448, "width": 130 / 800, "height": 265 / 448}}
    legs = {"label": "person", "confidence": 0.78,
            "box": {"x": 320 / 800, "y": 180 / 448, "width": 58 / 800, "height": 172 / 448}}
    assert _dedup_by_iou([legs, wide], 0.5) == [wide]


def test_nms_drops_a_small_part_poking_out_of_a_side():
    """The doorway frame: hands + leaf blower boxed as a second "person"
    (53%) mostly inside the woman's box, the blower sticking out (~0.76
    contained, too wide a share of the column for the column-part rule)."""
    from app.detector import non_max_suppression

    boxes = np.array([[345, 88, 490, 360], [320, 222, 425, 290]], dtype=np.float32)
    assert non_max_suppression(boxes, np.array([0.85, 0.53]), np.array([0, 0]), 0.45) == [0]
    # Two people side by side, or a smaller one only partly overlapping, stay.
    beside = np.array([[345, 88, 490, 360], [470, 120, 600, 380]], dtype=np.float32)
    assert sorted(non_max_suppression(beside, np.array([0.85, 0.8]), np.array([0, 0]), 0.45)) == [0, 1]
    child = np.array([[345, 88, 490, 360], [430, 230, 520, 360]], dtype=np.float32)
    assert sorted(non_max_suppression(child, np.array([0.85, 0.8]), np.array([0, 0]), 0.45)) == [0, 1]


@pytest.mark.parametrize(('small', 'small_score', 'kept'), [
    ([150, 120, 190, 260], 0.70, True),    # a person further back, feet well above the near one's
    ([150, 120, 190, 260], 0.55, False),   # the same box, but the model is unsure
    ([130, 330, 170, 500], 0.90, False),   # legs: reaches down to the near person's feet
    ([120, 110, 190, 400], 0.90, False),   # head and torso: too large to be someone further back
])
def test_nms_tells_a_person_further_back_from_a_part_of_the_near_one(small, small_score, kept):
    from app.detector import non_max_suppression

    boxes = np.array([[100, 100, 220, 500], small], dtype=np.float32)
    classes = np.array([0, 0])
    expected = [0, 1] if kept else [0]
    assert sorted(non_max_suppression(boxes, np.array([0.95, small_score]), classes, 0.45)) == expected
    # The same holds when the far person is the more certain of the two.
    if kept:
        assert sorted(non_max_suppression(boxes, np.array([small_score, 0.95]), classes, 0.45)) == [0, 1]


def test_grid_postprocess_drops_non_finite_rows_that_pass_confidence():
    """The finite check now runs after thresholding; a confident row with a
    NaN coordinate must still be rejected and a clean row kept."""
    det = _detector(nms_free=False)
    out = _grid_output(320, 320, 100, 200, 0, 0.9, extra=(100, 300, 50, 50, 2, 0.8))
    out[0, 2, 1] = np.nan  # second (confident) candidate has a NaN width
    out[0, 10, 5] = np.inf  # a non-confident row with junk stays irrelevant
    result = det._postprocess(out, SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert [d['label'] for d in result] == ['person']


def test_grid_postprocess_ignores_nan_scores():
    det = _detector(nms_free=False)
    out = _grid_output(320, 320, 100, 200, 0, 0.9)
    out[0, 4:, 1] = np.nan
    out[0, 0:4, 1] = (100, 300, 50, 50)
    result = det._postprocess(out, SCALE, PAD_X, PAD_Y, OW, OH, 0.45)
    assert len(result) == 1


def test_factory_setting_helpers_fall_back_on_malformed_values():
    from app.detector import _float_setting, _optional_int_setting

    assert _float_setting({'confidence': None}, 'confidence', 0.45) == 0.45
    assert _float_setting({'confidence': ''}, 'confidence', 0.45) == 0.45
    assert _float_setting({'confidence': 'junk'}, 'confidence', 0.45) == 0.45
    assert _float_setting({'confidence': '0.3'}, 'confidence', 0.45) == 0.3
    assert _float_setting({}, 'confidence', 0.5) == 0.5
    assert _optional_int_setting({'n': '4'}, 'n') == 4
    assert _optional_int_setting({'n': 'x'}, 'n') is None
    assert _optional_int_setting({}, 'n') is None


def test_create_detector_tolerates_null_thresholds():
    from app.detector import create_detector

    det = create_detector({
        'model_path': '/does-not-exist.onnx',
        'confidence': None,
        'iou_threshold': None,
    })
    assert det.confidence == 0.45
    assert det.iou_threshold == 0.45
    assert not det.available


def test_create_face_detector_reads_face_enabled_like_other_bool_settings(tmp_path):
    from app.detector import create_face_detector

    model = tmp_path / 'face.onnx'
    model.write_bytes(b'not a real model')
    base = {'face_model_path': str(model), 'face_confidence': 'junk', 'confidence': 0.3}
    assert create_face_detector({**base, 'face_enabled': 'off'}) is None
    for enabled in (True, 'true', 'on', 'enabled'):
        det = create_face_detector({**base, 'face_enabled': enabled})
        assert det is not None
        # A malformed face threshold falls back to the global confidence.
        assert det.confidence == 0.3
