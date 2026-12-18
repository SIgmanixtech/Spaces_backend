# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Invoice issuers, verification, owners, internal allocations, invoice clean-up and tenant
details (owner request of 14 Dec 2026, migration 0037). Every name, GSTIN and amount here
is invented. Needs the migrated test database."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.services.occupancy import business_today
from tests.sellers import sign, verify
from tests.test_automatic_invoices import BANK, invoices, pdf_text
from tests.test_client_api import hub  # noqa: F401
from tests.test_tax_invoices import (
    ADMIN,
    GST,
    OTHER_GSTIN,
    SAC,
    drafts,
    number,
    read,
    seller,
    storage,  # noqa: F401  (a fixture)
)

TODAY = business_today()
OTHER = {
    "legal_name": "Second Issuer LLP",
    "registered_address": "2 Issuer Road, Hyderabad 500032",
    "pan": "ABCDE1234F",
    "gstin": OTHER_GSTIN,
    "email": "billing@second.example",
    **BANK,
    **SAC,
}


def post(api: TestClient, path: str, body: object, code: int = 200) -> dict:
    response = api.post(f"{ADMIN}/{path}", json=body)
    assert response.status_code == code, response.text
    return response.json() if response.content else {}


def put(api: TestClient, path: str, body: object, code: int = 200) -> object:
    response = api.put(f"{ADMIN}/{path}", json=body)
    assert response.status_code == code, response.text
    return response.json()


def profile(api: TestClient, code: int = 201, **body: object) -> dict:
    return post(api, "company-profiles", body, code)


def test_a_profile_is_verified_before_it_issues_and_is_never_duplicated(api: TestClient) -> None:
    made = profile(api, legal_name="Person Participant", entity_type="INDIVIDUAL")
    assert (made["entity_type"], made["verification_status"]) == ("INDIVIDUAL", "UNVERIFIED")
    path = f"company-profiles/{made['id']}/verification"
    assert "registered address" in post(api, path, {"verified": True}, 400)["detail"]
    company = profile(
        api,
        legal_name="Sigma Ventures Pvt Ltd",
        registered_address="1 Owner Road",
        pan="AAACS1234F",
        gstin="36AAACS1234F1Z5",
        brand_names=["Sigma Tech Solutions"],
    )
    assert company["brand_names"] == ["Sigma Tech Solutions"]
    done = post(api, f"company-profiles/{company['id']}/verification", {"verified": True})
    assert (done["verification_status"], done["verified_at"] is not None) == ("VERIFIED", True)
    # Unverifying needs a reason.
    post(api, f"company-profiles/{company['id']}/verification", {"verified": False}, 400)
    # One profile per legal entity: the same GSTIN, legal name or a brand name is refused.
    assert (
        "36AAACS1234F1Z5"
        in profile(api, 409, legal_name="Another", gstin="36AAACS1234F1Z5")["detail"]
    )
    assert "Sigma Ventures" in profile(api, 409, legal_name="Sigma Tech Solutions")["detail"]
    assert "Use that profile" in profile(api, 409, legal_name="  sigma ventures pvt LTD ")["detail"]


def test_issuers_are_chosen_per_space_and_invoice_and_kept_once_issued(
    api: TestClient, hub: dict, storage: object
) -> None:
    own = seller(api, hub)  # the property's own company, signed and verified
    prop = hub["property"]["id"]
    second = sign(api, profile(api, **OTHER), verified=False)
    number(api, second, 1)
    issuers = put(api, f"properties/{prop}/issuers", {"company_profile_ids": []})
    assert [(i["legal_name"], i["is_property_company"]) for i in issuers] == [
        (own["legal_name"], True)  # its own company is always kept
    ]
    # Not allowed for the property yet: neither a space nor an invoice may use it.
    cabin = hub["cabin"]["id"]
    put(api, f"spaces/{cabin}/issuer", {"company_profile_id": second["id"]}, 409)
    made = drafts(api, hub)
    lease, upkeep = made["LEASE"], made["MAINTENANCE"]
    refused = api.patch(f"{ADMIN}/invoices/{lease['id']}", json={"issuer_profile_id": second["id"]})
    assert refused.status_code == 409
    put(api, f"properties/{prop}/issuers", {"company_profile_ids": [second["id"]]})
    # The space's default: both drafts now name it; the maintenance one is changed back.
    put(api, f"spaces/{cabin}/issuer", {"company_profile_id": second["id"]})
    assert read(api, lease)["issuer_name"] == "Second Issuer LLP"
    changed = api.patch(f"{ADMIN}/invoices/{upkeep['id']}", json={"issuer_profile_id": own["id"]})
    assert changed.status_code == 200 and changed.json()["issuer_name"] == own["legal_name"]
    # Not verified yet: the lease invoice cannot be issued.
    problems = read(api, lease)["issue_problems"]
    assert any("Second Issuer LLP is not verified" in p for p in problems), problems
    verify(api, second)
    issued = api.post(f"{ADMIN}/invoices/{lease['id']}/issue")
    assert issued.status_code == 200, issued.text
    body = issued.json()
    assert (body["invoice_number"], body["issuer_name"]) == (
        f"INV {body['invoice_number'][4:9]}-001",
        "Second Issuer LLP",
    )
    text = pdf_text(api.get(f"{ADMIN}/invoices/{lease['id']}/pdf"))
    assert "Second Issuer LLP" in text and OTHER_GSTIN in text and own["legal_name"] not in text
    # A company still a space's default cannot be removed; later changes leave it as issued.
    put(api, f"properties/{prop}/issuers", {"company_profile_ids": []}, 409)
    put(api, f"spaces/{cabin}/issuer", {"company_profile_id": None})
    assert read(api, lease)["issuer_name"] == "Second Issuer LLP"
    upkeep_issued = api.post(f"{ADMIN}/invoices/{upkeep['id']}/issue").json()
    assert upkeep_issued["issuer_name"] == own["legal_name"]  # separate issuer, separate series
    assert upkeep_issued["invoice_number"].endswith("-065")


def test_owners_are_kept_apart_from_issuers(api: TestClient, hub: dict) -> None:
    owner = profile(api, legal_name="Owner Ventures Pvt Ltd")
    prop = hub["property"]["id"]
    shares = put(
        api,
        f"properties/{prop}/owners",
        {"owners": [{"company_profile_id": owner["id"], "share_percent": "100"}]},
    )
    assert shares == [
        {
            "company_profile_id": owner["id"],
            "legal_name": owner["legal_name"],
            "share_percent": "100.00",
        }
    ]
    other = profile(api, legal_name="Second Owner")
    too_much = api.put(
        f"{ADMIN}/properties/{prop}/owners",
        json={
            "owners": [
                {"company_profile_id": owner["id"], "share_percent": "100"},
                {"company_profile_id": other["id"], "share_percent": "50"},
            ]
        },
    )
    assert too_much.status_code == 400 and "150" in too_much.text
    issuers = api.get(f"{ADMIN}/properties/{prop}/issuers").json()
    assert owner["id"] not in [i["company_profile_id"] for i in issuers]  # owning is not invoicing


def test_a_shared_space_is_invoiced_once_and_its_shares_are_internal(
    api: TestClient, hub: dict, storage: object
) -> None:
    seller(api, hub)
    madhu = profile(api, legal_name="Participant One", entity_type="INDIVIDUAL")
    shiva = profile(api, legal_name="Participant Two", entity_type="INDIVIDUAL")
    cabin = hub["cabin"]["id"]
    path = f"spaces/{cabin}/allocations"
    start = TODAY.replace(day=1) - timedelta(days=400)
    half = [
        {"participant_id": madhu["id"], "share_percent": "50"},
        {"participant_id": shiva["id"], "share_percent": "50"},
    ]
    wrong = api.put(f"{ADMIN}/{path}", json={"effective_from": str(start), "shares": half[:1]})
    assert wrong.status_code == 400 and "100%" in wrong.text
    rules = put(api, path, {"effective_from": str(start), "shares": half})
    assert sorted((r["participant_name"], r["share_percent"]) for r in rules) == [
        ("Participant One", "50.00"),
        ("Participant Two", "50.00"),
    ]
    # Shares never move back in time.
    put(api, path, {"effective_from": str(start - timedelta(days=1)), "shares": half}, 409)
    before = len(invoices(api))
    made = drafts(api, hub, monthly_rent="100001")
    lease = made["LEASE"]
    issued = api.post(f"{ADMIN}/invoices/{lease['id']}/issue").json()
    assert len(invoices(api)) == before + 2  # the lease and maintenance drafts only
    taxable = Decimal(issued["taxable"])
    shares = issued["allocations"]
    assert [s["participant_name"] for s in shares] == ["Participant One", "Participant Two"]
    assert sum(Decimal(s["amount"]) for s in shares) == taxable  # exactly, odd paise included
    first, last = (Decimal(s["amount"]) for s in shares)
    assert abs(first - last) <= Decimal("0.01") and first == (taxable / 2).quantize(Decimal("0.01"))
    # The customer owes the invoice total, nothing more.
    assert Decimal(issued["outstanding"]) == Decimal(issued["total"])
    # No allocation on a draft.
    assert read(api, made["MAINTENANCE"])["allocations"] == []


def test_the_cleanup_dry_run_and_safe_deletion(api: TestClient, hub: dict, storage: object) -> None:
    seller(api, hub)
    made = drafts(api, hub, **GST)
    account = made["LEASE"]["account_id"]
    by_hand = api.post(
        f"{ADMIN}/invoices",
        json={"account_id": account, "invoice_date": TODAY.isoformat()},
    ).json()
    report = api.get(f"{ADMIN}/invoices/cleanup-preview").json()
    assert report["by_status"] == {"DRAFT": 3} and report["with_payments"] == 0
    rows = {r["reference"]: r for r in report["rows"]}
    assert rows[by_hand["reference"]]["action"] == "delete"
    assert "No amount" in rows[by_hand["reference"]]["reasons"]
    assert rows[made["LEASE"]["reference"]]["action"] == "cancel"  # drafted automatically
    # Nothing changed by the dry run.
    assert len(invoices(api)) == 3
    wrong = post(api, f"invoices/{by_hand['id']}/delete", {"confirm": "nope"}, 400)
    assert by_hand["reference"] in wrong["detail"]
    auto = post(
        api, f"invoices/{made['LEASE']['id']}/delete", {"confirm": made["LEASE"]["reference"]}, 409
    )
    assert "Cancel it" in auto["detail"]
    post(api, f"invoices/{by_hand['id']}/delete", {"confirm": by_hand["reference"]}, 204)
    assert api.get(f"{ADMIN}/invoices/{by_hand['id']}").status_code == 404
    history = api.get(
        f"{ADMIN}/activity", params={"entity_type": "invoices", "entity_id": by_hand["id"]}
    ).json()["items"]
    assert any("deleted" in h["message"] and "never issued" in h["message"] for h in history)
    issued = api.post(f"{ADMIN}/invoices/{made['MAINTENANCE']['id']}/issue")
    assert issued.status_code == 200, issued.text
    keep = post(
        api,
        f"invoices/{made['MAINTENANCE']['id']}/delete",
        {"confirm": made["MAINTENANCE"]["reference"]},
        409,
    )
    assert "only a draft is deleted" in keep["detail"]


def test_tenant_details_and_pan_duplicates(api: TestClient) -> None:
    body = {
        "name": "Test Person",
        "entity_type": "INDIVIDUAL",
        "father_name": "Test Father",
        "personal_pan": "ABCPE1234F",
        "billing_address": "3 Bill Street, Hyderabad",
        "emergency_contact": "Test Contact, 90000 00000",
    }
    made = api.post(f"{ADMIN}/tenants", json=body)
    assert made.status_code == 201, made.text
    tenant = made.json()
    assert (tenant["entity_type"], tenant["father_name"], tenant["verification_status"]) == (
        "INDIVIDUAL",
        "Test Father",
        "UNVERIFIED",
    )
    matches = api.post(f"{ADMIN}/tenants/check-duplicates", json={"pan": "abcpe1234f"}).json()
    assert [(m["id"], m["matched_on"]) for m in matches] == [(tenant["id"], ["pan"])]
    verified = api.patch(
        f"{ADMIN}/tenants/{tenant['id']}", json={"verification_status": "VERIFIED"}
    )
    assert verified.json()["verification_status"] == "VERIFIED"


def test_a_person_is_never_asked_for_company_details(
    api: TestClient, hub: dict, storage: object
) -> None:
    """14 Dec 2026: a template that requires a GSTIN (or CIN) does not ask it of a person."""
    from tests.test_contract_signing import company_template, pending_contract, profile_for

    profile_for(api, hub["property"]["id"])
    company_template(api)  # requires legal name and GSTIN
    contract = pending_contract(api, hub)
    url = f"{ADMIN}/contracts/{contract['id']}/agreement"
    api.put(f"{url}/details", json={"values": {"legal_name": "Test Person"}})
    assert "GSTIN" in api.get(url).json()["missing"]
    saved = api.put(
        f"{url}/details",
        json={"values": {"legal_name": "Test Person", "entity_type": "INDIVIDUAL"}},
    )
    assert saved.status_code == 200, saved.text
    missing = api.get(url).json()["missing"]
    assert "GSTIN" not in missing and "Lock-in period" in missing  # its own terms still asked


def test_the_account_ledger_groups_by_company_property_customer_and_month(
    api: TestClient, hub: dict, storage: object
) -> None:
    """15 Dec 2026: read from the invoices; a month with no invoice never appears."""
    own = seller(api, hub)
    made = drafts(api, hub)
    rows = api.get(f"{ADMIN}/account-ledger").json()
    assert len(rows) == 2
    row = next(r for r in rows if r["invoice_id"] == made["LEASE"]["id"])
    start = row["period_start"]
    year = int(start[:4]) if int(start[5:7]) >= 4 else int(start[:4]) - 1
    assert row["financial_year"] == f"{year}-{(year + 1) % 100:02d}"
    assert row["month"] == start[:7]
    assert (row["company_id"], row["property_id"]) == (own["id"], hub["property"]["id"])
    assert row["customer_type"] in ("COMPANY", "INDIVIDUAL", None)
    one = api.get(
        f"{ADMIN}/account-ledger", params={"month": row["month"], "company_id": own["id"]}
    )
    assert {r["month"] for r in one.json()} == {row["month"]}
    other = api.get(f"{ADMIN}/account-ledger", params={"month": "1999-01"}).json()
    assert other == []


def test_a_billing_month_compares_expected_with_billed_and_never_makes_invoices(
    api: TestClient, hub: dict, storage: object
) -> None:
    seller(api, hub)
    made = drafts(api, hub)
    lease = read(api, made["LEASE"])
    month = lease["period_start"][:7]
    before = len(invoices(api))
    rows = api.get(f"{ADMIN}/billing-month", params={"month": month}).json()
    [row] = [r for r in rows if r["contract_id"] == lease["contract_id"]]
    assert Decimal(row["expected_rent"]) > 0 and row["drafts"] == 2
    upkeep = read(api, made["MAINTENANCE"])
    assert Decimal(row["billed"]) == Decimal(lease["total"]) + Decimal(upkeep["total"])
    before_gst = Decimal(lease["taxable"]) + Decimal(upkeep["taxable"])
    assert Decimal(row["billed_before_gst"]) == before_gst
    expected = Decimal(row["expected_rent"]) + Decimal(row["expected_maintenance"])
    assert Decimal(row["difference"]) == before_gst - expected
    assert Decimal(row["issued"]) == Decimal(row["paid"]) == Decimal(row["outstanding"]) == 0
    assert len(invoices(api)) == before  # opening a month never makes an invoice
    assert api.get(f"{ADMIN}/billing-month", params={"month": "2026-13"}).status_code == 422


def test_one_lakh_shared_fifty_fifty_gives_two_internal_shares_and_no_invoice(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owner's example: a customer charge of Rs 1,00,000 on a space shared 50/50 is one
    customer invoice; Shiva Juluri and Madhu Bezwada get Rs 50,000 each, internally."""
    from types import SimpleNamespace

    from app.models.company import CompanyProfile
    from app.models.invoice import Invoice, InvoiceAllocation
    from app.services import issuers

    shiva = CompanyProfile(legal_name="Shiva Juluri", entity_type="INDIVIDUAL")
    madhu = CompanyProfile(legal_name="Madhu Bezwada", entity_type="INDIVIDUAL")
    db_session.add_all([shiva, madhu])
    db_session.flush()
    space = uuid.uuid4()
    rules = [
        SimpleNamespace(participant_id=p.id, share_percent=Decimal("50")) for p in (shiva, madhu)
    ]
    monkeypatch.setattr(issuers, "invoice_spaces", lambda s, i: [space])
    monkeypatch.setattr(issuers, "rules_on", lambda s, ids, day: {space: rules})
    added: list[object] = []
    recorder = SimpleNamespace(execute=db_session.execute, add=added.append)
    invoice = SimpleNamespace(id=uuid.uuid4(), period_start=TODAY, invoice_date=TODAY)
    shares = issuers.allocate(recorder, invoice, Decimal("100000.00"))  # type: ignore[arg-type]
    assert [(s.participant_name, s.amount) for s in shares] == [
        ("Madhu Bezwada", Decimal("50000.00")),
        ("Shiva Juluri", Decimal("50000.00")),
    ]
    assert all(s.base_amount == Decimal("100000.00") for s in shares)
    assert all(isinstance(row, InvoiceAllocation) for row in added)  # never an Invoice
    assert not any(isinstance(row, Invoice) for row in added)
    db_session.rollback()


def test_a_draft_is_split_half_and_half_between_two_billers(
    api: TestClient, hub: dict, storage: object
) -> None:
    """Owner request of 18 Dec 2026: when an invoice is made, the biller can be changed, and
    an invoice can be shared 50/50 between two billers as two invoices to the tenant. Test
    amounts and names only."""
    own = seller(api, hub)
    prop = hub["property"]["id"]
    second = sign(api, profile(api, **OTHER))
    number(api, second, 1)
    lease = drafts(api, hub, monthly_rent="100001")["LEASE"]
    before = read(api, lease)
    split = f"{ADMIN}/invoices/{lease['id']}/split"
    # Only a biller allowed for the property, and not the same one.
    assert api.post(split, json={"issuer_profile_id": second["id"]}).status_code == 409
    put(api, f"properties/{prop}/issuers", {"company_profile_ids": [second["id"]]})
    assert api.post(split, json={"issuer_profile_id": own["id"]}).status_code == 400
    count = len(invoices(api))
    response = api.post(split, json={"issuer_profile_id": second["id"]})
    assert response.status_code == 200, response.text
    kept, other = response.json()
    assert len(invoices(api)) == count + 1
    assert (kept["id"], kept["issuer_name"]) == (lease["id"], own["legal_name"])
    assert other["issuer_name"] == "Second Issuer LLP" and other["status"] == "DRAFT"
    # Halves to the paisa, the odd paisa stays on the first; together exactly the original.
    halves = [Decimal(kept["taxable"]), Decimal(other["taxable"])]
    assert sum(halves) == Decimal(before["taxable"])
    assert halves[0] - halves[1] in (Decimal("0"), Decimal("0.01"))
    assert (other["period_start"], other["period_end"], other["contract_id"]) == (
        before["period_start"],
        before["period_end"],
        before["contract_id"],
    )
    # Each is issued by its own biller from its own number series.
    a = api.post(f"{ADMIN}/invoices/{kept['id']}/issue").json()
    b = api.post(f"{ADMIN}/invoices/{other['id']}/issue")
    assert b.status_code == 200, b.text
    assert a["issuer_name"] == own["legal_name"] and b.json()["issuer_name"] == "Second Issuer LLP"
    assert b.json()["invoice_number"].endswith("-001")
    # An issued invoice is never split.
    assert api.post(split, json={"issuer_profile_id": second["id"]}).status_code == 409
