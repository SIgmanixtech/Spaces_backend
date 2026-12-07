# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""The admin bell (owner request of 7 Dec 2026): what makes a notification, who gets it,
once each, and reading them. Every name here is invented. Needs the migrated test
database."""

import uuid
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.crm import Lead
from app.models.notification import Notification
from app.models.tenant import TenantOccupancy
from app.models.user import AppUser
from app.services import notifications as bell
from app.services.contracts import ContractService
from app.services.occupancy import business_today
from tests.test_agreements import storage  # noqa: F401
from tests.test_client_access import contract_for, new_tenant
from tests.test_client_api import MONDAY, book, hub, priya  # noqa: F401
from tests.test_crm import CRM, lead
from tests.test_resources import V1

BELL = f"{V1}/admin/notifications"
CUSTOMER = f"{V1}/client"
TODAY = business_today()


@pytest.fixture(autouse=True)
def checks_every_time(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bell, "CHECK_EVERY_SECONDS", -1)


def mine(api: TestClient) -> dict:
    response = api.get(BELL)
    assert response.status_code == 200, response.text
    return response.json()


def kinds(api: TestClient) -> list[str]:
    return [n["kind"] for n in mine(api)["items"]]


def test_a_customer_booking_request_rings_the_bell_once_and_is_read(
    api: TestClient, hub: dict, priya: TestClient
) -> None:
    assert mine(api) == {"items": [], "unread": 0}
    made = book(priya, hub["seat1"])
    seen = mine(api)
    [item] = seen["items"]
    assert (item["kind"], item["title"], item["link"]) == (
        "BOOKING_REQUEST",
        "Booking request",
        "/bookings",
    )
    assert made["reference"] in item["message"] and seen["unread"] == 1
    assert mine(api)["unread"] == 1  # listing again adds nothing
    read = api.post(f"{BELL}/{item['id']}/read").json()
    assert read["read_at"] and mine(api)["unread"] == 0
    # Customers have no bell.
    assert priya.get(BELL).status_code == 403


def test_follow_ups_due_go_to_their_owner_once_however_often_it_checks(
    api: TestClient, admin_user: AppUser, db_session: Session
) -> None:
    made = lead(api, owner_id=str(admin_user.id))
    url = f"{CRM}/leads/{made['id']}/tasks"
    api.post(url, json={"title": "Send floor plan", "due_date": TODAY.isoformat()})
    api.post(url, json={"title": "Later", "due_date": (TODAY + timedelta(days=3)).isoformat()})
    for _ in range(3):
        items = mine(api)["items"]
    assert [(i["kind"], i["title"]) for i in items] == [("FOLLOW_UP_DUE", "Follow-up due today")]
    assert '"Send floor plan"' in items[0]["message"]
    assert items[0]["link"] == f"/crm/leads/{made['id']}"
    # Another admin's notification is not mine to read.
    other = AppUser(id=uuid.uuid4(), email="other-admin@example.com", role="ADMIN", is_active=True)
    db_session.add(other)
    db_session.commit()
    bell.notify(
        db_session,
        bell.NotificationKind.NEW_LEAD,
        title="t",
        message="m",
        link=None,
        key="x",
        to=[other.id],
    )
    db_session.commit()
    theirs = db_session.scalar(select(Notification.id).where(Notification.recipient_id == other.id))
    assert api.post(f"{BELL}/{theirs}/read").status_code == 404
    assert len(mine(api)["items"]) == 1
    marked = api.post(f"{BELL}/read-all").json()
    assert marked == {"marked": 1} and mine(api)["unread"] == 0


def test_dates_ring_the_bell_contracts_ending_holds_ending_and_check_back(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    # An active contract ending within 60 days.
    ending = contract_for(api, new_tenant(api), hub)
    end = TODAY + timedelta(days=30)
    db_session.execute(
        update(TenantOccupancy)
        .where(TenantOccupancy.id == uuid.UUID(ending["id"]))
        .values(start_date=TODAY - timedelta(days=300), end_date=end)
    )
    # An on-hold lead whose check-back date has come.
    held = lead(api, company_name="Beta LLP")
    api.post(f"{CRM}/leads/{held['id']}/hold", json={"until": str(TODAY + timedelta(days=2))})
    db_session.execute(
        update(Lead).where(Lead.id == uuid.UUID(held["id"])).values(hold_until=TODAY)
    )
    db_session.commit()
    items = mine(api)["items"]
    found = {i["kind"]: i for i in items}
    assert set(found) == {"CONTRACT_ENDING", "LEAD_CHECK_BACK"}
    assert ending["reference"] in found["CONTRACT_ENDING"]["message"]
    assert found["CONTRACT_ENDING"]["link"] == "/contract-pipeline"
    assert held["reference"] in found["LEAD_CHECK_BACK"]["message"]
    assert len(mine(api)["items"]) == 2  # once each


def test_more_time_asked_rings_the_bell(api: TestClient, hub: dict, db_session: Session) -> None:
    owner = new_tenant(api)
    service = ContractService(db_session, None)
    row = service.request(
        {
            "tenant_id": uuid.UUID(owner["id"]),
            "property_id": uuid.UUID(hub["property"]["id"]),
            "space_id": uuid.UUID(hub["cabin"]["id"]),
            "start_date": TODAY + timedelta(days=20),
            "end_date": TODAY + timedelta(days=200),
        }
    )
    service.ask_hold_extension(row, TODAY + timedelta(days=12), "Board approval")
    [item] = mine(api)["items"]
    assert (item["kind"], item["link"]) == ("HOLD_EXTENSION", "/contracts")
    assert row.reference in item["message"]


def test_a_rental_request_from_the_client_app_rings_the_bell(
    api: TestClient, hub: dict, priya: TestClient
) -> None:
    body = {
        "space_id": hub["cabin"]["id"],
        "duration": "QUARTERLY",
        "start_date": str(TODAY + timedelta(days=20)),
    }
    made = priya.post(f"{CUSTOMER}/rental-requests", json=body)
    assert made.status_code == 201, made.text
    [item] = mine(api)["items"]
    assert (item["kind"], item["title"]) == ("NEW_LEAD", "Rental request")
    assert item["link"] == f"/crm/leads/{made.json()['id']}"
    assert "Cabin 1" in item["message"] and "3 month(s)" in item["message"]


def test_a_contract_request_and_a_meta_lead_ring_the_bell(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session, admin_user: AppUser
) -> None:
    mine_booking = book(priya, hub["seat1"])
    start = (MONDAY + timedelta(days=3)).date()
    request = priya.post(
        f"{CUSTOMER}/bookings/{mine_booking['id']}/contract",
        json={"start_date": str(start), "months": 3},
    )
    assert request.status_code == 201, request.text
    found = {i["kind"]: i for i in mine(api)["items"]}
    assert found["CONTRACT_REQUEST"]["link"] == "/contracts"
    assert request.json()["reference"] in found["CONTRACT_REQUEST"]["message"]

    from app.services.crm import CrmService

    meta = CrmService(db_session, None).insert(  # type: ignore[arg-type]
        {"source": "META_ADS", "contact_name": "Asha Rao"}, how=" from Meta Ads"
    )
    db_session.commit()
    item = next(i for i in mine(api)["items"] if i["title"] == "New lead from Meta Ads")
    assert meta.reference in item["message"] and item["link"] == f"/crm/leads/{meta.id}"
    # Leads typed in by the team ring nothing.
    lead(api, company_name="Typed In Ltd")
    assert [i["title"] for i in mine(api)["items"]].count("New lead from Meta Ads") == 1
