"""Tests for CPU/GPU dependency selection in the install helper."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO_DIR = Path(__file__).resolve().parents[1]
INSTALL_SCRIPT = REPO_DIR / "scripts" / "install_python_deps.sh"

# On Windows, ``subprocess.run(["bash", ...])`` resolves "bash" to the WSL
# launcher (the System32 bash.exe) because CreateProcess searches the system
# directory before PATH; that WSL bash cannot see the repo scripts and has no
# git. Resolve the real bash explicitly: Git Bash on Windows (which understands
# Windows paths, tolerates CRLF, and ships git), /usr/bin/bash elsewhere.
BASH = shutil.which("bash") or "bash"


class DependencyVariantSelectionTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="daygle_install_variant_"))
        self.bin_dir = self.tmpdir / "bin"
        self.bin_dir.mkdir()
        self.capture = self.tmpdir / "selected-requirements.txt"
        self.capture_args = self.tmpdir / "pip-args.txt"
        self.fake_python = self.bin_dir / "fake-python"
        self.fake_python.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "-c" ]]; then
  if [[ "${DAYGLE_TEST_PROVIDER_FAIL:-0}" == "1" ]]; then
    exit 1
  fi
  exit 0
fi
if [[ "$*" == *" uninstall "* ]]; then
  if [[ -n "${DAYGLE_TEST_UNINSTALL_LOG:-}" ]]; then
    printf '%s\n' "$*" >> "${DAYGLE_TEST_UNINSTALL_LOG}"
  fi
  exit 0
fi
if [[ "$*" == *" show opencv-python-headless" ]]; then
  [[ "${DAYGLE_TEST_LEGACY_OPENCV:-0}" == "1" ]] || exit 1
  # Like the real pip, fail when the reader closes the pipe early.
  printf '%s\n' 'Name: opencv-python-headless'
  sleep 0.2
  printf '%s\n' 'Version: 4.10.0.84' 2>/dev/null || exit 120
  exit 0
fi
if [[ "$*" == *" show "* ]]; then
  exit 1
fi
if [[ "$*" == *" download "* ]]; then
  printf '%s\n' "$*" >> "${DAYGLE_TEST_CAPTURE_ARGS}.migration"
  for ((i = 1; i < $#; i++)); do
    next=$((i + 1))
    case "${!i}" in
      --dest) touch "${!next}/opencv_python.whl" ;;
      -r) cp "${!next}" "${DAYGLE_TEST_CAPTURE}.opencv" ;;
    esac
  done
  exit 0
fi
if [[ "$*" == *" install --no-index --no-deps "* ]]; then
  printf '%s\n' "$*" >> "${DAYGLE_TEST_CAPTURE_ARGS}.migration"
  exit 0
fi
printf '%s\n' "$@" > "${DAYGLE_TEST_CAPTURE_ARGS}"
for ((i = 1; i <= $#; i++)); do
  if [[ "${!i}" == "-r" ]]; then
    next=$((i + 1))
    cp "${!next}" "${DAYGLE_TEST_CAPTURE}"
  fi
done
""",
            encoding="utf-8",
        )
        self.fake_python.chmod(0o755)
        fake_smi = self.bin_dir / "nvidia-smi"
        fake_smi.write_text(
            """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "-L" ]]; then
  if [[ "${DAYGLE_TEST_NO_GPU:-0}" == "1" ]]; then
    exit 1
  fi
  printf '%s\\n' 'GPU 0: Tesla P4'
fi
""",
            encoding="utf-8",
        )
        fake_smi.chmod(0o755)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _run(self, variant: str, provider_fail: bool = False, *, legacy_opencv: bool = False) -> str:
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = variant
        env["DAYGLE_TEST_CAPTURE"] = str(self.capture)
        env["DAYGLE_TEST_CAPTURE_ARGS"] = str(self.capture_args)
        env["DAYGLE_TEST_PROVIDER_FAIL"] = "1" if provider_fail else "0"
        env["DAYGLE_TEST_NO_GPU"] = "0"
        env["DAYGLE_TEST_LEGACY_OPENCV"] = "1" if legacy_opencv else "0"
        env["DAYGLE_TEST_UNINSTALL_LOG"] = str(self.tmpdir / "uninstalled.txt")
        result = subprocess.run(
            [BASH, str(INSTALL_SCRIPT), str(self.fake_python), str(REPO_DIR / "requirements.txt")],
            cwd=str(REPO_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return self.capture.read_text(encoding="utf-8")

    @staticmethod
    def _package_lines(requirements: str) -> list[str]:
        return [
            line.strip().lower()
            for line in requirements.splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]

    def _uninstalled(self) -> list[str]:
        log = self.tmpdir / "uninstalled.txt"
        return log.read_text(encoding="utf-8").split() if log.exists() else []

    def test_update_keeps_the_selected_runtime_installed(self):
        """Only the conflicting variant is removed before installing. Removing
        the selected one too left the app with no ONNX Runtime whenever the
        following install failed or was interrupted."""
        self._run("cpu")
        uninstalled = self._uninstalled()
        self.assertIn("onnxruntime-gpu", uninstalled)
        self.assertNotIn("onnxruntime", uninstalled)

        (self.tmpdir / "uninstalled.txt").unlink()
        self._run("gpu")
        uninstalled = self._uninstalled()
        self.assertIn("onnxruntime", uninstalled)
        self.assertNotIn("onnxruntime-gpu", uninstalled)

    def test_gpu_variant_replaces_cpu_onnxruntime(self):
        lines = self._package_lines(self._run("gpu"))
        self.assertTrue(any(line.startswith("onnxruntime-gpu") for line in lines))
        self.assertFalse(any(line.startswith("onnxruntime=") for line in lines))

    def test_auto_variant_detects_nvidia_smi(self):
        lines = self._package_lines(self._run("auto"))
        self.assertTrue(any(line.startswith("onnxruntime-gpu") for line in lines))
        self.assertFalse(any(line.startswith("onnxruntime=") for line in lines))

    def test_cpu_variant_keeps_cpu_onnxruntime(self):
        # A committed requirements.cpu.lock.txt exists in the repo, so the
        # installer uses the hash-pinned lock (exact == pins) rather than the
        # raw requirements.txt fallback.
        lines = self._package_lines(self._run("cpu"))
        self.assertTrue(any(line.startswith("onnxruntime==") for line in lines))
        self.assertFalse(any(line.startswith("onnxruntime-gpu") for line in lines))

    def test_cpu_upgrade_repairs_shared_opencv_files_with_locked_wheel(self):
        lines = self._package_lines(self._run("cpu", legacy_opencv=True))
        self.assertFalse(any(line.startswith("opencv-python-headless") for line in lines))
        opencv_lock = self.capture.with_suffix(".txt.opencv").read_text(encoding="utf-8")
        self.assertTrue(opencv_lock.startswith("opencv-python=="))
        self.assertIn("--hash=sha256:", opencv_lock)
        download, reinstall = self.capture_args.with_suffix(".txt.migration").read_text(encoding="utf-8").splitlines()
        self.assertIn("download", download)
        self.assertIn("--require-hashes", download)
        self.assertIn("opencv-python", self._uninstalled())
        self.assertIn("opencv-python-headless", self._uninstalled())
        self.assertIn("install --no-index --no-deps", reinstall)

    def test_cpu_lock_allows_litert_python_metadata_bug(self):
        self._run("cpu")
        args = self.capture_args.read_text(encoding="utf-8").splitlines()
        self.assertIn("--ignore-requires-python", args)
        self.assertIn("--require-hashes", args)

    def test_gpu_fallback_without_lock_allows_litert_python_metadata_bug(self):
        # GPU hosts have no committed requirements.gpu.lock.txt, so the
        # installer resolves requirements.txt directly; that path must also
        # tolerate the LiteRT/backports-strenum Python 3.13 metadata bug.
        staged = self.tmpdir / "stage-gpu"
        staged.mkdir()
        shutil.copy(INSTALL_SCRIPT, staged / "install_python_deps.sh")
        staged_req = staged / "requirements.txt"
        staged_req.write_text(
            (REPO_DIR / "requirements.txt").read_text(encoding="utf-8"), encoding="utf-8"
        )
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = "gpu"
        env["DAYGLE_TEST_CAPTURE"] = str(self.capture)
        env["DAYGLE_TEST_CAPTURE_ARGS"] = str(self.capture_args)
        env["DAYGLE_TEST_PROVIDER_FAIL"] = "0"
        env["DAYGLE_TEST_NO_GPU"] = "0"
        result = subprocess.run(
            [BASH, str(staged / "install_python_deps.sh"), str(self.fake_python), str(staged_req)],
            cwd=str(staged),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        args = self.capture_args.read_text(encoding="utf-8").splitlines()
        self.assertIn("--ignore-requires-python", args)
        lines = self._package_lines(self.capture.read_text(encoding="utf-8"))
        self.assertTrue(any(line.startswith("onnxruntime-gpu") for line in lines))

    def test_auto_variant_falls_back_to_cpu_without_usable_nvidia_smi(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = "auto"
        env["DAYGLE_TEST_CAPTURE"] = str(self.capture)
        env["DAYGLE_TEST_CAPTURE_ARGS"] = str(self.capture_args)
        env["DAYGLE_TEST_NO_GPU"] = "1"
        result = subprocess.run(
            [BASH, str(INSTALL_SCRIPT), str(self.fake_python), str(REPO_DIR / "requirements.txt")],
            cwd=str(REPO_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self._package_lines(self.capture.read_text(encoding="utf-8"))
        # auto with no usable GPU resolves to the CPU variant, which uses the
        # committed requirements.cpu.lock.txt (exact == pins).
        self.assertTrue(any(line.startswith("onnxruntime==") for line in lines))
        self.assertFalse(any(line.startswith("onnxruntime-gpu") for line in lines))

    def test_cpu_variant_without_lock_file_keeps_cpu_onnxruntime(self):
        # Stage the installer in a directory with no committed lock so the
        # awk-filtered requirements.txt fallback path is still exercised.
        staged = self.tmpdir / "stage"
        staged.mkdir()
        shutil.copy(INSTALL_SCRIPT, staged / "install_python_deps.sh")
        staged_req = staged / "requirements.txt"
        staged_req.write_text(
            (REPO_DIR / "requirements.txt").read_text(encoding="utf-8"), encoding="utf-8"
        )
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = "cpu"
        env["DAYGLE_TEST_CAPTURE"] = str(self.capture)
        env["DAYGLE_TEST_PROVIDER_FAIL"] = "0"
        env["DAYGLE_TEST_CAPTURE_ARGS"] = str(self.capture_args)
        env["DAYGLE_TEST_NO_GPU"] = "0"
        result = subprocess.run(
            [BASH, str(staged / "install_python_deps.sh"), str(self.fake_python), str(staged_req)],
            cwd=str(staged),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self._package_lines(self.capture.read_text(encoding="utf-8"))
        self.assertTrue(any(line.startswith("onnxruntime>=") for line in lines))
        self.assertFalse(any(line.startswith("onnxruntime-gpu") for line in lines))

    def test_gpu_provider_registration_failure_is_reported(self):
        env = dict(os.environ)
        env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = "gpu"
        env["DAYGLE_TEST_PROVIDER_FAIL"] = "1"
        env["DAYGLE_TEST_CAPTURE"] = str(self.capture)
        env["DAYGLE_TEST_CAPTURE_ARGS"] = str(self.capture_args)
        result = subprocess.run(
            [BASH, str(INSTALL_SCRIPT), str(self.fake_python), str(REPO_DIR / "requirements.txt")],
            cwd=str(REPO_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("CUDAExecutionProvider is unavailable", result.stderr)

    def test_invalid_variant_is_rejected(self):
        env = dict(os.environ)
        env["DAYGLE_ONNXRUNTIME_VARIANT"] = "cuda"
        result = subprocess.run(
            [BASH, str(INSTALL_SCRIPT), str(self.fake_python), str(REPO_DIR / "requirements.txt")],
            cwd=str(REPO_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("must be 'auto', 'cpu', or 'gpu'", result.stderr)


if __name__ == "__main__":
    unittest.main()
