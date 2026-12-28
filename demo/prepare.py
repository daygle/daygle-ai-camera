"""Download the demo's sample clips and detection model. Safe to run again."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

# Intel's sample videos, CC BY 4.0 (credited in README.md).
SOURCE = 'https://raw.githubusercontent.com/intel-iot-devkit/sample-videos/master/'
CLIPS = {
    'parking-lot': ('car-detection.mp4', 'd31e0ebf194cc16e50eea784e7c3b0b1bb7976a4fb9b3fec26cb92a6704cca34'),
    'visitor-parking': ('person-bicycle-car-detection.mp4', '452b11b7e0efbd019f1d9570d0c790e90416ad4ad29eec6003872d08443140ef'),
    'hallway': ('people-detection.mp4', '18ffe8672d741e3e29c9d891d22c59d453720b086c25b35c88b393d55f92f693'),
}
FPS = 12
# How long each clip holds its last picture, an empty scene in all three. The
# server only counts an object as new once it has been out of view for a while,
# so a clip on a plain loop would make one event and then nothing.
QUIET_SECONDS = 150

VIDEOS = Path('/videos')
MODEL = Path('/app/models/yolo26n.onnx')


def download(name: str, sha256: str, folder: Path) -> Path:
    target = folder / name
    with urllib.request.urlopen(SOURCE + name, timeout=120) as response, target.open('wb') as handle:
        shutil.copyfileobj(response, handle)
    if hashlib.sha256(target.read_bytes()).hexdigest() != sha256:
        sys.exit(f'{name} is not the file this demo was made with.')
    return target


def make_clip(name: str, source: str, sha256: str) -> None:
    output = VIDEOS / f'{name}.mp4'
    if output.exists():
        return
    with tempfile.TemporaryDirectory(dir=VIDEOS) as folder:
        clip = download(source, sha256, Path(folder))
        made = Path(folder) / 'made.mp4'
        subprocess.run([
            'ffmpeg', '-loglevel', 'error', '-y', '-i', str(clip),
            '-vf', f'fps={FPS},scale=768:432,setsar=1,format=yuv420p,'
                   f'tpad=stop_mode=clone:stop_duration={QUIET_SECONDS}',
            '-an', '-c:v', 'libx264', '-preset', 'medium', '-crf', '23',
            '-bf', '0', '-g', str(FPS * 2), str(made),
        ], check=True)
        made.chmod(0o644)
        made.replace(output)
    print(f'{name}: ready', flush=True)


def main() -> None:
    for name, (source, sha256) in CLIPS.items():
        make_clip(name, source, sha256)
    if not MODEL.exists():
        from app.model_management import export_yolo_onnx

        export_yolo_onnx('yolo26n', MODEL, imgsz=640, device='cpu')
        print('Detection model: ready', flush=True)
    # The server runs as this user and also writes here.
    for path in (MODEL.parent, *MODEL.parent.iterdir()):
        shutil.chown(path, 'daygle', 'daygle')


if __name__ == '__main__':
    main()
