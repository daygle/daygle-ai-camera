"""Readings of the AI config dict and of ONNX model metadata.

Extracted from ``app/detector.py``. Every reader here accepts a missing or
malformed value, so a hand-edited config cannot break detector construction.
The caller imports the names back, so ``app.detector._export_quantize_scheme``
and the rest keep working for the detector's own calls and for tests.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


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
