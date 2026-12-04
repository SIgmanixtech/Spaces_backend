# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Automatic monthly and booking invoice drafts, and invoice PDFs (owner request of
1 Dec 2026, migration 0028). Needs the migrated test database."""

from __future__ import annotations

import io
import threading
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.db.session import get_session_factory
from app.models import Tenant, TenantOccupancy
from app.models.booking import Booking
from app.models.invoice import Invoice
from app.services.invoice_drafts import MonthlyDrafts, contract_month
from app.services.invoice_pdf import _text
from app.services.occupancy import business_today
from tests.sellers import images, seller_signed, sign, signed_seller, storage  # noqa: F401
from tests.test_client_access import new_tenant
from tests.test_client_api import hub, priya, ravi  # noqa: F401
from tests.test_contract_signing import profile_for
from tests.test_resources import V1

IST = ZoneInfo("Asia/Kolkata")
ADMIN = f"{V1}/admin"
CLIENT = f"{V1}/client"
BANK = {
    "bank_name": "Yes Bank",
    "bank_account_name": "SIGMANIX TEST",
    "bank_account_number": "000111222333",
    "bank_ifsc": "YESB0001196",
}


def contract(api: TestClient, tenant_id: str, hub: dict, space: str = "cabin", **over) -> dict:
    body = {
        "tenant_id": tenant_id,
        "property_id": hub["property"]["id"],
        "space_id": hub[space]["id"],
        "start_date": (business_today() - timedelta(days=3)).isoformat(),
        "monthly_rent": 12000,
        "activate": True,
        **over,
    }
    made = api.post(f"{ADMIN}/contracts", json=body)
    assert made.status_code == 201, made.text
    return made.json()


def run(api: TestClient) -> dict:
    response = api.post(f"{ADMIN}/invoices/monthly-drafts")
    assert response.status_code == 200, response.text
    return response.json()


def invoices(api: TestClient, **query: str) -> list[dict]:
    response = api.get(f"{ADMIN}/invoices", params={"page_size": 100, **query})
    assert response.status_code == 200, response.text
    return response.json()["items"]


def book(api: TestClient, hub: dict, *, days: int = 4, expected: int = 201, **over) -> dict:
    start = (datetime.now(IST) + timedelta(days=days)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    body = {
        "property_id": hub["property"]["id"],
        "space_id": hub["seat1"]["id"],
        "customer_name": "Ravi Kumar",
        "customer_email": "ravi.booking@sigmanix-test.in",
        "start_at": start.isoformat(),
        "end_at": (start + timedelta(hours=4)).isoformat(),
        **over,
    }
    made = api.post(f"{ADMIN}/bookings", json=body)
    assert made.status_code == expected, made.text
    return made.json()


def act(api: TestClient, booking: dict, step: str, expected: int = 200) -> dict:
    response = api.post(f"{ADMIN}/bookings/{booking['id']}/{step}", json={})
    assert response.status_code == expected, response.text
    return response.json()


def issue(api: TestClient, invoice: dict) -> dict:
    response = api.post(f"{ADMIN}/invoices/{invoice['id']}/issue")
    assert response.status_code == 200, response.text
    return response.json()


def pdf_text(response) -> str:
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/pdf"
    assert "no-store" in response.headers["cache-control"]
    pages = PdfReader(io.BytesIO(response.content)).pages
    return " ".join(" ".join(p.extract_text() for p in pages).split())


# --- monthly ----------------------------------------------------------------------------


def test_contract_months_follow_the_start_date() -> None:
    assert contract_month(date(2026, 1, 15), date(2026, 12, 14)) == (
        date(2026, 11, 15),
        date(2026, 12, 14),
    )
    assert contract_month(date(2026, 1, 15), date(2026, 12, 15))[0] == date(2026, 12, 15)
    # A start on the 31st: every day is in exactly one month, with no gap or overlap.
    anchor, seen = date(2026, 1, 31), set()
    for n in range(800):
        day = anchor + timedelta(days=n)
        start, end = contract_month(anchor, day)
        assert start <= day <= end
        seen.add((start, end))
    months = sorted(seen)
    assert all(b[0] == a[1] + timedelta(days=1) for a, b in zip(months, months[1:], strict=False))


def test_one_monthly_draft_per_contract_and_never_twice(api: TestClient, hub: dict) -> None:
    tenant = new_tenant(api)
    made = contract(api, tenant["id"], hub)
    first = run(api)
    assert (len(first["created"]), first["already_drafted"], first["skipped"]) == (1, 0, [])
    [draft] = invoices(api)
    start, end = contract_month(date.fromisoformat(made["start_date"]), business_today())
    assert (draft["status"], draft["automatic"], draft["contract_id"]) == (
        "DRAFT",
        "MONTHLY",
        made["id"],
    )
    assert (draft["period_start"], draft["period_end"]) == (start.isoformat(), end.isoformat())
    assert [(x["category"], float(x["amount"])) for x in draft["lines"]] == [("SPACE_FEE", 12000.0)]
    # The rent is there already, so it is not suggested a second time.
    assert api.get(f"{ADMIN}/invoices/{draft['id']}/suggestions").json() == []

    again = run(api)
    assert (again["created"], again["already_drafted"]) == ([], 1)
    # Changing the draft's dates does not bring back a second one...
    api.patch(
        f"{ADMIN}/invoices/{draft['id']}",
        json={"contract_id": None, "period_start": "2020-01-01", "period_end": "2020-01-31"},
    )
    assert run(api)["created"] == []
    # ...and neither does cancelling it: that month was decided.
    api.post(f"{ADMIN}/invoices/{draft['id']}/cancel", json={"reason": "Not billed"})
    last = run(api)
    assert last["created"] == [] and "was cancelled" in last["skipped"][0]["reason"]
    assert len(invoices(api)) == 1


def test_the_next_month_gets_its_own_draft_and_maintenance_is_only_suggested(
    api: TestClient, hub: dict, db_session: Session
) -> None:
    contract(api, new_tenant(api)["id"], hub)
    run(api)
    [draft] = invoices(api)
    api.put(
        f"{ADMIN}/invoices/{draft['id']}/lines",
        json={
            "lines": [
                {"category": "SPACE_FEE", "description": "Rent", "amount": "12000"},
                {"category": "MAINTENANCE_FEE", "description": "Upkeep", "amount": "500"},
            ]
        },
    )
    later = date.fromisoformat(draft["period_end"]) + timedelta(days=1)
    result = MonthlyDrafts(db_session).run(on=later)
    assert len(result.created) == 1
    following = next(i for i in invoices(api) if i["id"] != draft["id"])
    assert following["period_start"] == later.isoformat()
    assert float(following["total"]) == 12000.0  # maintenance was not added by itself
    assert draft["reference"] in following["notes"] and "500" in following["notes"]
    [suggested] = api.get(f"{ADMIN}/invoices/{following['id']}/suggestions").json()
    assert (suggested["category"], float(suggested["amount"])) == ("MAINTENANCE_FEE", 500.0)
    assert suggested["description"] == "Maintenance Charges"
    assert draft["reference"] in suggested["source"]


def test_a_month_already_charged_by_hand_is_skipped(api: TestClient, hub: dict) -> None:
    made = contract(api, new_tenant(api)["id"], hub)
    run(api)
    [draft] = invoices(api)
    account = draft["account_id"]
    other = contract(api, made["tenant_id"], hub, space="seat1", monthly_rent=3000)
    by_hand = api.post(
        f"{ADMIN}/invoices",
        json={
            "account_id": account,
            "contract_id": other["id"],
            "invoice_date": business_today().isoformat(),
        },
    ).json()
    result = run(api)
    assert (result["created"], result["already_drafted"]) == ([], 1)
    assert by_hand["reference"] in result["skipped"][0]["reason"]
    # An invoice for reimbursements only does not charge the rent.
    api.put(
        f"{ADMIN}/invoices/{by_hand['id']}/lines",
        json={"lines": [{"category": "REIMBURSEMENT_FEE", "description": "Water", "amount": "90"}]},
    )
    assert len(run(api)["created"]) == 1


def test_part_months_missing_rent_and_inactive_contracts(
    api: TestClient, hub: dict, db_session: Session
) -> None:
    tenant = new_tenant(api)
    ending = contract(
        api, tenant["id"], hub, end_date=(business_today() + timedelta(days=5)).isoformat()
    )
    no_rent = contract(api, tenant["id"], hub, space="seat1", monthly_rent=None)
    contract(api, tenant["id"], hub, space="seat2", activate=False)  # pending
    result = run(api)
    assert [s["contract_reference"] for s in result["skipped"]] == [no_rent["reference"]]
    [draft] = invoices(api)
    assert draft["contract_id"] == ending["id"]
    assert draft["lines"] == [] and "only part of this month" in draft["notes"]
    assert api.post(f"{ADMIN}/invoices/{draft['id']}/issue").status_code == 409
    # Nothing for a contract that has not started, or after it has ended.
    result = MonthlyDrafts(db_session).run(on=business_today() - timedelta(days=30))
    assert result.created == []


def test_a_several_seat_contract_is_one_draft(
    api: TestClient, hub: dict, db_session: Session
) -> None:
    tenant = new_tenant(api)
    ids = [
        uuid.UUID(contract(api, tenant["id"], hub, space=s, monthly_rent=3000)["id"])
        for s in ("seat1", "seat2")
    ]
    group = uuid.uuid4()
    for row in db_session.scalars(select(TenantOccupancy).where(TenantOccupancy.id.in_(ids))):
        row.group_id = group
    db_session.commit()
    assert len(run(api)["created"]) == 1
    [draft] = invoices(api)
    assert float(draft["total"]) == 6000.0 and "2 spaces together" in draft["notes"]
    assert draft["lines"][0]["description"] == "Lease Services - Seat"
    assert run(api)["created"] == []


def test_the_agreed_due_day_is_used(api: TestClient, hub: dict, db_session: Session) -> None:
    today = business_today()
    made = contract(api, new_tenant(api)["id"], hub, start_date=today.isoformat())
    row = db_session.get(TenantOccupancy, uuid.UUID(made["id"]))
    row.payment_due_day = due_day = (today.day % 28) + 1
    db_session.commit()
    run(api)
    [draft] = invoices(api)
    due = date.fromisoformat(draft["due_date"])
    assert due.day == due_day and today <= due <= today + timedelta(days=31)


def test_runs_at_the_same_time_make_one_draft(api: TestClient, hub: dict) -> None:
    contract(api, new_tenant(api)["id"], hub)
    ready, results, errors = threading.Barrier(4), [], []

    def work() -> None:
        try:
            with get_session_factory()() as session:
                ready.wait(timeout=10)
                results.append(MonthlyDrafts(session).run())
        except Exception as exc:  # noqa: BLE001  (reported by the assertion below)
            errors.append(exc)

    threads = [threading.Thread(target=work) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == [] and len(results) == 4
    assert sum(len(r.created) for r in results) == 1
    assert sum(r.already_drafted for r in results) == 3
    assert len(invoices(api)) == 1


# --- bookings ---------------------------------------------------------------------------


def test_confirming_a_booking_makes_one_draft(api: TestClient, hub: dict) -> None:
    pending = book(api, hub)
    assert invoices(api) == []
    act(api, pending, "confirm")
    act(api, pending, "confirm", expected=409)
    [draft] = invoices(api)
    assert (draft["status"], draft["automatic"], draft["booking_reference"]) == (
        "DRAFT",
        "BOOKING",
        pending["reference"],
    )
    # No quote on a booking made by the team: nothing is invented and it cannot be issued.
    assert draft["lines"] == [] and "No price was recorded" in draft["notes"]
    assert api.post(f"{ADMIN}/invoices/{draft['id']}/issue").status_code == 409


def quoted(db_session: Session, booking: dict, **quote: float) -> None:
    row = db_session.get(Booking, uuid.UUID(booking["id"]))
    values = {"rent": 0, "maintenance": 0, "additional_charges": 0, "tax": 0, **quote}
    included = values.setdefault("tax_included", False)
    charges = values["rent"] + values["maintenance"] + values["additional_charges"]
    row.quote = values
    row.quoted_total = Decimal(str(charges + (0 if included else values["tax"])))
    row.quoted_currency = "INR"
    db_session.commit()


def test_quote_lines_and_tax_warnings(api: TestClient, hub: dict, db_session: Session) -> None:
    added = book(api, hub)
    quoted(db_session, added, rent=400, maintenance=50, additional_charges=25, tax=85.5)
    act(api, added, "confirm")
    included = book(api, hub, days=6)
    quoted(db_session, included, rent=400, tax=61.02, tax_included=True)
    act(api, included, "confirm")
    by_booking = {i["booking_reference"]: i for i in invoices(api)}
    draft = by_booking[added["reference"]]
    assert [(x["category"], float(x["amount"])) for x in draft["lines"]] == [
        ("SPACE_FEE", 400.0),
        ("SPACE_FEE", 25.0),
        ("MAINTENANCE_FEE", 50.0),
    ]
    assert "85.50 tax. That tax is NOT on this draft" in draft["notes"]
    assert "do not match" not in draft["notes"]
    draft = by_booking[included["reference"]]
    assert float(draft["total"]) == 400.0 and "already include INR 61.02 tax" in draft["notes"]


def test_cancelling_or_moving_a_booking(
    api: TestClient, hub: dict, db_session: Session, seller_signed: dict
) -> None:
    booking = book(api, hub, status="CONFIRMED")
    [first] = invoices(api)
    start = datetime.fromisoformat(booking["start_at"]) + timedelta(days=1)
    moved = api.patch(
        f"{ADMIN}/bookings/{booking['id']}",
        json={"start_at": start.isoformat(), "end_at": (start + timedelta(hours=2)).isoformat()},
    )
    assert moved.status_code == 200, moved.text
    live = [i for i in invoices(api) if i["status"] == "DRAFT"]
    assert len(live) == 1 and live[0]["id"] != first["id"]
    assert live[0]["period_start"] == start.astimezone(IST).date().isoformat()
    api.patch(f"{ADMIN}/bookings/{booking['id']}", json={"notes": "Bring a projector"})
    assert [i["id"] for i in invoices(api, status="DRAFT")] == [live[0]["id"]]  # unchanged
    act(api, booking, "cancel")
    assert {i["status"] for i in invoices(api)} == {"CANCELLED"}

    # An issued invoice is never changed by the booking.
    other = book(api, hub, days=8)
    quoted(db_session, other, rent=400)
    act(api, other, "confirm")
    [draft] = invoices(api, status="DRAFT")
    issue(api, draft)
    act(api, other, "cancel")
    kept = api.get(f"{ADMIN}/invoices/{draft['id']}").json()
    assert (kept["status"], float(kept["total"])) == ("ISSUED", 400.0)


# --- PDFs -------------------------------------------------------------------------------


def test_customers_download_only_their_own_issued_invoices(
    api: TestClient,
    client: TestClient,
    hub: dict,
    priya: TestClient,
    ravi: TestClient,
    db_session: Session,
    storage: object,
) -> None:
    profile = signed_seller(api, hub["property"]["id"], **BANK)
    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    mine.company_name = "Priya & Sons <Design>"
    db_session.commit()
    contract(api, str(mine.id), hub)
    run(api)
    [draft] = invoices(api)
    admin_path = f"{ADMIN}/invoices/{draft['id']}/pdf"
    my_path = f"{CLIENT}/invoices/{draft['id']}/pdf"

    assert "DRAFT - NOT ISSUED" in pdf_text(api.get(admin_path))
    assert priya.get(my_path).status_code == 404  # still a draft
    issue(api, draft)
    response = priya.get(my_path)
    text = pdf_text(response)
    assert f'filename="{draft["reference"]}.pdf"' in response.headers["content-disposition"]
    for expected in (
        "INVOICE",
        draft["reference"],
        profile["legal_name"],
        "Priya & Sons <Design>",
        "₹ 12,000.00",
        "Amount in Words: Twelve Thousand Only",
        BANK["bank_account_number"],
        "not a GST tax invoice",
    ):
        assert expected in text, expected
    assert "DRAFT" not in text
    assert "Made automatically" not in text  # internal notes are never printed

    assert ravi.get(my_path).status_code == 404  # someone else's
    assert client.get(my_path).status_code == 401
    assert priya.get(admin_path).status_code == 403
    assert priya.post(f"{ADMIN}/invoices/monthly-drafts").status_code == 403

    # What was issued is what is printed, whatever changes later.
    changed = api.patch(
        f"{ADMIN}/company-profiles/{profile['id']}", json={"legal_name": "Renamed Private Limited"}
    )
    assert changed.status_code == 200, changed.text
    assert "Renamed Private Limited" not in pdf_text(priya.get(my_path))

    api.post(f"{ADMIN}/invoices/{draft['id']}/cancel", json={"reason": "Wrong"})
    assert priya.get(my_path).status_code == 404
    assert "CANCELLED" in pdf_text(api.get(admin_path))
    # It was issued, so the customer still sees that it was cancelled.
    assert [i["status"] for i in priya.get(f"{CLIENT}/invoices").json()] == ["CANCELLED"]


def test_a_draft_cancelled_before_it_was_issued_is_never_shown(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session
) -> None:
    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    booking = book(api, hub, tenant_id=str(mine.id), status="CONFIRMED")
    act(api, booking, "cancel")
    [cancelled] = invoices(api)
    assert (cancelled["status"], cancelled["account_id"]) == (
        "CANCELLED",
        str(db_session.scalar(select(Invoice.account_id))),
    )
    assert priya.get(f"{CLIENT}/invoices").json() == []
    assert priya.get(f"{CLIENT}/invoices/{cancelled['id']}").status_code == 404


def test_the_pdf_and_issuing_need_the_billing_company_and_its_signature(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session, storage: object
) -> None:
    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    contract(api, str(mine.id), hub)
    run(api)
    [draft] = invoices(api)
    refused = api.get(f"{ADMIN}/invoices/{draft['id']}/pdf")
    assert refused.status_code == 409 and "company profile" in refused.json()["detail"]
    issuing = f"{ADMIN}/invoices/{draft['id']}/issue"
    no_seller = api.post(issuing)
    assert no_seller.status_code == 409 and "company profile" in no_seller.json()["detail"]
    # A seller without an uploaded signature: still never issued unsigned.
    profile = profile_for(api, hub["property"]["id"])
    shown = api.get(f"{ADMIN}/invoices/{draft['id']}").json()["issue_problems"]
    assert any("seller's signature" in p for p in shown), shown
    unsigned = api.post(issuing)
    assert unsigned.status_code == 409 and "seller's signature" in unsigned.json()["detail"]
    assert api.get(f"{ADMIN}/invoices/{draft['id']}").json()["status"] == "DRAFT"
    sign(api, profile, shade=30)
    issue(api, draft)
    response = priya.get(f"{CLIENT}/invoices/{draft['id']}/pdf")
    assert profile["legal_name"] in pdf_text(response)
    assert images(response) == [bytes([30, 30, 30])]  # the uploaded signature, nothing else


def test_text_the_pdf_cannot_print_is_refused() -> None:
    assert _text("₹500 & <b>") == "₹500 &amp; &lt;b&gt;"
    with pytest.raises(ConflictError, match="cannot print"):
        _text("ప్రియ")
