"""Label files and project-relative paths for the ONNX detector.

Extracted from ``app/detector.py``. Models and label files are configured with
paths relative to the application root, so they are resolved against it and not
against the process working directory. The caller imports the names back, so
``app.detector.load_labels`` (imported by ``app.ai_settings`` and the utility
router) keeps working.
"""
from __future__ import annotations

from pathlib import Path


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
