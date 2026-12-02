"""A new space is put on its floor's layout when it is created (owner request of 2 Dec 2026).

Only when the request gives no layout and no position, and the floor has exactly one layout
that is not archived (with several, which one is not guessed). The space goes inside its
portion or room when that is on the layout and has room, otherwise beside everything else;
it is sized from its type and capacity, and made smaller only when no free space holds that
size. A space never lands on top of another one, nothing already placed moves, and the
admin can move it afterwards. Without room on a layout whose grid size is stored, it is left
unplaced.

The same rules as the admin's layout editor (features/layouts/geometry.ts, defaultSize).
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.enums import LayoutStatus, SpaceType
from app.models.layout import Layout
from app.models.space import Space

GRID_LIMIT = 500
DEFAULT_COLUMNS = 12
ONE_CELL = {"DESK", "SEAT", "DEDICATED_WORKSTATION", "FLEXIBLE_WORKSTATION"}
TABLE_ROOMS = {"CONFERENCE_ROOM", "MEETING_ROOM", "TRAINING_ROOM"}
DESK_ROOMS = {"CABIN", "PRIVATE_OFFICE"}


@dataclass(frozen=True)
class Box:
    x: int
    y: int
    width: int
    height: int

    def overlaps(self, o: Box) -> bool:
        return (
            self.x < o.x + o.width
            and o.x < self.x + self.width
            and self.y < o.y + o.height
            and o.y < self.y + self.height
        )


def default_size(space_type: str, capacity: int | None) -> tuple[int, int]:
    seats = max(0, int(capacity or 0))
    if space_type == "DEDICATED_WORKSTATION" and seats > 1:
        # Its chairs in two rows, one cell each, as when a workstation is created with them.
        return math.ceil(seats / 2), 2
    if space_type in ONE_CELL:
        return 1, 1
    if space_type == "PARKING_SLOT":
        return 1, 2
    if space_type == "PORTION":
        return 8, 6
    if space_type == "COWORKING":
        return 6, 4
    if space_type in TABLE_ROOMS:
        return min(10, max(3, math.ceil(seats / 2) + 1)), (4 if seats > 12 else 3)
    if space_type in DESK_ROOMS:
        return (2, 2) if seats <= 2 else (3, 3) if seats <= 6 else (4, 4)
    return 2, 2


def free_spot(width: int, height: int, taken: list[Box], area: Box) -> Box | None:
    for y in range(area.y, area.y + area.height - height + 1):
        for x in range(area.x, area.x + area.width - width + 1):
            spot = Box(x, y, width, height)
            if not any(spot.overlaps(t) for t in taken):
                return spot
    return None


def smaller(width: int, height: int) -> list[tuple[int, int]]:
    """The size, then smaller ones down to one cell, for a plan with little room left."""
    sizes = [(width, height)]
    while sizes[-1] != (1, 1):
        w, h = sizes[-1]
        sizes.append((max(1, w // 2), max(1, h // 2)))
    return sizes


def fit(width: int, height: int, taken: list[Box], area: Box) -> Box | None:
    """The first free spot, at the size or the largest smaller one that fits."""
    for w, h in smaller(width, height):
        spot = free_spot(w, h, taken, area)
        if spot is not None:
            return spot
    return None


def best_spot(
    width: int,
    height: int,
    inside: tuple[list[Box], Box] | None,
    beside: tuple[list[Box], Box],
) -> tuple[Box | None, bool]:
    """Full size inside its parent, then full size beside it; smaller only when neither has
    room for the full size. Also says whether it ended up beside the parent."""
    for w, h in smaller(width, height):
        if inside is not None:
            spot = free_spot(w, h, *inside)
            if spot is not None:
                return spot, False
        spot = free_spot(w, h, *beside)
        if spot is not None:
            return spot, inside is not None
    return None, False


def _box(space: Space) -> Box:
    return Box(space.x, space.y, space.width or 1, space.height or 1)  # type: ignore[arg-type]


def place_new(session: Session, values: dict[str, Any]) -> None:
    """Fill layout_id, x, y, width and height of a space about to be created, when the rules
    above allow. Changes nothing otherwise."""
    if any(values.get(k) is not None for k in ("layout_id", "x", "y")):
        return
    floor_id = values.get("floor_id")
    if floor_id is None or values.get("space_type") == SpaceType.FLOOR:
        return
    layouts = list(
        session.scalars(
            select(Layout)
            .where(Layout.floor_id == floor_id, Layout.status != LayoutStatus.ARCHIVED)
            .with_for_update()  # two spaces created at once take turns, so never overlap
        )
    )
    if len(layouts) != 1:
        return
    layout = layouts[0]
    placed = list(
        session.scalars(
            select(Space).where(
                Space.layout_id == layout.id,
                Space.archived_at.is_(None),
                Space.x.is_not(None),
                Space.y.is_not(None),
            )
        )
    )
    by_id = {s.id: s for s in placed}
    ancestors: set[uuid.UUID] = set()
    parent_box: Box | None = None
    parent_id = values.get("parent_space_id")
    while parent_id is not None:
        ancestors.add(parent_id)
        parent = by_id.get(parent_id) or session.get(Space, parent_id)
        if parent is None:
            break
        if parent_box is None and parent.id in by_id:
            parent_box = _box(parent)
        parent_id = parent.parent_space_id
    width, height = default_size(str(values.get("space_type")), values.get("capacity"))
    others = [_box(s) for s in placed if s.id not in ancestors]
    columns = layout.grid_columns or max([DEFAULT_COLUMNS, *(b.x + b.width for b in others)])
    floor = Box(0, 0, columns, layout.grid_rows or GRID_LIMIT)
    spot, _ = best_spot(
        width,
        height,
        (others, parent_box) if parent_box else None,
        # Beside its parent: clear of it too, and of everything else.
        ([_box(s) for s in placed], floor),
    )
    if spot is None:
        return
    values.update(layout_id=layout.id, x=spot.x, y=spot.y, width=spot.width, height=spot.height)
