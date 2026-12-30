"""install_python_deps.sh installs the CUDA libraries that suit the GPU, and
keeps them intact across updates.

Regression for a real outage: an update pulled torch 2.13, whose
nvidia-cudnn-cu13 wheel wrote libcudnn.so.9 into the same nvidia/cudnn/lib
directory as the pinned nvidia-cudnn-cu12 9.1.0.70. pip still reported 9.1
installed, but the Tesla P4 now loaded a CUDA 13 cuDNN without sm_61 kernels
and every detection failed with CUDNN_STATUS_EXECUTION_FAILED_CUDART.

These tests run the real script with a wrapper ``python`` whose ``-c`` code is
executed by the real interpreter against a fake site-packages, so the RECORD
hash check itself is exercised; ``-m pip`` calls are only logged.
"""
from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_DIR = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash") or "bash"
PIN = "nvidia-cudnn-cu12==9.1.0.70"
STANDARD_PIN = "nvidia-cudnn-cu12==9.10.2.21"
RTX_2060_SUPER = "7.5"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell harness")


def _record_hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


@pytest.fixture
def harness(tmp_path):
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True)
    shutil.copy(REPO_DIR / "scripts" / "install_python_deps.sh", app / "scripts" / "install_python_deps.sh")
    (app / "requirements.txt").write_text("fastapi\n", encoding="utf-8")
    (app / "requirements-gpu-pascal.txt").write_text(f"# pins\n{PIN}\ntzdata>=2024.1\n", encoding="utf-8")
    (app / "requirements-gpu.txt").write_text(f"# pins\n{STANDARD_PIN}\n", encoding="utf-8")
    ort_requirement = tmp_path / "ort.txt"

    site = tmp_path / "site"
    lib = site / "nvidia" / "cudnn" / "lib"
    lib.mkdir(parents=True)
    (site / "nvidia" / "cu13" / "lib").mkdir(parents=True)
    pascal_build = b"cudnn 9.1 with sm_61 kernels"
    (lib / "libcudnn.so.9").write_bytes(pascal_build)
    dist_info = site / "nvidia_cudnn_cu12-9.1.0.70.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text("Metadata-Version: 2.1\nName: nvidia-cudnn-cu12\nVersion: 9.1.0.70\n", encoding="utf-8")
    (dist_info / "RECORD").write_text(
        f"nvidia/cudnn/lib/libcudnn.so.9,{_record_hash(pascal_build)},{len(pascal_build)}\n"
        "nvidia_cudnn_cu12-9.1.0.70.dist-info/METADATA,,\n",
        encoding="utf-8",
    )

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pip_log = tmp_path / "pip.log"
    fake_python = bin_dir / "python"
    fake_python.write_text(
        f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "${{1:-}}" == "-c" ]]; then
  case "$2" in
    *sysconfig*) echo "{site}"; exit 0 ;;
    *onnxruntime*) exit 0 ;;
  esac
  # -S: only the fake packages, not those of the environment running the tests.
  PYTHONPATH="{site}" exec "{sys.executable}" -S "$@"
fi
if [[ "${{1:-}} ${{2:-}}" == "-m pip" ]]; then
  shift 2
  printf '%s\\n' "$*" >> "{pip_log}"
  if [[ "${{1:-}}" == "show" ]]; then
    [[ " ${{DAYGLE_TEST_INSTALLED:-}} " == *" $2 "* ]] && exit 0 || exit 1
  fi
  if [[ "${{1:-}}" == "install" && "$*" == *requirements-gpu.txt ]]; then
    grep '^onnxruntime-gpu' "${{@: -1}}" > "{ort_requirement}"
  fi
  if [[ "$*" == *--force-reinstall* && -n "${{DAYGLE_TEST_LIBRARIES_FAIL:-}}" ]]; then
    exit 1
  fi
  if [[ "${{1:-}}" == "download" && -n "${{DAYGLE_TEST_DOWNLOAD_FAILS:-}}" ]]; then
    exit 1
  fi
  exit 0
fi
""",
        encoding="utf-8",
    )
    fake_python.chmod(0o755)
    smi = bin_dir / "nvidia-smi"
    smi.write_text(
        """#!/usr/bin/env bash
case "$*" in
  *-L*) echo 'GPU 0: Tesla P4' ;;
  *compute_cap*) printf '%b\\n' "${DAYGLE_TEST_COMPUTE_CAP-6.1}" ;;
esac
""",
        encoding="utf-8",
    )
    smi.chmod(0o755)
    ldconf = tmp_path / "daygle-cuda.conf"
    ldconf.write_text(f"{site}/nvidia/cu13/lib\n", encoding="utf-8")

    def run(expect=0, **env_overrides):
        pip_log.unlink(missing_ok=True)
        env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "DAYGLE_ONNXRUNTIME_VARIANT": "gpu",
            "DAYGLE_CUDA_LDCONF": str(ldconf),
            **env_overrides,
        }
        result = subprocess.run(
            [BASH, str(app / "scripts" / "install_python_deps.sh"), str(fake_python), str(app / "requirements.txt")],
            cwd=str(app), env=env, capture_output=True, text=True, check=False,
        )
        assert result.returncode == expect, result.stderr
        log = pip_log.read_text(encoding="utf-8").splitlines() if pip_log.exists() else []
        return result.stdout, log

    return {"run": run, "ort": lambda: ort_requirement.read_text(encoding="utf-8").strip(), "lib": lib / "libcudnn.so.9", "ldconf": ldconf, "site": site, "app": app}


def _reinstalls(log):
    return [line for line in log if line.startswith("install") and "--force-reinstall" in line]


def test_overwritten_cudnn_is_restored_and_cu13_removed(harness):
    harness["lib"].write_bytes(b"cudnn 9.20 built for CUDA 13, no sm_61")
    stdout, log = harness["run"](DAYGLE_TEST_INSTALLED="nvidia-cudnn-cu13 nvidia-nccl-cu13")
    assert "uninstall -y nvidia-cudnn-cu13" in log
    assert "uninstall -y nvidia-nccl-cu13" in log
    assert not any("uninstall -y nvidia-nvshmem-cu13" in line for line in log)  # not installed
    reinstalls = _reinstalls(log)
    assert len(reinstalls) == 1 and reinstalls[0].endswith(PIN) and "--no-deps" in reinstalls[0]
    assert "Restoring CUDA 12 wheels" in stdout


def test_intact_stack_downloads_nothing(harness):
    _stdout, log = harness["run"]()
    assert _reinstalls(log) == []


def test_loader_config_drops_cu13_directories(harness):
    harness["run"]()
    lines = harness["ldconf"].read_text(encoding="utf-8").splitlines()
    assert lines == [f"{harness['site']}/nvidia/cudnn/lib"]


def test_repair_can_be_disabled_or_forced(harness):
    harness["lib"].write_bytes(b"something else")
    _stdout, log = harness["run"](DAYGLE_PASCAL_CUDA_REPAIR="0")
    assert _reinstalls(log) == []
    _stdout, log = harness["run"](DAYGLE_GPU_STACK="none")
    assert _reinstalls(log) == []
    _stdout, log = harness["run"](DAYGLE_PASCAL_CUDA_REPAIR="1", DAYGLE_TEST_COMPUTE_CAP="8.6")
    (reinstall,) = _reinstalls(log)
    assert reinstall.endswith(PIN)


def test_cpu_variant_is_left_alone(harness):
    harness["lib"].write_bytes(b"something else")
    _stdout, log = harness["run"](DAYGLE_ONNXRUNTIME_VARIANT="cpu")
    assert _reinstalls(log) == []


def _fake_dist(site, name, version):
    dist_info = site / f"{name}-{version}.dist-info"
    dist_info.mkdir()
    (dist_info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    (dist_info / "RECORD").write_text("", encoding="utf-8")


def _torch_installs(log):
    return [line for line in log if line.startswith("install") and "download.pytorch.org/whl/cpu" in line]


def test_cuda_torch_is_swapped_for_the_cpu_build(harness):
    _fake_dist(harness["site"], "torch", "2.13.0")
    _fake_dist(harness["site"], "torchvision", "0.28.0")
    stdout, log = harness["run"]()
    installs = _torch_installs(log)
    assert len(installs) == 1
    assert "--no-deps" in installs[0]
    assert installs[0].endswith("torch==2.13.0+cpu torchvision==0.28.0+cpu")
    assert "CPU-only build" in stdout


def test_cpu_torch_is_left_alone(harness):
    _fake_dist(harness["site"], "torch", "2.13.0+cpu")
    _stdout, log = harness["run"]()
    assert _torch_installs(log) == []


def test_cudnn_is_downloaded_before_cu13_is_removed(harness):
    # Removing nvidia-cudnn-cu13 deletes the libcudnn*.so.9 files it shares
    # with the pinned cu12 wheel. An update cut off right after that step once
    # left a Tesla P4 with no cuDNN at all, so the replacement must already be
    # on disk and the reinstall must be able to use it.
    harness["lib"].write_bytes(b"cudnn 9.20 built for CUDA 13, no sm_61")
    stdout, log = harness["run"](DAYGLE_TEST_INSTALLED="nvidia-cudnn-cu13")
    download = next(i for i, line in enumerate(log) if line.startswith("download"))
    uninstall = log.index("uninstall -y nvidia-cudnn-cu13")
    assert download < uninstall
    assert log[download].endswith(PIN) and "--no-deps" in log[download]
    (reinstall,) = _reinstalls(log)
    assert "--find-links" in reinstall
    assert "Downloading nvidia-cudnn-cu12" in stdout


def test_failed_download_keeps_cudnn_in_place(harness):
    harness["lib"].write_bytes(b"cudnn 9.20 built for CUDA 13, no sm_61")
    _stdout, log = harness["run"](DAYGLE_TEST_INSTALLED="nvidia-cudnn-cu13", DAYGLE_TEST_DOWNLOAD_FAILS="1")
    assert not any("nvidia-cudnn-cu13" in line for line in log if line.startswith("uninstall"))
    assert _reinstalls(log) == []
    assert harness["lib"].exists()


def test_missing_cudnn_files_are_reinstalled(harness):
    # The state an interrupted update leaves behind: pip still lists the cu12
    # wheel, but its libraries are gone. The next update must put them back.
    harness["lib"].unlink()
    _stdout, log = harness["run"]()
    (reinstall,) = _reinstalls(log)
    assert reinstall.endswith(PIN) and "--find-links" not in reinstall
    assert not any(line.startswith("download") for line in log)


# --- which libraries suit which card -----------------------------------------


@pytest.mark.parametrize(("cards", "stack"), [
    ("6.1", "pascal"),               # Tesla P4, GTX 10 series
    ("7.0", "pascal"),               # Volta: CUDA 13-era wheels drop it too
    (RTX_2060_SUPER, "standard"),
    ("8.9", "standard"),             # RTX 40 series
    ("12.0", "standard"),            # RTX 50 series
    ("6.1\\n7.5", "pascal"),         # both: the older set runs on either card
    ("7.5\\n6.1", "pascal"),
    ("6.1\\n12.0", "standard"),      # the older set does not know an RTX 50
])
def test_the_cards_decide_the_stack(harness, cards, stack):
    stdout, _log = harness["run"](DAYGLE_TEST_COMPUTE_CAP=cards)
    assert f"GPU stack: {stack} " in stdout
    assert harness["ort"]() == (
        "onnxruntime-gpu>=1.18,<1.21" if stack == "pascal" else "onnxruntime-gpu>=1.26,<1.27"
    )


@pytest.mark.parametrize(("card", "pin"), [("6.1", PIN), (RTX_2060_SUPER, STANDARD_PIN)])
def test_a_new_gpu_server_gets_the_cuda_libraries(harness, card, pin):
    # Without them ONNX Runtime quietly runs detection on the CPU.
    shutil.rmtree(next(harness["site"].glob("nvidia_cudnn_cu12-*.dist-info")))
    stdout, log = harness["run"](DAYGLE_TEST_COMPUTE_CAP=card)
    (install,) = _reinstalls(log)
    assert install.endswith(pin)
    assert "Installing the CUDA libraries" in stdout


def test_replacing_a_tesla_p4_with_a_newer_card_switches_the_libraries(harness):
    _stdout, log = harness["run"](DAYGLE_TEST_COMPUTE_CAP=RTX_2060_SUPER)
    (install,) = _reinstalls(log)
    assert install.endswith(STANDARD_PIN)


def test_newer_cards_are_protected_from_cuda_13_too(harness):
    _fake_dist(harness["site"], "torch", "2.13.0")
    _stdout, log = harness["run"](
        DAYGLE_TEST_COMPUTE_CAP=RTX_2060_SUPER, DAYGLE_TEST_INSTALLED="nvidia-cudnn-cu13",
    )
    assert "uninstall -y nvidia-cudnn-cu13" in log
    assert len(_torch_installs(log)) == 1


def test_a_silent_driver_keeps_the_installed_stack(harness):
    # A driver upgrade waiting for its reboot must not move a Tesla P4 to an
    # ONNX Runtime its libraries were not chosen for.
    pin = "nvidia-cuda-runtime-cu12==12.4.127"
    with (harness["app"] / "requirements-gpu-pascal.txt").open("a", encoding="utf-8") as file:
        file.write(f"{pin}\n")
    _stdout, log = harness["run"](DAYGLE_TEST_COMPUTE_CAP="")
    assert harness["ort"]() == "onnxruntime-gpu>=1.26,<1.27"
    assert _reinstalls(log) == []
    _fake_dist(harness["site"], "nvidia_cuda_runtime_cu12", "12.4.127")
    _stdout, log = harness["run"](DAYGLE_TEST_COMPUTE_CAP="")
    assert harness["ort"]() == "onnxruntime-gpu>=1.18,<1.21"
    assert _reinstalls(log) == []


def test_a_failed_first_download_leaves_a_working_cpu_install(harness):
    shutil.rmtree(next(harness["site"].glob("nvidia_cudnn_cu12-*.dist-info")))
    harness["run"](DAYGLE_TEST_LIBRARIES_FAIL="1")
    # A container build names its stack, and must not end without it.
    harness["run"](expect=1, DAYGLE_TEST_LIBRARIES_FAIL="1", DAYGLE_GPU_STACK="standard")


def test_a_hand_picked_onnx_runtime_keeps_its_own_libraries(harness):
    _stdout, log = harness["run"](
        DAYGLE_TEST_COMPUTE_CAP=RTX_2060_SUPER, DAYGLE_ONNXRUNTIME_GPU_REQUIREMENT="onnxruntime-gpu==1.30.0",
    )
    assert harness["ort"]() == "onnxruntime-gpu==1.30.0"
    assert _reinstalls(log) == []


def test_only_the_pascal_stack_registers_libraries_with_the_system(harness):
    harness["ldconf"].unlink()
    harness["run"](DAYGLE_TEST_COMPUTE_CAP=RTX_2060_SUPER)
    assert not harness["ldconf"].exists()
    harness["run"]()
    assert harness["ldconf"].read_text(encoding="utf-8").splitlines() == [f"{harness['site']}/nvidia/cudnn/lib"]


def test_an_unknown_stack_is_refused(harness):
    harness["run"](expect=1, DAYGLE_GPU_STACK="turing")


# --- loading them ------------------------------------------------------------


def test_the_libraries_are_loaded_once_and_quietly(monkeypatch, capsys):
    from app import gpu_libraries

    calls = []

    class Ort:
        @staticmethod
        def preload_dlls():
            calls.append(1)
            print("Failed to load libcudnn.so.9")
            raise RuntimeError("no libraries")

    monkeypatch.setattr(gpu_libraries, "_loaded", False)
    gpu_libraries.load_cuda_libraries(object())  # ONNX Runtime 1.20 has no preload
    gpu_libraries.load_cuda_libraries(Ort)
    gpu_libraries.load_cuda_libraries(Ort)
    assert calls == [1]
    assert capsys.readouterr().out == ""
