# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Generating an invoice from a contract (22 Dec 2026): manual and automatic invoices share
one calculation, one duplicate rule and one set of issue checks; the issuer's whole section
follows the chosen company; issued invoices never change. Every name, GSTIN and bank detail
here is invented. Needs the migrated test database."""

from datetime import date, timedelta
from decimal import Decimal

from fastapi.testclient import TestClient

from app.services.customer_rentals import add_months
from app.services.invoice_drafts import escalated, escalations
from app.services.occupancy import business_today
from tests.sellers import images, png, storage  # noqa: F401  (storage is a fixture)
from tests.test_automatic_invoices import BANK, contract, invoices, issue, pdf_text, run
from tests.test_client_api import hub, priya, ravi  # noqa: F401  (fixtures)
from tests.test_reimbursements import R, term, types
from tests.test_resources import V1
from tests.test_tax_invoices import GST, GSTIN, OTHER_GSTIN, SAC, buyer, seller

ADMIN = f"{V1}/admin"
ALPHA = {
    "legal_name": "Alpha Spaces LLP",
    "gstin": GSTIN,
    "pan": "AAACS1234F",
    "registered_address": "1 Alpha Road, Madhapur, Hyderabad 500081",
    **BANK,
    "bank_branch": "Madhapur",
    "upi_id": "alpha@yesbank",
    "signatory_name": "Asha Alpha",
}
BETA = {
    "legal_name": "Beta Realty Pvt Ltd",
    "gstin": OTHER_GSTIN,
    "pan": "ABCDE1234F",
    "registered_address": "9 Beta Street, Kondapur, Hyderabad 500084",
    "bank_name": "HDFC Bank",
    "bank_account_name": "BETA REALTY PVT LTD",
    "bank_account_number": "50200099887766",
    "bank_ifsc": "HDFC0001234",
    "bank_branch": "Kondapur",
    "upi_id": None,
    "signatory_name": "Bala Beta",
}
TENANT_GSTIN = "36AAGCT1234H1Z9"


def two_issuers(api: TestClient, hub: dict) -> tuple[dict, dict]:
    """Two verified, signed companies, both allowed to invoice for the property."""
    alpha = seller(api, hub, start=1, **ALPHA)
    beta = _beta(api, hub)
    prop = hub["property"]["id"]
    allowed = api.put(
        f"{ADMIN}/properties/{prop}/issuers", json={"company_profile_ids": [alpha["id"]]}
    )
    assert allowed.status_code == 200, allowed.text
    return alpha, beta


def _beta(api: TestClient, hub: dict) -> dict:
    made = seller(api, hub, start=1, signed=False, **BETA)
    signed = api.put(
        f"{ADMIN}/company-profiles/{made['id']}/signature",
        files={"signature": ("s.png", png(200))},
    )
    assert signed.status_code == 200, signed.text
    verified = api.post(
        f"{ADMIN}/company-profiles/{made['id']}/verification", json={"verified": True}
    )
    assert verified.status_code == 200, verified.text
    return verified.json()


def preview(api: TestClient, code: int = 200, **body: object) -> dict:
    response = api.post(f"{ADMIN}/invoices/generate/preview", json=body)
    assert response.status_code == code, response.text
    return response.json()


def generate(api: TestClient, code: int = 201, **body: object) -> dict:
    response = api.post(f"{ADMIN}/invoices/generate", json=body)
    assert response.status_code == code, response.text
    return response.json()


def lease_contract(api: TestClient, hub: dict, **over: object) -> dict:
    terms = {"monthly_rent": "43725", "maintenance_charge": "4125", **GST, **over}
    tenant = buyer(api, name="Tara Tech", company_name="Tara Tech Pvt Ltd", gstin=TENANT_GSTIN)
    return contract(api, tenant["id"], hub, **terms)


# --- the calculation (no database) ---------------------------------------------------------


def test_escalation_compounds_every_interval_from_the_start_date() -> None:
    class Seat:  # only what the calculation reads
        start_date = date(2025, 2, 1)
        escalation_percent = Decimal("5")
        escalation_interval_months = 12

    assert escalations(Seat, date(2026, 1, 31)) == 0
    assert escalations(Seat, date(2026, 2, 1)) == 1
    assert escalations(Seat, date(2028, 3, 15)) == 3
    assert escalated(Decimal("10000"), Decimal("5"), 0) == Decimal("10000")
    assert escalated(Decimal("10000"), Decimal("5"), 2) == Decimal("11025.00")
    assert escalated(Decimal("33333"), Decimal("7.5"), 1) == Decimal("35832.98")
    Seat.escalation_percent = None
    assert escalations(Seat, date(2030, 1, 1)) == 0


# --- manual and automatic, rent and maintenance, two issuers --------------------------------


def test_manual_rent_and_maintenance_follow_the_contract_and_the_chosen_issuer(
    api: TestClient, hub: dict, storage: object
) -> None:
    alpha, beta = two_issuers(api, hub)
    made = lease_contract(api, hub)
    base = {"contract_id": made["id"]}

    # 1, 10. Rent from the contract, GST as recorded on it, total and words.
    rent = preview(api, **base, category="RENT", issuer_profile_id=alpha["id"])
    assert rent["blocked"] is None and rent["issue_problems"] == []
    assert [(x["category"], float(x["amount"])) for x in rent["lines"]] == [("SPACE_FEE", 43725.0)]
    assert tuple(float(rent[k]) for k in ("taxable", "cgst", "sgst", "total")) == (
        43725.0,
        3935.25,
        3935.25,
        51596.0,
    )
    assert rent["total_in_words"] == "Fifty One Thousand Five Hundred and Ninety Six Only"
    assert (rent["tenant_company"], rent["tenant_gstin"]) == ("Tara Tech Pvt Ltd", TENANT_GSTIN)
    assert rent["property_name"] == "Sigma Hub" and "Cabin" in (rent["place"] or "")
    assert {i["legal_name"] for i in rent["issuers"]} == {"Alpha Spaces LLP", "Beta Realty Pvt Ltd"}

    # 6-8. Switching the issuer replaces its whole section, never a mix of the two.
    shown = {}
    for profile, values in ((alpha, ALPHA), (beta, BETA)):
        issuer = preview(api, **base, category="RENT", issuer_profile_id=profile["id"])["issuer"]
        for key, value in values.items():
            assert issuer[key] == value, key
        assert issuer["has_signature"] and issuer["verification_status"] == "VERIFIED"
        shown[profile["id"]] = issuer
    a, b = (" ".join(str(v) for v in shown[p["id"]].values()) for p in (alpha, beta))
    for key in ("legal_name", "gstin", "bank_account_number", "bank_ifsc", "registered_address"):
        assert ALPHA[key] not in b and BETA[key] not in a

    # 3. Maintenance is its own invoice; made by hand first, the automatic run skips it.
    maintenance = generate(api, **base, category="MAINTENANCE", issuer_profile_id=beta["id"])
    assert [float(x["amount"]) for x in maintenance["lines"]] == [4125.0]
    assert maintenance["status"] == "DRAFT" and maintenance["issuer_name"] == "Beta Realty Pvt Ltd"
    # 4, 5. The automatic run drafts the rent; neither is ever drafted twice, either way.
    result = run(api)
    assert (len(result["created"]), result["already_drafted"]) == (1, 1)
    again = preview(api, **base, category="RENT")
    assert again["existing_invoice"] == result["created"][0] and "already" in again["blocked"]
    assert "already" in generate(api, 409, **base, category="MAINTENANCE")["detail"]
    assert run(api)["created"] == []
    mine = [i for i in invoices(api) if i["contract_reference"] == made["reference"]]
    assert sorted(i["purpose"] for i in mine) == ["LEASE", "MAINTENANCE"]
    automatic = next(i for i in mine if i["purpose"] == "LEASE")
    # The same calculation: the automatic draft has the amount the manual preview showed.
    assert [float(x["amount"]) for x in automatic["lines"]] == [
        float(x["amount"]) for x in rent["lines"]
    ]

    # 11. Draft PDF preview: marked as a draft, with Beta's details only.
    draft_pdf = pdf_text(api.get(f"{ADMIN}/invoices/{maintenance['id']}/pdf"))
    assert "DRAFT - NOT ISSUED" in draft_pdf and "Beta Realty Pvt Ltd" in draft_pdf

    # Issued with Beta: its GSTIN, address, bank, SAC and signature; nothing of Alpha's.
    issued = issue(api, maintenance)
    assert issued["invoice_number"] and issued["issuer_name"] == "Beta Realty Pvt Ltd"
    response = api.get(f"{ADMIN}/invoices/{maintenance['id']}/pdf")
    text = pdf_text(response)
    for value in (
        "TAX INVOICE",
        "Beta Realty Pvt Ltd",
        OTHER_GSTIN,
        "9 Beta Street",
        "50200099887766",
        "HDFC0001234",
        "Kondapur",
        "Tara Tech Pvt Ltd",
        TENANT_GSTIN,
        "Sigma Hub",
        SAC["maintenance_sac_code"],
        "CGST",
        "SGST",
        "Bala Beta",
        issued["invoice_number"],
    ):
        assert value in text, value
    for value in ("Alpha Spaces LLP", GSTIN, BANK["bank_account_number"], "alpha@yesbank"):
        assert value not in text, value
    assert images(response) == [bytes([200, 200, 200])]  # Beta's signature, not Alpha's

    # 12. Historical invoices never change: profile edits, a new signature and logo, and a
    # new issuer all leave the issued invoice and its saved PDF as they were.
    before = response.content
    changed = api.patch(
        f"{ADMIN}/company-profiles/{beta['id']}",
        json={"bank_account_number": "11112222333344", "registered_address": "New Road 1"},
    )
    assert changed.status_code == 200, changed.text
    api.put(
        f"{ADMIN}/company-profiles/{beta['id']}/signature", files={"signature": ("s.png", png(90))}
    )
    api.put(f"{ADMIN}/company-profiles/{beta['id']}/logo", files={"logo": ("l.png", png(30))})
    assert api.get(f"{ADMIN}/invoices/{maintenance['id']}/pdf").content == before
    kept = api.get(f"{ADMIN}/invoices/{maintenance['id']}").json()
    assert kept["issuer_name"] == "Beta Realty Pvt Ltd" and kept["status"] == "ISSUED"
    moved = api.patch(
        f"{ADMIN}/invoices/{maintenance['id']}", json={"issuer_profile_id": alpha["id"]}
    )
    assert moved.status_code == 409
    # A new draft takes the new details: the new logo and account, the old ones nowhere.
    fresh = preview(api, **base, category="RENT", issuer_profile_id=beta["id"])
    assert (
        fresh["issuer"]["has_logo"] and fresh["issuer"]["bank_account_number"] == "11112222333344"
    )


def test_the_logo_is_printed_and_kept_with_the_issued_invoice(
    api: TestClient, hub: dict, storage: object
) -> None:
    alpha, _ = two_issuers(api, hub)
    logo = api.put(
        f"{ADMIN}/company-profiles/{alpha['id']}/logo", files={"logo": ("logo.png", png(120))}
    )
    assert logo.status_code == 200 and logo.json()["has_logo"]
    bad = api.put(f"{ADMIN}/company-profiles/{alpha['id']}/logo", files={"logo": ("x.png", b"no")})
    assert bad.status_code == 400 and "logo" in bad.json()["detail"]
    made = lease_contract(api, hub)
    draft = generate(api, contract_id=made["id"], category="RENT", issuer_profile_id=alpha["id"])
    path = f"{ADMIN}/invoices/{draft['id']}/pdf"
    assert images(api.get(path)) == [bytes([120] * 3)]  # a draft: logo, no signature yet
    issue(api, draft)
    issued = api.get(path)
    assert images(issued) == [bytes([120] * 3), bytes([0] * 3)]  # logo and signature
    api.put(f"{ADMIN}/company-profiles/{alpha['id']}/logo", files={"logo": ("l.png", png(60))})
    api.delete(f"{ADMIN}/company-profiles/{alpha['id']}/logo")
    assert api.get(path).content == issued.content


# --- escalation, part periods, what is not invoiced -----------------------------------------


def test_escalation_is_applied_the_same_way_by_hand_and_automatically(
    api: TestClient, hub: dict, storage: object
) -> None:
    alpha, _ = two_issuers(api, hub)
    start = add_months(business_today(), -13)
    tenant = buyer(api)
    half = {
        "tenant_id": tenant["id"],
        "property_id": hub["property"]["id"],
        "space_id": hub["cabin"]["id"],
        "start_date": business_today().isoformat(),
        "monthly_rent": 1000,
        "escalation_percent": 5,
    }
    refused = api.post(f"{ADMIN}/contracts", json=half)
    assert refused.status_code == 400 and "both" in refused.json()["detail"]
    plain = contract(api, tenant["id"], hub)
    refused = api.patch(f"{ADMIN}/contracts/{plain['id']}", json={"escalation_percent": 5})
    assert refused.status_code == 400 and "both" in refused.json()["detail"]

    made = lease_contract(
        api,
        hub,
        space="seat1",
        start_date=start.isoformat(),
        monthly_rent="10000",
        maintenance_charge=None,
        escalation_percent=5,
        escalation_interval_months=12,
    )
    assert (float(made["escalation_percent"]), made["escalation_interval_months"]) == (5.0, 12)
    rent = preview(api, contract_id=made["id"], category="RENT", issuer_profile_id=alpha["id"])
    assert float(rent["monthly_amount"]) == 10500.0 and [
        float(x["amount"]) for x in rent["lines"]
    ] == [10500.0]
    assert any("escalated 1 time(s) by 5" in n for n in rent["notes"])
    run(api)
    automatic = next(
        i
        for i in invoices(api)
        if i["contract_reference"] == made["reference"] and i["purpose"] == "LEASE"
    )
    assert [float(x["amount"]) for x in automatic["lines"]] == [10500.0]

    # Quarterly, escalating every 5 months: the escalation falls inside a period, so no
    # amount is invented; the draft says so.
    quarterly = lease_contract(
        api,
        hub,
        space="seat2",
        start_date=add_months(business_today(), -4).isoformat(),
        monthly_rent="9000",
        maintenance_charge=None,
        billing_frequency="QUARTERLY",
        escalation_percent=10,
        escalation_interval_months=5,
    )
    split = preview(
        api, contract_id=quarterly["id"], category="RENT", issuer_profile_id=alpha["id"]
    )
    assert split["lines"] == [] and split["months"] == 3
    assert any("escalates on" in n for n in split["notes"])
    assert split["issue_problems"][0].startswith("There is no amount yet")


def test_only_active_contracts_in_their_own_dates_are_invoiced(
    api: TestClient, hub: dict, storage: object
) -> None:
    two_issuers(api, hub)
    tenant = buyer(api)
    pending = contract(api, tenant["id"], hub, activate=False, **GST)
    assert "pending" in preview(api, contract_id=pending["id"], category="RENT")["blocked"]
    generate(api, 409, contract_id=pending["id"], category="RENT")
    ended = contract(
        api,
        tenant["id"],
        hub,
        space="seat1",
        end_date=(business_today() + timedelta(days=20)).isoformat(),
    )
    later = (business_today() + timedelta(days=90)).isoformat()
    after = preview(api, contract_id=ended["id"], category="RENT", period_on=later)
    assert "does not run on" in after["blocked"]
    # No maintenance agreed: there is no maintenance invoice, and none is made up.
    none = preview(api, contract_id=ended["id"], category="MAINTENANCE")
    assert "no agreed maintenance" in none["blocked"]
    # An issuer not allowed for the property is refused.
    stranger = api.post(f"{ADMIN}/company-profiles", json={"legal_name": "Elsewhere Ltd"}).json()
    body = {"contract_id": ended["id"], "category": "RENT", "issuer_profile_id": stranger["id"]}
    assert api.post(f"{ADMIN}/invoices/generate/preview", json=body).status_code == 409


def test_additional_charges_are_only_the_approved_ones(
    api: TestClient, hub: dict, storage: object
) -> None:
    alpha, _ = two_issuers(api, hub)
    made = lease_contract(api, hub)
    body = {"contract_id": made["id"], "category": "ADDITIONAL", "issuer_profile_id": alpha["id"]}
    # 3. Nothing reviewed yet: no third invoice, no amount.
    assert "no approved additional charges" in preview(api, **body)["blocked"]
    generate(api, 409, **body)
    t = types(api)
    term(
        api,
        property_id=hub["property"]["id"],
        contract_id=made["id"],
        expense_type_id=t["Water"],
        method="ACTUAL",
        recurrence="RECURRING",
        billing_period="MONTHLY",
        tax_treatment="ADDITIONAL",
        tax_rate=5,
    )
    day = business_today().replace(day=1)
    entry = {
        "contract_id": made["id"],
        "expense_type_id": t["Water"],
        "period_start": day.isoformat(),
        "period_end": (add_months(day, 1) - timedelta(days=1)).isoformat(),
        "description": "Water bill",
        "amount": 2000,
    }
    expense = api.post(f"{R}/expenses", json=entry)
    assert expense.status_code == 201, expense.text
    pending = preview(api, **body)  # entered but not reviewed: still nothing
    assert pending["blocked"] is not None
    reviewed = api.post(
        f"{R}/expenses/{expense.json()['id']}/review", json={"decision": "REVIEWED"}
    )
    assert reviewed.status_code == 200, reviewed.text

    extra = preview(api, **body)
    assert extra["blocked"] is None and extra["gst_treatment"] is None
    assert [(x["category"], float(x["amount"])) for x in extra["lines"]] == [
        ("REIMBURSEMENT_FEE", 2100.0)
    ]
    draft = generate(api, **body)
    assert [float(x["amount"]) for x in draft["lines"]] == [2100.0] and float(
        draft["total"]
    ) == 2100.0
    assert "no approved additional charges" in preview(api, **body)["blocked"]  # billed once


def test_a_missing_issuer_detail_is_shown_and_stops_issuing(
    api: TestClient, hub: dict, storage: object
) -> None:
    alpha, _ = two_issuers(api, hub)
    made = lease_contract(api, hub, gst_treatment=None, gst_rate=None)  # no GST at all
    body = {"contract_id": made["id"], "category": "RENT", "issuer_profile_id": alpha["id"]}
    assert preview(api, **body)["issue_problems"] == []
    for field, label in (
        ("bank_account_number", "bank account number"),
        ("bank_ifsc", "bank IFSC"),
    ):
        cleared = api.patch(f"{ADMIN}/company-profiles/{alpha['id']}", json={field: None})
        assert cleared.status_code == 200, cleared.text
        problems = preview(api, **body)["issue_problems"]
        assert any(label in p for p in problems), problems
    draft = generate(api, **body)  # a draft may wait for the details
    refused = api.post(f"{ADMIN}/invoices/{draft['id']}/issue")
    assert refused.status_code == 409 and "bank account number" in refused.json()["detail"]
    assert api.get(f"{ADMIN}/invoices/{draft['id']}").json()["status"] == "DRAFT"
    removed = api.delete(f"{ADMIN}/company-profiles/{alpha['id']}/signature")
    assert removed.status_code == 200, removed.text
    problems = api.get(f"{ADMIN}/invoices/{draft['id']}").json()["issue_problems"]
    assert any("signature" in p for p in problems), problems
    assert any("bank account number" in p for p in problems), problems


def test_a_damaged_signature_or_logo_image_is_refused_on_upload(
    api: TestClient, hub: dict, storage: object
) -> None:
    """A file with a PNG header but broken image data used to be accepted and only failed
    when an invoice was drawn with it (found on 22 Dec 2026)."""
    alpha, _ = two_issuers(api, hub)
    broken = png()[:-20] + b"\x00" * 20
    for field in ("signature", "logo"):
        path = f"{ADMIN}/company-profiles/{alpha['id']}/{field}"
        refused = api.put(path, files={field: (f"{field}.png", broken)})
        assert refused.status_code == 400, refused.text
        assert "complete PNG or JPG" in refused.json()["detail"]
        assert api.put(path, files={field: (f"{field}.png", png(40))}).status_code == 200
