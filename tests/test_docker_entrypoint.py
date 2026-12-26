"""Regression tests for the container entrypoint."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
ENTRYPOINT = ROOT / "scripts" / "docker-entrypoint.sh"
DOCKERFILE = ROOT / "Dockerfile"


def _stage_entrypoint(tmp_path: Path):
    app = tmp_path / "app"
    (app / "scripts").mkdir(parents=True)
    shutil.copy2(ENTRYPOINT, app / "scripts" / "docker-entrypoint.sh")
    (app / "config.example.yaml").write_text("server: {}\n", encoding="utf-8")
    seed_dir = app / "model-seeds"
    seed_dir.mkdir()
    models_dir = app / "models"
    models_dir.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text("server: {}\n", encoding="utf-8")
    return app, seed_dir, models_dir, config


def _run_entrypoint(app: Path, config: Path):
    env = dict(os.environ)
    env["DAYGLE_CONFIG"] = str(config)
    return subprocess.run(
        ["/bin/sh", str(app / "scripts" / "docker-entrypoint.sh"), "true"],
        cwd=str(app),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


@pytest.mark.skipif(os.name == "nt", reason="runs /bin/sh - Windows cannot exec it directly")
def test_existing_models_volume_receives_image_metadata(tmp_path):
    app, seed_dir, models_dir, config = _stage_entrypoint(tmp_path)
    (seed_dir / "coco.names").write_text("person\ncar\n", encoding="utf-8")
    (seed_dir / "face.names").write_text("face\n", encoding="utf-8")
    existing_model = models_dir / "yolo11n-640.onnx"
    existing_model.write_bytes(b"onnx-model")

    result = _run_entrypoint(app, config)

    assert result.returncode == 0, result.stderr
    assert (models_dir / "coco.names").read_text(encoding="utf-8") == "person\ncar\n"
    assert (models_dir / "face.names").read_text(encoding="utf-8") == "face\n"
    assert existing_model.read_bytes() == b"onnx-model"


@pytest.mark.skipif(os.name == "nt", reason="runs /bin/sh - Windows cannot exec it directly")
def test_existing_model_metadata_is_not_overwritten(tmp_path):
    app, seed_dir, models_dir, config = _stage_entrypoint(tmp_path)
    (seed_dir / "coco.names").write_text("person\ncar\n", encoding="utf-8")
    (seed_dir / "face.names").write_text("face\n", encoding="utf-8")
    (models_dir / "coco.names").write_text("custom-label\n", encoding="utf-8")

    result = _run_entrypoint(app, config)

    assert result.returncode == 0, result.stderr
    assert (models_dir / "coco.names").read_text(encoding="utf-8") == "custom-label\n"
    assert (models_dir / "face.names").read_text(encoding="utf-8") == "face\n"


def test_dockerfile_keeps_unshadowed_model_seed_copy():
    content = DOCKERFILE.read_text(encoding="utf-8")
    assert "COPY models/ /app/models/" in content
    assert "COPY models/ /app/model-seeds/" in content


@pytest.mark.skipif(os.name == "nt", reason="runs /bin/sh - Windows cannot exec it directly")
@pytest.mark.parametrize("volume", ["empty", "from an image that made the database a directory"])
def test_the_database_can_be_created_on_the_data_volume(tmp_path, volume):
    app, _, _, config = _stage_entrypoint(tmp_path)
    data = tmp_path / "volume"
    data.mkdir()
    database = data / "daygle_ai_camera.sqlite3"
    if volume == "empty":
        config.unlink()
    else:
        database.mkdir()
    script = app / "scripts" / "docker-entrypoint.sh"
    text = script.read_text(encoding="utf-8").replace("/opt/venv/bin/python", sys.executable)
    script.write_text(text.replace("/data", str(data)), encoding="utf-8")

    result = _run_entrypoint(app, config)

    assert result.returncode == 0, result.stderr
    sqlite3.connect(database).close()
    if volume == "empty":
        storage = yaml.safe_load(config.read_text(encoding="utf-8"))["storage"]
        assert storage.pop("database") == str(database)
        assert all(Path(path).is_dir() for path in storage.values())
