"""A camera changing its own exposure or infrared level is not motion.

Someone close to an infrared camera makes it dim the whole picture, and brighten
it again once they left. Each step changed up to two thirds of the pixels for
two checks in a row, which is what a motion rule waits for.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import cv2  # noqa: E402
import numpy as np  # noqa: E402
import pytest  # noqa: E402

import app.main as app_main  # noqa: E402  -- break the circular-import gate
assert app_main is sys.modules["app.main"]

from app.detection_motion import (  # noqa: E402
    clear_frame_motion_state, detect_frame_motion, shadow_inclusive_motion_mask,
)

WIDTH, HEIGHT = 320, 240
_rng = np.random.default_rng(5)
SCENE = np.clip(90 + cv2.GaussianBlur(_rng.normal(0, 700, (HEIGHT, WIDTH)).astype(np.float32), (0, 0), 14), 20, 200)
# Infrared light falls off with distance, so near and far do not change alike.
NEARER = np.linspace(0.9, 1.1, HEIGHT, dtype=np.float32)[:, None]
SUBJECT = (slice(100, 160), slice(150, 180))


def _frame(exposure=1.0, *, subject=False, lamp=False):
    picture = SCENE.copy()
    if subject:
        picture[SUBJECT] = 230
    if exposure != 1.0:
        picture = picture * exposure * NEARER
    if lamp:
        picture[:, : WIDTH // 3] *= 1.8
    picture = picture + np.random.default_rng(int(exposure * 100)).normal(0, 1, picture.shape)
    return np.repeat(np.clip(picture, 0, 255).astype(np.uint8)[..., None], 3, axis=2)


def _shares(frames, algorithm='mog2', shadow='off'):
    """The moving share of the picture for each frame after a quiet start."""
    camera = 'exposure'
    clear_frame_motion_state(camera)
    options = {'algorithm': algorithm, 'shadow_suppression': shadow, 'frame_size': (WIDTH, HEIGHT)}
    for _ in range(6):
        detect_frame_motion(camera, _frame(), **options)
    results = [detect_frame_motion(camera, frame, **options) for frame in frames]
    return [result[3] for result in results], [result[2] for result in results]


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
@pytest.mark.parametrize('levels', [
    [0.6] * 5,                      # someone walked up to the camera
    [1.4] * 5,                      # and left again
    [0.85] * 5,
    [0.6, 1.0, 0.6, 0.6, 1.0],      # a flickering infrared lamp
    [0.9, 0.8, 0.7, 0.6, 0.5],
])
def test_a_camera_wide_brightness_change_is_not_motion(algorithm, levels):
    shares, _masks = _shares([_frame(level) for level in levels], algorithm)
    assert max(shares) < 0.005


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
def test_someone_there_while_the_camera_dims_is_still_motion(algorithm):
    _all, masks = _shares([_frame(0.6, subject=True)], algorithm)
    inside = masks[0][SUBJECT].mean()
    outside = (masks[0].sum() - masks[0][SUBJECT].sum()) / masks[0].size
    assert inside > 0.9 and outside < 0.01


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
def test_light_on_part_of_the_picture_still_counts(algorithm):
    """A car's headlights announce the car: motion rules keep reacting to them."""
    shares, _masks = _shares([_frame(lamp=True)], algorithm)
    assert shares[0] > 0.2


@pytest.mark.parametrize('algorithm', ['mog2', 'diff'])
def test_a_covered_lens_still_counts(algorithm):
    """It darkens the whole picture as well, but the scene is gone."""
    cover = np.random.default_rng(2).normal(12, 3, (HEIGHT, WIDTH, 1)).clip(0, 255).astype(np.uint8)
    shares, _masks = _shares([np.repeat(cover, 3, axis=2)], algorithm)
    assert shares[0] > 0.5


def test_the_shadow_mask_ignores_it_too():
    """That mask may keep a recording going, so it must not follow the exposure."""
    _shares([_frame(0.6)], shadow='on')
    follow = shadow_inclusive_motion_mask('exposure')
    assert follow is not None and follow.mean() < 0.005
