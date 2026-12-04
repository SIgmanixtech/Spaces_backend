# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Contract charges, stages and signed terms, and separate lease and maintenance invoices
(owner request of 1 Dec 2026, migration 0030). Needs the migrated test database."""

from __future__ import annotations

import io
import threading
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError
from app.db.session import get_session_factory
from app.models import Tenant, TenantOccupancy
from app.models.enums import DocumentStatus
from app.services.addenda import clean_changes
from app.services.agreements import gst_text
from app.services.contracts import agreed_gst, contract_stage
from app.services.invoice_drafts import MonthlyDrafts, contract_month
from app.services.occupancy import business_today
from tests.sellers import seller_signed, signed_seller  # noqa: F401  (seller_signed is a fixture)
from tests.test_agreements import SIGNED_PDF, storage  # noqa: F401
from tests.test_automatic_invoices import contract as active_contract
from tests.test_automatic_invoices import invoices, issue, run
from tests.test_client_access import agreement, new_tenant
from tests.test_client_api import hub, priya  # noqa: F401
from tests.test_contract_lifecycle import ADMIN, BOTH, act, contract, tenant
from tests.test_resources import V1, post

GST = {"gst_treatment": "ADDITIONAL", "gst_rate": "18"}


def patch(api: TestClient, contract_id: str, code: int = 200, **body: object) -> dict:
    response = api.patch(f"{ADMIN}/contracts/{contract_id}", json=body)
    assert response.status_code == code, response.text
    return response.json()


def get(api: TestClient, contract_id: str) -> dict:
    return api.get(f"{ADMIN}/contracts/{contract_id}").json()


def addendum(api: TestClient, contract_id: str, code: int = 201, **changes: object) -> dict:
    response = api.post(
        f"{ADMIN}/contracts/{contract_id}/addenda",
        json={
            "effective_date": str(business_today()),
            "summary": "Terms revised",
            "changes": changes,
        },
    )
    assert response.status_code == code, response.text
    return response.json()


def sign(api: TestClient, made: dict, code: int = 200) -> dict:
    response = api.post(
        f"{ADMIN}/addenda/{made['id']}/signed-copy",
        data={"signed_on": str(business_today()), "signers": BOTH},
        files={"file": ("addendum.pdf", SIGNED_PDF, "application/pdf")},
    )
    assert response.status_code == code, response.text
    return response.json()


def grouped(db_session: Session, *ids: str) -> None:
    group = uuid.uuid4()
    wanted = [uuid.UUID(i) for i in ids]
    for row in db_session.scalars(select(TenantOccupancy).where(TenantOccupancy.id.in_(wanted))):
        row.group_id = group
    db_session.commit()


def signed_contract(api: TestClient, hub: dict, **extra: object) -> dict:
    made = contract(api, hub, tenant(api), **extra)
    patch(api, made["id"], contract_type="SPACE_LEASE")
    act(api, made["id"], "activate")
    agreement(api, get(api, made["id"]), up_to="done")
    return get(api, made["id"])


# --- the charges on a contract -------------------------------------------------------------


def test_the_charges_are_saved_changed_and_renewed(api: TestClient, hub: dict) -> None:
    made = contract(
        api,
        hub,
        tenant(api),
        maintenance_charge="1500.50",
        billing_frequency="QUARTERLY",
        **GST,
    )
    assert (made["maintenance_charge"], made["billing_frequency"]) == ("1500.50", "QUARTERLY")
    assert (made["gst_treatment"], Decimal(made["gst_rate"])) == ("ADDITIONAL", 18)
    changed = patch(api, made["id"], gst_treatment="EXEMPT", gst_rate=None, maintenance_charge=None)
    assert (changed["gst_rate"], changed["maintenance_charge"]) == (None, None)
    patch(api, made["id"], maintenance_charge="1600", **GST)
    act(api, made["id"], "activate")
    renewal = act(api, made["id"], "renew", {"maintenance_charge": "1700"}, code=201)
    assert Decimal(renewal["maintenance_charge"]) == 1700
    assert renewal["billing_frequency"] == "QUARTERLY"
    assert (renewal["gst_treatment"], Decimal(renewal["gst_rate"])) == ("ADDITIONAL", 18)


@pytest.mark.parametrize(
    ("over", "code"),
    [
        ({"gst_treatment": "ADDITIONAL"}, 400),  # no rate is ever assumed
        ({"gst_treatment": "INCLUDED"}, 400),
        ({"gst_rate": "18"}, 400),
        ({"gst_treatment": "EXEMPT", "gst_rate": "18"}, 400),
        ({"gst_treatment": "ADDITIONAL", "gst_rate": "101"}, 422),
        ({"maintenance_charge": "-1"}, 422),
        ({"billing_frequency": "WEEKLY"}, 422),
    ],
)
def test_wrong_charges_are_refused(api: TestClient, hub: dict, over: dict, code: int) -> None:
    made = contract(api, hub, tenant(api))
    patch(api, made["id"], code, **over)
    body = {
        "tenant_id": made["tenant_id"],
        "property_id": made["property_id"],
        "start_date": str(business_today() + timedelta(days=900)),
        **over,
    }
    assert api.post(f"{ADMIN}/contracts", json=body).status_code == code


def test_pricing_keeps_rent_maintenance_and_gst_apart(api: TestClient, hub: dict) -> None:
    """A booking turned into a contract must not charge maintenance or GST twice."""
    made = post(
        api,
        "pricing-rules",
        {
            "property_id": hub["property"]["id"],
            "space_id": hub["cabin"]["id"],
            "rate_basis": "PER_CABIN",
            "billing_period": "MONTHLY",
            "amount": "10000",
            "maintenance_amount": "1000",
            "maintenance_basis": "FIXED",
            "tax_treatment": "ADDITIONAL",
            "tax_rate": "18",
            "currency": "INR",
            "effective_from": "2026-01-01",
            "status": "ACTIVE",
        },
    )
    assert made["id"]
    start = business_today() + timedelta(days=10)
    suggested = api.get(
        f"{ADMIN}/contracts/pricing-suggestion",
        params={"space_id": hub["cabin"]["id"], "start_date": str(start)},
    ).json()
    assert Decimal(suggested["monthly_rent"]) == 10000  # not 12,980
    assert Decimal(suggested["maintenance_charge"]) == 1000
    assert (suggested["gst_treatment"], Decimal(suggested["gst_rate"])) == ("ADDITIONAL", 18)

    owner = tenant(api)

    def convert(days: int, **body: object) -> dict:
        begin = datetime.fromisoformat(f"{start + timedelta(days=days)}T09:00:00+05:30")
        booking = post(
            api,
            "bookings",
            {
                "property_id": hub["property"]["id"],
                "space_id": hub["cabin"]["id"],
                "tenant_id": owner["id"],
                "start_at": begin.isoformat(),
                "end_at": (begin + timedelta(days=40)).isoformat(),
            },
        )
        response = api.post(f"{ADMIN}/contracts/from-booking/{booking['id']}", json=body)
        assert response.status_code == 201, response.text
        return response.json()

    priced = convert(0)
    assert (Decimal(priced["monthly_rent"]), Decimal(priced["maintenance_charge"])) == (10000, 1000)
    assert priced["gst_treatment"] == "ADDITIONAL"
    # A rent the admin typed may already include them: nothing is added to it.
    typed = convert(60, monthly_rent="12980")
    assert Decimal(typed["monthly_rent"]) == 12980
    assert (typed["maintenance_charge"], typed["gst_treatment"]) == (None, None)


def test_a_taxed_price_without_a_rate_records_no_gst() -> None:
    assert agreed_gst("ADDITIONAL", None) == {"gst_treatment": None, "gst_rate": None}
    assert agreed_gst("EXEMPT", 18) == {"gst_treatment": "EXEMPT", "gst_rate": None}
    assert agreed_gst("INCLUDED", 5.0)["gst_rate"] == Decimal("5.0")


def test_how_gst_is_printed() -> None:
    assert gst_text("ADDITIONAL", Decimal("18.00")) == "18% GST, added to the price"
    assert gst_text("INCLUDED", Decimal("10.00")) == "10% GST, included in the price"
    assert gst_text("EXEMPT", None) == "No GST"
    assert gst_text(None, None) is None


# --- stages --------------------------------------------------------------------------------


def test_the_stage_follows_the_agreement_then_the_dates() -> None:
    today = date(2026, 12, 1)

    def stage(status: str, end: date | None = None, doc: str | None = None, renewed=False) -> str:
        row = TenantOccupancy(status=status, start_date=date(2026, 1, 1), end_date=end)
        return contract_stage(row, today, DocumentStatus(doc) if doc else None, renewed)

    assert stage("PENDING") == "DRAFT"
    for doc in ("GENERATED", "APPROVED", "SENT_FOR_SIGNATURE", "SIGNED"):
        assert stage("PENDING", doc=doc) == doc
        assert stage("ACTIVE", doc=doc) == "ACTIVE"  # a document never changes the status
    assert stage("ACTIVE", today + timedelta(days=61)) == "ACTIVE"
    assert stage("ACTIVE", today + timedelta(days=60)) == "EXPIRING"
    assert stage("ACTIVE", today) == "EXPIRING"  # the last day still counts
    assert stage("ACTIVE", today + timedelta(days=5), renewed=True) == "ACTIVE"
    assert stage("ACTIVE", today - timedelta(days=1)) == "EXPIRED"
    assert stage("ACTIVE", today - timedelta(days=1), renewed=True) == "SUPERSEDED"
    assert stage("TERMINATED", today) == "TERMINATED"
    assert stage("CANCELLED") == "CANCELLED"


def test_a_stage_cannot_be_set_and_wrong_steps_are_refused(api: TestClient, hub: dict) -> None:
    made = contract(api, hub, tenant(api))
    assert made["stage"] == "DRAFT"
    for field in ("stage", "status"):
        assert patch(api, made["id"], 422, **{field: "SIGNED"})
    act(api, made["id"], "terminate", {"termination_date": str(business_today())}, code=409)
    act(api, made["id"], "renew", code=409)
    act(api, made["id"], "activate")
    assert get(api, made["id"])["stage"] == "ACTIVE"
    act(api, made["id"], "activate", code=409)
    act(api, made["id"], "cancel", {"reason": "Not needed"})
    assert get(api, made["id"])["stage"] == "CANCELLED"
    for step in ("activate", "renew"):
        act(api, made["id"], step, code=409)


# --- signed terms --------------------------------------------------------------------------


def test_signed_terms_cannot_be_changed_from_another_seat(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    owner = tenant(api)
    seats = [contract(api, hub, owner, space=s, monthly_rent=3000) for s in ("seat1", "seat2")]
    first, second = seats[0]["id"], seats[1]["id"]
    grouped(db_session, first, second)
    patch(api, first, contract_type="SPACE_LEASE")
    act(api, first, "activate")
    agreement(api, get(api, first), up_to="done")
    for seat in (first, second):  # the agreement was made from the first one
        for change in (
            {"notice_period": "1 day"},
            {"monthly_rent": "1"},
            {"maintenance_charge": "1"},
            {"billing_frequency": "YEARLY"},
            GST,
        ):
            refused = patch(api, seat, 409, **change)
            assert "addendum" in refused["detail"]
        assert patch(api, seat, notes="Still editable")["notes"] == "Still editable"
    for seat in (first, second):
        now = get(api, seat)
        assert (now["notice_period"], now["gst_treatment"], float(now["monthly_rent"])) == (
            None,
            None,
            3000,
        )


def test_an_addendum_changes_every_kind_of_term(
    api: TestClient, hub: dict, storage: object
) -> None:
    made = signed_contract(api, hub, maintenance_charge="1000", payment_due_day=5)
    draft = addendum(
        api,
        made["id"],
        maintenance_charge="1250.5",
        billing_frequency="QUARTERLY",
        payment_due_day="10",
        tds_percent="2",
        **GST,
    )
    assert get(api, made["id"])["payment_due_day"] == 5  # a draft changes nothing
    signed = sign(api, draft)
    assert float(signed["previous"]["maintenance_charge"]) == 1000
    now = get(api, made["id"])
    assert (now["maintenance_charge"], now["billing_frequency"]) == ("1250.50", "QUARTERLY")
    assert (now["payment_due_day"], Decimal(now["tds_percent"])) == (10, 2)
    assert (now["gst_treatment"], Decimal(now["gst_rate"])) == ("ADDITIONAL", 18)
    # Ending GST clears its rate, which would mean nothing without it.
    sign(api, addendum(api, made["id"], gst_treatment="EXEMPT"))
    assert get(api, made["id"])["gst_rate"] is None


def test_an_addendum_changes_shared_terms_on_every_seat(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    owner = tenant(api)
    ids = [contract(api, hub, owner, space=s)["id"] for s in ("seat1", "seat2")]
    grouped(db_session, *ids)
    act(api, ids[0], "activate")
    changes = {"billing_frequency": "YEARLY", "notice_period": "3 months", "monthly_rent": "9000"}
    sign(api, addendum(api, ids[0], **changes))
    first, second = (get(api, i) for i in ids)
    for seat in (first, second):
        assert (seat["billing_frequency"], seat["notice_period"]) == ("YEARLY", "3 months")
    assert (float(first["monthly_rent"]), float(second["monthly_rent"])) == (9000, 12000)


def test_two_addenda_cannot_leave_a_wrong_gst(api: TestClient, hub: dict, storage: object) -> None:
    made = signed_contract(api, hub, **GST)
    addendum(api, made["id"], 400, gst_treatment="INCLUDED", gst_rate="")
    new_rate = addendum(api, made["id"], gst_rate="12")
    sign(api, addendum(api, made["id"], gst_treatment="EXEMPT"))
    refused = sign(api, new_rate, 400)  # right when drafted, wrong now
    assert "GST" in refused["detail"]
    assert get(api, made["id"])["gst_rate"] is None


@pytest.mark.parametrize(
    "changes",
    [
        {"payment_due_day": "29"},
        {"payment_due_day": "05"},
        {"tds_percent": "101"},
        {"gst_rate": "NaN"},
        {"monthly_rent": "NaN"},
        {"maintenance_charge": "Infinity"},
        {"billing_frequency": "WEEKLY"},
        {"gst_treatment": "SOME"},
        {"stage": "ACTIVE"},
    ],
)
def test_an_addendum_refuses_wrong_values(changes: dict) -> None:
    with pytest.raises(BadRequestError):
        clean_changes(changes)


# --- separate lease and maintenance invoices ------------------------------------------------


def lines(invoice: dict) -> list[tuple[str, float]]:
    return [(x["category"], float(x["amount"])) for x in invoice["lines"]]


def by_purpose(api: TestClient, **query: str) -> dict[str, dict]:
    found = invoices(api, **query)
    out = {i["purpose"]: i for i in found}
    assert len(out) == len(found), "two invoices for the same purpose"
    return out


def test_the_lease_and_maintenance_have_their_own_invoices(
    api: TestClient, hub: dict, storage: object
) -> None:
    codes = {"lease_sac_code": "997212", "maintenance_sac_code": "997212"}
    profile = signed_seller(api, hub["property"]["id"], **codes)
    api.put(
        f"{ADMIN}/company-profiles/{profile['id']}/next-invoice-number", json={"next_number": 1}
    )
    owner = new_tenant(api, registered_address="1 Test Road, Hyderabad")
    active_contract(api, owner["id"], hub, maintenance_charge="1500", **GST)
    first = run(api)
    assert (len(first["created"]), first["skipped"]) == (2, [])
    made = by_purpose(api)
    assert set(made) == {"LEASE", "MAINTENANCE"}
    assert lines(made["LEASE"]) == [("SPACE_FEE", 12000.0)]
    assert lines(made["MAINTENANCE"]) == [("MAINTENANCE_FEE", 1500.0)]
    assert made["LEASE"]["reference"] != made["MAINTENANCE"]["reference"]
    for invoice in made.values():
        assert invoice["status"] == "DRAFT" and invoice["automatic"] == "MONTHLY"
        assert "this adds 18.00% GST, shown as CGST and SGST" in invoice["notes"]
        # Neither offers the other's charge, which would be charged twice.
        path = f"{ADMIN}/invoices/{invoice['id']}"
        assert api.get(f"{path}/suggestions").json() == []
        text = "".join(
            p.extract_text() for p in PdfReader(io.BytesIO(api.get(f"{path}/pdf").content)).pages
        )
        lease = invoice["purpose"] == "LEASE"
        assert ("Lease Services" in text) is lease
        assert ("Maintenance Charges" in text) is not lease
    again = run(api)
    assert (again["created"], again["already_drafted"]) == ([], 2)
    # Each is decided on its own: cancelling one neither repeats it nor touches the other.
    lease, maintenance = made["LEASE"], made["MAINTENANCE"]
    api.post(f"{ADMIN}/invoices/{maintenance['id']}/cancel", json={"reason": "Waived"})
    issue(api, lease)
    last = run(api)
    assert (last["created"], last["already_drafted"], len(last["skipped"])) == ([], 1, 1)
    assert "Maintenance Fee" in last["skipped"][0]["reason"]
    assert len(invoices(api)) == 2


def test_without_a_maintenance_charge_there_is_one_invoice(api: TestClient, hub: dict) -> None:
    active_contract(api, new_tenant(api)["id"], hub)
    active_contract(api, new_tenant(api, name="Zero", email="z@example.com")["id"], hub,
                    space="seat1", maintenance_charge="0")  # fmt: skip
    assert len(run(api)["created"]) == 2
    assert {i["purpose"] for i in invoices(api)} == {"LEASE"}


def test_maintenance_agreed_later_gets_the_months_missing_invoice(
    api: TestClient, hub: dict
) -> None:
    made = active_contract(api, new_tenant(api)["id"], hub)
    assert len(run(api)["created"]) == 1
    patch(api, made["id"], maintenance_charge="700")
    second = run(api)
    assert (len(second["created"]), second["already_drafted"]) == (1, 1)
    assert lines(by_purpose(api)["MAINTENANCE"]) == [("MAINTENANCE_FEE", 700.0)]


def test_an_invoice_with_both_charges_blocks_both_drafts(api: TestClient, hub: dict) -> None:
    tenant_id = new_tenant(api)["id"]
    first = active_contract(api, tenant_id, hub, maintenance_charge="1500")
    run(api)
    account = invoices(api)[0]["account_id"]
    other = active_contract(
        api, tenant_id, hub, space="seat1", monthly_rent=3000, maintenance_charge="300"
    )
    combined = api.post(
        f"{ADMIN}/invoices",
        json={
            "account_id": account,
            "contract_id": other["id"],
            "invoice_date": business_today().isoformat(),
        },
    ).json()

    def set_lines(*categories: str) -> dict:
        body = [{"category": c, "description": c, "amount": "10"} for c in categories]
        path = f"{ADMIN}/invoices/{combined['id']}"
        assert api.put(f"{path}/lines", json={"lines": body}).status_code == 200
        return api.get(path).json()

    assert set_lines("SPACE_FEE", "MAINTENANCE_FEE")["purpose"] is None
    blocked = run(api)
    assert blocked["created"] == [] and len(blocked["skipped"]) == 2
    assert all(combined["reference"] in s["reason"] for s in blocked["skipped"])
    # With only the rent on it, just the lease is blocked.
    assert set_lines("SPACE_FEE")["purpose"] == "LEASE"
    partly = run(api)
    assert len(partly["created"]) == 1 and len(partly["skipped"]) == 1
    newest = next(i for i in invoices(api) if i["reference"] == partly["created"][0])
    assert (newest["purpose"], newest["contract_id"]) == ("MAINTENANCE", other["id"])
    assert first["id"] != other["id"]


def test_a_part_period_makes_two_empty_drafts(api: TestClient, hub: dict) -> None:
    """The first one, with no lines yet, must not block the second."""
    end = (business_today() + timedelta(days=5)).isoformat()
    active_contract(api, new_tenant(api)["id"], hub, end_date=end, maintenance_charge="900")
    assert len(run(api)["created"]) == 2
    made = by_purpose(api)
    assert set(made) == {"LEASE", "MAINTENANCE"}
    for invoice, amount in ((made["LEASE"], "12000"), (made["MAINTENANCE"], "900")):
        assert invoice["lines"] == [] and amount in invoice["notes"]
        assert api.post(f"{ADMIN}/invoices/{invoice['id']}/issue").status_code == 409
    offered = api.get(f"{ADMIN}/invoices/{made['MAINTENANCE']['id']}/suggestions").json()
    assert [(s["category"], float(s["amount"])) for s in offered] == [("MAINTENANCE_FEE", 900.0)]
    offered = api.get(f"{ADMIN}/invoices/{made['LEASE']['id']}/suggestions").json()
    assert [s["category"] for s in offered] == ["SPACE_FEE"]


def test_several_seats_share_one_pair(api: TestClient, hub: dict, db_session: Session) -> None:
    owner = new_tenant(api)["id"]
    ids = [
        active_contract(api, owner, hub, space=s, monthly_rent=3000, maintenance_charge=m)["id"]
        for s, m in (("seat1", "250"), ("seat2", None))
    ]
    grouped(db_session, *ids)
    assert len(run(api)["created"]) == 2
    made = by_purpose(api)
    assert lines(made["LEASE"]) == [("SPACE_FEE", 6000.0)]
    assert lines(made["MAINTENANCE"]) == [("MAINTENANCE_FEE", 250.0)]


def test_longer_periods_have_no_gap_or_overlap() -> None:
    for months in (3, 6, 12):
        anchor, seen = date(2026, 1, 31), set()
        for n in range(1500):
            day = anchor + timedelta(days=n)
            start, end = contract_month(anchor, day, months)
            assert start <= day <= end
            seen.add((start, end))
        periods = sorted(seen)
        pairs = zip(periods, periods[1:], strict=False)
        assert all(b[0] == a[1] + timedelta(days=1) for a, b in pairs)
        assert len(periods) in (1500 // (months * 30), 1500 // (months * 30) + 1)


def test_a_quarterly_contract_is_billed_for_three_months_once(
    api: TestClient, hub: dict, db_session: Session
) -> None:
    made = active_contract(
        api,
        new_tenant(api)["id"],
        hub,
        billing_frequency="QUARTERLY",
        maintenance_charge="100.10",
    )
    assert len(run(api)["created"]) == 2
    start, end = contract_month(date.fromisoformat(made["start_date"]), business_today(), 3)
    drafts = by_purpose(api)
    assert lines(drafts["LEASE"]) == [("SPACE_FEE", 36000.0)]
    assert lines(drafts["MAINTENANCE"]) == [("MAINTENANCE_FEE", 300.3)]
    for draft in drafts.values():
        assert (draft["period_start"], draft["period_end"]) == (start.isoformat(), end.isoformat())
        assert "3 months at INR" in draft["notes"]
    # Nothing more for any other day of the quarter; the next one starts the day after.
    for day in (start + timedelta(days=45), end):
        result = MonthlyDrafts(db_session).run(on=day)
        assert (result.created, result.already_drafted) == ([], 2)
    assert len(MonthlyDrafts(db_session).run(on=end + timedelta(days=1)).created) == 2


def test_changing_the_frequency_never_charges_a_month_twice(api: TestClient, hub: dict) -> None:
    started = (business_today() - timedelta(days=45)).isoformat()
    made = active_contract(
        api, new_tenant(api)["id"], hub, start_date=started, maintenance_charge="100"
    )
    assert len(run(api)["created"]) == 2
    patch(api, made["id"], billing_frequency="QUARTERLY")
    result = run(api)  # this quarter began earlier and includes the month already drafted
    assert result["created"] == [] and len(result["skipped"]) == 2
    assert len(invoices(api)) == 2


def test_runs_at_the_same_time_make_one_of_each(api: TestClient, hub: dict) -> None:
    active_contract(api, new_tenant(api)["id"], hub, maintenance_charge="500")
    ready = threading.Barrier(4)
    results: list = []
    errors: list[Exception] = []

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
    assert sum(len(r.created) for r in results) == 2
    assert set(by_purpose(api)) == {"LEASE", "MAINTENANCE"}


def test_customers_see_what_each_issued_invoice_is_for(
    api: TestClient, hub: dict, priya: TestClient, db_session: Session, seller_signed: dict
) -> None:
    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    active_contract(api, str(mine.id), hub, maintenance_charge="500")
    run(api)
    issue(api, by_purpose(api)["MAINTENANCE"])
    shown = priya.get(f"{V1}/client/invoices").json()
    assert [(i["purpose"], float(i["total"])) for i in shown] == [("MAINTENANCE", 500.0)]
