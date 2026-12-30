"""Guard dependency/install conventions against configuration drift."""

from __future__ import annotations

from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def test_optional_model_simplifier_is_not_installed_on_every_server():
    """The exporter must keep its optional simplifier out of the base install."""
    installer = _read("scripts/install_debian.sh")
    model_management = _read("app/model_management.py")
    readme = _read("README.md")

    assert "onnxslim" not in installer
    assert "_onnxslim_available" in model_management
    assert "pip install --no-cache-dir onnxslim" in readme


def test_dependency_variants_keep_cpu_and_gpu_onnx_runtime_exclusive():
    """The installer must select one ONNX Runtime wheel, never both."""
    installer = _read("scripts/install_python_deps.sh")

    # The OTHER variant is removed before installing the selected one (the
    # selected one is upgraded in place, so a failed install cannot leave the
    # app without any ONNX Runtime).
    assert "pip uninstall -y onnxruntime >" in installer
    assert "pip uninstall -y onnxruntime-gpu >" in installer
    assert "DAYGLE_ONNXRUNTIME_VARIANT" in installer
    assert "onnxruntime-gpu" in installer
    assert "onnxruntime>=1.20.1,<1.21" in _read("requirements.txt")


def test_cuda_dependencies_are_kept_out_of_generic_requirements():
    """CUDA libraries are installed only on servers with an NVIDIA card."""
    requirements = _read("requirements.txt")
    pascal_requirements = _read("requirements-gpu-pascal.txt")

    assert "nvidia-cuda-runtime-cu12" not in requirements
    assert "nvidia-cudnn-cu12" not in requirements
    assert "nvidia-cuda-runtime-cu12==12.4.127" in pascal_requirements
    assert "nvidia-cudnn-cu12==9.1.0.70" in pascal_requirements
    # The same libraries for newer cards, plus the one newer cuFFT links to.
    names = {line.split("==")[0] for line in pascal_requirements.splitlines() if line.startswith("nvidia-")}
    standard = {line.split("==")[0] for line in _read("requirements-gpu.txt").splitlines() if line.startswith("nvidia-")}
    assert standard == names | {"nvidia-nvjitlink-cu12"}


def test_cpu_lock_matches_requirements():
    """CPU installs use the lock, everything else ``requirements.txt``. A bump
    of one without the other makes them run different versions, so a direct
    dependency change must regenerate the lock (scripts/lock_python_deps.sh)."""
    def requirements(name: str) -> list[Requirement]:
        lines = (line.split(" #")[0].rstrip("\\ ") for line in _read(name).splitlines())
        return [Requirement(line) for line in lines if line and not line.startswith(("#", " ", "-"))]

    locked = {
        canonicalize_name(item.name): next(iter(item.specifier)).version
        for item in requirements("requirements.cpu.lock.txt")
    }
    stale = [
        f"{item} (locked: {locked.get(canonicalize_name(item.name))})"
        for item in requirements("requirements.txt")
        if not item.specifier.contains(locked.get(canonicalize_name(item.name), "0"), prereleases=True)
    ]
    assert not stale
