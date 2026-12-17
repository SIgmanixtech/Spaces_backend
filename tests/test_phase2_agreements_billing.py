# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Phase 2 (17 Dec 2026, migration 0041): agreement statuses PARTIALLY_SIGNED, REJECTED and
policy-based expiry; billing policies with calculation previews; reconciliation exceptions.
Templates are test files without legal wording; amounts are test values. Needs the migrated
test database."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.agreement import ContractDocument
from app.models.invoice import Invoice
from app.models.tenant import TenantOccupancy
from tests.test_agreement_records import agreement, make, step, template
from tests.test_agreements import sign_with_copy, storage  # noqa: F401  (fixture)
from tests.test_booking_agreement_generation import ADMIN
from tests.test_client_api import hub  # noqa: F401  (fixture)
from tests.test_contract_signing import pending_contract


def note(api: TestClient, document: dict, name: str, text: str | None, expected: int = 200):  # noqa: ANN201
    body = {} if text is None else {"note": text}
    response = api.post(f"{ADMIN}/contract-documents/{document['id']}/{name}", json=body)
    assert response.status_code == expected, response.text
    return response.json()


@pytest.fixture
def sent(api: TestClient, hub: dict, storage) -> tuple[dict, dict]:  # noqa: ANN001, F811
    contract = pending_contract(api, hub)
    template(api, "TEST {{ contract.reference }}")
    document = make(api, contract)
    step(api, document, "approve")
    step(api, document, "send")
    return contract, document


def test_partial_signature_needs_a_note_and_is_never_signed(
    api: TestClient, sent: tuple[dict, dict]
) -> None:
    contract, document = sent
    note(api, document, "partially-signed", None, 422)
    note(api, document, "partially-signed", "   ", 422)
    marked = note(api, document, "partially-signed", "Tenant signed; company to sign")
    assert marked["status"] == "PARTIALLY_SIGNED" and marked["signed_at"] is None
    shown = agreement(api, contract)
    assert shown["lifecycle"].startswith("Partially signed")
    assert shown["documents"][0]["signature_note"] == "Tenant signed; company to sign"
    # A dropdown-style jump to SIGNED is refused: only the uploaded copy signs it.
    assert api.post(f"{ADMIN}/contract-documents/{document['id']}/sign").status_code == 409
    sign_with_copy(api, document["id"])
    assert agreement(api, contract)["documents"][0]["status"] == "SIGNED"


def test_rejection_keeps_the_record_and_allows_a_new_document(
    api: TestClient, sent: tuple[dict, dict], db_session: Session
) -> None:
    contract, document = sent
    note(api, document, "reject", None, 422)
    rejected = note(api, document, "reject", "Tenant asked for different terms")
    assert rejected["status"] == "REJECTED"
    # Rejected is final: no step moves it on.
    for name in ("approve", "send", "partially-signed", "reject"):
        response = api.post(
            f"{ADMIN}/contract-documents/{document['id']}/{name}", json={"note": "x"}
        )
        assert response.status_code == 409, name
    shown = agreement(api, contract)
    assert shown["lifecycle"].startswith("Rejected")
    assert shown["documents"][0]["rejection_reason"] == "Tenant asked for different terms"
    # The same details make a new document; the refused one stays as it was.
    again = make(api, contract)
    assert again["id"] != document["id"] and again["status"] == "GENERATED"
    states = {d["id"]: d["status"] for d in agreement(api, contract)["documents"]}
    assert states == {document["id"]: "REJECTED", again["id"]: "GENERATED"}
    history = api.get(
        f"{ADMIN}/activity",
        params={"entity_type": "contract_documents", "entity_id": document["id"]},
    ).json()["items"]
    assert history[0]["action"] == "rejected" and "different terms" in history[0]["message"]


def test_invalid_transitions_are_refused(api: TestClient, hub: dict, storage) -> None:  # noqa: ANN001, F811
    contract = pending_contract(api, hub)
    template(api, "TEST {{ contract.reference }}")
    document = make(api, contract)
    # Generated (not yet approved) cannot be partially signed, rejected or sent.
    note(api, document, "partially-signed", "x", 409)
    note(api, document, "reject", "x", 409)
    assert api.post(f"{ADMIN}/contract-documents/{document['id']}/send").status_code == 409


def test_expiry_needs_a_configured_policy(
    api: TestClient, sent: tuple[dict, dict], db_session: Session
) -> None:
    contract, document = sent
    policy = api.get(f"{ADMIN}/agreement-policy").json()
    assert policy == {"unsigned_expiry_days": None, "configured": False, "updated_at": None}
    # Sent long ago, but no period is configured: nothing expires.
    row = db_session.get(ContractDocument, __import__("uuid").UUID(document["id"]))
    row.sent_at = datetime.now(UTC) - timedelta(days=400)
    db_session.commit()
    shown = agreement(api, contract)
    assert shown["lifecycle"] == "Given for signing"
    assert shown["documents"][0]["expired"] is False
    assert api.put(f"{ADMIN}/agreement-policy", json={"unsigned_expiry_days": 0}).status_code == 422
    saved = api.put(f"{ADMIN}/agreement-policy", json={"unsigned_expiry_days": 30})
    assert saved.json()["configured"] is True
    shown = agreement(api, contract)
    assert shown["lifecycle"].startswith("Expired")
    assert shown["documents"][0]["expired"] is True
    assert shown["documents"][0]["status"] == "SENT_FOR_SIGNATURE"  # read, never stored
    # Cleared again: back to awaiting action.
    api.put(f"{ADMIN}/agreement-policy", json={"unsigned_expiry_days": None})
    assert agreement(api, contract)["documents"][0]["expired"] is False


# --- billing policies and the calculation preview ------------------------------------------

HALF = {"name": "Test half month", "method": "HALF_MONTH", "half_month_threshold_days": 15}


def test_policies_start_as_drafts_and_one_is_approved_at_a_time(api: TestClient) -> None:
    bad = dict(HALF, half_month_threshold_days=None)
    assert api.post(f"{ADMIN}/billing-policies", json=bad).status_code == 422
    first = api.post(f"{ADMIN}/billing-policies", json=HALF)
    assert first.status_code == 201 and first.json()["status"] == "DRAFT"
    assert "half month" in first.json()["description"]
    second = api.post(
        f"{ADMIN}/billing-policies", json={"name": "Test calendar", "method": "CALENDAR_DAYS"}
    ).json()
    assert api.post(f"{ADMIN}/billing-policies/{first.json()['id']}/approve").status_code == 200
    assert api.post(f"{ADMIN}/billing-policies/{second['id']}/approve").status_code == 200
    states = {p["name"]: p["status"] for p in api.get(f"{ADMIN}/billing-policies").json()}
    assert states == {"Test half month": "RETIRED", "Test calendar": "APPROVED"}
    # An approved policy is not edited; a new one is made instead.
    changed = api.put(f"{ADMIN}/billing-policies/{second['id']}", json=HALF)
    assert changed.status_code == 409


def test_preview_uses_recorded_terms_and_changes_nothing(
    api: TestClient, hub: dict, db_session: Session
) -> None:
    contract = pending_contract(api, hub)
    row = db_session.get(TenantOccupancy, __import__("uuid").UUID(contract["id"]))
    start = row.start_date
    invoices_before = db_session.scalar(select(__import__("sqlalchemy").func.count(Invoice.id)))
    period_start = date(start.year, start.month, 1)
    period_end = (period_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
    body = {
        "contract_ids": [contract["id"]],
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "policy": {"name": "Unsaved calendar", "method": "CALENDAR_DAYS"},
    }
    response = api.post(f"{ADMIN}/billing-calculations/preview", json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["policy_approved"] is False
    assert any("Policy not approved" in w for w in result["warnings"])
    line = result["lines"][0]
    assert line["source"]["commencement"] == start.isoformat()
    assert Decimal(line["full_rent"]) == row.monthly_rent
    assert line["explanation"] and result["explanation"]
    # An adjustment needs its reason.
    body.update(adjustment="100.00")
    assert api.post(f"{ADMIN}/billing-calculations/preview", json=body).status_code == 422
    db_session.expire_all()
    assert (
        db_session.scalar(select(__import__("sqlalchemy").func.count(Invoice.id)))
        == invoices_before
    )


# --- reconciliation exceptions ---------------------------------------------------------------


def test_exceptions_stay_open_until_a_decision_and_change_no_amount(
    api: TestClient, hub: dict
) -> None:
    contract = pending_contract(api, hub)
    made = api.post(
        f"{ADMIN}/reconciliation-exceptions",
        json={
            "title": "Test rent differs from deed",
            "category": "RENT_MISMATCH",
            "contract_id": contract["id"],
            "recorded_amount": "50000.00",
            "expected_amount": "52500.00",
            "source_reference": "Test deed",
        },
    )
    assert made.status_code == 201, made.text
    row = made.json()
    assert row["code"].startswith("EX-") and row["status"] == "OPEN"
    assert Decimal(row["difference"]) == Decimal("2500.00")
    assert row["contract_reference"] == contract["reference"]
    open_rows = api.get(f"{ADMIN}/reconciliation-exceptions", params={"status": "OPEN"}).json()
    assert [r["id"] for r in open_rows] == [row["id"]]
    url = f"{ADMIN}/reconciliation-exceptions/{row['id']}/decision"
    assert api.post(url, json={"status": "OPEN", "resolution": "x"}).status_code == 422
    decided = api.post(url, json={"status": "ACCEPTED", "resolution": "Owner accepted"})
    assert decided.json()["status"] == "ACCEPTED" and decided.json()["resolved_at"]
    assert api.post(url, json={"status": "RESOLVED", "resolution": "again"}).status_code == 409
    after = api.get(f"{ADMIN}/contracts/{contract['id']}").json()
    assert after["monthly_rent"] == contract["monthly_rent"]


# --- one agreement listing separately dated contracts ----------------------------------------


def _schedule_template() -> bytes:
    import io

    import docx

    document = docx.Document()
    document.add_paragraph("CONSOLIDATED TEST {{ contract.reference }}")
    table = document.add_table(rows=3, cols=5)
    table.rows[0].cells[0].text = "{%tr for space in tenant_spaces %}"
    for cell, text in zip(
        table.rows[1].cells,
        [
            "{{ space.contract }}",
            "{{ space.name }}",
            "{{ space.start_date }}",
            "{{ space.rent }}",
            "{{ space.billing }}",
        ],
        strict=True,
    ):
        cell.text = text
    table.rows[2].cells[0].text = "{%tr endfor %}"
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


def test_one_agreement_lists_separate_contracts_with_their_own_terms(
    api: TestClient,
    hub: dict,
    storage,
    db_session: Session,  # noqa: ANN001, F811
) -> None:
    """Akash-like example with test values: two cabins, two contracts, two commencement
    dates and two rents in one document; neither contract changes."""
    import docx

    tenant = api.post(f"{ADMIN}/tenants", json={"name": "Test Member"}).json()

    def contract(space: dict, start: str, rent: str) -> dict:
        made = api.post(
            f"{ADMIN}/contracts",
            json={
                "tenant_id": tenant["id"],
                "property_id": hub["property"]["id"],
                "space_id": space["id"],
                "start_date": start,
                "monthly_rent": rent,
            },
        )
        assert made.status_code == 201, made.text
        api.patch(f"{ADMIN}/contracts/{made.json()['id']}", json={"contract_type": "SPACE_LEASE"})
        return made.json()

    first = contract(hub["cabin"], "2027-11-01", "15000")
    second = contract(hub["5B"], "2027-12-01", "12000")
    before = {c["id"]: api.get(f"{ADMIN}/contracts/{c['id']}").json() for c in (first, second)}
    template(api, "x", data=_schedule_template())
    document = make(api, first)
    row = db_session.get(ContractDocument, __import__("uuid").UUID(document["id"]))
    text = "\n".join(
        " | ".join(cell.text for cell in r.cells)
        for t in docx.Document(__import__("io").BytesIO(storage.get(row.object_path))).tables
        for r in t.rows
    )
    assert first["reference"] in text and second["reference"] in text
    assert "01 Nov 2027" in text and "01 Dec 2027" in text  # never merged into one date
    assert "15,000" in text and "12,000" in text
    assert text.count("Monthly") == 2
    # Generating changed neither contract's terms (only its agreement stage is new).
    terms = ("start_date", "end_date", "monthly_rent", "security_deposit", "space_id", "status")
    for c in (first, second):
        after = api.get(f"{ADMIN}/contracts/{c['id']}").json()
        assert {k: after[k] for k in terms} == {k: before[c["id"]][k] for k in terms}
