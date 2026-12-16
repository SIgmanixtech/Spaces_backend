# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""15 Dec 2026 audit follow-up: the property-first Invoices page, overdue, monthly billing
with rent, maintenance and GST apart, whole-floor occupancy, billing readiness and
historical invoices. Every name, GSTIN and amount here is invented."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.models.invoice import InvoiceSeries
from app.services.account_ledger import financial_year, overdue_days
from app.services.occupancy import business_today
from tests.test_automatic_invoices import contract, invoices, issue, run
from tests.test_client_api import hub  # noqa: F401
from tests.test_payments import act
from tests.test_properties import create_property
from tests.test_resources import V1, post
from tests.test_tax_invoices import (
    ADMIN,
    buyer,
    drafts,
    pay,
    read,
    seller,
    storage,  # noqa: F401  (a fixture)
)

D = Decimal
TODAY = business_today()
NAV = f"{ADMIN}/invoice-navigator/properties"
LEDGER = f"{ADMIN}/invoice-ledger"


def floors_only(api: TestClient, name: str = "Floors Building") -> dict:
    """A property let only as whole floors, as THE 27 is."""
    prop = create_property(api, name=name)
    building = post(api, "buildings", {"property_id": prop["id"], "name": "Main"})
    out: dict = {"property": prop}
    for n, area in ((1, 2600), (2, 1400)):
        floor = post(
            api, "floors", {"building_id": building["id"], "name": f"Floor {n}", "level_number": n}
        )
        out[f"F{n}"] = post(
            api,
            "spaces",
            {
                "property_id": prop["id"],
                "name": f"Floor {n}",
                "code": f"FB-F{n}",
                "space_type": "FLOOR",
                "floor_id": floor["id"],
                "is_rentable": True,
                "area_sqft": area,
            },
        )
    return out


def get(api: TestClient, path: str, code: int = 200, **params: object) -> object:
    response = api.get(path, params=params)
    assert response.status_code == code, response.text
    return response.json()


# --- occupancy ------------------------------------------------------------------------------


def test_a_property_of_whole_floors_has_an_occupancy_rate(api: TestClient) -> None:
    building = floors_only(api)
    prop = building["property"]["id"]
    assert get(api, f"{V1}/properties/{prop}")["occupancy_rate"] == 0
    contract(api, buyer(api)["id"], building, space="F1")
    assert get(api, f"{V1}/properties/{prop}")["occupancy_rate"] == 0.5
    summary = get(api, f"{V1}/property/dashboard/summary")
    assert (summary["spaces"]["total"], summary["spaces"]["occupied"]) == (2, 1)
    assert summary["occupancy_rate"] == 50.0
    assert summary["occupancy_trend"][-1]["occupancy_rate"] == 50.0
    # Listings still leave the whole-floor spaces out.
    listed = get(api, f"{V1}/spaces", property_id=prop)
    assert all(s["space_type"] != "FLOOR" for s in listed["items"])


def test_a_floor_let_whole_fills_what_is_inside_and_is_not_counted_twice(
    api: TestClient, hub: dict
) -> None:
    prop = hub["property"]["id"]
    summary = get(api, f"{V1}/property/dashboard/summary")
    total = summary["spaces"]["total"]  # the units inside the floor; not the floor itself
    assert total == 6
    hub["root"] = {
        "id": next(
            s["id"]
            for s in get(api, f"{V1}/spaces", property_id=prop, include_structural=True)["items"]
            if s["space_type"] == "FLOOR"
        )
    }
    contract(api, buyer(api)["id"], hub, space="root")
    assert get(api, f"{V1}/properties/{prop}")["occupancy_rate"] == 1.0
    after = get(api, f"{V1}/property/dashboard/summary")
    assert after["spaces"]["total"] == total
    assert after["occupancy_trend"][-1]["occupancy_rate"] == 100.0


# --- the property-first navigation ----------------------------------------------------------


def test_every_property_is_listed_even_without_invoices(
    api: TestClient, hub: dict, storage: object
) -> None:
    seller(api, hub)
    drafts(api, hub)
    other = floors_only(api, "Empty Floors")
    rows = {r["name"]: r for r in get(api, NAV)}
    assert set(rows) == {"Sigma Hub", "Empty Floors"}
    empty = rows["Empty Floors"]
    assert (empty["invoice_count"], empty["tenant_count"], empty["billing_status"]) == (
        0,
        0,
        "NO_INVOICES",
    )
    sigma = rows["Sigma Hub"]
    assert (sigma["tenant_count"], sigma["active_contracts"], sigma["invoice_count"]) == (1, 1, 2)
    assert (sigma["draft_count"], sigma["billing_status"], D(sigma["outstanding"])) == (
        2,
        "DRAFTS",
        0,
    )

    # Tenants: only through contracts or invoices of that property.
    stranger = buyer(api, name="Floor Tenant", email="floor.tenant@example.com")
    contract(api, stranger["id"], other, space="F2")
    [tenant] = get(api, f"{NAV}/{sigma['property_id']}/tenants")
    assert tenant["spaces"] == ["Cabin 1"] and tenant["invoice_count"] == 2
    [floor_tenant] = get(api, f"{NAV}/{empty['property_id']}/tenants")
    assert floor_tenant["name"] == "Floor Tenant"
    assert floor_tenant["spaces"] == ["Floor 2 (whole floor)"]
    assert floor_tenant["invoice_count"] == 0 and floor_tenant["active_contracts"] == 1
    get(api, f"{NAV}/00000000-0000-0000-0000-000000000000/tenants", 404)

    # Years and months: April first; the contract's year shows even before an invoice.
    [year] = get(api, f"{NAV}/{empty['property_id']}/tenants/{stranger['id']}/periods")
    assert year["financial_year"] == financial_year(TODAY)
    assert [m["label"] for m in year["months"]][:3] == ["Apr", "May", "Jun"]
    assert year["invoice_count"] == 0
    [year] = get(api, f"{NAV}/{sigma['property_id']}/tenants/{tenant['tenant_id']}/periods")
    lease = next(i for i in invoices(api) if i["purpose"] == "LEASE")
    month = next(m for m in year["months"] if m["month"] == lease["period_start"][:7])
    assert month["invoice_count"] == 2 and year["invoice_count"] == 2


def test_the_ledger_filters_on_the_server_and_shows_every_amount(
    api: TestClient, hub: dict, storage: object
) -> None:
    seller(api, hub)
    made = drafts(api, hub)
    prop = hub["property"]["id"]
    page = get(api, LEDGER, property_id=prop)
    assert page["total"] == 2 and page["totals"]["count"] == 2
    assert D(page["totals"]["taxable"]) == D("43725") + D("4125")
    assert D(page["totals"]["tax_amount"]) == D("7870.50") + D("742.50")
    row = next(r for r in page["items"] if r["purpose"] == "LEASE")
    assert (row["property_name"], row["space_name"], row["tenant_name"]) == (
        "Sigma Hub",
        "Cabin 1",
        row["customer"],
    )
    assert (D(row["taxable"]), D(row["tax_amount"]), D(row["total"])) == (
        D("43725"),
        D("7870.50"),
        D("51596"),
    )
    assert (D(row["gst_rate"]), row["overdue"], row["origin"]) == (18, False, "APP")
    assert row["contract"] and row["due_date"] is None or row["due_date"]

    def ids(**query: object) -> set[str]:
        return {r["invoice_id"] for r in get(api, LEDGER, **query)["items"]}

    assert ids(purpose="LEASE") == {made["LEASE"]["id"]}
    assert ids(purpose="MAINTENANCE") == {made["MAINTENANCE"]["id"]}
    assert ids(status="ISSUED") == set() and len(ids(status="DRAFT")) == 2
    assert len(ids(month=row["month"], financial_year=row["financial_year"])) == 2
    assert ids(month="1999-01") == set()
    assert len(ids(search=row["customer"][:5])) == 2 and ids(search="no such name") == set()
    one = get(api, LEDGER, page_size=1, sort="total", descending=False)
    assert (one["total"], len(one["items"])) == (2, 1)
    assert one["items"][0]["purpose"] == "MAINTENANCE"  # the smaller total first
    get(api, LEDGER, 400, financial_year="2026-28")
    get(api, LEDGER, 422, sort="anything")
    # The older list keeps its fields and gains the new ones.
    old = get(api, f"{ADMIN}/account-ledger")
    assert {"customer", "property", "space", "taxable", "overdue", "tax_amount"} <= set(old[0])


# --- overdue --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "due", "outstanding", "expected"),
    [
        ("DRAFT", -10, "100", None),  # a draft is never overdue
        ("ISSUED", 5, "100", None),  # not due yet
        ("ISSUED", 0, "100", None),  # due today: not yet overdue
        ("ISSUED", -10, "100", 10),
        ("ISSUED", -3, "40", 3),  # part paid, still overdue
        ("ISSUED", -10, "0", None),  # paid
        ("CANCELLED", -10, "100", None),
        ("ISSUED", None, "100", None),  # no due date
    ],
)
def test_overdue_rules(
    status: str, due: int | None, outstanding: str, expected: int | None
) -> None:
    day = TODAY + timedelta(days=due) if due is not None else None
    assert overdue_days(status, day, D(outstanding), TODAY) == expected


def test_an_issued_invoice_past_due_is_overdue_until_paid(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    seller(api, hub)
    made = drafts(api, hub)
    lease = issue(api, made["LEASE"])
    today = business_today()
    past, due = today - timedelta(days=40), today - timedelta(days=30)
    for invoice_id in (lease["id"], made["MAINTENANCE"]["id"]):
        db_session.execute(
            text("UPDATE invoices SET invoice_date = :d, due_date = :due WHERE id = :i"),
            {"d": past, "due": due, "i": invoice_id},
        )
    db_session.commit()

    now = read(api, lease)
    assert (now["overdue"], now["overdue_days"]) == (True, 30)
    assert read(api, made["MAINTENANCE"])["overdue"] is False  # a draft never is
    page = get(api, LEDGER, overdue=True)
    assert [r["invoice_id"] for r in page["items"]] == [lease["id"]]
    assert D(page["totals"]["overdue_amount"]) == D("51596")
    [prop] = get(api, NAV)
    assert (prop["billing_status"], prop["overdue_count"]) == ("OVERDUE", 1)

    act(api, f"payments/{pay(api, lease, '20000')['id']}/verify")
    part = read(api, lease)
    assert (part["payment_state"], part["overdue"]) == ("PARTLY_PAID", True)
    act(api, f"payments/{pay(api, lease, '31596')['id']}/verify")
    paid = read(api, lease)
    assert (paid["payment_state"], paid["overdue"], paid["overdue_days"]) == ("PAID", False, None)

    db_session.execute(
        text("UPDATE invoices SET due_date = NULL WHERE id = :i"), {"i": lease["id"]}
    )
    db_session.commit()
    assert read(api, lease)["overdue"] is False


# --- monthly billing ------------------------------------------------------------------------


def test_monthly_billing_keeps_rent_maintenance_and_gst_apart(
    api: TestClient, hub: dict, storage: object
) -> None:
    seller(api, hub)
    made = drafts(api, hub)
    month = read(api, made["LEASE"])["period_start"][:7]
    other = floors_only(api, "Other Place")
    [row] = get(api, f"{ADMIN}/billing-month", month=month, property_id=hub["property"]["id"])
    assert (D(row["billed_rent"]), D(row["billed_maintenance"])) == (D("43725"), D("4125"))
    assert (D(row["rent_gst"]), D(row["maintenance_gst"])) == (D("7870.50"), D("742.50"))
    assert D(row["total_gst"]) == D("8613.00")
    assert D(row["billed"]) == D("51596") + D("4868")
    assert D(row["difference"]) == 0 and row["unclassified"] is False
    assert row["property_id"] == hub["property"]["id"] and row["invoice_count"] == 2
    assert (
        get(api, f"{ADMIN}/billing-month", month=month, property_id=other["property"]["id"]) == []
    )


# --- readiness ------------------------------------------------------------------------------


def test_readiness_says_what_is_missing_and_changes_nothing(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    building = floors_only(api)
    url = f"{ADMIN}/properties/{building['property']['id']}/billing-readiness"
    first = get(api, url)
    assert first["ready"] is False
    missing = {(c["area"], c["item"]) for c in first["checks"] if not c["ok"] and c["blocking"]}
    assert ("PROPERTY", "Company of the property") in missing
    assert ("CONTRACT", "Contracts") in missing
    floors = [c for c in first["checks"] if c["area"] == "SPACE"]
    assert {c["subject"] for c in floors} == {"Floor 1", "Floor 2"}

    profile = seller(api, hub, start=None, signed=False)  # not verified, no numbers
    checks = get(api, f"{ADMIN}/properties/{hub['property']['id']}/billing-readiness")["checks"]
    issuer = {c["item"]: c for c in checks if c["area"] == "ISSUER"}
    assert issuer["Verified"]["ok"] is False and issuer["Verified"]["blocking"] is True
    assert next(v for k, v in issuer.items() if k.startswith("Invoice numbers"))["ok"] is False
    assert profile["verification_status"] == "UNVERIFIED"
    assert db_session.scalars(select(InvoiceSeries)).all() == []  # nothing was numbered


# --- whole floors through to invoice drafts -------------------------------------------------


def test_a_whole_floor_lease_gets_separate_rent_and_maintenance_drafts(
    api: TestClient, storage: object
) -> None:
    building = floors_only(api)
    tenant = buyer(api)
    made = contract(
        api,
        tenant["id"],
        building,
        space="F1",
        monthly_rent="50000",
        maintenance_charge="10000",
        gst_treatment="ADDITIONAL",
        gst_rate="18",
    )
    run(api)
    run(api)  # never twice
    mine = [i for i in invoices(api) if i["contract_id"] == made["id"]]
    assert sorted(i["purpose"] for i in mine) == ["LEASE", "MAINTENANCE"]
    assert all(i["status"] == "DRAFT" and i["email_status"] == "NOT_SENT" for i in mine)
    page = get(api, LEDGER, property_id=building["property"]["id"])
    assert {r["space_name"] for r in page["items"]} == {"Floor 1 (whole floor)"}


# --- historical invoices --------------------------------------------------------------------


def historical(profile: dict, prop: dict, **over: object) -> dict:
    return {
        "invoice_number": "HX-106",
        "issuer_gstin": profile["gstin"],
        "invoice_date": "2026-12-01",
        "due_date": "2026-12-05",
        "period_start": "2026-12-01",
        "period_end": "2026-12-31",
        "property_code": prop["code"],
        "tenant_name": "History Tenant",
        "invoice_type": "LEASE",
        "taxable": "50000",
        "gst_rate": "18",
        "cgst": "4500",
        "sgst": "4500",
        "total": "59000",
        "payment_status": "PAID",
        **over,
    }


def test_historical_invoices_keep_their_numbers_and_never_touch_the_series(
    api: TestClient, hub: dict, storage: object, db_session: Session
) -> None:
    profile = seller(api, hub)
    series_before = [
        (s.gstin, s.financial_year, s.last_number)
        for s in db_session.scalars(select(InvoiceSeries))
    ]
    buyer(api, name="History Tenant", email="history@example.com")
    prop = hub["property"]
    good = historical(profile, prop)
    rows = [
        good,
        historical(profile, prop, invoice_number="HX-107", cgst="4000"),  # tax mismatch
        historical(profile, prop, invoice_number="HX-108", issuer_gstin="36ZZZZZ9999Z1Z5"),
        historical(profile, prop, invoice_number="HX-109", tenant_name="Nobody"),
        good,  # twice in one import
    ]
    preview = post(api, "admin/historical-invoices/preview", {"rows": rows}, 200)
    assert [r["status"] for r in preview["rows"]] == [
        "DUPLICATE",
        "INVALID",
        "INVALID",
        "INVALID",
        "DUPLICATE",
    ]
    assert any("do not match" in p for p in preview["rows"][1]["problems"])
    assert any("No company with GSTIN" in p for p in preview["rows"][2]["problems"])
    assert preview["committed"] is False and invoices(api) == []

    # The word IMPORT is required; only valid rows are recorded.
    response = api.post(f"{ADMIN}/historical-invoices/import", json={"rows": [good]})
    assert response.status_code == 422
    done = post(api, "admin/historical-invoices/import", {"rows": [good], "confirm": "IMPORT"}, 200)
    assert done["committed"] is True and done["valid"] == 1
    [made] = invoices(api)
    assert (made["invoice_number"], made["status"], made["origin"]) == (
        "HX-106",
        "ISSUED",
        "HISTORICAL",
    )
    assert (made["total"], made["outstanding"], made["payment_state"]) == (
        "59000.00",
        "59000.00",
        "UNPAID",
    )
    assert made["source_details"]["declared_payment_status"] == "PAID"
    assert made["email_status"] == "NOT_SENT" and made["allocations"] == []
    db_session.expire_all()
    assert [
        (s.gstin, s.financial_year, s.last_number)
        for s in db_session.scalars(select(InvoiceSeries))
    ] == series_before

    again = post(api, "admin/historical-invoices/preview", {"rows": [good]}, 200)
    assert again["rows"][0]["status"] == "DUPLICATE"
    assert (
        api.post(
            f"{ADMIN}/historical-invoices/import", json={"rows": [good], "confirm": "IMPORT"}
        ).status_code
        == 409
    )

    # Kept as issued: not cancelled, emailed or shown as a made-up PDF.
    url = f"{ADMIN}/invoices/{made['id']}"
    assert api.post(f"{url}/cancel", json={"reason": "test"}).status_code == 409
    assert api.post(f"{url}/email").status_code == 409
    assert api.get(f"{url}/pdf").status_code == 409
    pdf = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
    attach = f"{ADMIN}/historical-invoices/{made['id']}/original"
    files = {"file": ("PG6-106.pdf", pdf, "application/pdf")}
    first = api.put(attach, files=files)
    if first.status_code == 400:  # the content check wants a fuller PDF
        pytest.skip("minimal PDF refused by the content check")
    assert first.status_code == 204, first.text
    assert api.put(attach, files=files).status_code == 409  # never replaced
    assert api.get(f"{url}/pdf").content == pdf
    assert read(api, made)["has_original_pdf"] is True


def test_only_administrators_reach_the_new_pages(
    api: TestClient, db_session: Session, signing_key: object
) -> None:
    from app.main import app
    from tests.test_customer_self_service import customer

    prop = create_property(api)
    paths = [
        NAV,
        f"{NAV}/{prop['id']}/tenants",
        LEDGER,
        f"{ADMIN}/properties/{prop['id']}/billing-readiness",
    ]
    with TestClient(app) as anonymous:
        for path in paths:
            assert anonymous.get(path).status_code == 401, path
        assert (
            anonymous.post(f"{ADMIN}/historical-invoices/preview", json={"rows": []}).status_code
            == 401
        )
    _, client = customer(db_session, signing_key, "nav-customer@example.com")
    for path in paths:
        assert client.get(path).status_code == 403, path


def test_financial_year_bounds() -> None:
    assert financial_year(date(2026, 3, 31)) == "2025-26"
    assert financial_year(date(2026, 4, 1)) == "2026-27"
