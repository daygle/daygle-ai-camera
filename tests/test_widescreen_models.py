"""Widescreen (16:9) exports: sizes and names, install / delete bookkeeping,
and the detector showing tall close-ups on a square input of the same model."""
import json
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

from app.model_sizes import (
    exportable_model_size,
    model_size_label,
    parse_model_size,
    split_model_name,
)
from tests.support import _load_app


@pytest.mark.parametrize(('value', 'size'), [
    (640, 640), ('640', 640), (650, 640), (5000, 1280), (1, 32),
    ('640x384', '640x384'), ('640x360', '640x352'), ('1280x720', '1280x736'),
    ('640x640', 640), ('4000x20', '1280x32'),
])
def test_exportable_size_is_clamped_and_a_multiple_of_32(value, size):
    assert exportable_model_size(value) == size


@pytest.mark.parametrize('value', ['', 'wide', '640x', '640x384x2', None, '../640', float('inf')])
def test_not_a_size(value):
    with pytest.raises(ValueError):
        parse_model_size(value)


@pytest.mark.parametrize(('path', 'expected'), [
    ('models/yolo11n-640x384.onnx', ('yolo11n', '640x384')),
    ('models\\yolo26s_416.onnx', ('yolo26s', 416)),
    ('yolov11n-face-832x480.onnx', ('yolov11n-face', '832x480')),
    ('models/yolo11n.onnx', ('yolo11n', None)),
    ('models/custom-v2.onnx', ('custom-v2', None)),
])
def test_size_in_a_model_name(path, expected):
    assert split_model_name(path) == expected


def test_size_label():
    assert model_size_label(640) == '640×640'
    assert model_size_label('640x384') == '640×384'


# ── detector ──────────────────────────────────────────────────────────────

def _write_model(path, width, height):
    """A tiny ONNX model that finds one object, at the same input pixels
    whatever it is shown. ``'width'`` / ``'height'`` make a flexible input."""
    onnx = pytest.importorskip('onnx')
    pytest.importorskip('onnxruntime')
    from onnx import TensorProto, helper, numpy_helper

    row = np.zeros((1, 300, 6), dtype=np.float32)
    row[0, 0] = [280, 160, 360, 224, 0.9, 0]
    graph = helper.make_graph(
        [
            helper.make_node('ReduceMin', ['images'], ['low'], keepdims=0),
            helper.make_node('Mul', ['low', 'zero'], ['nothing']),
            helper.make_node('Add', ['rows', 'nothing'], ['output0']),
        ],
        'tiny',
        [helper.make_tensor_value_info('images', TensorProto.FLOAT, [1, 3, height, width])],
        [helper.make_tensor_value_info('output0', TensorProto.FLOAT, [1, 300, 6])],
        [numpy_helper.from_array(row, 'rows'), numpy_helper.from_array(np.float32(0), 'zero')],
    )
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid('', 13)])
    model.ir_version = 8
    onnx.save(model, str(path))


@pytest.fixture
def widescreen(tmp_path, monkeypatch):
    """``build(flexible)`` loads a 640x384 model; ``shapes`` collects the input
    (width, height) of every inference after that."""
    import app.detector as detector_module
    shapes = []

    def build(flexible=True, size='640x384'):
        path = tmp_path / f'yolo26n-{size}.onnx'
        width, height = parse_model_size(size)
        _write_model(path, 'width' if flexible else width, 'height' if flexible else height)
        detector = detector_module.create_detector({
            'model_path': str(path), 'labels_path': '', 'categories': ['cat'], 'input_size': 640,
        })
        assert detector.available, detector.unavailable_reason
        preprocess = detector._preprocess

        def spy(image):
            prepared = preprocess(image)
            shapes.append(prepared[0].shape[:1:-1])
            return prepared

        monkeypatch.setattr(detector, '_preprocess', spy)
        return detector
    return SimpleNamespace(build=build, folder=tmp_path, module=detector_module, shapes=shapes)


def _picture(width, height):
    return np.zeros((height, width, 3), dtype=np.uint8)


@pytest.mark.parametrize('flexible', [True, False])
def test_widescreen_model_takes_its_input_size_from_the_name_without_a_warning(widescreen, monkeypatch, flexible):
    messages = []
    monkeypatch.setattr(widescreen.module, 'log_ai_diagnostic', lambda _kind, message, **_k: messages.append(message))
    detector = widescreen.build(flexible)
    assert (detector.input_width, detector.input_height) == (640, 384)
    assert detector.flexible_input is flexible
    assert not [message for message in messages if 'differs from configured' in message]


@pytest.mark.parametrize(('width', 'height'), [(3840, 2160), (800, 448), (2688, 1520), (2304, 1296)])
def test_widescreen_pictures_use_the_widescreen_input(widescreen, width, height):
    assert widescreen.build().detect_frame(_picture(width, height))[0]['label'] == 'cat'
    assert widescreen.shapes == [(640, 384)]


@pytest.mark.parametrize(('width', 'height'), [(400, 800), (500, 500), (2560, 1920)])
def test_tall_square_and_4_3_pictures_use_a_square_input(widescreen, width, height):
    """The same session, and the same boxes a square export would give."""
    picture = _picture(width, height)
    found = widescreen.build().detect_frame(picture)
    assert found == widescreen.build(flexible=False, size='640x640').detect_frame(picture)
    assert widescreen.shapes == [(640, 640), (640, 640)]


def test_a_fixed_widescreen_file_keeps_its_own_shape(widescreen):
    """Files exported before flexible inputs only accept the one shape."""
    assert widescreen.build(flexible=False).detect_frame(_picture(400, 800))[0]['label'] == 'cat'
    assert widescreen.shapes == [(640, 384)]


def test_both_input_shapes_are_warmed_up(widescreen, monkeypatch):
    ort = pytest.importorskip('onnxruntime')
    ran = []

    class Session(ort.InferenceSession):
        def run(self, names, feeds, *args):
            ran.append(next(iter(feeds.values())).shape[2:])
            return super().run(names, feeds, *args)

    monkeypatch.setattr(ort, 'InferenceSession', Session)
    widescreen.build()
    assert ran == [(384, 640), (640, 640)]


def test_int8_calibrates_a_flexible_model_at_its_own_size(widescreen):
    from app.quantization import _model_input_contract
    widescreen.build()
    assert _model_input_contract(widescreen.folder / 'yolo26n-640x384.onnx') == ('images', (1, 3, 384, 640))


# ── model library ─────────────────────────────────────────────────────────

@pytest.fixture
def library(tmp_path, monkeypatch):
    _load_app(tmp_path, monkeypatch)
    import app.api.settings_ai_router as router
    import app.camera_models as camera_models
    import app.config_facades as facades
    import app.model_management as mm

    settings = {
        'backend': 'onnx', 'model_path': 'models/yolo11n-640.onnx', 'labels_path': 'models/coco.names', 'input_size': 640,
    }
    cameras = []
    reloads = []
    for module in (mm, router, camera_models):
        monkeypatch.setattr(module, 'BASE_DIR', tmp_path)
    monkeypatch.setattr(mm, 'MODELS_DIR', tmp_path / 'models')
    for module in (mm, router):
        monkeypatch.setattr(module, 'effective_ai_config', lambda: dict(settings))
    monkeypatch.setattr(facades, 'effective_cameras_config', lambda: cameras)
    monkeypatch.setattr(mm, 'detector_status', lambda value: dict(value))
    monkeypatch.setattr(mm, 'validate_ai_settings', lambda value: dict(value))
    monkeypatch.setattr(mm, '_installed_package_version', lambda _package: 'test')
    monkeypatch.setattr(mm._state.database, 'set_setting', lambda *_args: settings.update(_args[1]))
    monkeypatch.setattr(mm._state, 'reload_detector', lambda value: reloads.append(value['model_path']) or (True, None))

    def export(_model, destination, imgsz, **_kwargs):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(str(imgsz).encode())
        return destination.stat().st_size

    monkeypatch.setattr(mm, 'export_yolo_onnx', export)
    return SimpleNamespace(mm=mm, router=router, settings=settings, cameras=cameras, reloads=reloads,
                           camera_models=camera_models, folder=tmp_path / 'models')


def test_widescreen_and_square_of_one_width_are_separate_installs(library):
    library.mm._do_download_model('yolo11n', False, 640)
    result = library.mm._do_download_model('yolo11n', False, '640x384')
    assert result['model_path'] == 'models/yolo11n-640x384.onnx'
    assert (library.folder / 'yolo11n-640.onnx').read_bytes() == b'640'
    rows = {row['export_size']: row for row in library.router.list_ai_models() if row['id'] == 'yolo11n' and row['installed']}
    assert rows['640x384']['variant_id'] == 'yolo11n-640x384'
    assert rows['640x384']['label'].endswith('640×384')
    assert rows['640x384']['exported_imgsz'] == 640
    assert rows[640]['active'] and not rows['640x384']['active']


def test_installed_json_keeps_a_plain_width_for_older_versions(library):
    library.mm._do_download_model('yolo11n', False, '640x384')
    record = json.loads((library.folder / 'installed.json').read_text())['yolo11n']
    assert (record['imgsz'], record['height']) == (640, 384)
    assert (record['variants']['640x384']['imgsz'], record['variants']['640x384']['height']) == (640, 384)


def test_a_widescreen_file_is_found_without_its_record(library):
    library.folder.mkdir(exist_ok=True)
    (library.folder / 'yolo11n-832x480.onnx').write_bytes(b'x')
    variants = library.mm._model_variants('yolo11n', {})
    assert library.mm.variant_size(variants['832x480']) == '832x480'
    assert variants['832x480']['path'] == 'models/yolo11n-832x480.onnx'


def test_activating_a_widescreen_model_saves_a_numeric_input_size(library):
    library.mm._do_download_model('yolo11n', True, '832x480')
    assert library.settings['model_path'] == 'models/yolo11n-832x480.onnx'
    assert library.settings['input_size'] == 832


def test_deleting_one_size_leaves_the_other_of_the_same_width(library):
    library.mm._do_download_model('yolo11n', False, 640)
    library.mm._do_download_model('yolo11n', False, '640x384')
    library.mm.delete_model('yolo11n', imgsz='640x384')
    assert not (library.folder / 'yolo11n-640x384.onnx').exists()
    assert (library.folder / 'yolo11n-640.onnx').exists()
    record = library.mm._read_installed_models()['yolo11n']
    assert set(record['variants']) == {'640'} and 'height' not in record


@pytest.mark.parametrize('used_by', ['default', 'camera'])
def test_the_square_size_can_be_deleted_beside_a_widescreen_one_in_use(library, used_by):
    library.mm._do_download_model('yolo11n', False, 640)
    library.mm._do_download_model('yolo11n', False, '640x384')
    library.settings['model_path'] = 'models/yolo11n-640x384.onnx' if used_by == 'default' else 'models/yolo11s-640.onnx'
    if used_by == 'camera':
        library.cameras.append({'id': 'camera-1', 'detection': {'model_path': 'models/yolo11n-640x384.onnx'}})
    library.mm.delete_model('yolo11n', imgsz=640)
    assert not (library.folder / 'yolo11n-640.onnx').exists()
    with pytest.raises(HTTPException):
        library.mm.delete_model('yolo11n', imgsz='640x384')


def test_only_a_fixed_widescreen_file_asks_for_an_update(library):
    library.folder.mkdir(exist_ok=True)
    _write_model(library.folder / 'yolo11n-640.onnx', 640, 640)
    _write_model(library.folder / 'yolo11n-640x384.onnx', 640, 384)
    _write_model(library.folder / 'yolo11n-832x480.onnx', 'width', 'height')
    (library.folder / 'yolo11n-768x448.onnx').write_bytes(b'unreadable')
    rows = {row['export_size']: row['update_for_close_ups'] for row in library.router.list_ai_models() if row['id'] == 'yolo11n' and row['installed']}
    assert rows == {640: False, '640x384': True, '832x480': False, '768x448': False}


@pytest.mark.parametrize('size', ['640x', 'wide', '640x2000', '16x16'])
def test_an_impossible_size_is_refused(library, size):
    with pytest.raises(HTTPException) as refused:
        library.mm.delete_model('yolo11n', imgsz=size)
    assert refused.value.status_code == 400


def test_camera_model_names_show_the_widescreen_size(library):
    assert library.camera_models._model_label('models/yolo26s-640x384.onnx') == 'YOLO26s · Small · 640×384'
    assert library.camera_models._model_input_size('models/yolo26s-640x384.onnx') == 640


def test_export_passes_height_first_to_ultralytics(tmp_path, monkeypatch):
    """Ultralytics takes ``imgsz=[height, width]``; the wrong order would export
    a portrait model."""
    import app.model_management as mm
    sizes = []

    def run(command, cwd, **_kwargs):
        calls = {}
        model = SimpleNamespace(export=lambda **kwargs: calls.update(kwargs))
        monkeypatch.setattr('sys.argv', command[2:])
        source = command[2].replace('from ultralytics import YOLO\n', '')
        exec(source, {'YOLO': lambda _name: model})  # noqa: S102 - the app's own export script
        sizes.append((calls['imgsz'], calls.get('dynamic', False)))
        (cwd / 'yolo11n.onnx').write_bytes(b'model')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(mm, 'MODELS_DIR', tmp_path)
    monkeypatch.setattr(mm, 'log_ai_diagnostic', lambda *_a, **_k: None)
    monkeypatch.setattr(mm.subprocess, 'run', run)
    mm.export_yolo_onnx('yolo11n', tmp_path / 'a.onnx', imgsz=640)
    mm.export_yolo_onnx('yolo11n', tmp_path / 'b.onnx', imgsz='640x384')
    # Only the widescreen one takes a flexible input.
    assert sizes == [(640, False), ([384, 640], True)]


@pytest.mark.parametrize(('size', 'flexible', 'expected'), [
    ((640, 384), True, False),
    ((640, 384), False, True),
    ((640, 640), False, False),
])
def test_status_says_when_a_model_file_needs_an_update_for_close_ups(library, monkeypatch, size, flexible, expected):
    import app.ai_settings as ai_settings
    detector = SimpleNamespace(
        backend='onnx', available=True, unavailable_reason=None, active_precision='fp32',
        active_providers=['CPUExecutionProvider'], input_width=size[0], input_height=size[1], flexible_input=flexible,
    )
    monkeypatch.setattr(ai_settings._state, 'detector', detector)
    ai_settings.invalidate_ai_status_cache()
    status = ai_settings.detector_status({'backend': 'onnx', 'model_path': 'models/x.onnx'})
    assert status['model_input_size'] == f'{size[0]}×{size[1]}'
    assert status['update_for_close_ups'] is expected
