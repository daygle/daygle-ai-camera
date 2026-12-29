"""Widescreen (16:9) exports: sizes and names, install / delete bookkeeping,
and the detector handing close-ups to the square export of the same model."""
import json
import threading
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import HTTPException

from app.model_sizes import (
    exportable_model_size,
    model_size_label,
    parse_model_size,
    split_model_name,
    square_model_for,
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


@pytest.mark.parametrize(('installed', 'model', 'square'), [
    (['yolo11n-640.onnx', 'yolo11n-1024.onnx'], 'yolo11n-1024x576.onnx', 'yolo11n-1024.onnx'),
    # No square size of the same width: the nearest amount of work.
    (['yolo11n-640.onnx', 'yolo11n-1280.onnx'], 'yolo11n-832x480.onnx', 'yolo11n-640.onnx'),
    (['yolo11n.onnx'], 'yolo11n-640x384.onnx', 'yolo11n.onnx'),
    # Never another model, another widescreen size or the INT8 cache.
    (['yolo11s-640.onnx', 'yolo11n-face-640.onnx', 'yolo11n-832x480.onnx', 'yolo11n-640.int8.onnx'],
     'yolo11n-640x384.onnx', None),
    (['yolo11n-1024.onnx'], 'yolo11n-640.onnx', None),
])
def test_square_partner_of_a_widescreen_model(tmp_path, installed, model, square):
    for name in [*installed, model]:
        (tmp_path / name).write_bytes(b'x')
    found = square_model_for(tmp_path / model)
    assert (found.name if found else None) == square


# ── detector ──────────────────────────────────────────────────────────────

def _write_model(path, width, height):
    """A tiny ONNX model of the given input size that always finds one object,
    in the middle of its input."""
    onnx = pytest.importorskip('onnx')
    pytest.importorskip('onnxruntime')
    from onnx import TensorProto, helper, numpy_helper

    row = np.zeros((1, 300, 6), dtype=np.float32)
    row[0, 0] = [width * 0.4, height * 0.4, width * 0.6, height * 0.6, 0.9, 0]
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
def widescreen(tmp_path):
    import app.detector as detector_module
    _write_model(tmp_path / 'yolo26n-640x384.onnx', 640, 384)
    _write_model(tmp_path / 'yolo26n-640.onnx', 640, 640)

    def build(name='yolo26n-640x384.onnx'):
        return detector_module.create_detector({
            'model_path': str(tmp_path / name), 'labels_path': '', 'categories': ['cat'], 'input_size': 640,
        })
    return SimpleNamespace(build=build, folder=tmp_path, module=detector_module)


def _picture(width, height):
    return np.zeros((height, width, 3), dtype=np.uint8)


def test_widescreen_model_takes_its_input_size_from_the_name_without_a_warning(widescreen, monkeypatch):
    messages = []
    monkeypatch.setattr(widescreen.module, 'log_ai_diagnostic', lambda _kind, message, **_k: messages.append(message))
    detector = widescreen.build()
    assert (detector.input_width, detector.input_height) == (640, 384)
    assert not [message for message in messages if 'differs from configured' in message]


@pytest.mark.parametrize(('width', 'height'), [(3840, 2160), (800, 448), (2688, 1520), (2304, 1296)])
def test_widescreen_pictures_stay_on_the_widescreen_model(widescreen, width, height):
    detector = widescreen.build()
    assert detector.detect_frame(_picture(width, height))[0]['label'] == 'cat'
    assert detector._square_detector is None  # not even loaded


@pytest.mark.parametrize(('width', 'height'), [(400, 800), (500, 500), (2560, 1920)])
def test_tall_square_and_4_3_pictures_go_to_the_square_model(widescreen, width, height):
    detector = widescreen.build()
    square = widescreen.build('yolo26n-640.onnx')
    picture = _picture(width, height)
    assert detector.detect_frame(picture) == square.detect_frame(picture)
    assert detector._square_detector.input_height == 640
    assert detector.last_timing == detector._square_detector.last_timing
    # The pair shares one limit, so Concurrent Cameras keeps its meaning.
    assert detector._square_detector._inference_semaphore is detector._inference_semaphore


def test_whole_frames_stay_on_the_widescreen_model_beside_a_larger_square(widescreen):
    """640x384 is picked for less work: a 1280 square must only take the close-ups."""
    _write_model(widescreen.folder / 'yolo26n-1280.onnx', 1280, 1280)
    (widescreen.folder / 'yolo26n-640.onnx').unlink()
    detector = widescreen.build()
    detector.detect_frame(_picture(3840, 2160))
    assert detector._square_detector is None
    detector.detect_frame(_picture(400, 800))
    assert detector._square_detector.input_height == 1280


def test_a_square_file_without_a_size_loads_only_for_a_close_up(widescreen):
    (widescreen.folder / 'yolo26n-640.onnx').rename(widescreen.folder / 'yolo26n.onnx')
    detector = widescreen.build()
    detector.detect_frame(_picture(3840, 2160))
    assert detector.square_model_path.name == 'yolo26n.onnx' and detector._square_detector is None
    detector.detect_frame(_picture(400, 800))
    assert detector._square_detector.input_height == 640


def test_a_reload_during_a_close_up_does_not_lose_the_frame(widescreen, monkeypatch):
    detector = widescreen.build()
    picture = _picture(400, 800)
    expected = detector.detect_frame(picture)
    pick = detector._square_detector_for

    def pick_then_reload(image):
        chosen = pick(image)
        detector.release()
        return chosen

    monkeypatch.setattr(detector, '_square_detector_for', pick_then_reload)
    assert detector.detect_frame(picture) == expected
    assert detector.session is None


def test_a_square_model_has_no_partner(widescreen):
    detector = widescreen.build('yolo26n-640.onnx')
    detector.detect_frame(_picture(400, 800))
    assert detector.square_model_path is None and detector._square_detector is None


def test_without_a_square_export_the_widescreen_model_does_the_close_ups(widescreen):
    (widescreen.folder / 'yolo26n-640.onnx').unlink()
    detector = widescreen.build()
    assert detector.square_model_path is None
    assert detector.detect_frame(_picture(400, 800))[0]['label'] == 'cat'


def test_a_square_model_that_cannot_load_is_reported_once(widescreen, monkeypatch):
    (widescreen.folder / 'yolo26n-640.onnx').write_bytes(b'not a model')
    detector = widescreen.build()
    messages = []
    monkeypatch.setattr(widescreen.module, 'log_ai_diagnostic', lambda _kind, message, **_k: messages.append(message))
    for _ in range(3):
        assert detector.detect_frame(_picture(400, 800))[0]['label'] == 'cat'
    assert len([message for message in messages if 'could not be loaded' in message]) == 1


def test_the_square_model_is_loaded_once_when_cameras_need_it_together(widescreen, monkeypatch):
    detector = widescreen.build()
    built = []
    factory = detector._square_factory
    monkeypatch.setattr(detector, '_square_factory', lambda: built.append(1) or factory())
    threads = [threading.Thread(target=detector.detect_frame, args=(_picture(400, 800),)) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert built == [1]


def test_reload_frees_both_sessions(widescreen):
    from app.camera_lifecycle import _release_detector
    detector = widescreen.build()
    detector.detect_frame(_picture(400, 800))
    square = detector._square_detector
    _release_detector(detector)
    assert detector.session is None and square.session is None
    with pytest.raises(widescreen.module.DetectorUnavailableError):
        detector.detect_frame(_picture(400, 800))
    # A detector without ``release`` (the reload sentinel) still works.
    sentinel = SimpleNamespace(session=object())
    _release_detector(sentinel)
    assert sentinel.session is None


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
    assert 'Install a square size' not in result['message']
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


def test_installing_only_a_widescreen_size_says_a_square_one_helps(library):
    assert 'Install a square size' in library.mm._do_download_model('yolo11n', False, '640x384')['message']


def test_activating_a_widescreen_model_saves_a_numeric_input_size(library):
    library.mm._do_download_model('yolo11n', True, '832x480')
    assert library.settings['model_path'] == 'models/yolo11n-832x480.onnx'
    assert library.settings['input_size'] == 832


def test_a_new_square_partner_reloads_the_running_widescreen_model(library):
    library.mm._do_download_model('yolo11n', True, '640x384')
    library.reloads.clear()
    library.mm._do_download_model('yolo11s', False, 640)
    assert library.reloads == []
    library.mm._do_download_model('yolo11n', False, 640)
    assert library.reloads == ['models/yolo11n-640x384.onnx']
    assert library.settings['model_path'] == 'models/yolo11n-640x384.onnx'


def test_a_new_square_partner_drops_a_cameras_cached_widescreen_detector(library, monkeypatch):
    key, other = ('models/yolo11n-640x384.onnx', 'l'), ('models/yolo11s-640x384.onnx', 'l')
    library.folder.mkdir(exist_ok=True)
    (library.folder / 'yolo11n-640.onnx').write_bytes(b'x')
    monkeypatch.setattr(library.camera_models, '_detector_cache', {key: object(), other: object()})
    library.camera_models.evict_camera_model_cache('models/yolo11n-640.onnx')
    assert set(library.camera_models._detector_cache) == {other}


def test_deleting_one_size_leaves_the_other_of_the_same_width(library):
    library.mm._do_download_model('yolo11n', False, 640)
    library.mm._do_download_model('yolo11n', False, '640x384')
    library.mm.delete_model('yolo11n', imgsz='640x384')
    assert not (library.folder / 'yolo11n-640x384.onnx').exists()
    assert (library.folder / 'yolo11n-640.onnx').exists()
    record = library.mm._read_installed_models()['yolo11n']
    assert set(record['variants']) == {'640'} and 'height' not in record


@pytest.mark.parametrize('used_by', ['default', 'camera', 'face'])
def test_the_square_partner_of_a_model_in_use_cannot_be_deleted(library, used_by):
    model = 'yolo11n-face' if used_by == 'face' else 'yolo11n'
    stem = 'yolov11n-face' if used_by == 'face' else 'yolo11n'
    library.settings['model_path'] = 'models/yolo11s-640.onnx'
    library.mm._do_download_model(model, False, 640)
    library.mm._do_download_model(model, False, '640x384')
    path = f'models/{stem}-640x384.onnx'
    if used_by == 'default':
        library.settings['model_path'] = path
    elif used_by == 'camera':
        library.cameras.append({'id': 'camera-1', 'detection': {'model_path': path}})
    else:
        library.settings.update(face_enabled=True, face_model_path=path)
    with pytest.raises(HTTPException) as refused:
        library.mm.delete_model(model, imgsz=640)
    assert refused.value.status_code == 400 and 'close-ups' in refused.value.detail
    assert (library.folder / f'{stem}-640.onnx').exists()
    # The page shows that instead of a Delete button that would be refused.
    rows = {row['export_size']: row['used_for_close_ups'] for row in library.router.list_ai_models() if row['id'] == model and row['installed']}
    assert rows == {640: True, '640x384': False}
    library.settings.update(model_path='models/yolo11s-640.onnx', face_enabled=False)
    library.cameras.clear()
    assert not any(row.get('used_for_close_ups') for row in library.router.list_ai_models())
    library.mm.delete_model(model, imgsz=640)
    assert not (library.folder / f'{stem}-640.onnx').exists()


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
        sizes.append(calls['imgsz'])
        (cwd / 'yolo11n.onnx').write_bytes(b'model')
        return SimpleNamespace(returncode=0, stdout='', stderr='')

    monkeypatch.setattr(mm, 'MODELS_DIR', tmp_path)
    monkeypatch.setattr(mm, 'log_ai_diagnostic', lambda *_a, **_k: None)
    monkeypatch.setattr(mm.subprocess, 'run', run)
    mm.export_yolo_onnx('yolo11n', tmp_path / 'a.onnx', imgsz=640)
    mm.export_yolo_onnx('yolo11n', tmp_path / 'b.onnx', imgsz='640x384')
    assert sizes == [640, [384, 640]]


@pytest.mark.parametrize(('size', 'square', 'expected'), [
    ((640, 384), 'yolo11n-640.onnx', 'models/yolo11n-640.onnx'),
    ((640, 384), None, ''),
    ((640, 640), None, None),
])
def test_status_names_the_model_that_runs_the_close_ups(library, monkeypatch, size, square, expected):
    import app.ai_settings as ai_settings
    detector = SimpleNamespace(
        backend='onnx', available=True, unavailable_reason=None, active_precision='fp32',
        active_providers=['CPUExecutionProvider'], input_width=size[0], input_height=size[1],
        square_model_path=library.folder / square if square else None,
    )
    monkeypatch.setattr(ai_settings._state, 'detector', detector)
    ai_settings.invalidate_ai_status_cache()
    status = ai_settings.detector_status({'backend': 'onnx', 'model_path': 'models/x.onnx'})
    assert status['model_input_size'] == f'{size[0]}×{size[1]}'
    assert status['square_model_path'] == expected
