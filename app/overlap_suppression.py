"""Resolve person/animal boxes the detector drew on the same subject.

Two confusions are handled here:

* A small, low-contrast animal (a grey cat on an IR-lit driveway) can come
  back twice in one frame: as ``cat`` at 85% and as a squat ``person`` box at
  68% on the same spot. That person box is dropped, but only when it is also
  not shaped like a person (see ``covering_animal``), so a real person beside
  or holding a confidently detected dog is always kept.
  A cat walking straight at the camera is upright and does get a
  person-shaped box. There the close-up of Region Boost decides, and only for a
  box too small to be a person anywhere near.
* An overhead camera can read a person's hair as a cat or dog; that animal box
  is dropped (see ``head_of_person``).
"""
from __future__ import annotations

from typing import Any

from app.box_geometry import box_iou
from app.label_groups import DEFAULT_LABEL_GROUPS
from app.zone_schema import canonical_label

# The built-in animal labels, not the editable ``animal`` group: renaming or
# reshaping that group on the Objects page must not change what counts as an
# animal here.
ANIMAL_LABELS = DEFAULT_LABEL_GROUPS['animal']


def _confidence(detection: dict[str, Any]) -> float:
    try:
        return float(detection.get('confidence') or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _box(detection: dict[str, Any]) -> dict[str, Any]:
    # Live detections carry ``box``; stored event detections are flat.
    box = detection.get('box')
    return box if isinstance(box, dict) else detection


# A person box is the same object as an animal box when BOTH hold (or a close-up
# says so, see ``_closer_look_saw_animal``):
# * it overlaps a more confident animal box by at least ``PERSON_ANIMAL_IOU``,
# * it is clearly wider than tall in pixels. An upright person is roughly
#   0.3-0.6 wide per unit of height; the driveway-cat person box was ~2.6.
# Overlap alone cannot separate the cat from a person standing over a large
# dog (that pair overlaps even more), so the shape is what keeps real people.
PERSON_ANIMAL_IOU = 0.5
PERSON_MIN_ANIMAL_ASPECT = 1.3   # pixel width / height above which a person box is animal-shaped
DEFAULT_FRAME_ASPECT = 16.0 / 9.0
# An upright person box up to this share of the frame's height may be an animal
# seen head-on. A cat is about 7% of it at 2.5 metres; a person is that small
# only tens of metres away.
SMALL_PERSON_HEIGHT = 0.1
ZOOMED_ANIMAL_CONFIDENCE = 0.4


def _closer_look_saw_animal(person: dict[str, Any], animal: dict[str, Any]) -> bool:
    """Whether Region Boost's close-up recognised ``animal``, more surely than any
    person in the same place, where a wider view drew the small ``person``."""
    box = _xywh(_box(person))
    zoomed_person = animal.get('_zoomed_person')
    return (
        box is not None and box[3] <= SMALL_PERSON_HEIGHT and zoomed_person is not None
        and _confidence(animal) >= ZOOMED_ANIMAL_CONFIDENCE and _confidence(animal) > float(zoomed_person)
    )


def _pixel_aspect(box: dict[str, Any], frame_aspect: float) -> float | None:
    """Width / height of a normalized box in pixels of a ``frame_aspect`` frame."""
    xywh = _xywh(box)
    if xywh is None:
        return None
    _x, _y, w, h = xywh
    return (w / h) * frame_aspect


def covering_animal(
    person: dict[str, Any], evidence: list[dict[str, Any]], *, frame_aspect: float = DEFAULT_FRAME_ASPECT,
) -> dict[str, Any] | None:
    """The strongest animal box that is the same object as ``person``, if any."""
    if canonical_label(person.get('label')) != 'person':
        return None
    aspect = _pixel_aspect(_box(person), frame_aspect)
    if aspect is None:
        return None
    confidence = _confidence(person)
    best = None
    for other in evidence:
        if canonical_label(other.get('label')) not in ANIMAL_LABELS:
            continue
        animal_shaped = aspect >= PERSON_MIN_ANIMAL_ASPECT and _confidence(other) > confidence
        if not animal_shaped and not _closer_look_saw_animal(person, other):
            continue
        try:
            overlap = box_iou(_box(person), _box(other))
        except (TypeError, ValueError, AttributeError):
            continue
        if overlap >= PERSON_ANIMAL_IOU and (best is None or _confidence(other) > _confidence(best)):
            best = other
    return best


def drop_people_boxed_as_animals(
    detections: list[dict[str, Any]], evidence: list[dict[str, Any]], *, frame_aspect: float = DEFAULT_FRAME_ASPECT,
) -> list[dict[str, Any]]:
    """``detections`` without the animal-shaped person boxes an animal explains.

    ``evidence`` is every box the detector found this cycle, so an animal the
    camera does not watch still explains a person box drawn on it.
    """
    return [
        detection for detection in detections
        if covering_animal(detection, evidence, frame_aspect=frame_aspect) is None
    ]


def overlap_reason(person: dict[str, Any], evidence: list[dict[str, Any]], *, frame_aspect: float = DEFAULT_FRAME_ASPECT) -> str:
    animal = covering_animal(person, evidence, frame_aspect=frame_aspect)
    if animal is None:
        return 'Same object as an animal box'
    return f"Same object as {canonical_label(animal.get('label'))} ({_confidence(animal):.0%})"


# An overhead camera can mistake a person's hair for a cat or dog. The
# animal box must sit mostly inside a confident person box, cover a small
# share of it, and be near the top. An animal at chest level keeps its box.
HEAD_CONTAINMENT = 0.8      # animal box area inside the person box
HEAD_AREA_RATIO = 0.35      # animal area / person area, at most
HEAD_TOP_SHARE = 0.15       # animal top within this share of the person's height from its top
HEAD_CENTRE_SHARE = 0.35    # animal centre within this share of the person's height from its top
HEAD_PERSON_CONFIDENCE = 0.5


def _xywh(box: dict[str, Any]) -> tuple[float, float, float, float] | None:
    try:
        x, y = float(box.get('x') or 0.0), float(box.get('y') or 0.0)
        w, h = float(box.get('width') or 0.0), float(box.get('height') or 0.0)
    except (TypeError, ValueError, AttributeError):
        return None
    return (x, y, w, h) if w > 0 and h > 0 else None


def head_of_person(animal: dict[str, Any], evidence: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The confident person whose head ``animal`` is, if any."""
    if canonical_label(animal.get('label')) not in ANIMAL_LABELS:
        return None
    a = _xywh(_box(animal))
    if a is None:
        return None
    ax, ay, aw, ah = a
    for person in evidence:
        if canonical_label(person.get('label')) != 'person' or _confidence(person) < HEAD_PERSON_CONFIDENCE:
            continue
        p = _xywh(_box(person))
        if p is None:
            continue
        px, py, pw, ph = p
        inter = (max(0.0, min(ax + aw, px + pw) - max(ax, px))
                 * max(0.0, min(ay + ah, py + ph) - max(ay, py)))
        if (
            inter >= HEAD_CONTAINMENT * aw * ah
            and aw * ah <= HEAD_AREA_RATIO * pw * ph
            and ay - py <= HEAD_TOP_SHARE * ph
            and ay + ah / 2.0 - py <= HEAD_CENTRE_SHARE * ph
        ):
            return person
    return None


def drop_animals_on_heads(detections: list[dict[str, Any]], evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """``detections`` without the animal boxes drawn on a person's head."""
    return [detection for detection in detections if head_of_person(detection, evidence) is None]


def head_reason(animal: dict[str, Any], evidence: list[dict[str, Any]]) -> str:
    person = head_of_person(animal, evidence)
    return f"A person's head ({_confidence(person):.0%} person)" if person else "A person's head"
