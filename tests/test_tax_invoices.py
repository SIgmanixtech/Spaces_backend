# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Tax invoices like the owner's two samples (1 Dec 2026, migration 0032): the amounts, the
layout, what stops one from being issued, its number, and the signature. Every name, GSTIN
and bank detail here is invented. Needs the migrated test database."""

import io
import threading
from collections.abc import Iterator
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.v1.endpoints.files import get_storage, get_storage_factory
from app.core.errors import BadRequestError, ConflictError
from app.db.session import get_session_factory
from app.main import app
from app.models.company import CompanyProfile
from app.models.invoice import Invoice, InvoiceLine, InvoiceSeries
from app.models.tenant import Tenant, TenantOccupancy
from app.services.files import FileService
from app.services.invoice_drafts import LEASE, MAINTENANCE, contract_month, describe
from app.services.invoice_pdf import _text, _words, whole_months
from app.services.invoice_tax import (
    STATE_CODES,
    check_invoice_gst,
    contract_gst,
    financial_year,
    invoice_totals,
    next_number,
    number_text,
    set_next_number,
    state_code,
    take_number,
)
from app.services.occupancy import business_today
from app.storage import LocalStorage
from tests.test_automatic_invoices import BANK, contract, invoices, issue, pdf_text, run
from tests.test_client_access import new_tenant
from tests.test_client_api import hub, priya, ravi  # noqa: F401  (fixtures)
from tests.test_contract_signing import profile_for
from tests.test_resources import V1

ADMIN, CLIENT = f"{V1}/admin", f"{V1}/client"
D = Decimal
GSTIN, OTHER_GSTIN = "36AAACS1234F1Z5", "36ABCDE1234F1Z5"
SAC = {"lease_sac_code": "997212", "maintenance_sac_code": "998599"}
GST = {"gst_treatment": "ADDITIONAL", "gst_rate": "18"}
YEAR = financial_year(business_today())


def png(shade: int = 0) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (60, 20), (shade, shade, shade)).save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def storage(tmp_path: Path) -> Iterator[LocalStorage]:
    local = LocalStorage(tmp_path, "http://testserver")
    app.dependency_overrides[get_storage] = lambda: local
    app.dependency_overrides[get_storage_factory] = lambda: lambda: local
    yield local
    app.dependency_overrides.pop(get_storage, None)
    app.dependency_overrides.pop(get_storage_factory, None)


def seller(api: TestClient, hub: dict, start: int | None = 65, **over: object) -> dict:
    email = {"email": "seller@example.com"}
    made = profile_for(api, hub["property"]["id"], **{**BANK, **SAC, **email, **over})
    if start is not None:
        number(api, made, start)
    return made


def number(api: TestClient, profile: dict, value: int, code: int = 200) -> dict:
    path = f"{ADMIN}/company-profiles/{profile['id']}/next-invoice-number"
    response = api.put(path, json={"next_number": value})
    assert response.status_code == code, response.text
    return response.json()


def buyer(api: TestClient, **over: object) -> dict:
    address = {"registered_address": "1 Test Road, Hyderabad 500001"}
    return new_tenant(api, **{**address, **over})


def drafts(api: TestClient, hub: dict, **over: object) -> dict[str, dict]:
    terms = {"monthly_rent": "43725", "maintenance_charge": "4125", **GST, **over}
    contract(api, buyer(api)["id"], hub, **terms)
    run(api)
    return {i["purpose"]: i for i in invoices(api)}


def read(api: TestClient, invoice: dict) -> dict:
    return api.get(f"{ADMIN}/invoices/{invoice['id']}").json()


def patch(api: TestClient, path: str, code: int = 200, **body: object) -> dict:
    response = api.patch(f"{ADMIN}/{path}", json=body)
    assert response.status_code == code, response.text
    return response.json()


def refused(api: TestClient, invoice: dict) -> str:
    response = api.post(f"{ADMIN}/invoices/{invoice['id']}/issue")
    assert response.status_code == 409, response.text
    now = read(api, invoice)
    assert (now["status"], now["invoice_number"]) == ("DRAFT", None)
    # The screen already showed every reason.
    assert all(p in response.json()["detail"] for p in now["issue_problems"])
    return response.json()["detail"]


# --- amounts --------------------


def test_the_amounts_are_those_of_the_samples() -> None:
    lease = invoice_totals([D("43725.00")], "ADDITIONAL", D("18.00"))
    assert (lease.cgst, lease.sgst, lease.round_off, lease.total) == (
        D("3935.25"),
        D("3935.25"),
        D("0.50"),
        D("51596.00"),
    )
    maintenance = invoice_totals([D("4125.00")], "ADDITIONAL", D("18.00"))
    assert (maintenance.cgst, maintenance.sgst, maintenance.total) == (
        D("371.25"),
        D("371.25"),
        D("4868.00"),
    )
    assert _words(lease.total) == "Fifty One Thousand Five Hundred and Ninety Six Only"
    assert _words(maintenance.total) == "Four Thousand Eight Hundred and Sixty Eight Only"
    assert _words(D("500")) == "Five Hundred Only"
    assert _words(D("1200")) == "One Thousand Two Hundred Only"
    assert _words(D("100005")) == "One Lakh Five Only"


@pytest.mark.parametrize("rate", ["5", "12", "18", "0.25", "28"])
def test_the_parts_always_make_the_total(rate: str) -> None:
    for amount in ("0.01", "1", "999.99", "1000.50", "43725", "87654.33"):
        for treatment in ("INCLUDED", "ADDITIONAL"):
            t = invoice_totals([D(amount), D("33.33")], treatment, D(rate))
            assert t.taxable + t.cgst + t.sgst + t.round_off == t.total
            assert sum(t.lines) == t.taxable and t.cgst == t.sgst
            assert t.total == t.total.to_integral_value()
            assert abs(t.round_off) <= D("0.52")


def test_included_gst_is_taken_out_of_the_price_and_no_gst_changes_nothing() -> None:
    included = invoice_totals([D("1180")], "INCLUDED", D("18"))
    assert (included.lines, included.cgst, included.total) == ((D("1000.00"),), D("90"), D("1180"))
    for treatment in (None, "EXEMPT"):
        plain = invoice_totals([D("99.55"), D("0.10")], treatment, None)
        assert (plain.total, plain.cgst, plain.round_off) == (D("99.65"), 0, 0)
    assert invoice_totals([], "ADDITIONAL", D("18")).total == 0


def test_no_rate_is_assumed() -> None:
    for treatment, rate in (
        ("ADDITIONAL", None),
        ("INCLUDED", D(0)),
        (None, D(18)),
        ("EXEMPT", D(5)),
    ):
        with pytest.raises(BadRequestError):
            check_invoice_gst(treatment, rate)
    zero = TenantOccupancy(gst_treatment="ADDITIONAL", gst_rate=D(0))
    assert contract_gst(zero) == contract_gst(None) == (None, None)


def test_years_states_months_and_words() -> None:
    assert financial_year(date(2026, 12, 1)) == "26-27"
    assert financial_year(date(2027, 3, 31)) == "26-27"
    assert financial_year(date(2027, 4, 1)) == "27-28"
    assert financial_year(date(2099, 4, 1)) == "99-00"
    assert (number_text("26-27", 65), number_text("26-27", 1234)) == (
        "INV 26-27-065",
        "INV 26-27-1234",
    )
    assert state_code(" telangana ") == "36" and state_code("Jammu & Kashmir") == "01"
    assert state_code("Chandigarh") is None and state_code(None) is None  # UTGST
    assert len(set(STATE_CODES.values())) == len(STATE_CODES)
    assert whole_months(date(2026, 12, 1), date(2026, 12, 31)) == 1
    assert whole_months(*contract_month(date(2026, 1, 31), date(2026, 2, 10))) == 1
    assert whole_months(date(2026, 11, 15), date(2027, 2, 14)) == 3
    assert whole_months(date(2026, 12, 1), date(2026, 12, 30)) is None
    assert describe(LEASE, None, ["PRIVATE_OFFICE"]) == "Lease Services - Private Office"
    assert describe(LEASE, "COWORKING_LICENCE", ["SEAT", "SEAT"]) == "Coworking Services - Seat"
    assert describe(LEASE, None, []) == "Lease Services"
    assert describe(MAINTENANCE, None, ["SEAT"]) == "Maintenance Charges"
    assert _text("₹500") == "₹500"
    with pytest.raises(ConflictError, match="cannot print"):
        _text("ప్రియ")


# --- the two invoices --------------------


def test_the_lease_and_maintenance_are_separate_tax_invoices(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    profile = seller(api, hub)
    made = drafts(api, hub)
    assert set(made) == {"LEASE", "MAINTENANCE"}
    for invoice, tax, total in (
        (made["LEASE"], "3935.25", "51596.00"),
        (made["MAINTENANCE"], "371.25", "4868.00"),
    ):
        assert (invoice["gst_treatment"], D(invoice["gst_rate"])) == ("ADDITIONAL", 18)
        assert (invoice["cgst"], invoice["sgst"], invoice["total"]) == (tax, tax, total)
        assert invoice["invoice_number"] is None and read(api, invoice)["issue_problems"] == []
    draft = pdf_text(api.get(f"{ADMIN}/invoices/{made['LEASE']['id']}/pdf"))
    assert "Given when issued" in draft and "DRAFT - NOT ISSUED" in draft

    lease = issue(api, made["LEASE"])
    maintenance = issue(api, made["MAINTENANCE"])
    assert (lease["invoice_number"], maintenance["invoice_number"]) == (
        f"INV {YEAR}-065",
        f"INV {YEAR}-066",
    )
    assert lease["outstanding"] == "51596.00"
    response = api.get(f"{ADMIN}/invoices/{lease['id']}/pdf")
    assert f'filename="INV {YEAR}-065.pdf"' in response.headers["content-disposition"]
    text = pdf_text(response)
    for expected in (
        "TAX INVOICE",
        f"Invoice# INV {YEAR}-065",
        "Bill to:",
        "Acme Pvt Ltd",
        "1 Test Road, Hyderabad 500001",
        profile["legal_name"],
        f"GST# {GSTIN}",
        "Leased Property",
        "Sigma Hub, Tower A, Floor 5, Cabin 1",
        "HSN/SAC",
        "1 Lease Services - Cabin 997212 ₹ 43,725.00 ₹ 43,725.00",
        "2 CGST 9% ₹ 3,935.25",
        "3 SGST 9% ₹ 3,935.25",
        "Total Invoice Amount ₹ 51,596 ",
        "Amount in Words: Fifty One Thousand Five Hundred and Ninety Six Only",
        "Lessor's Bank Details",
        f"Beneficiary A/C# {BANK['bank_account_number']}",
        f"IFSC Code: {BANK['bank_ifsc']}",
    ):
        assert expected in text, expected
    for absent in ("DRAFT", "not a GST", "Maintenance", "CT-", "Paid"):
        assert absent not in text, absent
    text = pdf_text(api.get(f"{ADMIN}/invoices/{maintenance['id']}/pdf"))
    assert "1 Maintenance Charges 998599 ₹ 4,125.00 ₹ 4,125.00" in text
    assert "₹ 4,868 " in text and "Lease Services" not in text

    # The whole amount with GST is what is paid, and payments name the printed number.
    assert pay(api, lease, "51596.01", 409)
    assert pay(api, lease, "51596")["invoice_reference"] == f"INV {YEAR}-065"
    found = api.get(f"{ADMIN}/invoices", params={"search": f"{YEAR}-066"}).json()["items"]
    assert [i["id"] for i in found] == [maintenance["id"]]


def pay(api: TestClient, invoice: dict, amount: str, code: int = 201) -> dict:
    response = api.post(
        f"{ADMIN}/invoices/{invoice['id']}/payments",
        json={"amount": amount, "paid_on": str(business_today()), "method": "UPI"},
    )
    assert response.status_code == code, response.text
    return response.json()


def test_a_quarter_shows_the_monthly_rate_and_included_gst_is_taken_out(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    seller(api, hub)
    made = drafts(
        api,
        hub,
        monthly_rent="1180",
        maintenance_charge=None,
        billing_frequency="QUARTERLY",
        gst_treatment="INCLUDED",
    )
    lease = issue(api, made["LEASE"])
    assert (lease["taxable"], lease["total"]) == ("3000.00", "3540.00")
    text = pdf_text(api.get(f"{ADMIN}/invoices/{lease['id']}/pdf"))
    assert "997212 ₹ 1,000.00 ₹ 3,000.00" in text and "₹ 3,540 " in text


def test_without_gst_it_is_not_a_tax_invoice(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    seller(api, hub, start=None, gstin=None)
    none = {"gst_treatment": None, "gst_rate": None}
    made = drafts(api, hub, monthly_rent="999.50", maintenance_charge=None, **none)
    invoice = issue(api, made["LEASE"])
    assert (invoice["invoice_number"], invoice["total"]) == (None, "999.50")
    text = pdf_text(api.get(f"{ADMIN}/invoices/{invoice['id']}/pdf"))
    assert invoice["reference"] in text and "₹ 999.50" in text
    assert "not a GST tax invoice" in text
    assert "TAX INVOICE" not in text and "CGST" not in text


def test_wording_changed_once_is_kept_but_never_with_a_date(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    seller(api, hub)
    lease = drafts(api, hub, maintenance_charge=None)["LEASE"]

    def word(text: str) -> None:
        body = {"lines": [{"category": "SPACE_FEE", "description": text, "amount": "43725"}]}
        path = f"{ADMIN}/invoices/{lease['id']}/lines"
        assert api.put(path, json=body).status_code == 200

    word("Lease Services - Test Wording")
    issue(api, lease)
    account = lease["account_id"]
    body = {
        "account_id": account,
        "contract_id": lease["contract_id"],
        "invoice_date": str(business_today()),
    }
    new = api.post(f"{ADMIN}/invoices", json=body).json()
    assert D(new["gst_rate"]) == 18  # from the contract
    [first, *_] = api.get(f"{ADMIN}/invoices/{new['id']}/suggestions").json()
    assert first["description"] == "Lease Services - Test Wording"
    row = db_session.scalar(select(Invoice).where(Invoice.invoice_number.is_not(None)))
    line = db_session.scalar(select(InvoiceLine).where(InvoiceLine.invoice_id == row.id))
    line.description = "Rent to 14 Dec 2026"
    db_session.commit()
    [first, *_] = api.get(f"{ADMIN}/invoices/{new['id']}/suggestions").json()
    assert first["description"] == "Lease Services - Cabin"


# --- what stops one from being issued --------------------


def test_nothing_missing_is_filled_in(api: TestClient, hub: dict, storage: LocalStorage) -> None:
    profile = seller(
        api,
        hub,
        start=None,
        gstin=None,
        registered_address=None,
        lease_sac_code=None,
    )
    made = drafts(api, hub)
    lease = made["LEASE"]
    message = refused(api, lease)
    for part in ("seller's GSTIN", "seller's registered address", "SAC code for lease"):
        assert part in message, part
    assert "SAC code for maintenance" not in message
    path = f"company-profiles/{profile['id']}"
    assert number(api, profile, 65, 400)["detail"].startswith("Add the GSTIN first")
    patch(api, path, gstin=GSTIN, registered_address="1 Seller Road", lease_sac_code="997212")
    # The app never guesses where the numbers had got to.
    assert f"next invoice number for {YEAR}" in refused(api, lease)
    shown = number(api, profile, 65)["invoice_numbers"]
    assert shown == {
        "financial_year": YEAR,
        "next_number": 65,
        "next_invoice": f"INV {YEAR}-065",
    }
    tenant_id = api.get(f"{ADMIN}/tenants").json()["items"][0]["id"]
    patch(api, f"tenants/{tenant_id}", registered_address=None)
    assert "customer's registered address" in refused(api, lease)
    patch(api, f"tenants/{tenant_id}", registered_address="1 Test Road")
    assert issue(api, lease)["invoice_number"] == f"INV {YEAR}-065"
    patch(api, path, 422, lease_sac_code="9972")


def test_another_state_is_refused(api: TestClient, hub: dict, storage: LocalStorage) -> None:
    profile = seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    tenant_id = api.get(f"{ADMIN}/tenants").json()["items"][0]["id"]
    patch(api, f"tenants/{tenant_id}", gstin="29AAAAA0000A1Z5")
    assert "same state" in refused(api, lease)
    patch(api, f"tenants/{tenant_id}", gstin="36AAAAA0000A1Z5")
    patch(api, f"company-profiles/{profile['id']}", gstin="29AAACS1234F1Z5")
    assert "same state" in refused(api, lease)
    patch(api, f"company-profiles/{profile['id']}", gstin=GSTIN)
    patch(api, f"properties/{hub['property']['id']}", state="Ladakh")
    assert "same state" in refused(api, lease)
    patch(api, f"properties/{hub['property']['id']}", state="Telangana")
    issue(api, lease)


def test_the_gst_must_be_the_contracts(api: TestClient, hub: dict, storage: LocalStorage) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    path = f"invoices/{lease['id']}"
    patch(api, path, 400, gst_rate=None)
    patch(api, path, 422, gst_rate="0")
    patch(api, path, gst_rate="5")
    assert "not the GST recorded on the contract" in refused(api, lease)
    patch(api, path, gst_treatment=None, gst_rate=None)
    assert "not the GST recorded on the contract" in refused(api, lease)
    patch(api, path, **GST)
    # A reimbursed expense already includes its tax.
    lines = [
        {"category": c, "description": "Test", "amount": "100"}
        for c in ("SPACE_FEE", "REIMBURSEMENT_FEE")
    ]
    api.put(f"{ADMIN}/{path}/lines", json={"lines": lines})
    assert "already includes its own tax" in refused(api, lease)
    api.put(f"{ADMIN}/{path}/lines", json={"lines": lines[:1]})
    patch(api, path, contract_id=None)
    assert "Choose the contract" in refused(api, lease)
    patch(api, path, contract_id=lease["contract_id"], currency="USD")
    assert "in INR" in refused(api, lease)
    patch(api, path, currency="INR")
    issue(api, lease)
    patch(api, path, 409, gst_rate="5")


# --- numbers --------------------


def test_numbers_only_go_up_and_belong_to_a_gstin(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    profile = seller(api, hub)
    assert number(api, profile, 70)["invoice_numbers"]["next_number"] == 70
    assert "already used" in number(api, profile, 69, 409)["detail"]
    number(api, profile, 0, 422)
    lease = issue(api, drafts(api, hub)["LEASE"])
    assert lease["invoice_number"] == f"INV {YEAR}-070"
    # A cancelled invoice keeps its number, and nothing else gets it.
    cancelled = api.post(f"{ADMIN}/invoices/{lease['id']}/cancel", json={"reason": "Test"})
    assert cancelled.json()["invoice_number"] == f"INV {YEAR}-070"
    number(api, profile, 70, 409)
    [other] = [i for i in invoices(api) if i["status"] == "DRAFT"]
    assert issue(api, other)["invoice_number"] == f"INV {YEAR}-071"

    db_session.expire_all()
    assert next_number(db_session, OTHER_GSTIN, YEAR) is None
    set_next_number(db_session, GSTIN, "98-99", 5)
    assert take_number(db_session, GSTIN, "98-99") == "INV 98-99-005"
    assert take_number(db_session, GSTIN, "99-00") == "INV 99-00-001"  # the year after
    with pytest.raises(ConflictError, match="Enter the next invoice number"):
        take_number(db_session, GSTIN, "01-02")  # not the year after
    db_session.add(InvoiceSeries(gstin=OTHER_GSTIN, financial_year="26-27", last_number=999_999))
    db_session.flush()
    with pytest.raises(ConflictError, match="longer than"):
        take_number(db_session, OTHER_GSTIN, "26-27")
    db_session.rollback()


def test_invoices_issued_together_get_different_numbers_without_gaps(
    db_session: Session,
) -> None:
    set_next_number(db_session, GSTIN, YEAR, 65)
    db_session.commit()
    ready, taken = threading.Barrier(8), []

    def take(n: int) -> None:
        with get_session_factory()() as session:
            ready.wait()
            text = take_number(session, GSTIN, YEAR)
            if n % 2:
                session.rollback()  # this one was not issued after all
            else:
                session.commit()
                taken.append(text)

    threads = [threading.Thread(target=take, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(20)
    assert sorted(taken) == [number_text(YEAR, n) for n in range(65, 69)]


# --- what was issued stays --------------------


def images(response) -> list[bytes]:  # noqa: ANN001
    pages = PdfReader(io.BytesIO(response.content)).pages
    return [image.image.convert("RGB").tobytes()[:3] for page in pages for image in page.images]


def test_the_signature_and_details_stay_as_issued(
    api: TestClient,
    hub: dict,
    storage: LocalStorage,
    priya: TestClient,
    ravi: TestClient,
    db_session: Session,
) -> None:
    profile = seller(api, hub)
    path = f"{ADMIN}/company-profiles/{profile['id']}"
    assert profile["has_signature"] is False
    assert api.get(f"{path}/signature").status_code == 404
    wrong = api.put(f"{path}/signature", files={"signature": ("a.png", b"not an image")})
    assert wrong.status_code == 400
    added = api.put(f"{path}/signature", files={"signature": ("a.png", png(10))})
    assert added.status_code == 200 and added.json()["has_signature"] is True
    assert "signature_path" not in added.json()
    assert api.get(f"{path}/signature").json()["url"]
    for method, end in (("GET", "signature"), ("PUT", "next-invoice-number")):
        assert priya.request(method, f"{path}/{end}").status_code == 403

    mine = db_session.scalar(select(Tenant).where(Tenant.email == "priya@example.com"))
    mine.registered_address = "2 Test Road, Hyderabad"
    db_session.commit()
    contract(api, str(mine.id), hub, **GST)
    run(api)
    [draft] = invoices(api)
    pdf = f"{ADMIN}/invoices/{draft['id']}/pdf"
    assert images(api.get(pdf)) == []  # a draft is never signed
    issue(api, draft)
    my_pdf = f"{CLIENT}/invoices/{draft['id']}/pdf"
    assert images(priya.get(my_pdf)) == [bytes([10, 10, 10])]
    assert ravi.get(my_pdf).status_code == 404
    shown = priya.get(f"{CLIENT}/invoices/{draft['id']}").json()
    assert (shown["invoice_number"], shown["total"]) == (f"INV {YEAR}-065", "14160.00")
    assert (shown["taxable"], shown["cgst"], shown["sgst"]) == ("12000.00", "1080.00", "1080.00")
    assert "issue_problems" not in shown

    # Later changes to the profile, property and tenant change nothing that was issued.
    api.put(f"{path}/signature", files={"signature": ("b.png", png(200))})
    patch(
        api,
        f"company-profiles/{profile['id']}",
        legal_name="Changed Seller",
        lease_sac_code="111111",
        bank_account_number="999999999",
    )
    patch(api, f"properties/{hub['property']['id']}", name="Changed Property")
    cleanup = FileService(db_session, storage)
    assert cleanup.purge_orphans(min_age_seconds=-60, dry_run=False) == []
    response = priya.get(my_pdf)
    assert images(response) == [bytes([10, 10, 10])]
    text = pdf_text(response)
    assert "Changed" not in text and "111111" not in text and "999999999" not in text

    # Removed for new invoices only; a signature that cannot be read is never left out.
    removed = api.delete(f"{path}/signature")
    assert removed.status_code == 200 and removed.json()["has_signature"] is False
    db_session.expire_all()
    assert db_session.scalar(select(CompanyProfile.signature_path)) is None
    assert images(priya.get(my_pdf)) == [bytes([10, 10, 10])]
    storage.delete(db_session.scalar(select(Invoice.seller_signature_path)))
    missing = api.get(pdf)
    assert missing.status_code == 409 and "signature" in missing.json()["detail"]
    assert "Contact the property team" in priya.get(my_pdf).json()["detail"]


def test_many_lines_and_long_text_still_print(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    seller(api, hub, legal_name="Long Name " * 15, registered_address="Long Address " * 30)
    lease = drafts(api, hub, maintenance_charge=None)["LEASE"]
    lines = [
        {"category": "SPACE_FEE", "description": f"Charge {n} " + "words " * 40, "amount": "10"}
        for n in range(60)
    ]
    saved = api.put(f"{ADMIN}/invoices/{lease['id']}/lines", json={"lines": lines})
    assert saved.status_code == 200, saved.text
    issue(api, lease)
    response = api.get(f"{ADMIN}/invoices/{lease['id']}/pdf")
    text = pdf_text(response)
    assert len(PdfReader(io.BytesIO(response.content)).pages) > 1
    assert "Charge 59" in text and "62 SGST 9%" in text and "₹ 708 " in text


def test_the_due_day_is_on_the_monthly_drafts(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    seller(api, hub)
    today = business_today()
    due = today + timedelta(days=1)
    if due.day > 28:
        due = (due + timedelta(days=4)).replace(day=1)
    made = drafts(api, hub, start_date=str(today), payment_due_day=due.day)
    assert {i["due_date"] for i in made.values()} == {str(due)}
