"""Load the CUDA libraries installed beside ONNX Runtime.

The installer puts CUDA and cuDNN in the virtual environment as pip wheels
(requirements-gpu.txt), where the system loader does not look. ONNX Runtime
1.21+ can load them from there; without that, a session asked to run on the GPU
quietly runs on the CPU. The older release used for Pascal cards cannot, so its
libraries are registered with ld.so (docs/tesla-p4-gpu-setup.md).
"""
from __future__ import annotations

import contextlib
import io
import logging
import threading
from typing import Any

logger = logging.getLogger('daygle.ai.detection')

_lock = threading.Lock()
_loaded = False


def load_cuda_libraries(ort: Any) -> None:
    """Call before creating a CUDA session; does its work once per process."""
    global _loaded
    preload = getattr(ort, 'preload_dlls', None)
    if preload is None:
        return
    with _lock:
        if _loaded:
            return
        _loaded = True
        # It prints what it could not load. That is only a hint: the session
        # reports the actual failure, so keep it out of the service log.
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                preload()
        except Exception as exc:  # noqa: BLE001 - the session falls back to the CPU and says so
            logger.debug('Could not preload the CUDA libraries: %s', exc)
        if output.getvalue().strip():
            logger.debug('CUDA library preload: %s', output.getvalue().strip())
