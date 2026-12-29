"""Export sizes of the YOLO models: square (``640``) and widescreen (``640x384``).

A 16:9 camera picture is letterboxed into the model's input, so on a square
640x640 model 44% of the pixels the GPU works through are grey padding. A
widescreen export drops the padding: 640x384 shows a 16:9 picture at exactly
the same scale with 40% fewer pixels.

Close-ups (Motion-Region Boost, Second Look) are cut around the subject and can
be tall or square, and those would come out smaller on a widescreen input. So a
widescreen model is paired with an installed square export of the same model
(:func:`square_model_for`), and the detector sends each picture to whichever
shows it larger (``OnnxYoloDetector._run_inference``).

A size is written canonically as an ``int`` for a square export and as
``'WIDTHxHEIGHT'`` otherwise; ``str(size)`` is the suffix of the model's file
name and its key in ``models/installed.json``.

No app imports, so the detector and the model library can both use it.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

MIN_MODEL_SIDE = 32
MAX_MODEL_SIDE = 1280

_WIDE_SIZE_RE = re.compile(r'([0-9]{2,4})[x×]([0-9]{2,4})', re.IGNORECASE)
# ``yolo11n-640.onnx``, ``yolo11n_640.onnx`` and ``yolo11n-640x384.onnx``.
_NAME_SUFFIX_RE = re.compile(r'[-_]([0-9]{2,4}x[0-9]{2,4}|[0-9]{3,4})$')


def parse_model_size(value: Any) -> tuple[int, int]:
    """``(width, height)`` of ``640``, ``'640'`` or ``'640x384'``.

    Raises ``ValueError`` for anything else."""
    if isinstance(value, str):
        match = _WIDE_SIZE_RE.fullmatch(value.strip())
        if match:
            return int(match.group(1)), int(match.group(2))
    try:
        side = int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f'Not a model size: {value!r}') from exc
    return side, side


def model_size(width: int, height: int) -> int | str:
    """The canonical form of a size."""
    return int(width) if int(width) == int(height) else f'{int(width)}x{int(height)}'


def exportable_model_size(value: Any) -> int | str:
    """``value`` clamped to the supported range and rounded to the multiple of
    32 a YOLO model needs on both sides. Raises ``ValueError`` like
    :func:`parse_model_size`."""
    width, height = (
        ((max(MIN_MODEL_SIDE, min(MAX_MODEL_SIDE, side)) + 16) // 32) * 32
        for side in parse_model_size(value)
    )
    return model_size(width, height)


def model_size_label(size: int | str) -> str:
    width, height = parse_model_size(size)
    return f'{width}×{height}'


def split_model_name(model_path: Any) -> tuple[str, int | str | None]:
    """``('yolo11n', '640x384')`` for ``models/yolo11n-640x384.onnx``; the size
    is ``None`` when the file name carries none."""
    name = Path(str(model_path or '').replace('\\', '/')).name
    stem = name[:-5] if name.lower().endswith('.onnx') else name
    match = _NAME_SUFFIX_RE.search(stem)
    if match is None:
        return stem, None
    return stem[:match.start()], model_size(*parse_model_size(match.group(1)))


def square_model_for(model_path: str | Path) -> Path | None:
    """The installed square export that takes a widescreen model's close-ups.

    The one as wide as the widescreen model when there is one, so a crop is
    shown at the scale it had before the switch; else the one with the nearest
    number of pixels, else the original file without a size in its name.
    ``None`` when ``model_path`` is not a widescreen export or no square one is
    installed."""
    path = Path(model_path)
    base, size = split_model_name(path)
    if not isinstance(size, str):
        return None
    width, height = parse_model_size(size)
    squares: dict[int, Path] = {}
    try:
        for candidate in sorted(path.parent.glob('*.onnx')):
            candidate_base, side = split_model_name(candidate)
            if candidate_base == base and isinstance(side, int) and candidate.is_file():
                squares.setdefault(side, candidate)
        if squares:
            return squares.get(width) or squares[min(squares, key=lambda side: abs(side * side - width * height))]
        unsized = path.parent / f'{base}.onnx'
        return unsized if unsized.is_file() else None
    except OSError:
        return None
