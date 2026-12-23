# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Admin redesign of 23 Dec 2026 (migration 0044): the deposit and clean-up permissions, the
invoice ledger's new filters and columns, payment filters, balances per tenant, and the
Spaces & Bookings views. All names and references are invented."""

from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.services.occupancy import business_today
from app.storage import LocalStorage
from tests.sellers import seller_signed, storage  # noqa: F401  (fixtures)
from tests.test_billing import ADMIN, account_with_contract
from tests.test_client_api import MONDAY, hub, priya  # noqa: F401
from tests.test_payments import act, issued, record, to
from tests.test_team_and_finance import FakeGateway, add_member, as_user, gateway  # noqa: F401

D = Decimal
TODAY = business_today()


@pytest.fixture(autouse=True)
def _signed(seller_signed: dict) -> None:
    """Invoices here are issued, which needs the seller's signature."""


# --- permissions ------------------------------------------------------------------------------


def test_deposits_and_clean_up_need_their_own_permission(
    api: TestClient, gateway: FakeGateway, signing_key, hub: dict
) -> None:
    member = add_member(api, "VIEW_ACCOUNTS", "MANAGE_INVOICES")
    with as_user(signing_key, member["id"]) as asha:
        assert asha.get(f"{ADMIN}/finance/summary").status_code == 200
        assert asha.get(f"{ADMIN}/finance/deposits").status_code == 403
        assert asha.get(f"{ADMIN}/billing/deposits").status_code == 403
        assert asha.get(f"{ADMIN}/invoices/cleanup-preview").status_code == 403
        assert asha.get(f"{ADMIN}/finance/balances").status_code == 403
        # Spaces & Bookings is part of viewing My Accounts (read only).
        assert asha.get(f"{ADMIN}/space-register/summary").status_code == 200
        assert asha.get(f"{ADMIN}/space-register/spaces").status_code == 200
        assert asha.get(f"{ADMIN}/space-register/bookings").status_code == 200
    api.put(
        f"{ADMIN}/team/{member['id']}/permissions",
        json={
            "permissions": [
                "VIEW_ACCOUNTS",
                "VIEW_DEPOSITS",
                "CLEAN_UP_INVOICES",
                "VIEW_REPORTS",
            ]
        },
    )
    with as_user(signing_key, member["id"]) as asha:
        assert asha.get(f"{ADMIN}/finance/deposits").status_code == 200
        assert asha.get(f"{ADMIN}/invoices/cleanup-preview").status_code == 200
        assert asha.get(f"{ADMIN}/finance/balances").status_code == 200
        # Viewing deposits is not managing them, and clean-up is not issuing.
        assert asha.get(f"{ADMIN}/payments").status_code == 403
    labels = {p["key"]: p["label"] for p in api.get(f"{ADMIN}/team/permissions").json()}
    assert labels["VIEW_DEPOSITS"] == "View deposits"
    assert labels["CLEAN_UP_INVOICES"] == "Access invoice clean-up"
    assert labels["VIEW_REPORTS"] == "View balances"


# --- invoices, monthly billing and payments ------------------------------------------------------


def test_the_invoice_ledger_filters_by_entity_origin_and_dates_and_splits_charges(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    account, contract = account_with_contract(api, hub)
    bill = issued(api, account, "10000", contract_id=contract["id"])
    made = api.post(
        f"{ADMIN}/invoices", json={"account_id": account, "invoice_date": TODAY.isoformat()}
    ).json()
    lines = [
        {"category": "SPACE_FEE", "description": "Rent", "amount": "9000"},
        {"category": "MAINTENANCE_FEE", "description": "Maintenance", "amount": "1500"},
        {"category": "REIMBURSEMENT_FEE", "description": "Power", "amount": "500"},
    ]
    assert api.put(f"{ADMIN}/invoices/{made['id']}/lines", json={"lines": lines}).status_code == 200
    paid = record(api, account, bill["total"], allocations=[to(bill, bill["total"])])
    act(api, f"payments/{paid['id']}/verify")

    ledger = api.get(f"{ADMIN}/invoice-ledger").json()
    by_id = {r["invoice_id"]: r for r in ledger["items"]}
    draft = by_id[made["id"]]
    assert (D(draft["rent"]), D(draft["maintenance"]), D(draft["additional"])) == (9000, 1500, 500)
    totals = ledger["totals"]
    assert (totals["draft_count"], totals["issued_count"], totals["paid_count"]) == (1, 1, 1)
    assert totals["outstanding_count"] == 0

    issuer = bill["issuer_id"]
    mine = api.get(f"{ADMIN}/invoice-ledger", params={"company_id": issuer}).json()
    assert {r["invoice_id"] for r in mine["items"]} >= {bill["id"]}
    nobody = "00000000-0000-0000-0000-000000000001"
    assert api.get(f"{ADMIN}/invoice-ledger", params={"company_id": nobody}).json()["total"] == 0
    assert api.get(f"{ADMIN}/invoice-ledger", params={"origin": "HISTORICAL"}).json()["total"] == 0
    assert api.get(f"{ADMIN}/invoice-ledger", params={"origin": "APP"}).json()["total"] == 2
    tomorrow = (TODAY + timedelta(days=1)).isoformat()
    later = api.get(f"{ADMIN}/invoice-ledger", params={"invoice_date_from": tomorrow}).json()
    assert later["total"] == 0
    today = api.get(
        f"{ADMIN}/invoice-ledger",
        params={"invoice_date_from": TODAY.isoformat(), "invoice_date_to": TODAY.isoformat()},
    ).json()
    assert today["total"] == 2
    backwards = api.get(
        f"{ADMIN}/invoice-ledger",
        params={"invoice_date_from": tomorrow, "invoice_date_to": TODAY.isoformat()},
    )
    assert backwards.status_code == 400

    # Payments: by tenant, property, method and date, with the property named.
    tenant_id = api.get(f"{ADMIN}/accounts/{account}").json()["tenant_id"]
    found = api.get(
        f"{ADMIN}/payments",
        params={"tenant_id": tenant_id, "property_id": hub["property"]["id"]},
    ).json()
    assert [p["id"] for p in found["items"]] == [paid["id"]]
    assert found["items"][0]["property_name"] == "Sigma Hub"
    assert api.get(f"{ADMIN}/payments", params={"method": "CASH"}).json()["total"] == 0
    assert api.get(f"{ADMIN}/payments", params={"paid_from": tomorrow}).json()["total"] == 0
    assert (
        api.get(
            f"{ADMIN}/payments", params={"paid_from": tomorrow, "paid_to": TODAY.isoformat()}
        ).status_code
        == 400
    )


def test_balances_per_tenant_add_up_to_the_summary(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    first, contract = account_with_contract(api, hub)
    bill = issued(api, first, "10000")
    paid = record(api, first, "4000", allocations=[to(bill, "4000")])
    act(api, f"payments/{paid['id']}/verify")
    advance = record(api, first, "3000", purpose="ADVANCE")
    act(api, f"payments/{advance['id']}/verify")

    rows = api.get(f"{ADMIN}/finance/balances").json()
    summary = api.get(f"{ADMIN}/finance/summary").json()
    assert rows["total"] == len(rows["items"]) >= 1
    for field in ("billed", "paid", "closing_balance", "advance_received", "deposit_received"):
        assert sum(D(r[field]) for r in rows["items"]) == D(summary[field]), field
    row = rows["items"][0]
    assert (D(row["paid"]), D(row["advance_remaining"])) == (4000, 3000)
    assert api.get(f"{ADMIN}/finance/balances", params={"search": "nobody"}).json()["total"] == 0


# --- spaces and bookings ------------------------------------------------------------------------


def test_spaces_and_bookings_follow_the_allocation_rules(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    _, contract = account_with_contract(api, hub)  # Cabin 1 from MONDAY + 60 days
    start = MONDAY + timedelta(days=1, hours=4)
    made = api.post(
        f"{ADMIN}/bookings",
        json={
            "property_id": hub["property"]["id"],
            "space_id": hub["seat1"]["id"],
            "customer_name": "Walk-in Guest",
            "start_at": start.isoformat(),
            "end_at": (start + timedelta(hours=3)).isoformat(),
            "status": "CONFIRMED",
        },
    )
    assert made.status_code == 201, made.text
    booking = made.json()

    spaces = api.get(f"{ADMIN}/space-register/spaces", params={"page_size": 50}).json()
    by_name = {s["name"]: s for s in spaces["items"]}
    # Structural spaces (the whole floor) are not listed as rentable spaces.
    assert "Floor 5" not in by_name
    cabin = by_name["Cabin 1"]
    assert cabin["contract_reference"] == contract["reference"]
    assert D(cabin["monthly_rent"]) == 12000
    assert (cabin["building_name"], cabin["floor_name"]) == ("Tower A", "Floor 5")
    assert by_name["Seat 1"]["booking_reference"] == booking["reference"]
    assert spaces["total"] == len(spaces["items"])
    found = api.get(f"{ADMIN}/space-register/spaces", params={"search": "seat"}).json()
    assert {s["name"] for s in found["items"]} == {"Seat 1", "Seat 2"}
    for status in ("AVAILABLE", "OCCUPIED"):
        listed = api.get(f"{ADMIN}/space-register/spaces", params={"status": status}).json()
        assert all(s["status"] == status for s in listed["items"])

    summary = api.get(
        f"{ADMIN}/space-register/summary", params={"property_id": hub["property"]["id"]}
    ).json()
    assert summary["total_spaces"] == spaces["total"]
    assert (
        summary["available"]
        + summary["reserved"]
        + summary["booked"]
        + summary["occupied"]
        + summary["unavailable"]
        == summary["total_spaces"]
    )
    assert summary["active_bookings"] >= 1

    # Bookings and history are kept apart; the detail names the space and its invoices.
    upcoming = api.get(f"{ADMIN}/space-register/bookings", params={"history": False}).json()
    assert booking["id"] in {b["id"] for b in upcoming["items"]}
    history = api.get(f"{ADMIN}/space-register/bookings", params={"history": True}).json()
    assert booking["id"] not in {b["id"] for b in history["items"]}
    detail = api.get(f"{ADMIN}/space-register/bookings/{booking['id']}").json()
    assert detail["booking"]["reference"] == booking["reference"]
    # Confirming a booking drafts its invoice; nothing is issued or paid yet.
    assert detail["space_type"] == "SEAT" and detail["payment_state"] == "DRAFT"
    assert [i["status"] for i in detail["invoices"]] == ["DRAFT"]
    assert any("Walk-in Guest" in e["message"] or e["action"] for e in detail["history"])

    # Availability over dates: the contract and the booking are in the way, by the same
    # rules that accept a booking.
    day = (MONDAY + timedelta(days=1)).date()
    free = api.get(
        f"{ADMIN}/space-register/availability",
        params={
            "property_id": hub["property"]["id"],
            "date_from": day.isoformat(),
            "date_to": day.isoformat(),
        },
    ).json()
    states = {r["name"]: r["status"] for r in free["spaces"]}
    assert states["Seat 1"] == "BOOKED"
    assert states["Seat 2"] == "AVAILABLE"
    assert states["Open Bay"] == "PARTLY_TAKEN"  # a seat inside it is booked
    leased = (MONDAY + timedelta(days=70)).date()
    later = api.get(
        f"{ADMIN}/space-register/availability",
        params={
            "property_id": hub["property"]["id"],
            "date_from": leased.isoformat(),
            "date_to": leased.isoformat(),
        },
    ).json()
    states = {r["name"]: (r["status"], r["held_by"]) for r in later["spaces"]}
    assert states["Cabin 1"] == ("OCCUPIED", contract["reference"])
    assert states["Portion 5A"][0] == "PARTLY_TAKEN"
    assert later["occupied"] >= 1 and later["available"] >= 1
    backwards = api.get(
        f"{ADMIN}/space-register/availability",
        params={
            "property_id": hub["property"]["id"],
            "date_from": leased.isoformat(),
            "date_to": day.isoformat(),
        },
    )
    assert backwards.status_code == 400
