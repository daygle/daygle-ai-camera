"""Reusable mode-specific camera detection profile presets."""
from __future__ import annotations

import re
from typing import Any

from app.recording_settings import normalize_camera_detection_profiles

_PRESET_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
_MAX_PRESETS = 100
_MAX_NAME_LENGTH = 80
# Motion-engine values that moved to the global Advanced Motion Engine. They are
# never part of a profile, and ``link_camera_profiles`` drops any a camera saved
# by an older version still carries, so every camera follows the global values.
LEGACY_MOTION_OVERRIDE_KEYS: frozenset[str] = frozenset({
    'motion_gate_fraction', 'motion_scale_fraction', 'motion_background_alpha', 'motion_algorithm',
})

# Shipped presets provide reusable defaults for either Day or Night. The
# source groups below are expanded into separate, mode-specific records below
# so a preset can never contain settings for the other mode.
#
# Every built-in sets Second Look, Low-Light Mode and the AI Near-Miss Check
# explicitly, so a preset behaves the same whatever the global Live
# Performance values are. The AI check only runs with Second Look on (and an
# AI model server), so it is on only where a preset chases borderline small
# subjects. Presets that confirm over several frames let a confident
# detection count at once (Skip Confirmation Above 0.8); borderline ones still
# need confirming.
_BUILTIN_PRESET_GROUPS: tuple[dict[str, Any], ...] = (
    {
        'id': 'cat-small-animal',
        'name': 'Cat / Small Animal',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.35,
            'ingest_frame_fps': 6,
            'detection_confirm_frames': 2,
            'detection_confirm_window': 3,
            # Spatial-persistence IoU kept low: a small/distant cat walking moves
            # several box-widths per cycle, so consecutive boxes barely overlap.
            # A high value would fail exactly the small moving subject this
            # profile exists to catch; 0.05 still rejects noise that teleports
            # around the frame while the 2-of-3 label count carries the rest.
            'detection_confirm_iou': 0.05,
            'always_run_object_detection': True,
            # Region boost (motion-guided high-res crops) recovers small MOVING
            # cats without the whole-frame cost of tiling. Daytime tiling stays
            # off so a CPU host can sustain the 0.35s cadence; night keeps full
            # tiling below where IR shrinks distant cats and lighting is worst.
            'object_detection_region_boost': True,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 15,
            # Speckle clean-up erases anything under 3 cells across, and at
            # 320x240 a cat sitting down the driveway is narrower than that:
            # Region Boost then has nothing to zoom in on.
            'motion_frame_width': 640,
            'motion_frame_height': 480,
            'motion_pixel_threshold': 25,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'object_detection_second_look': True,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': True,
            'detection_confirm_skip_confidence': 0.8,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.3,
            'ingest_frame_fps': 8,
            'detection_confirm_frames': 2,
            'detection_confirm_window': 3,
            'detection_confirm_iou': 0.05,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            # IR frames make distant cats especially small, so night keeps
            # tiling on where day leaves it off. 2x2 (four passes) already ~2x
            # the pixels on a small cat over full-frame -- the bulk of the recall
            # win -- while 3x3 (nine passes) adds only marginal resolution at
            # >2x the GPU cost. On a thermally-marginal accelerator that extra
            # cost risks throttle/backlog, which drops whole frames and misses
            # moving cats outright -- a worse failure than slightly coarser
            # tiles. So night spends region boost + 2x2, not 3x3.
            'object_detection_tiling': '2x2',
            'periodic_scan_interval_seconds': 10,
            'motion_frame_width': 640,
            'motion_frame_height': 480,
            'motion_pixel_threshold': 45,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'adaptive_detection_enabled': False,
            'object_detection_second_look': True,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': True,
            'detection_confirm_skip_confidence': 0.8,
        },
    },
    {
        'id': 'balanced',
        'name': 'Balanced',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.5,
            'ingest_frame_fps': 4,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': False,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 30,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.5,
            'ingest_frame_fps': 4,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 15,
            'motion_pixel_threshold': 45,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
    },
    {
        'id': 'maximum-recall',
        'name': 'Maximum Recall',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.2,
            'ingest_frame_fps': 8,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0.05,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': '2x2',
            'periodic_scan_interval_seconds': 10,
            'motion_pixel_threshold': 20,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'adaptive_detection_enabled': False,
            'object_detection_second_look': True,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': True,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.2,
            'ingest_frame_fps': 10,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': '3x3',
            'periodic_scan_interval_seconds': 5,
            'motion_pixel_threshold': 35,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'adaptive_detection_enabled': False,
            'object_detection_second_look': True,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': True,
        },
    },
    {
        'id': 'low-cpu',
        'name': 'Low CPU',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 1.0,
            'ingest_frame_fps': 2,
            'detection_confirm_frames': 2,
            'detection_confirm_window': 3,
            'detection_confirm_iou': 0,
            'always_run_object_detection': False,
            'object_detection_region_boost': False,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 40,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
            'detection_confirm_skip_confidence': 0.8,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 1.5,
            'ingest_frame_fps': 2,
            'detection_confirm_frames': 2,
            'detection_confirm_window': 3,
            'detection_confirm_iou': 0,
            'always_run_object_detection': False,
            'object_detection_region_boost': False,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 60,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
            'detection_confirm_skip_confidence': 0.8,
        },
    },
    {
        'id': 'night-ir',
        'name': 'Night / IR',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.5,
            'ingest_frame_fps': 4,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': False,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 30,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.4,
            'ingest_frame_fps': 6,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0.05,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': '2x2',
            'periodic_scan_interval_seconds': 10,
            'motion_pixel_threshold': 60,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'object_detection_second_look': True,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
    },
    {
        'id': 'fast-motion',
        'name': 'Fast Motion',
        'builtin': True,
        'day': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.2,
            'ingest_frame_fps': 12,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': 'off',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 25,
            'motion_denoise': True,
            'motion_shadow_suppression': 'auto',
            'adaptive_detection_enabled': False,
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
        'night': {
            'background_detection_enabled': True,
            'detection_interval_seconds': 0.25,
            'ingest_frame_fps': 12,
            'detection_confirm_frames': 1,
            'detection_confirm_window': 1,
            'detection_confirm_iou': 0,
            'always_run_object_detection': True,
            'object_detection_region_boost': True,
            'object_detection_tiling': '2x2',
            'periodic_scan_interval_seconds': 0,
            'motion_pixel_threshold': 50,
            'motion_denoise': True,
            'motion_shadow_suppression': 'off',
            'adaptive_detection_enabled': False,
            'object_detection_second_look': False,
            'object_detection_low_light': 'off',
            'object_detection_ai_near_miss': False,
        },
    },
)


BUILTIN_PRESETS: tuple[dict[str, Any], ...] = tuple(
    {
        'id': f"{group['id']}-{mode}",
        'name': f"{group['name']} ({mode.capitalize()})",
        'builtin': True,
        'mode': mode,
        'settings': {
            **group[mode],
            # Adaptive cadence is enabled by default system-wide. Keep that
            # behavior explicit when a built-in preset is applied to a
            # Day/Night profile, while allowing a group to opt out if needed.
            'adaptive_detection_enabled': group[mode].get('adaptive_detection_enabled', True),
        },
    }
    for group in _BUILTIN_PRESET_GROUPS
    for mode in ('day', 'night')
)


# Values a built-in had in an earlier release. A camera on that built-in still
# stores them at the first start after the upgrade; without this the start-up
# migration would take them for the user's own edits and give the camera a
# private copy of the old profile instead of the new values.
_SUPERSEDED_BUILTIN_VALUES: dict[str, dict[str, Any]] = {
    preset_id: {'object_detection_low_light': 'auto'}
    for preset_id in ('cat-small-animal-night', 'balanced-night', 'maximum-recall-night', 'night-ir-night')
}


def _copy_preset(preset: dict[str, Any]) -> dict[str, Any]:
    return {
        'id': str(preset['id']),
        'name': str(preset['name']),
        'builtin': bool(preset.get('builtin', False)),
        'mode': str(preset['mode']),
        'settings': dict(preset.get('settings') or {}),
    }


def _legacy_preset_items(raw: Any) -> list[dict[str, Any]]:
    """Expand the former combined preset shape into Day/Night records."""
    if not isinstance(raw, dict):
        return []
    if raw.get('mode') in {'day', 'night'} and isinstance(raw.get('settings'), dict):
        return [raw]
    base_id = str(raw.get('id') or '').strip().lower()
    if not base_id or not any(isinstance(raw.get(mode), dict) for mode in ('day', 'night')):
        return []
    result = []
    for mode in ('day', 'night'):
        suffix = f'-{mode}'
        migrated_id = base_id
        if not migrated_id.endswith(suffix):
            migrated_id = f'{base_id[:64 - len(suffix)]}{suffix}'
        result.append({
            **raw,
            'id': migrated_id,
            'mode': mode,
            'settings': raw.get(mode) if isinstance(raw.get(mode), dict) else {},
        })
    return result


def normalize_preset(raw: Any, *, preset_id: str | None = None, builtin: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Preset must be an object.')
    name = str(raw.get('name') or '').strip()
    if not name or len(name) > _MAX_NAME_LENGTH:
        raise ValueError(f'Preset name must be 1-{_MAX_NAME_LENGTH} characters.')
    mode = str(raw.get('mode') or 'day').strip().lower()
    if mode not in {'day', 'night'}:
        raise ValueError('Preset mode must be day or night.')
    resolved_id = str(preset_id or raw.get('id') or '').strip().lower()
    if not _PRESET_ID_RE.fullmatch(resolved_id):
        raise ValueError('Preset id must contain lowercase letters, numbers, hyphens, or underscores.')
    settings = raw.get('settings') if isinstance(raw.get('settings'), dict) else raw.get(mode)
    normalized = normalize_camera_detection_profiles({'day': settings if isinstance(settings, dict) else {}})['day']
    normalized = {key: value for key, value in normalized.items() if key not in LEGACY_MOTION_OVERRIDE_KEYS}
    return {
        'id': resolved_id,
        'name': name,
        'builtin': builtin,
        'mode': mode,
        'settings': normalized,
    }


def _slugify(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', '-', name.strip().lower()).strip('-')[:64] or 'preset'


def _expand_custom_item(item: Any) -> list[dict[str, Any]]:
    result = []
    for candidate in _legacy_preset_items(item):
        try:
            result.append(normalize_preset(candidate, builtin=False))
        except ValueError:
            continue
    return result


def list_presets(raw: Any) -> list[dict[str, Any]]:
    result = [_copy_preset(preset) for preset in BUILTIN_PRESETS]
    seen = {preset['id'] for preset in result}
    if isinstance(raw, list):
        for item in raw[:_MAX_PRESETS]:
            for preset in _expand_custom_item(item):
                if preset['id'] in seen:
                    continue
                result.append(preset)
                seen.add(preset['id'])
    return result


def create_preset(raw: Any, existing: list[dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError('Preset must be an object.')
    # ``list_presets`` reads no further than this, so one more would be saved and
    # then never shown.
    if len(custom_presets(existing)) >= _MAX_PRESETS:
        raise ValueError(f'You can save up to {_MAX_PRESETS} profiles. Delete one first.')
    name = str(raw.get('name') or '').strip()
    mode = str(raw.get('mode') or 'day').strip().lower()
    if mode not in {'day', 'night'}:
        raise ValueError('Preset mode must be day or night.')
    base_id = _slugify(name)
    if not base_id.endswith(f'-{mode}'):
        base_id = f'{base_id[:64 - len(mode) - 1]}-{mode}'
    used = {preset['id'] for preset in existing}
    preset_id = base_id
    suffix = 2
    while preset_id in used:
        suffix_text = f'-{suffix}'
        preset_id = f'{base_id[:64 - len(suffix_text)]}{suffix_text}'
        suffix += 1
    return normalize_preset({**raw, 'mode': mode}, preset_id=preset_id, builtin=False)


def get_preset(raw: Any, preset_id: str) -> dict[str, Any] | None:
    return next((preset for preset in list_presets(raw) if preset['id'] == preset_id), None)


def custom_presets(raw: Any) -> list[dict[str, Any]]:
    """Return only persisted custom presets, excluding shipped presets."""
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw:
        if isinstance(item, dict) and not item.get('builtin'):
            result.extend(_expand_custom_item(item))
    return result


# ---------------------------------------------------------------------------
# Linked camera profiles
# ---------------------------------------------------------------------------
#
# A camera's Day and Night profiles point at a preset by id
# (``detection_profiles.day_preset_id`` / ``night_preset_id``). The preset's
# settings are copied into the camera's ``day`` / ``night`` dict whenever the
# camera is saved, the preset is edited, or the app starts, so the detection
# pipeline keeps reading the camera's own values unchanged while an edit made
# on the Settings page reaches every camera that uses the profile.
#
# ``global-default-<mode>`` is the reserved profile with no settings: every
# value follows the global Live Performance settings. A camera with no id at all
# keeps its own values ("Custom"), which only an older install or a direct API
# write produces; the start-up migration turns those into named profiles.

def global_default_profile_id(mode: str) -> str:
    return f'global-default-{mode}'


def _profile_values(values: Any) -> dict[str, Any]:
    """A mode dict's preset-able part, normalized the way presets are."""
    normalized = normalize_camera_detection_profiles({'day': values if isinstance(values, dict) else {}})['day']
    return {key: value for key, value in normalized.items() if key not in LEGACY_MOTION_OVERRIDE_KEYS}


def profile_settings(raw_presets: Any, preset_id: Any, mode: str) -> dict[str, Any] | None:
    """Settings of the profile ``preset_id`` for ``mode``, or None if unknown."""
    resolved = str(preset_id or '').strip().lower()
    if not resolved:
        return None
    if resolved == global_default_profile_id(mode):
        return {}
    preset = get_preset(raw_presets, resolved)
    if preset is None or preset.get('mode') != mode:
        return None
    return _profile_values(preset.get('settings'))


def _profile_holds(raw_presets: Any, preset_id: Any, mode: str, values: dict[str, Any]) -> bool:
    """Whether ``values`` are the profile's settings, now or in an earlier release."""
    settings = profile_settings(raw_presets, preset_id, mode)
    if settings is None:
        return False
    superseded = _SUPERSEDED_BUILTIN_VALUES.get(str(preset_id).strip().lower())
    return values == settings or (superseded is not None and values == {**settings, **superseded})


def link_camera_profiles(cameras: list[dict[str, Any]], raw_presets: Any) -> tuple[list[dict[str, Any]], bool]:
    """Copy each camera's linked Day/Night profile into its mode dicts.

    Per-camera values for the settings that moved to the global Advanced Motion
    Engine (``LEGACY_MOTION_OVERRIDE_KEYS``) are dropped: no profile carries
    them and nothing on the camera page shows them, so they would be silent
    hidden overrides. Unlinked modes and unknown ids keep their other values.
    Returns ``(cameras, changed)``; the input list is not modified.
    """
    changed = False
    result = []
    for camera in cameras:
        profiles = camera.get('detection_profiles') if isinstance(camera, dict) else None
        if not isinstance(profiles, dict):
            result.append(camera)
            continue
        updated = dict(profiles)
        for mode in ('day', 'night'):
            if not profiles.get(f'{mode}_preset_id') and not _profile_values(profiles.get(mode)):
                # Nothing set and nothing linked (a new camera): that is Global Default.
                updated[f'{mode}_preset_id'] = global_default_profile_id(mode)
            current = profiles.get(mode) if isinstance(profiles.get(mode), dict) else {}
            settings = profile_settings(raw_presets, updated.get(f'{mode}_preset_id'), mode)
            if settings is None:
                settings = {key: value for key, value in current.items() if key not in LEGACY_MOTION_OVERRIDE_KEYS}
            if settings != current:
                updated[mode] = settings
        stale_flat = any(camera.get(key) is not None for key in LEGACY_MOTION_OVERRIDE_KEYS)
        if updated != profiles or stale_flat:
            changed = True
            camera = {**camera, 'detection_profiles': updated}
            active = updated.get('active') if updated.get('active') in ('day', 'night') else 'day'
            # Keep the flat projection of the active profile in step, as
            # ``apply_active_camera_detection_profile`` would on the next read.
            from app.recording_settings import CAMERA_MOTION_PROFILE_FIELDS
            camera = {key: value for key, value in camera.items() if key not in CAMERA_MOTION_PROFILE_FIELDS}
            camera.update(updated[active])
        result.append(camera)
    return result, changed


def cameras_using_profile(cameras: list[dict[str, Any]], preset_id: str) -> list[str]:
    """Names of the cameras whose Day or Night profile is ``preset_id``."""
    names = []
    for camera in cameras:
        profiles = camera.get('detection_profiles') if isinstance(camera, dict) else None
        if not isinstance(profiles, dict):
            continue
        if preset_id in (profiles.get('day_preset_id'), profiles.get('night_preset_id')):
            names.append(str(camera.get('name') or camera.get('id') or 'Camera'))
    return names


def migrate_camera_profile_links(
    cameras: list[dict[str, Any]], raw_presets: Any,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Link every camera mode to a profile without changing what it runs.

    The one exception is a built-in whose shipped values changed since: its
    cameras stay on it and get the new values.

    - Its stored preset id is kept when that profile still holds the same
      values (it was applied and not edited since).
    - A mode with no values links to Global Default.
    - Otherwise it links to the first profile of that mode with exactly the
      same values, or to a new custom profile named after the camera.

    Returns ``(cameras, custom_presets, changed)``.
    """
    customs = custom_presets(raw_presets)
    changed = False
    result = []
    for camera in cameras:
        profiles = camera.get('detection_profiles') if isinstance(camera, dict) else None
        if not isinstance(profiles, dict):
            result.append(camera)
            continue
        updated = dict(profiles)
        for mode in ('day', 'night'):
            values = _profile_values(profiles.get(mode))
            stored_id = profiles.get(f'{mode}_preset_id')
            if stored_id and _profile_holds(customs, stored_id, mode, values):
                continue
            if not values:
                profile_id = global_default_profile_id(mode)
            else:
                match = next(
                    (preset for preset in list_presets(customs)
                     if _profile_holds(customs, preset['id'], mode, values)),
                    None,
                )
                if match is None:
                    camera_name = str(camera.get('name') or camera.get('id') or 'Camera').strip() or 'Camera'
                    match = create_preset(
                        {'name': f'{camera_name} ({mode.capitalize()})'[:_MAX_NAME_LENGTH], 'mode': mode, 'settings': values},
                        list_presets(customs),
                    )
                    customs.append(match)
                profile_id = match['id']
            if stored_id != profile_id:
                updated[f'{mode}_preset_id'] = profile_id
        if updated != profiles:
            changed = True
            camera = {**camera, 'detection_profiles': updated}
        result.append(camera)
    return result, customs, changed


def migrate_stored_camera_profiles(db: Any) -> bool:
    """Start-up step: link stored cameras to profiles, then refresh their values."""
    from app.camera_config import normalize_camera_settings
    from app.utils import utc_now

    stored = db.get_setting('cameras')
    if not isinstance(stored, list) or not stored:
        return False
    cameras = [normalize_camera_settings(camera, index) for index, camera in enumerate(stored, start=1)]
    raw_presets = db.get_setting('camera_profile_presets')
    cameras, customs, migrated = migrate_camera_profile_links(cameras, raw_presets)
    if migrated:
        db.set_setting('camera_profile_presets', customs, utc_now())
        raw_presets = customs
    cameras, relinked = link_camera_profiles(cameras, raw_presets)
    if migrated or relinked:
        db.set_setting('cameras', cameras, utc_now())
    return migrated or relinked
