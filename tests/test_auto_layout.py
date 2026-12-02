# ruff: noqa: F811  (pytest fixtures shared from test_client_api)
"""A new space is put on its floor's layout when it is created (owner request of 2 Dec 2026):
inside its portion when that is placed and has room, never on top of another space, and only
when the floor has exactly one layout and the request gives no position."""

import threading
import uuid

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.session import get_session_factory
from app.models.user import AppUser
from app.services.auto_layout import Box, default_size, fit, free_spot
from app.services.spaces import SpaceService
from tests.test_client_api import hub  # noqa: F401
from tests.test_resources import post
from tests.test_workstations import WS, layout  # noqa: F401  (layout is a fixture)


def space(api: TestClient, hub: dict, name: str, space_type: str, **over: object) -> dict:
    return post(
        api,
        "spaces",
        {"property_id": hub["property"]["id"], "name": name, "space_type": space_type, **over},
    )


def box(s: dict) -> Box:
    return Box(s["x"], s["y"], s["width"], s["height"])


def inside(a: Box, b: Box) -> bool:
    return (
        a.x >= b.x
        and a.y >= b.y
        and a.x + a.width <= b.x + b.width
        and (a.y + a.height <= b.y + b.height)
    )


def test_sizes_and_spots() -> None:
    assert default_size("CABIN", 4) == (3, 3)
    assert default_size("CONFERENCE_ROOM", 10) == (6, 3)
    assert default_size("DEDICATED_WORKSTATION", 4) == (2, 2)
    assert default_size("SEAT", None) == (1, 1)
    taken = [Box(0, 0, 2, 2)]
    assert free_spot(2, 2, taken, Box(0, 0, 4, 2)) == Box(2, 0, 2, 2)
    assert free_spot(3, 2, taken, Box(0, 0, 4, 2)) is None
    # Smaller when the full size has no room, down to one cell.
    assert fit(8, 6, taken, Box(0, 0, 6, 4)) == Box(2, 0, 4, 3)
    assert fit(8, 6, [Box(0, 0, 2, 1)], Box(0, 0, 2, 1)) is None


def test_a_new_portion_goes_on_the_floor_and_its_rooms_inside_it(
    api: TestClient, hub: dict, layout: dict
) -> None:
    portion = space(api, hub, "5C", "PORTION", floor_id=hub["floor"]["id"])
    assert portion["layout_id"] == layout["id"]
    assert (portion["width"], portion["height"]) == (8, 6)
    rooms = [
        space(api, hub, "Cabin 9", "CABIN", parent_space_id=portion["id"], capacity=4),
        space(api, hub, "Board", "CONFERENCE_ROOM", parent_space_id=portion["id"], capacity=6),
        space(api, hub, "Cabin 10", "CABIN", parent_space_id=portion["id"], capacity=2),
    ]
    for room in rooms:
        assert room["layout_id"] == layout["id"], room["name"]
        assert inside(box(room), box(portion)), room["name"]
    boxes = [box(r) for r in rooms]
    assert not any(a.overlaps(b) for i, a in enumerate(boxes) for b in boxes[i + 1 :])
    # A room that no longer fits goes beside the portion, never on top of anything.
    big = space(api, hub, "Hall", "TRAINING_ROOM", parent_space_id=portion["id"], capacity=20)
    assert big["layout_id"] == layout["id"]
    assert not any(box(big).overlaps(b) for b in [box(portion), *boxes])


def test_given_positions_are_kept_and_unclear_floors_are_left_alone(
    api: TestClient, hub: dict, layout: dict
) -> None:
    mine = space(
        api, hub, "Set by hand", "CABIN", floor_id=hub["floor"]["id"],
        layout_id=layout["id"], x=30, y=20, width=2, height=2,
    )  # fmt: skip
    assert (mine["x"], mine["y"]) == (30, 20)
    # Spaces made before the layout stay as they were.
    assert hub["5A"]["layout_id"] is None
    # With two layouts on the floor, which one is never guessed.
    post(
        api,
        "layouts",
        {
            "property_id": hub["property"]["id"],
            "building_id": hub["building"]["id"],
            "floor_id": hub["floor"]["id"],
            "name": "Second plan",
        },
    )
    unclear = space(api, hub, "5D", "PORTION", floor_id=hub["floor"]["id"])
    assert (unclear["layout_id"], unclear["x"]) == (None, None)


def test_a_workstation_without_a_position_gets_one_with_its_chairs(
    api: TestClient, hub: dict, layout: dict
) -> None:
    response = api.post(
        WS,
        json={
            "property_id": hub["property"]["id"],
            "floor_id": hub["floor"]["id"],
            "name": "WS7",
            "chairs": 4,
        },
    )
    assert response.status_code == 201, response.text
    made = response.json()
    ws = made["workstation"]
    assert (ws["layout_id"], ws["width"], ws["height"]) == (layout["id"], 2, 2)
    cells = {(c["x"], c["y"]) for c in made["chairs"]}
    assert len(cells) == 4
    for chair in made["chairs"]:
        assert chair["layout_id"] == layout["id"] and inside(box(chair), box(ws))


def test_spaces_created_at_the_same_time_never_overlap(
    api: TestClient, hub: dict, layout: dict, db_session: Session
) -> None:
    admin = db_session.query(AppUser).filter(AppUser.role == "ADMIN").one()
    ready, made, failed = threading.Barrier(5), [], []

    def create(n: int) -> None:
        with get_session_factory()() as session:
            actor = session.get(AppUser, admin.id)
            ready.wait()
            try:
                made.append(
                    SpaceService(session, actor).create(
                        {
                            "property_id": uuid.UUID(hub["property"]["id"]),
                            "floor_id": uuid.UUID(hub["floor"]["id"]),
                            "name": f"Room {n}",
                            "space_type": "CABIN",
                            "capacity": 4,
                        }
                    )
                )
            except Exception as exc:
                failed.append(repr(exc))

    threads = [threading.Thread(target=create, args=(n,)) for n in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert failed == [] and len(made) == 5
    boxes = [Box(s.x, s.y, s.width, s.height) for s in made]
    assert all(s.layout_id == uuid.UUID(layout["id"]) for s in made)
    assert not any(a.overlaps(b) for i, a in enumerate(boxes) for b in boxes[i + 1 :])
