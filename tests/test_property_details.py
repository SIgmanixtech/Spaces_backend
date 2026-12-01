# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Property details: what the Create Property form asks for is saved, checked and kept
private (owner request of 1 Dec 2026, migration 0029)."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.db.session import get_session_factory
from app.models.property import Property
from app.schemas.property import PropertyCreate, property_field_rules
from app.services.properties import PropertyService
from app.services.property_address import full_address
from scripts.export_property_fields import ADMIN_COPY, BACKEND_COPY
from tests.test_client_api import priya  # noqa: F401
from tests.test_contract_signing import profile_for
from tests.test_properties import PROPERTIES, create_property, property_payload
from tests.test_resources import V1

PRIVATE = {
    "management_type": "MANAGED",
    "manager_name": "Manager Private-One",
    "contact_name": "Contact Private-Two",
    "contact_phone": "+91 90000 12345",
    "contact_email": "private.contact@example.com",
    "internal_notes": "Private-Three: call before visiting",
}
DETAILS = {
    "address_line2": "Second Floor, East Wing",
    "landmark": "Near the metro",
    "locality": "Kondapur",
    "area_name": "HITEC City",
    "district": "Ranga Reddy",
    "land_area_sqft": 5000.5,
    **PRIVATE,
}


def refused(api: TestClient, **over: object) -> dict:
    """The field problems of a refused property, by field name."""
    response = api.post(PROPERTIES, json=property_payload(**over))
    assert response.status_code == 422, response.text
    return {e["field"].split(".")[-1]: e["message"] for e in response.json()["errors"]}


def test_every_detail_is_saved_edited_and_cleared(api: TestClient) -> None:
    made = create_property(api, **DETAILS)
    saved = api.get(f"{PROPERTIES}/{made['id']}").json()
    assert saved["country"] == "India"
    assert {k: saved[k] for k in DETAILS} == DETAILS
    response = api.patch(
        f"{PROPERTIES}/{made['id']}", json={"manager_name": "New Manager", "contact_email": None}
    )
    assert response.status_code == 200, response.text
    changed = response.json()
    assert (changed["manager_name"], changed["contact_email"]) == ("New Manager", None)
    assert changed["locality"] == "Kondapur"


def test_the_required_fields_are_enforced(api: TestClient) -> None:
    required = {name for name, rule in property_field_rules().items() if rule["required"]}
    assert required == {
        "name",
        "property_type",
        "category",
        "address",
        "city",
        "state",
        "country",
        "postal_code",
    }
    for name in required:
        payload = property_payload()
        payload.pop(name)
        assert api.post(PROPERTIES, json=payload).status_code == 422, name
        assert name in refused(api, **{name: "   "}), name
    assert api.get(PROPERTIES).json()["total"] == 0


@pytest.mark.parametrize(
    ("over", "field"),
    [
        ({"postal_code": "50008"}, "postal_code"),
        ({"postal_code": "050081"}, "postal_code"),
        ({"postal_code": "ABCDEF", "country": " india "}, "postal_code"),
        ({"contact_phone": "call me"}, "contact_phone"),
        ({"contact_email": "not-an-email"}, "contact_email"),
        ({"management_type": "BORROWED"}, "management_type"),
        ({"land_area_sqft": -1}, "land_area_sqft"),
        ({"area_sqft": 10_000_000_000}, "area_sqft"),
        ({"latitude": 91, "longitude": 10}, "latitude"),
        ({"latitude": 17.4}, "longitude"),
        ({"longitude": 78.4}, "longitude"),
    ],
)
def test_wrong_values_are_refused_next_to_their_field(
    api: TestClient, over: dict, field: str
) -> None:
    assert list(refused(api, **over)) == [field]


def test_other_countries_keep_their_own_postal_codes(api: TestClient) -> None:
    assert create_property(api, country="United Kingdom", postal_code="SW1A 1AA")["id"]


def test_the_owner_is_an_existing_company_profile(api: TestClient) -> None:
    first = create_property(api)
    assert first["company_name"] is None
    profile = profile_for(api, first["id"])
    second = create_property(api, name="Second", company_profile_id=profile["id"])
    assert second["company_name"] == profile["legal_name"]
    missing = api.post(
        PROPERTIES, json=property_payload(name="Third", company_profile_id=str(uuid.uuid4()))
    )
    assert missing.status_code == 400, missing.text


def test_the_same_property_is_not_made_twice(api: TestClient) -> None:
    first = create_property(api, name="Sigma Hub")
    again = api.post(PROPERTIES, json=property_payload(name="  sigma   HUB "))
    assert again.status_code == 409 and first["code"] in again.json()["detail"]
    other = create_property(api, name="Sigma Hub", postal_code="500081")  # another place
    moved = api.patch(f"{PROPERTIES}/{other['id']}", json={"postal_code": "500001"})
    assert moved.status_code == 409
    # Saving a property with its own name is not a duplicate.
    same = api.patch(f"{PROPERTIES}/{first['id']}", json={"name": "SIGMA HUB"})
    assert same.status_code == 200, same.text


def test_an_archived_property_does_not_block_its_name(api: TestClient, db_session: Session) -> None:
    first = create_property(api)
    row = db_session.get(Property, uuid.UUID(first["id"]))
    row.archived_at = datetime.now(UTC)
    db_session.commit()
    assert create_property(api)["id"] != first["id"]


def test_the_same_property_sent_at_the_same_moment_is_made_once(db_session: Session) -> None:
    ready = threading.Barrier(4)
    made: list[uuid.UUID] = []
    refusals: list[str] = []
    errors: list[Exception] = []

    def work() -> None:
        try:
            with get_session_factory()() as session:
                values = PropertyCreate.model_validate(property_payload()).model_dump()
                ready.wait(timeout=10)
                made.append(PropertyService(session).create(values).id)
        except ConflictError as exc:
            refusals.append(str(exc))
        except Exception as exc:  # noqa: BLE001  (reported by the assertion below)
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert (errors, len(made), len(refusals)) == ([], 1, 3)


def test_an_older_property_can_still_be_edited(api: TestClient, db_session: Session) -> None:
    """Made before countries were asked, with a PIN and a lone latitude refused today."""
    row = Property(
        name="Old Hub",
        property_type="COMMERCIAL",
        category="OFFICE",
        address="1 Road",
        city="Hyderabad",
        state="Telangana",
        postal_code="5000",
        latitude=17.4,
    )
    db_session.add(row)
    db_session.commit()
    path = f"{PROPERTIES}/{row.id}"
    edited = api.patch(path, json={"description": "Still works"})
    assert edited.status_code == 200, edited.text
    assert edited.json()["country"] is None
    wrong = api.patch(path, json={"country": "India"})
    assert wrong.status_code == 400 and "6 digits" in wrong.json()["detail"]
    fixed = api.patch(path, json={"country": "India", "postal_code": "500081"})
    assert fixed.status_code == 200, fixed.text
    assert api.patch(path, json={"country": None}).status_code == 422


def test_private_details_never_reach_customers(
    api: TestClient, client: TestClient, priya: TestClient
) -> None:
    made = create_property(api, is_published=True, **DETAILS)
    for who in (client, priya):
        listed = who.get(f"{V1}/client/public/properties")
        detail = who.get(f"{V1}/client/public/properties/{made['id']}")
        assert (listed.status_code, detail.status_code) == (200, 200), detail.text
        assert made["name"] in listed.text and made["name"] in detail.text
        for body in (listed.text, detail.text):
            for name, value in PRIVATE.items():
                assert name not in body and str(value) not in body, name
    assert client.get(f"{PROPERTIES}/{made['id']}").status_code == 401
    assert priya.get(f"{PROPERTIES}/{made['id']}").status_code == 403


def test_the_printed_address() -> None:
    old = Property(address="1 Road", city="Hyderabad", state="Telangana", postal_code="500001")
    assert full_address(old) == "1 Road, Hyderabad, Telangana, 500001"  # as before
    new = Property(
        address="1 Road",
        address_line2="East Wing",
        locality="Kondapur",
        area_name="HITEC City",
        city="Hyderabad",
        district="hyderabad",
        state="Telangana",
        postal_code="500084",
        landmark="Near the metro",
    )
    assert full_address(new) == (
        "1 Road, East Wing, Kondapur, HITEC City, Hyderabad, Telangana, 500084"
    )
    new.district = "Ranga Reddy"
    assert "Hyderabad, Ranga Reddy, Telangana" in (full_address(new) or "")
    assert full_address(None) is None


def test_the_shared_rules_files_are_up_to_date() -> None:
    """Out of date? Run: python scripts/export_property_fields.py"""
    assert json.loads(BACKEND_COPY.read_text(encoding="utf-8")) == property_field_rules()
    if ADMIN_COPY.parent.is_dir():  # the admin app is next to the backend
        assert json.loads(ADMIN_COPY.read_text(encoding="utf-8")) == property_field_rules()
