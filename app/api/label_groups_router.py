"""Object-label groups APIRouter.

Create / edit / remove the umbrella object groups used by zone allow-lists and
object rules (e.g. ``animal`` -> cat/dog/...). Stores the whole group map under
the ``label_groups`` database setting and refreshes the process-wide matching
cache after every write.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool

import app.state as _state
from app.ai_settings import detector_status
from app.auth import utc_now
from app.auth_gates import require_admin
from app.config_facades import effective_ai_config, effective_cameras_config
from app.deps import get_apply_cameras_settings, get_database
from app.label_groups import (
    _MAX_GROUPS,
    _MAX_MEMBERS_PER_GROUP,
    _RESERVED_GROUP_NAMES,
    cached_label_groups,
    normalize_label_groups,
    refresh_label_groups,
    rename_group_references,
)
from app.request_helpers import read_json_object, write_audit_log

router = APIRouter()


def _available_labels() -> list[str]:
    return detector_status(effective_ai_config()).get('available_labels') or []


def _serialized_groups() -> dict[str, list[str]]:
    return {
        name: sorted(members)
        for name, members in cached_label_groups().items()
    }


@router.get('/api/settings/label_groups')
def get_label_groups(request: Request):
    require_admin(request)
    return {
        'groups': _serialized_groups(),
        'available_labels': _available_labels(),
    }


@router.put('/api/settings/label_groups')
async def update_label_groups(
    request: Request,
    db=Depends(get_database),
    apply_cameras_settings=Depends(get_apply_cameras_settings),
):
    require_admin(request)
    payload = await read_json_object(request)
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail='Payload must be a JSON object.')

    raw_groups = payload.get('groups', {})
    if raw_groups is None:
        raw_groups = {}
    if not isinstance(raw_groups, dict):
        raise HTTPException(
            status_code=400,
            detail='groups must be an object mapping a group name to its member labels.',
        )

    groups: dict[str, list[str]] = {}
    member_labels: set[str] = set()
    for raw_name, raw_members in raw_groups.items():
        name = str(raw_name or '').strip().lower()
        if not name:
            raise HTTPException(status_code=400, detail='Group names must not be empty.')
        if ' ' in name or ',' in name:
            raise HTTPException(
                status_code=400,
                detail=f"Group name '{raw_name}' must be a single word (no spaces or commas).",
            )
        if name in _RESERVED_GROUP_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"'{name}' is reserved and cannot be used as a group name.",
            )
        if len(groups) >= _MAX_GROUPS:
            raise HTTPException(
                status_code=400,
                detail=f'At most {_MAX_GROUPS} groups are allowed.',
            )
        members = _validate_members(name, raw_members)
        groups[name] = members
        member_labels.update(members)

    # A group name that is also some group's member would silently broaden a
    # concrete-label rule (a group named "cat" would make a "cat" rule match
    # the group's other members), so reject the collision.
    for name in groups:
        if name in member_labels:
            raise HTTPException(
                status_code=400,
                detail=f"Group name '{name}' collides with a member label; choose a different name.",
            )

    normalized = normalize_label_groups(groups)
    # Re-validate after normalization so a group that canonicalizes away (e.g.
    # only empty/reserved members) is reported rather than persisted empty.
    for name in groups:
        if name not in normalized:
            raise HTTPException(
                status_code=400,
                detail=f"Group '{name}' has no valid member labels.",
            )

    renames = _validated_renames(payload.get('renames'), normalized)

    def _persist_groups() -> None:
        db.set_setting('label_groups', normalized, utc_now())
        refresh_label_groups()
        if renames:
            # Zone rules store the group name as text, so a rename must follow
            # it into every camera or those rules would stop matching anything.
            # Applying camera settings restarts workers (blocking), so keep the
            # whole persist path off the event loop.
            _rename_in_cameras(renames, db, apply_cameras_settings)
            _rename_group_modes(renames, db)
        write_audit_log(request, db, 'update', 'settings.label_groups', details={
            'groups': sorted(normalized),
            **({'renames': renames} if renames else {}),
        })

    await run_in_threadpool(_persist_groups)
    return {
        'groups': {name: sorted(members) for name, members in normalized.items()},
        'available_labels': _available_labels(),
    }


def _validate_members(group_name: str, raw_members: Any) -> list[str]:
    """Validate one group's member list and return the canonical sorted list."""
    if isinstance(raw_members, str):
        raw_members = raw_members.split(',')
    if not isinstance(raw_members, (list, tuple, set, frozenset)):
        raise HTTPException(
            status_code=400,
            detail=f"Group '{group_name}' members must be a list of labels.",
        )
    members: list[str] = []
    seen: set[str] = set()
    for raw in raw_members:
        member = str(raw or '').strip().lower()
        if not member:
            continue
        if member in _RESERVED_GROUP_NAMES:
            raise HTTPException(
                status_code=400,
                detail=f"'{member}' is reserved and cannot be a group member.",
            )
        if member == group_name:
            raise HTTPException(
                status_code=400,
                detail=f"Group '{group_name}' cannot contain itself as a member.",
            )
        if member in seen:
            continue
        if len(members) >= _MAX_MEMBERS_PER_GROUP:
            raise HTTPException(
                status_code=400,
                detail=f"Group '{group_name}' has more than {_MAX_MEMBERS_PER_GROUP} members.",
            )
        members.append(member)
        seen.add(member)
    if not members:
        raise HTTPException(
            status_code=400,
            detail=f"Group '{group_name}' has no valid member labels.",
        )
    return sorted(members)


def _validated_renames(raw: Any, groups: dict[str, list[str]]) -> dict[str, str]:
    """``{old_name: new_name}`` pairs whose new name is a saved group and whose
    old name no longer is. Anything else is ignored rather than rejected: the
    group map itself has already been validated, and a stale rename hint must
    not block the save."""
    if not isinstance(raw, dict):
        return {}
    renames: dict[str, str] = {}
    for raw_old, raw_new in raw.items():
        old = str(raw_old or '').strip().lower()
        new = str(raw_new or '').strip().lower()
        if old and new and old != new and new in groups and old not in groups:
            renames[old] = new
    return renames


def _rename_in_cameras(renames: dict[str, str], db, apply_cameras_settings) -> None:
    with _state._cameras_config_write_lock:
        cameras, changed = rename_group_references(list(effective_cameras_config()), renames)
        if changed:
            db.set_setting('cameras', cameras, utc_now())
            apply_cameras_settings(cameras)


def _rename_group_modes(renames: dict[str, str], db) -> None:
    """Carry a renamed group's Objects-page detection mode and box colour over
    to its new name."""
    objects = db.get_setting('objects')
    if not isinstance(objects, dict):
        return
    updated = dict(objects)
    moved = False
    for key in ('group_modes', 'group_box_colors'):
        if not isinstance(objects.get(key), dict):
            continue
        values = dict(objects[key])
        for old, new in renames.items():
            if old in values:
                value = values.pop(old)
                values.setdefault(new, value)
                moved = True
        updated[key] = values
    if moved:
        db.set_setting('objects', updated, utc_now())
