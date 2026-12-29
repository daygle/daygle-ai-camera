"""YOLO model download, export and metadata helpers.

- ``_installed_models_lock`` -- lock guarding the installed-models JSON I/O
- ``PYPI_ULTRALYTICS_URL`` -- PyPI endpoint for Ultralytics version checks
- ``BASE_DIR`` -- project root
- ``_installed_models_path()`` / ``_read_installed_models()`` /
  ``_write_installed_models(data)`` -- installed-models registry
- ``_sha256_file(path)`` -- SHA-256 digest of a file
- ``_installed_package_version(package)`` -- importlib.metadata version lookup
- ``_fetch_ultralytics_version()`` / ``_parse_semver(v)`` /
  ``_fetch_models_manifest()`` -- remote version manifest
- ``export_yolo_onnx(model_name, destination)`` -- run the Ultralytics export
- ``model_export_info(path)`` -- how an installed ONNX file was exported
- ``_do_download_model(model_name, switch_active)`` -- export, persist and
  reload in one flow

``_do_download_model`` reloads the detector through the ``reload_detector``
callable registered on :mod:`app.state`.
"""
from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import logging
import math
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.error
import shutil
import urllib.request
from pathlib import Path
from typing import Any

from app.diagnostics import log_ai_diagnostic


def _onnxslim_available() -> bool:
    """Return ``True`` iff the ``onnxslim`` package is importable.

    Ultralytics' ``YOLO(...).export(simplify=True)`` graph simplifier is
    ``onnxslim`` (it replaced ``onnxsim``). ``simplify`` also defaults to
    ``True`` in Ultralytics 8.4.x, so leaving it unset on a host without
    ``onnxslim`` makes the export try to pip auto-install it (plus an
    ``onnxruntime`` build) from inside the running service. We detect
    availability up front and pass an explicit ``simplify=False`` instead,
    so minimal installs still get a working ONNX file with no package
    changes behind the operator's back.
    """
    return importlib.util.find_spec('onnxslim') is not None


def _export_kwargs(nms_free: bool, precision: str = 'fp32', device: str = 'auto') -> str:
    """Build the ``YOLO(...).export(...)`` kwargs string for the model variant.

    Emits ``simplify=True`` when ``onnxslim`` is importable and an explicit
    ``simplify=False`` otherwise (Ultralytics defaults it to ``True`` and would
    try to auto-install ``onnxslim``), so the export still succeeds on minimal
    installs. YOLO26 models
    additionally need ``nms=False`` to fold NMS into the graph (end-to-end
    head) and emit the ``[N, 6]`` output ``_postprocess_nms_free`` decodes.
    Standard models get ``nms=None`` (the Ultralytics default), which carries
    no meaning -- Ultralytics deprecated ``end2end`` in 8.4.172 in favour of
    ``nms`` (``end2end=True`` maps to ``nms=False``, ``end2end=False`` to
    ``nms=None``; see its ``cfg`` deprecation shim).

    ``opset=13`` is always set so the newer ONNX graph-fusion passes in ORT
    are usable on the exported model (the Ultralytics default opset often
    lands below 13 and skips some CPU-friendly fusions).

    ``max_det=300`` is always set: it caps the YOLO26 end-to-end head at the
    ``[1, 300, 6]`` output ``_postprocess_nms_free`` decodes. Ultralytics
    8.4.230 raised the unset export default from 300 to 1000, which would
    emit ``[1, 1000, 6]`` -- outside the ``< 1000`` bound
    ``OnnxYoloDetector._shape_looks_nms_free`` uses to recognise an NMS-free
    head, so the output would be misread as a grid head. Grid-head (nms=None)
    exports ignore it (byte-identical either way).

    ``precision='fp16'`` emits ``quantize=16`` (Ultralytics 8.4.172+ replaced
    the deprecated ``half=True`` with it) when ``device`` is ``'cuda'``
    OR ``'auto'`` (the default) AND ``onnxruntime-gpu`` is registered on the
    host. ``'auto'`` is treated like CUDA because the detector's auto device
    resolution lands on the CUDA provider whenever it is available -- an fp16
    request under the default ``device=auto`` must produce a genuine
    half-precision model on a CUDA-capable host. On CPU-only hosts (no
    onnxruntime-gpu) we deliberately drop ``quantize=16``: an FP16 graph
    gains nothing on the CPU provider, and an FP32 export is still a valid
    ORT input.
    ``precision='int8'`` is NOT honored at export time (Ultralytics would
    require a calibration dataset which the download flow doesn't carry);
    INT8 is a runtime concern handled by ``app.quantization.quantize_int8``.
    """
    # nms=False = end-to-end/NMS-free head (YOLO26); nms=None = standard
    # export with runtime NMS (YOLOv8/11). Replaces the deprecated end2end
    # kwarg (Ultralytics >=8.4.172).
    # max_det=300 pins the YOLO26 end-to-end output at [1, 300, 6]; see the
    # docstring (Ultralytics 8.4.230 changed the unset default to 1000).
    parts = ["format='onnx'", f"nms={'False' if nms_free else 'None'}", 'opset=13', 'max_det=300']
    # Delegate the precision rule to its single source of truth in
    # ``app.quantization.precision_export_kwargs``: fp16 emits ``quantize=16``
    # when ``device`` is 'cuda' OR 'auto' (the default) AND onnxruntime-gpu
    # is registered; fp32 and int8 never contribute export kwargs here (INT8
    # is a runtime concern handled by ``quantize_int8`` at detector load
    # time).
    from app.quantization import onnxruntime_gpu_available, precision_export_kwargs
    precision_kwargs = precision_export_kwargs(
        precision, device, onnxruntime_gpu_available()
    )
    if precision_kwargs:
        parts.append(precision_kwargs)
    elif precision == 'fp16' and device.lower() in ('cuda', 'auto'):
        # Keep the operator-visible warning for the fp16-without-GPU case so
        # the silent FP32 export is not hidden.
        logging.getLogger('daygle.ai.models').warning(
            'precision=fp16 requested but onnxruntime-gpu is not installed; '
            'exporting FP32. Install onnxruntime-gpu + CUDA drivers and re-export.',
        )
    parts.append(f"simplify={'True' if _onnxslim_available() else 'False'}")
    return ', '.join(parts)

from fastapi import HTTPException

import app.state as _state
from app.ai_settings import (
    YOLO_MODELS,
    detector_status,
    invalidate_ai_status_cache,
    validate_ai_settings,
)
from app.auth import utc_now
from app.config_facades import effective_ai_config
from app.model_sizes import (
    MAX_MODEL_SIDE,
    MIN_MODEL_SIDE,
    model_size,
    model_size_label,
    parse_model_size,
    square_model_for,
)

logger = logging.getLogger('daygle.ai.models')

BASE_DIR = Path(__file__).resolve().parent.parent
PYPI_ULTRALYTICS_URL = 'https://pypi.org/pypi/ultralytics/json'
_installed_models_lock = threading.Lock()
# Ultralytics exports and weight-cache updates are process-local and must not
# overlap: two resolutions of the same model can otherwise race on the source
# .pt cache or the temporary export lifecycle.
_model_export_lock = threading.Lock()


MODELS_DIR: Path = BASE_DIR / 'models'


def _relative_model_path(path: Path) -> str:
    """Return a stable forward-slash path for settings/API payloads."""
    return path.relative_to(BASE_DIR).as_posix()


def _normalise_model_path(value: Any) -> str:
    return str(value or '').replace('\\', '/')


def _same_model_path(left: Any, right: Any) -> bool:
    """Compare project-relative/absolute model paths canonically."""
    def resolve(value: Any) -> Path:
        path = Path(_normalise_model_path(value))
        return (path if path.is_absolute() else BASE_DIR / path).resolve()

    return bool(left) and resolve(left) == resolve(right)


def _is_square_partner_of(model_path: Any, square_path: str) -> bool:
    """Whether ``square_path`` takes the close-ups of the widescreen model at
    ``model_path`` (see ``app.model_sizes.square_model_for``)."""
    path = _normalise_model_path(model_path)
    return bool(path) and _same_model_path(square_model_for(BASE_DIR / path), square_path)


def model_paths_in_use(ai_settings: dict[str, Any]) -> list[str]:
    """Paths of the models in use, any of which may be a widescreen one that
    needs its square partner: the default, the enabled face model and every
    camera's own model."""
    from app.camera_models import camera_model_assignment
    from app.config_facades import effective_cameras_config
    paths = [str(ai_settings.get('model_path') or '')]
    if ai_settings.get('face_enabled'):
        paths.append(str(ai_settings.get('face_model_path') or ''))
    paths += [assigned[0] for assigned in map(camera_model_assignment, effective_cameras_config()) if assigned]
    return paths


def _resolution_filename(model_name: str, imgsz: int | str) -> str:
    """Return the stable filename for one model/export resolution."""
    info = YOLO_MODELS[model_name]
    stem = Path(info['onnx']).stem
    return f'{stem}-{model_size(*parse_model_size(imgsz))}.onnx'


def _resolution_path(model_name: str, imgsz: int | str) -> Path:
    return _safe_within_models_dir(_resolution_filename(model_name, imgsz))


def _size_fields(imgsz: int | str) -> dict[str, int]:
    """How installed.json records a size. ``imgsz`` stays a plain number (the
    width) so an older version of the app can still read the file; only a
    widescreen export also has a ``height``."""
    width, height = parse_model_size(imgsz)
    return {'imgsz': width} if width == height else {'imgsz': width, 'height': height}


def variant_size(variant: dict[str, Any], default: int = 640) -> int | str:
    """The export size an installed.json record describes."""
    width = int(variant.get('imgsz') or default)
    return model_size(width, int(variant.get('height') or width))


def _model_variants(model_name: str, installed_meta: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    """Collect installed resolution variants, including legacy flat metadata."""
    info = YOLO_MODELS[model_name]
    meta = installed_meta if installed_meta is not None else _read_installed_models()
    raw = meta.get(model_name, {})
    variants: dict[str, dict[str, Any]] = {}
    stored_variants = raw.get('variants') if isinstance(raw, dict) else None
    if isinstance(stored_variants, dict):
        for key, value in stored_variants.items():
            if isinstance(value, dict):
                variants[str(key)] = dict(value)
    elif isinstance(raw, dict) and raw:
        # Metadata written before resolution-specific artifacts existed. Keep
        # its original fixed filename when that file is still present; older
        # installs may have exported the legacy file at a non-default size.
        try:
            size: Any = variant_size(raw, info.get('input_size', 640))
        except (TypeError, ValueError):
            size = raw.get('imgsz')
        variants[str(size)] = dict(raw)
        if (MODELS_DIR / info['onnx']).is_file():
            variants[str(size)].setdefault('path', _relative_model_path(MODELS_DIR / info['onnx']))

    # Discover files created by an earlier/newer process even if metadata was
    # interrupted. Only the exact model stem and a size suffix are accepted.
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    stem = Path(info['onnx']).stem
    for path in MODELS_DIR.glob(f'{stem}-*.onnx'):
        match = re.fullmatch(re.escape(stem) + r'-(\d+(?:x\d+)?)\.onnx', path.name)
        if match:
            variants.setdefault(match.group(1), _size_fields(match.group(1)))

    # Preserve support for the original fixed filename. A resolution-specific
    # artifact takes precedence for the same size, but the legacy file is never
    # deleted or overwritten by the new flow.
    legacy = MODELS_DIR / info['onnx']
    legacy_size = str(info.get('input_size', 640))
    has_flat_metadata = (
        isinstance(raw, dict)
        and bool(raw)
        and not isinstance(raw.get('variants'), dict)
    )
    legacy_rel = _relative_model_path(legacy) if legacy.is_file() else ''
    legacy_already_represented = any(
        _normalise_model_path(value.get('path')) == legacy_rel
        for value in variants.values()
        if isinstance(value, dict)
    )
    if legacy.is_file() and not has_flat_metadata and not legacy_already_represented:
        variants.setdefault(legacy_size, {'imgsz': int(legacy_size), 'path': legacy_rel})
    for key, value in variants.items():
        value.setdefault('imgsz', _size_fields(key)['imgsz'])
        if value.get('path'):
            value['path'] = _normalise_model_path(value['path'])
        if not value.get('path'):
            size = variant_size(value)
            value['path'] = _relative_model_path(
                legacy if str(size) == legacy_size and legacy.is_file() else _resolution_path(model_name, size)
            )
    # Do not advertise metadata-only artifacts that disappeared or were
    # manually removed. Also reject tampered metadata paths that escape the
    # models directory before they can reach the API/UI.
    models_root = MODELS_DIR.resolve()
    valid_variants: dict[str, dict[str, Any]] = {}
    for key, value in variants.items():
        candidate = (BASE_DIR / _normalise_model_path(value['path'])).resolve()
        if candidate.is_relative_to(models_root) and candidate.is_file():
            valid_variants[key] = value
    return valid_variants


def _safe_within_models_dir(filename: str) -> Path:
    """Resolve ``filename`` against ``MODELS_DIR`` and refuse traversal.

    M4 (round-7) defence-in-depth for any code path that takes a
    user/operator-supplied filename and joins it onto the models directory:

    - Requires a plain basename; absolute paths, separators, and parent
      components are rejected instead of being silently stripped.
    - Rejects empty / dot-only / leading-dot names so a misconfigured
      ``YOLO_MODELS[model_name]['onnx'] = ''`` cannot resolve to MODELS_DIR
      itself and ``.bashrc`` / ``..`` cannot pass through.
    - Confirms the resolved path stays inside ``MODELS_DIR``.

    Raises ``RuntimeError`` on rejection. Download flows map this to a
    generic HTTP 502 response so malformed internal registry data cannot
    become an unhandled server error or leak path details.

    The check is deliberately tighter than ``PurePath.is_relative_to``:
    a filename like ``yolov8n.pt`` resolves inside MODELS_DIR, while
    ``../etc/passwd`` and ``models/yolov8n.pt`` are rejected before
    resolution because they are not plain basenames.
    """
    if not isinstance(filename, str) or not filename.strip():
        raise RuntimeError('Model filename must be a non-empty string.')
    name = filename.strip()
    # Do not normalize away path components: callers of this helper are
    # expected to provide a model filename, not a path. Reject both POSIX and
    # Windows separators so this remains safe if a config is moved between
    # platforms.
    if (
        not name
        or name in {'.', '..'}
        or name.startswith('.')
        or '/' in name
        or '\\' in name
        or Path(name).is_absolute()
        or any(part == '..' for part in Path(name).parts)
    ):
        raise RuntimeError('Model filename must be a non-hidden basename.')
    resolved = (MODELS_DIR / name).resolve()
    if not resolved.is_relative_to(MODELS_DIR.resolve()):
        raise RuntimeError('Model filename resolved outside the models directory.')
    return resolved


def _installed_models_path() -> Path:
    # Use the M4 helper so this function is robust to any future caller
    # that tries to re-use it with a derived / templated name. Today it's
    # only called with the literal ``'installed.json'`` (a basename that
    # trivially passes the check), but routing through the helper keeps
    # the invariant in one place.
    resolved = _safe_within_models_dir('installed.json')
    resolved.parent.mkdir(parents=True, exist_ok=True)
    return resolved


def _read_installed_models() -> dict[str, Any]:
    p = _installed_models_path()
    if p.exists():
        try:
            return json.loads(p.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            # The installed-models registry is the model-install lifecycle's
            # own state: a corrupted/unreadable file belongs in the AI Log
            # next to the download/export records, not the app logger.
            log_ai_diagnostic(
                'ai_model_install',
                f'Failed to read models/installed.json: {exc}',
                severity='warning',
                details={'step': 'registry'},
            )
            return {}
    return {}


def _write_installed_models(data: dict[str, Any]) -> None:
    p = _installed_models_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    # Atomic replace: a crash mid-write would otherwise leave truncated JSON,
    # which ``_read_installed_models`` treats as "no models installed".
    tmp = p.with_name(f'.{p.name}.{os.getpid()}.tmp')
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding='utf-8')
        os.replace(tmp, p)
    finally:
        tmp.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def _installed_package_version(package: str) -> str:
    try:
        return importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        return 'unknown'


def _fetch_ultralytics_version() -> str:
    req = urllib.request.Request(PYPI_ULTRALYTICS_URL, headers={'User-Agent': 'daygle-ai-camera-updater/1.0'})
    with urllib.request.urlopen(req, timeout=10) as response:
        payload = json.loads(response.read())
    version = str(payload.get('info', {}).get('version') or '').strip()
    if not version:
        raise RuntimeError('PyPI ultralytics response did not include a version.')
    return version


def _parse_semver(v: str) -> tuple[int, ...]:
    try:
        return tuple(int(x) for x in v.split('.'))
    except ValueError:
        return (0,)


def _fetch_models_manifest() -> dict[str, Any]:
    """Return remote YOLO export versions from the upstream Ultralytics package.

    The app exports ONNX files from Ultralytics YOLO weights, so the remote
    version that matters for update checks is the latest Ultralytics release,
    not a Daygle-maintained model manifest version.

    The effective version is capped at the locally installed package version:
    if PyPI has a newer release but the local package hasn't been upgraded yet,
    re-exporting the model would produce the same file, so no update is shown.
    """
    remote_version = _fetch_ultralytics_version()
    local_version = _installed_package_version('ultralytics')
    if local_version != 'unknown' and _parse_semver(local_version) < _parse_semver(remote_version):
        effective_version = local_version
    else:
        effective_version = remote_version
    return {'updated_at': None, 'source': 'pypi:ultralytics', 'models': {model_id: {'version': effective_version} for model_id in YOLO_MODELS}}


def _download_weights(
    url: str,
    destination: Path,
    *,
    expected_sha256: str | None = None,
    max_bytes: int = 512 * 1024 * 1024,
) -> None:
    """Fetch a source ``.pt`` weight file from an explicit ``weights_url``.

    Ultralytics auto-resolves its own catalog names (``yolo11n.pt`` etc.) from
    the Ultralytics release assets, but a third-party model -- e.g. a YOLO-face
    weight hosted on another GitHub release -- is not in that asset set, so the
    catalog entry must name a ``weights_url`` and we fetch it here before the
    export subprocess runs ``YOLO(pt_name)``.

    Only ``https`` URLs are accepted (defence against ``file://`` / plaintext
    fetches), the download is size-capped, and the file is written atomically to
    a sibling temp path so a partial transfer can never masquerade as a cached
    weight.

    ``expected_sha256`` is mandatory: a ``.pt`` file is a pickle that the export
    step loads (executes), so a replaced or tampered upstream asset must be
    rejected before it is ever cached.
    """
    if not str(url).lower().startswith('https://'):
        raise RuntimeError(f'weights_url must be an https URL, got: {url!r}')
    if not expected_sha256:
        raise RuntimeError(f'weights_url {url} has no pinned weights_sha256; refusing to download it.')
    destination.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={'User-Agent': 'daygle-ai-camera-updater/1.0'})
    tmp = destination.with_suffix(destination.suffix + f'.download-{os.getpid()}')
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            total = 0
            with tmp.open('wb') as handle:
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError(
                            f'weights download exceeded the {max_bytes} byte cap for {url}.'
                        )
                    handle.write(chunk)
        if tmp.stat().st_size <= 0:
            raise RuntimeError(f'weights download from {url} was empty.')
        actual = _sha256_file(tmp)
        if actual != str(expected_sha256).lower():
            raise RuntimeError(
                f'weights download from {url} failed its integrity check '
                f'(sha256 {actual}, expected {expected_sha256}).'
            )
        tmp.replace(destination)
        log_ai_diagnostic(
            'ai_model_install',
            f'Downloaded {destination.name} ({total} bytes) from {url}; sha256 verified.',
            details={'step': 'download', 'url': url, 'file': destination.name,
                     'size_bytes': total, 'sha256': actual},
        )
    except Exception as exc:
        log_ai_diagnostic(
            'ai_model_install',
            f'Weight download failed: {exc}',
            severity='error',
            details={'step': 'download', 'url': url, 'file': destination.name, 'error': str(exc)},
        )
        raise
    finally:
        tmp.unlink(missing_ok=True)


# (path, mtime_ns, size) -> parsed export info. Parsing an ONNX file costs a
# full protobuf load, so each file is read once per on-disk version.
_export_info_cache: dict[tuple[str, int, int], dict[str, Any] | None] = {}


def model_export_info(path: Path) -> dict[str, Any] | None:
    """Return how an installed ONNX model was exported, read from the file.

    Ultralytics records its export args (``quantize``, ``simplify``,
    ``opset`` ...) and its own version in the ONNX metadata, so this reflects
    what the file actually is -- including a fp16 request that exported as
    fp32, or a simplify that was skipped -- not what was asked for. Keys:
    ``precision`` ('fp32' | 'fp16' | 'int8'), ``simplified`` (bool, or None
    when the file does not record it), ``opset`` (int or None) and
    ``ultralytics_version`` (str or None). Returns None when the file cannot
    be read or the ``onnx`` package is unavailable.
    """
    import ast

    try:
        stat = path.stat()
    except OSError:
        return None
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if key in _export_info_cache:
        return _export_info_cache[key]
    info: dict[str, Any] | None = None
    try:
        import onnx  # type: ignore[import-untyped]

        model = onnx.load(str(path), load_external_data=False)
        meta = {prop.key: prop.value for prop in model.metadata_props}
        try:
            args = ast.literal_eval(meta['args']) if meta.get('args') else {}
        except (ValueError, SyntaxError):
            args = {}
        if not isinstance(args, dict):
            args = {}
        quantize = args.get('quantize')
        input_fp16 = any(
            graph_input.type.tensor_type.elem_type == onnx.TensorProto.FLOAT16
            for graph_input in model.graph.input
        )
        # ``half`` covers files exported before Ultralytics 8.4.172 renamed it.
        if str(quantize) == '16' or input_fp16 or args.get('half') is True:
            precision = 'fp16'
        elif str(quantize) == '8' or args.get('int8') is True:
            precision = 'int8'
        else:
            precision = 'fp32'
        simplified = args.get('simplify')
        opset = next(
            (int(entry.version) for entry in model.opset_import if entry.domain in ('', 'ai.onnx')),
            None,
        )
        info = {
            'precision': precision,
            'simplified': simplified if isinstance(simplified, bool) else None,
            'opset': opset,
            'ultralytics_version': meta.get('version') or None,
        }
    except Exception as exc:  # noqa: BLE001 - export info is optional display data
        logger.debug('Could not read export info from %s: %s', path, exc)
        info = None
    # Drop stale entries for the same path so re-exports don't accumulate.
    for stale in [cached for cached in _export_info_cache if cached[0] == key[0]]:
        del _export_info_cache[stale]
    _export_info_cache[key] = info
    return info


def export_yolo_onnx(model_name: str, destination: Path, imgsz: int | str = 640, precision: str = 'fp32', device: str = 'auto') -> int:
    if model_name not in YOLO_MODELS:
        raise ValueError(f"Unknown model '{model_name}'. Available: {', '.join(YOLO_MODELS)}")
    info = YOLO_MODELS[model_name]
    pt_name = info['pt']
    nms_free = info.get('nms_free', False)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Pre-fetch third-party source weights that Ultralytics cannot resolve by
    # name (e.g. face models hosted outside the Ultralytics asset set). Once the
    # ``.pt`` is cached in ``models/`` the export subprocess below reuses it
    # exactly like an Ultralytics-hosted weight; catalog entries without a
    # ``weights_url`` (all the built-in COCO models) skip this entirely.
    weights_url = info.get('weights_url')
    if weights_url:
        cached_source = MODELS_DIR / pt_name
        expected_sha256 = info.get('weights_sha256')
        if not expected_sha256:
            raise RuntimeError(f'weights_url {weights_url} has no pinned weights_sha256; refusing to use it.')
        if cached_source.is_file() and _sha256_file(cached_source) != str(expected_sha256).lower():
            # A cached copy from before the hash was pinned (or one altered on
            # disk) is not trusted: discard it and fetch a verified one.
            log_ai_diagnostic(
                'ai_model_install',
                f'Cached weights {cached_source.name} failed their integrity check; re-downloading.',
                severity='warning',
                details={'step': 'integrity', 'file': cached_source.name},
            )
            cached_source.unlink(missing_ok=True)
        if not cached_source.is_file():
            _download_weights(str(weights_url), cached_source, expected_sha256=expected_sha256)
    # Pass the weights name and image size as argv rather than interpolating
    # into the ``python -c`` source.  Defence-in-depth against injection.
    #
    # YOLO26 models need nms=False for NMS-free export;
    # YOLOv8/YOLO11 models use nms=None (standard export, NMS at runtime).
    # ``simplify=True`` is set when onnxslim is importable (``simplify=False``
    # otherwise) so the graph-slimming pass runs without ever triggering an
    # Ultralytics auto-install or breaking the export on minimal installs.
    # ``opset=13`` unlocks the newer ORT graph-fusion passes (the default
    # Ultralytics picks is often ``opset=12`` which skips some fusions that
    # matter on the per-camera hot path).
    # ``precision='fp16'`` emits ``quantize=16`` only when the host has
    # onnxruntime-gpu -- on CPU-only deployments it silently drops so the
    # export still succeeds. INT8 is NOT honored here; it's a runtime
    #    concern handled by ``app.quantization.quantize_int8``.
    export_kwargs = _export_kwargs(nms_free, precision=precision, device=device)
    cached_weights = MODELS_DIR / pt_name
    export_script = (
        "import sys\n"
        "from ultralytics import YOLO\n"
        # Ultralytics takes [height, width]; a square size stays one number.
        "size = [int(side) for side in sys.argv[2].split('x')][::-1]\n"
        f"YOLO(sys.argv[1]).export({export_kwargs}, imgsz=size[0] if len(size) == 1 else size)\n"
    )
    # Every export runs separately from the installed artifact. Validate the
    # new file before replacing an existing model, even for legacy filenames.
    temporary_export_dir = tempfile.TemporaryDirectory(prefix='daygle-onnx-', dir=str(destination.parent))
    export_dir = Path(temporary_export_dir.name)
    try:
        if cached_weights.is_file():
            shutil.copy2(cached_weights, export_dir / pt_name)
        command = [sys.executable, '-c', export_script, pt_name, str(imgsz)]
        result = subprocess.run(command, cwd=export_dir, capture_output=True, text=True, timeout=600, check=False)
        if result.returncode != 0:
            details = (result.stderr or result.stdout or '').strip()
            raise RuntimeError(details or f'Ultralytics export exited with status {result.returncode}.')
        exported = export_dir / info['onnx']
        if not exported.is_file():
            details = (result.stderr or result.stdout or '').strip()
            raise RuntimeError(details or f'Ultralytics export did not create {destination.name}.')
        exported_bytes = exported.stat().st_size
        if exported_bytes <= 0:
            raise RuntimeError('Exported model file is empty.')
        exported.replace(destination)
        log_ai_diagnostic(
            'ai_model_install',
            f'Exported {model_name} ONNX to {destination.name} ({exported_bytes} bytes) '
            f'at imgsz={imgsz}, precision={precision}, device={device}.',
            details={'step': 'export', 'model': model_name, 'imgsz': imgsz,
                     'precision': precision, 'device': device, 'nms_free': nms_free,
                     'file': destination.name, 'size_bytes': exported_bytes},
        )
        return exported_bytes
    except Exception as exc:
        log_ai_diagnostic(
            'ai_model_install',
            f'ONNX export of {model_name} failed: {exc}',
            severity='error',
            details={'step': 'export', 'model': model_name, 'imgsz': imgsz,
                     'precision': precision, 'device': device, 'error': str(exc)},
        )
        raise
    finally:
        try:
            # Preserve Ultralytics' downloaded built-in weights for reuse.
            downloaded_weights = export_dir / pt_name
            if not weights_url and downloaded_weights.is_file() and not cached_weights.is_file():
                cached_weights.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(downloaded_weights, cached_weights)
                log_ai_diagnostic(
                    'ai_model_install',
                    f'Ultralytics downloaded {pt_name} into the export sandbox; cached it for reuse.',
                    details={'step': 'download', 'file': pt_name, 'via': 'ultralytics'},
                )
        finally:
            temporary_export_dir.cleanup()


def _validated_size(imgsz: Any) -> int | str:
    """The canonical export size, or a 400 for one that cannot be exported."""
    try:
        sides = parse_model_size(imgsz)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail='imgsz must be an integer, or WIDTHxHEIGHT for a widescreen model.',
        ) from exc
    if not all(MIN_MODEL_SIDE <= side <= MAX_MODEL_SIDE for side in sides):
        raise HTTPException(status_code=400, detail=f'imgsz must be between {MIN_MODEL_SIDE} and {MAX_MODEL_SIDE}.')
    return model_size(*sides)


def delete_model(model_name: str, imgsz: int | str | None = None) -> dict[str, Any]:
    """Delete an installed ONNX model file and its metadata.

    Safety checks:
    - Model must be in YOLO_MODELS whitelist
    - Model must be currently installed (ONNX file exists)
    - Model must NOT be the active model (in use by detector)

    Returns a dict with deletion status and updated model list.
    Raises HTTPException on validation errors.
    """
    if model_name not in YOLO_MODELS:
        raise HTTPException(status_code=400, detail=f"Unknown model '{model_name}'.")

    info = YOLO_MODELS[model_name]
    installed_meta = _read_installed_models()
    variants = _model_variants(model_name, installed_meta)
    if imgsz is not None:
        imgsz = _validated_size(imgsz)
    if imgsz is None:
        if len(variants) > 1:
            raise HTTPException(status_code=400, detail=f"Specify a resolution when deleting '{model_name}'.")
        if variants:
            imgsz = variant_size(next(iter(variants.values())), info.get('input_size', 640))
        else:
            imgsz = int(info.get('input_size', 640))
    try:
        variant = variants.get(str(imgsz), {})
        stored_path = variant.get('path') if isinstance(variant, dict) else None
        if isinstance(stored_path, str) and stored_path.strip():
            candidate = (BASE_DIR / _normalise_model_path(stored_path)).resolve()
            models_root = MODELS_DIR.resolve()
            if candidate.is_relative_to(models_root):
                onnx_path = candidate
            else:
                raise RuntimeError('Stored model variant path is outside the models directory.')
        else:
            onnx_path = _resolution_path(model_name, imgsz)
        legacy_path = _safe_within_models_dir(info['onnx'])
        if not onnx_path.exists() and imgsz == int(info.get('input_size', 640)) and legacy_path.exists():
            onnx_path = legacy_path
    except RuntimeError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Model path is invalid for {info['label']}.",
        ) from exc

    if not onnx_path.exists():
        raise HTTPException(status_code=404, detail=f"Model '{model_name}' is not installed.")

    # Check if this model is currently active
    ai_settings = effective_ai_config()
    active_path = str(ai_settings.get('model_path') or '')
    rel_path = _relative_model_path(onnx_path)
    if _same_model_path(active_path, rel_path):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete '{model_name}' because it is the active model. Switch to another model first."
        )
    # Also protect the secondary face model while it is enabled and in use.
    if (
        ai_settings.get('face_enabled')
        and _same_model_path(str(ai_settings.get('face_model_path') or ''), rel_path)
    ):
        raise HTTPException(
            status_code=400,
            detail=f"Cannot delete '{model_name}' because it is the active face detection model. Disable face detection or choose another face model first."
        )

    # Also protect models assigned to a camera as its per-camera detector
    # (app/camera_models.py): deleting the file would silently break that
    # camera's object detection on the next cycle.
    from app.camera_models import camera_model_assignment
    from app.config_facades import effective_cameras_config
    assigned_cameras = []
    for _camera in effective_cameras_config():
        _assignment = camera_model_assignment(_camera)
        if _assignment and _same_model_path(_assignment[0], rel_path):
            assigned_cameras.append(str(_camera.get('id') or ''))
    if assigned_cameras:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot delete '{model_name}' because it is assigned to camera(s): "
                f"{', '.join(assigned_cameras)}. Unassign the model on Models > Camera Models (/models/cameras) first."
            ),
        )

    # And the square model a widescreen one in use sends its close-ups to:
    # without it, those silently lose detail on the next reload.
    if any(_is_square_partner_of(path, rel_path) for path in model_paths_in_use(ai_settings)):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Cannot delete '{model_name}' at {model_size_label(imgsz)} because the widescreen model in use "
                'runs its close-ups on it. Switch to another model first.'
            ),
        )

    # Delete the source together with its INT8 cache under the same advisory
    # lock used by quantization. This prevents a concurrent worker from
    # publishing a cache for a model that is being deleted.
    #
    # Also remove the sibling INT8 quantization cache (``*.int8.onnx``) if one
    # was produced for this model, so precision=int8 deployments don't leave an
    # orphaned quantized copy behind after the source model is deleted.
    had_int8_cache = False
    try:
        from app.quantization import (
            _int8_cache_metadata_path,
            _int8_process_lock,
            int8_cache_path,
        )
        int8_path = int8_cache_path(onnx_path)
        had_int8_cache = int8_path.exists() or _int8_cache_metadata_path(onnx_path).exists()
        with _int8_process_lock(int8_path):
            # Remove derived artifacts first. If a later source unlink fails,
            # the model remains usable and no stale INT8 artifact can be
            # mistaken for a complete deployment.
            int8_path.unlink(missing_ok=True)
            _int8_cache_metadata_path(onnx_path).unlink(missing_ok=True)
            onnx_path.unlink(missing_ok=True)
    except Exception as exc:  # pragma: no cover - lock/filesystem failure is environment-specific
        # Never report success when the source could not be deleted. Leaving
        # the model intact is safer than a partial deletion with an orphaned
        # cache that can later be mistaken for a complete deployment.
        log_ai_diagnostic(
            'ai_model_install',
            f'Deletion of {info["label"]} failed: {exc}',
            severity='error',
            details={'step': 'delete', 'model': model_name, 'imgsz': imgsz,
                     'file': rel_path, 'error': str(exc)},
        )
        raise HTTPException(
            status_code=503,
            detail=f"Could not safely delete '{info['label']}'. Retry after the model is no longer in use.",
        ) from exc

    # Remove only this resolution's metadata. Other model resolutions remain
    # installed and available for switching.
    with _installed_models_lock:
        installed_meta = _read_installed_models()
        raw = installed_meta.get(model_name, {})
        stored = raw.get('variants') if isinstance(raw, dict) else None
        if isinstance(stored, dict):
            stored.pop(str(imgsz), None)
            if stored:
                # Keep the flat summary pointed at a real remaining variant;
                # otherwise a later update with no explicit resolution would
                # target the variant just deleted.
                _remaining_key, remaining = max(
                    stored.items(),
                    key=lambda item: math.prod(parse_model_size(variant_size(item[1]))),
                )
                raw['variants'] = stored
                raw.pop('height', None)
                for field in ('version', 'installed_at', 'sha256', 'imgsz', 'height', 'path'):
                    if field in remaining:
                        raw[field] = remaining[field]
                installed_meta[model_name] = raw
            else:
                installed_meta.pop(model_name, None)
        elif model_name in installed_meta:
            installed_meta.pop(model_name, None)
        _write_installed_models(installed_meta)

    # Any cached per-camera detector running this file must go with it
    # (app/camera_models.py), or a later assignment would reuse a session
    # whose backing file no longer exists.
    from app.camera_models import evict_camera_model_cache
    evict_camera_model_cache(rel_path)

    log_ai_diagnostic(
        'ai_model_install',
        f'Deleted {info["label"]} ONNX model {rel_path} (variant imgsz={imgsz}).',
        details={'step': 'delete', 'model': model_name, 'imgsz': imgsz,
                 'file': rel_path, 'int8_cache_removed': had_int8_cache},
    )

    return {
        'ok': True,
        'message': f"Deleted {info['label']} model.",
        'deleted': model_name,
        'deleted_path': rel_path,
    }


# No model is fetched at first start, by design. A clean install starts with
# an empty ``models/`` directory and object detection OFF until an admin
# installs a model from the Object Models tab; the Status tab says so and
# links straight there. The alternative - silently exporting a default on
# startup - made three invisible choices at once (which model, a network
# fetch on hosts that may be air-gapped, and a ~10 MB export competing with
# the ffmpeg workers for CPU) and could not tell the operator it had
# happened. ``_DEFAULT_MODEL`` survives as the model the UI recommends and
# as the fallback path the legacy-face repair below installs.


def _do_download_model(model_name: str, switch_active: bool = True, imgsz: int | str = 640, configure_face: bool = False) -> dict[str, Any]:
    if model_name not in YOLO_MODELS:
        raise HTTPException(status_code=400, detail=f"Unknown model '{model_name}'. Available: {', '.join(YOLO_MODELS)}")
    info = YOLO_MODELS[model_name]
    imgsz = _validated_size(imgsz)
    # Route the resolution-specific destination through the strict basename
    # canonicaliser. The legacy fixed filename remains untouched.
    try:
        destination = _resolution_path(model_name, imgsz)
    except RuntimeError as exc:
        raise HTTPException(status_code=500, detail=f"Model export destination is invalid for {info['label']}.") from exc
    # Route the registry filename through the strict basename
    # canonicaliser so a malformed entry cannot become an export destination
    # outside the models directory. Rejections are mapped to a generic 502
    # below rather than exposing internal path details.
    # Honour the active ``precision`` / ``device`` so re-downloading a model
    # reuses the user's chosen export knobs. INT8 is intentionally excluded
    # from this path -- Ultralytics export can't satisfy it without
    # calibration data; INT8 is handled at detector load time by
    # ``app.quantization.quantize_int8``.
    ai_settings_for_export = effective_ai_config()
    precision = str(ai_settings_for_export.get('precision', 'fp32') or 'fp32').strip().lower()
    if precision not in ('fp32', 'fp16'):
        precision = 'fp32'
    device = str(ai_settings_for_export.get('device', 'auto') or 'auto').strip().lower()
    try:
        with _model_export_lock:
            exported_bytes = export_yolo_onnx(
                model_name,
                destination,
                imgsz=imgsz,
                precision=precision,
                device=device,
            )
    except ModuleNotFoundError as exc:
        # ``torch.onnx._internal.exporter._core`` imports ``onnxscript`` at
        # module-load time (and ``onnx`` itself does not pull it in), so a
        # missing install surfaces as ``ModuleNotFoundError: No module named
        # 'onnxscript'`` rather than a generic ``RuntimeError``. Surface the
        # exact missing module + a copy-pasteable install command so the
        # operator can fix it without reading tracebacks.
        #
        # Status code: 503 (Service Unavailable) is the right HTTP
        # semantic for "we are missing a dependency in our own venv";
        # 502 (Bad Gateway) implies an upstream/downstream issue that is
        # not the case here. Tests that already wired against 502 should
        # be updated to match the new status (round-9 + audit-finding-2
        # contract: missing-pkg-in-local-venv == 503).
        missing = getattr(exc, 'name', None) or 'the missing module'
        raise HTTPException(
            status_code=503,
            detail=(
                f"Failed to export {info['label']} ONNX model: missing Python "
                f"dependency `{missing}`. Install export dependencies with "
                f"`pip install onnx onnxscript ultralytics`, then retry. "
                f"Details: {exc}"
            ),
        ) from exc
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
        raise HTTPException(status_code=500, detail=f"Failed to export {info['label']} ONNX model. Install export dependencies with `pip install ultralytics onnx`, then retry. Details: {exc}") from exc
    installed_version = _installed_package_version('ultralytics')
    with _installed_models_lock:
        installed_meta = _read_installed_models()
        existing_variants = _model_variants(model_name, installed_meta)
        variants = {key: dict(value) for key, value in existing_variants.items()}
        variants[str(imgsz)] = {
            'version': installed_version,
            'installed_at': utc_now(),
            'sha256': _sha256_file(destination),
            **_size_fields(imgsz),
            'path': _relative_model_path(destination),
        }
        installed_meta[model_name] = {
            'version': installed_version,
            'installed_at': variants[str(imgsz)]['installed_at'],
            'sha256': variants[str(imgsz)]['sha256'],
            **_size_fields(imgsz),
            'path': _relative_model_path(destination),
            'variants': variants,
        }
        _write_installed_models(installed_meta)
    invalidate_ai_status_cache()
    ai_settings = effective_ai_config()
    rel_path = _relative_model_path(destination)
    # A re-export rewrites the file behind the SAME path, and per-camera
    # detectors are cached per path (app/camera_models.py). Without evicting
    # here, a camera assigned to this model keeps running the previous weights
    # in memory until a global reload or a restart -- the update would silently
    # not take effect. Dropping the cached reference is safe: a cycle already
    # running holds its own reference and finishes on the session it started.
    from app.camera_models import evict_camera_model_cache
    evict_camera_model_cache(rel_path)
    # Face-family downloads never take over the PRIMARY object-detector slot:
    # they are wired into the secondary face pass instead (face_model_path),
    # leaving the active COCO/object model untouched. They must also NOT flip
    # the pass on or off: pointing the pass at a model and enabling it are
    # separate decisions. ``ai_settings`` already carries the persisted
    # ``face_enabled`` value (re-coerced by ``validate_ai_settings``), so a
    # download/update keeps the operator's choice -- downloading a model while
    # the pass is disabled leaves it disabled, and an already-enabled pass
    # starts using the fresh file. Operators turn Face Detection on explicitly
    # via AI Settings or the "Use" action on an installed face card.
    if configure_face:
        updated = validate_ai_settings({
            **ai_settings,
            'face_model_path': rel_path,
        })
        _state.database.set_setting('ai', updated, utc_now())
        rebuild_face_detector = getattr(_state, 'rebuild_face_detector', None)
        reloaded = False
        error = None
        if callable(rebuild_face_detector):
            rebuild_face_detector(updated)
            reloaded = True
        face_is_enabled = bool(updated.get('face_enabled'))
        message = (
            f"Exported {info['label']} ONNX to {rel_path} and set it as the Face Detection model."
            if face_is_enabled
            else f"Exported {info['label']} ONNX to {rel_path}. Enable Face Detection in AI Settings to use it."
        )
        return {'ok': True, 'message': message, 'model_path': rel_path, 'bytes': exported_bytes, 'reload_succeeded': reloaded, 'reload_error': error, 'status': detector_status(updated)}
    is_active = _same_model_path(ai_settings.get('model_path'), rel_path)
    if switch_active or is_active:
        # Persist the resolution actually used for this export. The model
        # endpoint allows an operator-selected ``imgsz``; using the catalog's
        # nominal size here made dynamic-input models run at a different
        # resolution than the one just exported until the next reload.
        model_overrides: dict[str, Any] = {'model_path': rel_path, 'input_size': parse_model_size(imgsz)[0]}
        # Bind the model's labels file and pose/keypoint head to the active
        # AI settings so a non-COCO model (e.g. a face detector shipping
        # ``models/face.names`` + a 5-point landmark head) is usable straight
        # after download without hand-editing settings. Both keys are written
        # unconditionally -- from the catalog entry when present, otherwise the
        # COCO defaults -- so switching *back* from a face model to a plain COCO
        # model also resets the labels file and clears the keypoint count.
        model_overrides['labels_path'] = info.get('labels', 'models/coco.names')
        model_overrides['keypoint_count'] = int(info.get('keypoint_count', 0) or 0)
        updated = validate_ai_settings({**ai_settings, **model_overrides})
        _state.database.set_setting('ai', updated, utc_now())
        reloaded, error = _state.reload_detector(updated)
    else:
        updated = ai_settings
        reloaded = False
        error = None
        # The running widescreen model holds its square partner's session, so a
        # new or re-exported partner needs a reload to take effect.
        if _is_square_partner_of(ai_settings.get('model_path'), rel_path):
            reloaded, error = _state.reload_detector(ai_settings)
    # Say plainly which of the three things happened, so the operator is never
    # left guessing whether the running detector changed:
    #   * switch_active -> installed AND made the default (legacy-face
    #     repair, and any future internal caller that asks for it),
    #   * is_active     -> re-exported the model already running as default,
    #   * neither       -> installed only; the default model is untouched.
    if switch_active and not is_active:
        message = f"Exported {info['label']} ONNX to {rel_path} and set it as the default model."
    elif is_active:
        message = f"Re-exported {info['label']} ONNX to {rel_path}; it stays the default model."
    else:
        message = (
            f"Installed {info['label']} ONNX to {rel_path}. It is not the default model - "
            "use Use to switch to it, or assign it to a camera on Camera Models."
        )
    if isinstance(imgsz, str) and square_model_for(destination) is None:
        message += ' Install a square size of it too, so close-ups keep their detail.'
    return {'ok': True, 'message': message, 'model_path': rel_path, 'bytes': exported_bytes, 'reload_succeeded': reloaded, 'reload_error': error, 'status': detector_status(updated)}
