"""The drives an automatic backup may be saved to.

The website never takes a typed path for this: a folder outside the data
directory would let anyone who can change settings write anywhere on the server
(see ``_resolve_within_data_envelope``). It offers the drives that are mounted
under the usual places instead, and backups always go to one fixed folder there.

Reading the live mount table also tells an unplugged drive from a connected one.
Its empty mount folder still exists, and writing there would quietly fill the
main drive.
"""

from __future__ import annotations

import contextlib
import os
import re
from dataclasses import dataclass
from pathlib import Path

import app.state as _state
from app.config_facades import effective_storage_config
from app.storage_metrics import volume_usage

DRIVE_ROOTS = ('/mnt', '/media', '/run/media', '/srv', '/backup', '/backups')
MOUNT_TABLE = '/proc/self/mountinfo'
_NOT_A_DRIVE = {
    'autofs', 'tmpfs', 'ramfs', 'devtmpfs', 'overlay', 'squashfs', 'iso9660', 'udf', 'proc', 'sysfs', 'fusectl',
}


@dataclass(frozen=True)
class Mount:
    path: str
    device: str
    source: str
    filesystem: str
    read_only: bool


def _unescape(value: str) -> str:
    return re.sub(r'\\([0-7]{3})', lambda match: chr(int(match[1], 8)), value)


def _read_mounts() -> list[Mount]:
    mounts: dict[str, Mount] = {}
    try:
        lines = Path(MOUNT_TABLE).read_text(encoding='utf-8', errors='surrogateescape').splitlines()
    except OSError:
        return []
    for line in lines:
        before, separator, after = line.partition(' - ')
        fields, details = before.split(' '), after.split(' ')
        if not separator or len(fields) < 6 or len(details) < 2:
            continue
        options = set(fields[5].split(',')) | set(details[2].split(',') if len(details) > 2 else ())
        path = _unescape(fields[4])
        # A later line covers an earlier one at the same place.
        mounts[path] = Mount(path, fields[2], _unescape(details[1]), details[0], 'ro' in options)
    return list(mounts.values())


def _is_offered_place(path: str) -> bool:
    return any(path == root or path.startswith(root + '/') for root in DRIVE_ROOTS)


def _mounts() -> list[Mount]:
    mounts = _read_mounts()
    waiting = [mount.path for mount in mounts if mount.filesystem == 'autofs' and _is_offered_place(mount.path)]
    if not waiting:
        return mounts
    # A drive set to mount on first use is only there once something looks.
    for path in waiting:
        with contextlib.suppress(OSError):
            os.listdir(path)
    return _read_mounts()


def _disks(mount: Mount) -> set[str]:
    """The physical disks under a mount; empty for a network share or when unknown."""
    device = mount.device
    if device.startswith('0:') and mount.source.startswith('/dev/'):
        # btrfs reports a made-up device number.
        with contextlib.suppress(OSError):
            number = os.stat(mount.source).st_rdev
            device = f'{os.major(number)}:{os.minor(number)}'
    found: set[str] = set()
    pending = [Path('/sys/dev/block') / device]
    while pending:
        entry = pending.pop()
        if not entry.exists():
            continue
        entry = entry.resolve()
        parts = list((entry / 'slaves').iterdir()) if (entry / 'slaves').is_dir() else []
        if parts:
            pending += parts
        else:
            found.add(entry.parent.name if (entry / 'partition').exists() else entry.name)
    return found


def _mount_holding(path: Path, mounts: list[Mount]) -> Mount | None:
    text = str(path.resolve(strict=False))
    holding = [m for m in mounts if m.path == '/' or text == m.path or text.startswith(m.path + '/')]
    return max(holding, key=lambda mount: len(mount.path), default=None)


def _shares_a_disk(first: Mount, second: Mount) -> bool:
    return first.device == second.device or bool(_disks(first) & _disks(second))


def _problems(mount: Mount, mounts: list[Mount]) -> dict[str, str]:
    """Why this drive cannot take each kind of backup; '' when it can."""
    if mount.read_only or not os.access(mount.path, os.W_OK | os.X_OK):
        return dict.fromkeys(('database', 'full'), 'The server is not allowed to write to this drive.')
    storage = effective_storage_config()

    def on_this_disk(paths: list[Path]) -> bool:
        return any(
            holder is not None and _shares_a_disk(mount, holder)
            for holder in (_mount_holding(path, mounts) for path in paths)
        )

    if on_this_disk([Path(str(_state.database.database_path)), Path(str(storage.get('data_dir') or 'data'))]):
        return dict.fromkeys(('database', 'full'), 'This is the disk your settings are already on.')
    media = [Path(str(storage[key])) for key in ('recordings_dir', 'snapshots_dir', 'events_dir') if storage.get(key)]
    if on_this_disk(media):
        return {'database': '', 'full': 'This is the disk your recordings are already on.'}
    return {'database': '', 'full': ''}


def list_drives() -> list[dict]:
    mounts = _mounts()
    drives = []
    for mount in sorted(mounts, key=lambda item: item.path):
        if mount.filesystem in _NOT_A_DRIVE or not _is_offered_place(mount.path) or not os.path.isdir(mount.path):
            continue
        usage = volume_usage(mount.path) or {}
        drives.append({
            'path': mount.path,
            'free_bytes': usage.get('free_bytes'),
            'total_bytes': usage.get('total_bytes'),
            'problems': _problems(mount, mounts),
        })
    return drives


def find_drive(path: str) -> dict | None:
    """The connected drive mounted at ``path``. Only paths from the mount table are ever returned."""
    return next((drive for drive in list_drives() if drive['path'] == path), None)
