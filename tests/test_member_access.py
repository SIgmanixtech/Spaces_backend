# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Member access (16 Dec 2026): passes from bookings and contracts, short-lived signed QR
codes decided on the server, door rules, hours, revocation, members, the append-only log,
member-only workspace information and the website enquiry form."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.main import app
from app.models import AccessCredential, Lead, LeadNote, Tenant
from app.services import access
from app.services.access import within_hours
from tests.test_billing import ADMIN
from tests.test_client_api import book, hub, priya, ravi  # noqa: F401
from tests.test_properties import create_property
from tests.test_resources import V1

CLIENT = f"{V1}/client"
DEVICES = f"{V1}/devices"
IST = ZoneInfo("Asia/Kolkata")


def _today() -> datetime:
    return datetime.now(IST)


def tenant_of(db: Session, email: str) -> Tenant:
    tenant = db.scalar(select(Tenant).where(Tenant.email == email))
    assert tenant is not None
    return tenant


def live_contract(api: TestClient, tenant: Tenant, hub: dict, space: str = "cabin") -> dict:
    created = api.post(
        f"{ADMIN}/contracts",
        json={
            "tenant_id": str(tenant.id),
            "property_id": hub["property"]["id"],
            "space_id": hub[space]["id"],
            "start_date": str((_today() - timedelta(days=5)).date()),
            "monthly_rent": 12000,
            "activate": True,
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "ACTIVE"
    return created.json()


def device(api: TestClient, hub: dict, kind: str = "ENTRANCE", **extra: object) -> dict:
    body = {"property_id": hub["property"]["id"], "name": f"{kind} door", "kind": kind, **extra}
    made = api.post(f"{ADMIN}/access/devices", json=body)
    assert made.status_code == 201, made.text
    return made.json()


def scan(dev: dict, code: str) -> dict:
    response = TestClient(app).post(
        f"{DEVICES}/access/scan", json={"code": code}, headers={"X-Device-Key": dev["device_key"]}
    )
    assert response.status_code == 200, response.text
    return response.json()


def only_pass(client: TestClient) -> dict:
    passes = client.get(f"{CLIENT}/access/passes")
    assert passes.status_code == 200, passes.text
    assert len(passes.json()) == 1, passes.json()
    return passes.json()[0]


def code_for(client: TestClient, pass_id: str, expected: int = 200) -> str:
    response = client.post(f"{CLIENT}/access/passes/{pass_id}/code")
    assert response.status_code == expected, response.text
    return response.json().get("code", "") if expected == 200 else response.json()["detail"]


def test_a_contract_pass_opens_the_right_doors_once_per_code(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session
) -> None:
    live_contract(api, tenant_of(db_session, "priya@example.com"), hub)
    mine = only_pass(priya)
    assert (mine["source"], mine["status"], mine["space_name"]) == ("CONTRACT", "ACTIVE", "Cabin 1")
    assert mine["property_name"] == "Sigma Hub"

    entrance = device(api, hub)
    assert "device_key" in entrance and entrance["key_hint"] == entrance["device_key"][-4:]
    listed = api.get(f"{ADMIN}/access/devices").json()
    assert "device_key" not in listed[0] and listed[0]["health"] == "NEVER_SEEN"

    code = code_for(priya, mine["id"])
    assert code.startswith("SMX1.") and "priya" not in code  # no personal details
    assert scan(entrance, code)["result"] == "GRANTED"
    replay = scan(entrance, code)
    assert (replay["result"], replay["reason"]) == ("DENIED", "CODE_ALREADY_USED")
    assert scan(entrance, code_for(priya, mine["id"]))["result"] == "GRANTED"
    assert api.get(f"{ADMIN}/access/devices").json()[0]["health"] == "ONLINE"

    # Doors of spaces: her cabin, the portion that contains it; not the other portion's seat.
    cabin = device(api, hub, "SPACE", space_id=hub["cabin"]["id"])
    portion = device(api, hub, "SPACE", space_id=hub["5A"]["id"])
    seat = device(api, hub, "SPACE", space_id=hub["seat1"]["id"])
    assert scan(cabin, code_for(priya, mine["id"]))["result"] == "GRANTED"
    assert scan(portion, code_for(priya, mine["id"]))["result"] == "GRANTED"
    assert scan(seat, code_for(priya, mine["id"]))["reason"] == "WRONG_DOOR"

    parking = device(api, hub, "PARKING")
    assert scan(parking, code_for(priya, mine["id"]))["reason"] == "NO_PARKING"
    api.patch(f"{ADMIN}/access/passes/{mine['id']}", json={"parking": True})
    assert scan(parking, code_for(priya, mine["id"]))["result"] == "GRANTED"

    other = create_property(api, name="Nexus One")
    elsewhere = device(api, {"property": other})
    assert scan(elsewhere, code_for(priya, mine["id"]))["reason"] == "WRONG_PROPERTY"

    # Codes that are not ours, or too old.
    good = code_for(priya, mine["id"])
    tampered = good[:-3] + ("AAA" if not good.endswith("AAA") else "BBB")
    assert scan(entrance, tampered)["reason"] == "INVALID_CODE"
    assert scan(entrance, "a booking id")["reason"] == "INVALID_CODE"
    old, _ = access.sign_code(
        db_session.get(AccessCredential, mine["id"]).id, datetime.now(UTC) - timedelta(minutes=2)
    )
    assert scan(entrance, old)["reason"] == "CODE_EXPIRED"

    # A disabled device refuses everything; an unknown key is not a device.
    api.patch(f"{ADMIN}/access/devices/{entrance['id']}", json={"status": "DISABLED"})
    assert scan(entrance, code_for(priya, mine["id"]))["reason"] == "DEVICE_DISABLED"
    unknown = TestClient(app).post(
        f"{DEVICES}/access/scan", json={"code": good}, headers={"X-Device-Key": "smxd_nope"}
    )
    assert unknown.status_code == 401

    # Replacing a key stops the old one at once.
    replaced = api.post(f"{ADMIN}/access/devices/{cabin['id']}/key").json()
    assert replaced["device_key"] != cabin["device_key"]
    stale = TestClient(app).post(
        f"{DEVICES}/access/scan", json={"code": good}, headers={"X-Device-Key": cabin["device_key"]}
    )
    assert stale.status_code == 401

    log = api.get(f"{ADMIN}/access/events").json()
    assert {e["reason"] for e in log} >= {"OK", "CODE_ALREADY_USED", "WRONG_DOOR", "NO_PARKING"}
    assert all(e["simulated"] is False for e in log)


def test_revoking_stops_a_pass_at_once_and_reinstating_restores_it(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session
) -> None:
    live_contract(api, tenant_of(db_session, "priya@example.com"), hub)
    mine = only_pass(priya)
    entrance = device(api, hub)
    shown = code_for(priya, mine["id"])  # already on her screen

    assert (
        api.post(f"{ADMIN}/access/passes/{mine['id']}/revoke", json={"reason": "x"}).status_code
        == 422
    )
    revoked = api.post(f"{ADMIN}/access/passes/{mine['id']}/revoke", json={"reason": "Lost phone"})
    assert revoked.json()["status"] == "REVOKED"
    assert scan(entrance, shown)["reason"] == "REVOKED"
    assert "revoked" in code_for(priya, mine["id"], expected=409)
    assert only_pass(priya)["status"] == "REVOKED"

    api.post(f"{ADMIN}/access/passes/{mine['id']}/reinstate")
    assert scan(entrance, code_for(priya, mine["id"]))["result"] == "GRANTED"
    history = api.get(f"{ADMIN}/activity", params={"entity_type": "access_credentials"})
    if history.status_code == 200:
        text_ = str(history.json())
        assert "Lost phone" in text_


def test_ordinary_hours_apply_to_contracts_unless_after_hours_is_allowed(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session
) -> None:
    live_contract(api, tenant_of(db_session, "priya@example.com"), hub)
    mine = only_pass(priya)
    entrance = device(api, hub)
    now = _today()
    # A window that is certainly not now, in the property's time zone.
    opens = (now + timedelta(hours=2)).time().replace(second=0, microsecond=0)
    closes = (now + timedelta(hours=3)).time().replace(second=0, microsecond=0)
    saved = api.put(
        f"{ADMIN}/properties/{hub['property']['id']}/member-info",
        json={"opens_at": opens.isoformat(), "closes_at": closes.isoformat()},
    )
    assert saved.status_code == 200, saved.text
    assert scan(entrance, code_for(priya, mine["id"]))["reason"] == "OUTSIDE_HOURS"
    api.patch(f"{ADMIN}/access/passes/{mine['id']}", json={"after_hours": True})
    assert scan(entrance, code_for(priya, mine["id"]))["result"] == "GRANTED"

    half = api.put(
        f"{ADMIN}/properties/{hub['property']['id']}/member-info", json={"opens_at": "09:00:00"}
    )
    assert half.status_code == 400


@pytest.mark.parametrize(
    ("local", "opens", "closes", "inside"),
    [
        (time(10, 0), time(9, 0), time(18, 0), True),
        (time(18, 0), time(9, 0), time(18, 0), False),
        (time(23, 30), time(20, 0), time(6, 0), True),  # night shift across midnight
        (time(5, 59), time(20, 0), time(6, 0), True),
        (time(12, 0), time(20, 0), time(6, 0), False),
        (time(3, 0), None, None, True),
    ],
)
def test_hours_are_read_in_the_property_time_zone(
    local: time, opens: time | None, closes: time | None, inside: bool
) -> None:
    moment = datetime.combine(datetime(2026, 12, 16).date(), local, tzinfo=IST)
    # The member's phone zone never matters: the same instant in UTC decides the same way.
    assert within_hours(moment.astimezone(UTC), opens, closes) is inside


def test_booking_passes_follow_the_booking(api: TestClient, hub: dict, priya: TestClient) -> None:
    booking = book(priya, hub["seat1"])
    assert priya.get(f"{CLIENT}/access/passes").json() == []  # a request is not entitlement
    assert api.post(f"{V1}/bookings/{booking['id']}/confirm").status_code == 200
    mine = only_pass(priya)
    assert (mine["source"], mine["status"], mine["reference"]) == (
        "BOOKING",
        "UPCOMING",
        booking["reference"],
    )
    assert "not valid yet" in code_for(priya, mine["id"], expected=409)
    cancelled = api.post(f"{V1}/bookings/{booking['id']}/cancel", json={"reason": "Changed plans"})
    assert cancelled.status_code == 200, cancelled.text
    assert priya.get(f"{CLIENT}/access/passes").json() == []


def test_members_get_passes_and_workspace_but_never_the_tenants_money(
    api: TestClient, hub: dict, priya: TestClient, ravi: TestClient, db_session: Session
) -> None:
    acme = tenant_of(db_session, "priya@example.com")
    live_contract(api, acme, hub)
    entrance = device(api, hub)
    assert ravi.get(f"{CLIENT}/access/passes").json() == []

    missing = api.post(f"{ADMIN}/tenants/{acme.id}/members", json={"email": "nobody@example.com"})
    assert missing.status_code == 404
    self_add = api.post(f"{ADMIN}/tenants/{acme.id}/members", json={"email": "priya@example.com"})
    assert self_add.status_code == 409
    added = api.post(f"{ADMIN}/tenants/{acme.id}/members", json={"email": "ravi@example.com"})
    assert added.status_code == 201, added.text
    member = added.json()
    assert (member["role"], member["status"]) == ("MEMBER", "ACTIVE")
    roles = [m["role"] for m in api.get(f"{ADMIN}/tenants/{acme.id}/members").json()]
    assert roles == ["REPRESENTATIVE", "MEMBER"]
    again = api.post(f"{ADMIN}/tenants/{acme.id}/members", json={"email": "ravi@example.com"})
    assert again.status_code == 409

    theirs = only_pass(ravi)
    assert theirs["member_name"] == "ravi" and theirs["source"] == "CONTRACT"
    shown = code_for(ravi, theirs["id"])
    # Ravi's contracts and invoices are his own tenant's (none), never Acme's.
    assert ravi.get(f"{V1}/customer/contracts").json() == []
    # A pass is the holder's own: Priya cannot ask for a code from Ravi's pass.
    assert priya.post(f"{CLIENT}/access/passes/{theirs['id']}/code").status_code == 404

    suspended = api.patch(f"{ADMIN}/tenant-members/{member['id']}", json={"status": "SUSPENDED"})
    assert suspended.json()["status"] == "SUSPENDED"
    assert scan(entrance, shown)["reason"] == "MEMBER_SUSPENDED"
    assert ravi.get(f"{CLIENT}/access/passes").json() == []
    assert ravi.get(f"{CLIENT}/workspace").json() == []

    api.patch(f"{ADMIN}/tenant-members/{member['id']}", json={"status": "ACTIVE"})
    assert scan(entrance, code_for(ravi, theirs["id"]))["result"] == "GRANTED"

    prepared = api.post(f"{ADMIN}/tenants/{acme.id}/access-passes")
    assert prepared.status_code == 200
    assert {p["member_email"] for p in prepared.json()} == {"priya@example.com", "ravi@example.com"}


def test_workspace_information_is_for_current_members_only(
    api: TestClient, hub: dict, priya: TestClient, ravi: TestClient, db_session: Session
) -> None:
    live_contract(api, tenant_of(db_session, "priya@example.com"), hub)
    url = f"{ADMIN}/properties/{hub['property']['id']}/member-info"
    body = {
        "visible_to_members": False,
        "wifi_network": "SigmaHub-Members",
        "wifi_password": "correct horse battery",
        "wifi_password_visible": True,
        "ac_available": True,
        "access_instructions": "Show your QR code at the lobby reader.",
    }
    saved = api.put(url, json=body).json()
    assert saved["wifi_password_set"] is True and "wifi_password" not in saved
    assert "correct horse" not in str(api.get(url).json())

    hidden = priya.get(f"{CLIENT}/workspace").json()
    assert [w["property_name"] for w in hidden] == ["Sigma Hub"]
    assert hidden[0]["wifi_network"] is None and hidden[0]["wifi_password"] is None

    api.put(url, json={**body, "visible_to_members": True, "wifi_password": None})
    shown = priya.get(f"{CLIENT}/workspace").json()[0]
    assert shown["wifi_network"] == "SigmaHub-Members"
    assert shown["wifi_password"] == "correct horse battery"  # kept when left out
    assert shown["spaces"] == ["Cabin 1"] and shown["ac_available"] is True

    # Someone without a pass here sees nothing, and the public catalogue never shows it.
    assert ravi.get(f"{CLIENT}/workspace").json() == []
    public = TestClient(app).get(f"{V1}/public/properties/{hub['property']['id']}").text
    assert "correct horse" not in public and "SigmaHub-Members" not in public

    api.put(url, json={**body, "visible_to_members": True, "wifi_password_visible": False})
    assert priya.get(f"{CLIENT}/workspace").json()[0]["wifi_password"] is None


def test_simulated_scans_are_logged_as_simulated_and_the_log_cannot_be_rewritten(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session
) -> None:
    live_contract(api, tenant_of(db_session, "priya@example.com"), hub)
    mine = only_pass(priya)
    sim = device(api, hub, adapter="SIMULATOR")
    tried = api.post(
        f"{ADMIN}/access/devices/{sim['id']}/simulate", json={"code": code_for(priya, mine["id"])}
    )
    assert tried.json()["result"] == "GRANTED"
    event = api.get(f"{ADMIN}/access/events").json()[0]
    assert event["simulated"] is True and event["member_name"] == "priya"
    assert event["reference"] and event["device_name"] == "ENTRANCE door"
    assert api.get(f"{ADMIN}/access/devices").json()[0]["health"] == "NEVER_SEEN"

    for statement in (
        "UPDATE access_events SET result = 'DENIED'",
        "DELETE FROM access_events",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            db_session.execute(text(statement))
        db_session.rollback()

    adapters = {a["adapter"]: a for a in api.get(f"{ADMIN}/access/adapters").json()}
    assert adapters["BIOMAX"]["verified"] is False
    assert set(adapters["BIOMAX"]["capabilities"].values()) >= {"Not verified"}
    biomax = device(api, hub, adapter="BIOMAX", vendor="BioMax", model="N-MULTIBIO500")
    assert biomax["adapter_verified"] is False


def test_access_endpoints_need_the_right_account(
    client: TestClient, api: TestClient, hub: dict, priya: TestClient
) -> None:
    assert client.get(f"{CLIENT}/access/passes").status_code == 401
    assert client.get(f"{CLIENT}/workspace").status_code == 401
    assert api.get(f"{CLIENT}/access/passes").status_code == 403  # an admin is not a customer
    for path in ("access/passes", "access/devices", "access/events", "access/adapters"):
        assert priya.get(f"{ADMIN}/{path}").status_code == 403
        assert client.get(f"{ADMIN}/{path}").status_code == 401
    space_door = api.post(
        f"{ADMIN}/access/devices",
        json={"property_id": hub["property"]["id"], "name": "Cabin", "kind": "SPACE"},
    )
    assert space_door.status_code == 400
    assert TestClient(app).get(f"{V1}/public/capabilities").json()["qr_access"] is True


def test_the_website_enquiry_becomes_a_lead_and_bots_are_dropped(
    hub: dict, db_session: Session, api: TestClient
) -> None:
    visitor = TestClient(app)
    body = {
        "full_name": "Anita Rao",
        "company_name": "Rao Design",
        "email": "anita@rao.example",
        "phone": "+91 98765 43210",
        "property_id": hub["property"]["id"],
        "workspace_type": "CABIN",
        "area_sqft": 400,
        "start_date": str((_today() + timedelta(days=30)).date()),
        "requirements": "Ten people, a meeting room twice a week.",
    }
    sent = visitor.post(f"{V1}/client/public/inquiries", json=body)
    assert sent.status_code == 202, sent.text
    assert sent.json()["received"] is True and "LD-" not in sent.text  # no internal reference
    lead = db_session.scalar(select(Lead).where(Lead.contact_email == "anita@rao.example"))
    assert lead is not None and lead.source == "WEBSITE" and lead.space_type == "CABIN"
    assert int(lead.area_sqft) == 400 and lead.created_by is None
    note = db_session.scalar(select(LeadNote).where(LeadNote.lead_id == lead.id))
    assert note is not None and "meeting room" in note.body

    bot = visitor.post(
        f"{V1}/client/public/inquiries",
        json={**body, "email": "bot@spam.example", "website": "http://spam"},
    )
    assert bot.status_code == 202
    assert db_session.scalar(select(Lead).where(Lead.contact_email == "bot@spam.example")) is None

    hidden = create_property(api, name="Draft Tower", is_published=False)
    refused = visitor.post(
        f"{V1}/client/public/inquiries",
        json={**body, "email": "x@y.example", "property_id": hidden["id"]},
    )
    assert refused.status_code == 404
    assert (
        visitor.post(f"{V1}/client/public/inquiries", json={**body, "email": "nope"}).status_code
        == 422
    )
    assert (
        visitor.post(f"{V1}/client/public/inquiries", json={**body, "phone": "abc"}).status_code
        == 422
    )
