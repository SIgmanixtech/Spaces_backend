# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Readiness phase 5 (1 Dec 2026, migration 0031): which template applies, references, who
did each step, previews, and signed agreements that nothing can replace. The templates
here are test files without any legal wording. Needs the migrated test database."""

import io
import threading
import uuid
from datetime import UTC, datetime

import docx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.session import get_session_factory
from app.models.agreement import BookingDocument, ContractDocument, ContractTemplate
from app.models.enums import DocumentStatus
from app.models.tenant import Tenant, TenantOccupancy
from app.services.agreements import PDF, AgreementService
from app.services.document_text import document_blocks
from app.services.files import FileService
from app.storage import LocalStorage
from tests.test_agreements import (  # noqa: F401  (storage is a fixture)
    LEASE_TEXT,
    SIGNED_PDF,
    approved_contract,
    make_docx,
    sign_with_copy,
    storage,
)
from tests.test_booking_agreement_generation import (
    ADMIN,
    BANK,
    booking_template,
    four_hour_booking,
    generate,
    plan,
)
from tests.test_client_api import CUSTOMER, hub, priya  # noqa: F401  (fixtures)
from tests.test_contract_signing import pending_contract, profile_for
from tests.test_coworking_agreement import TERMS, onboard, setup_coworking
from tests.test_resources import V1

SIGNERS = [{"party": "TENANT", "name": "Test Tenant"}, {"party": "COMPANY", "name": "Test Co"}]


def template(
    api: TestClient,
    text: str = "TEST {{ contract.reference }}",
    contract_type: str = "SPACE_LEASE",
    *,
    approve: int | None = 200,
    expected: int = 201,
    data: bytes | None = None,
    **form: str,
) -> dict:
    made = api.post(
        f"{V1}/contract-templates",
        data={"contract_type": contract_type, "name": text[:40], **form},
        files={"file": ("t.docx", data or make_docx([text]), "application/octet-stream")},
    )
    assert made.status_code == expected, made.text
    if expected != 201 or approve is None:
        return made.json()
    approved = api.post(f"{V1}/contract-templates/{made.json()['id']}/approve")
    assert approved.status_code == approve, approved.text
    return approved.json() if approve == 200 else {**made.json(), **approved.json()}


def agreement(api: TestClient, contract: dict) -> dict:
    response = api.get(f"{ADMIN}/contracts/{contract['id']}/agreement")
    assert response.status_code == 200, response.text
    return response.json()


def make(api: TestClient, contract: dict, expected: int = 201) -> dict:
    response = api.post(f"{ADMIN}/contracts/{contract['id']}/agreement/documents")
    assert response.status_code == expected, response.text
    return response.json()


def step(api: TestClient, document: dict, name: str) -> dict:
    response = api.post(f"{ADMIN}/contract-documents/{document['id']}/{name}")
    assert response.status_code == 200, response.text
    return response.json()


# --- which template applies ----------------------------------------------------------------


def test_a_template_is_used_only_for_its_own_space_types(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    contract = pending_contract(api, hub)  # a cabin
    floors = template(api, "FLOOR {{ contract.reference }}", space_types="FLOOR")
    assert floors["space_types"] == ["FLOOR"]
    found = agreement(api, contract)
    assert found["template"] is None and "type of space" in found["problem"]
    assert found["can_generate"] is False

    general = template(api, "ANY {{ contract.reference }}")
    found = agreement(api, contract)
    assert found["template"]["id"] == general["id"] and general["space_types"] == []
    assert "any type of space" in found["template_reason"]

    # Order and repeats do not matter; its own type comes before any type.
    cabins = template(api, "CABIN {{ contract.reference }}", space_types="CABIN, CABIN,PORTION")
    assert cabins["space_types"] == ["CABIN", "PORTION"]
    found = agreement(api, contract)
    assert found["template"]["id"] == cabins["id"]
    assert "this type of space" in found["template_reason"]

    # The property's own template still comes before the default (D9.2).
    own = template(api, "OWN {{ contract.reference }}", property_id=hub["property"]["id"])
    assert agreement(api, contract)["template"]["id"] == own["id"]

    template(api, expected=400, space_types="CASTLE")
    template(api, expected=400, space_types="NON_RENTABLE")


def test_two_active_templates_never_fit_the_same_space(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    first = template(api, "ONE {{ contract.reference }}", space_types="CABIN,PORTION")
    clash = template(api, "TWO {{ contract.reference }}", space_types="CABIN,FLOOR", approve=409)
    assert "already active for cabin" in clash["detail"]
    # The same space types: a new version, and the old one is retired.
    newer = template(api, "THREE {{ contract.reference }}", space_types="PORTION,CABIN")
    assert (first["version"], newer["version"]) == (1, 2)
    states = {t["id"]: t["status"] for t in api.get(f"{V1}/contract-templates").json()}
    assert (states[first["id"]], states[newer["id"]]) == ("RETIRED", "ACTIVE")


def test_an_exact_copy_of_a_template_is_refused(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    data = make_docx(["COPY {{ contract.reference }}"])
    first = template(api, data=data)
    copy = template(api, data=data, expected=409)
    assert "already here" in copy["detail"]
    # The same file for other spaces, or with other fields, is not a copy.
    template(api, data=data, approve=None, space_types="FLOOR")
    template(api, data=data, approve=None, required_fields="legal_name")
    # A retired template can be brought back.
    assert api.post(f"{V1}/contract-templates/{first['id']}/retire").status_code == 200
    assert template(api, data=data)["status"] == "ACTIVE"


def test_a_template_must_fit_every_seat(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    desks = setup_coworking(api, hub)
    made = onboard(api, hub, desks, **TERMS)
    contract = made["contract"]
    text = "SEATS {{ contract.reference }}"
    fits = template(api, text, "COWORKING_LICENCE", space_types="DEDICATED_WORKSTATION")
    assert agreement(api, contract)["template"]["id"] == fits["id"]
    changed = db_session.get(TenantOccupancy, uuid.UUID(contract["id"]))
    other = db_session.scalar(
        select(TenantOccupancy).where(
            TenantOccupancy.group_id == changed.group_id, TenantOccupancy.id != changed.id
        )
    )
    other.space_id = uuid.UUID(hub["seat1"]["id"])
    service = AgreementService(db_session, None)
    db_session.flush()
    assert len(service.space_types(changed)) == 2
    assert service.plan(changed, admin=True)["template"] is None
    db_session.rollback()


# --- references, people and previews ----------------------------------------------------------


def test_each_document_has_its_own_reference_people_and_history(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    contract = pending_contract(api, hub)
    template(api, "REF {{ document.reference }} RENT {{ lease.rent }}")
    first = make(api, contract)
    assert first["reference"].startswith("AG-") and len(first["reference"]) == 14
    assert make(api, contract)["id"] == first["id"]  # the reference alone changes nothing

    api.patch(f"{ADMIN}/contracts/{contract['id']}", json={"monthly_rent": "120000"})
    second = make(api, contract)
    assert second["reference"] != first["reference"]
    # Changed back: the details of the superseded document can be generated again.
    api.patch(f"{ADMIN}/contracts/{contract['id']}", json={"monthly_rent": "115500.50"})
    third = make(api, contract)
    assert third["id"] not in (first["id"], second["id"])
    states = {d["id"]: d["status"] for d in agreement(api, contract)["documents"]}
    assert states == {
        first["id"]: "SUPERSEDED",
        second["id"]: "SUPERSEDED",
        third["id"]: "GENERATED",
    }

    row = db_session.get(ContractDocument, uuid.UUID(third["id"]))
    assert row.data["document.reference"] == third["reference"]
    assert third["reference"] in document_blocks(storage.get(row.object_path))[0]["text"]

    step(api, third, "approve")
    step(api, third, "send")
    shown = agreement(api, contract)["documents"][0]
    assert shown["generated_by_name"]
    assert shown["generated_by_name"] == shown["approved_by_name"] == shown["sent_by_name"]
    sign_with_copy(api, third["id"])
    history = api.get(
        f"{ADMIN}/activity",
        params={"entity_type": "contract_documents", "entity_id": third["id"]},
    ).json()["items"]
    assert [h["action"] for h in history] == [
        "signed_copy_uploaded",
        "sent_for_signature",
        "approved",
        "generated",
    ]
    assert all(h["actor"] for h in history) and third["reference"] in history[-1]["message"]


def test_a_preview_shows_the_text_and_stores_nothing(
    api: TestClient,
    priya: TestClient,
    hub: dict,
    storage: LocalStorage,
    db_session: Session,
) -> None:
    contract = pending_contract(api, hub)
    url = f"{ADMIN}/contracts/{contract['id']}/agreement"
    assert api.get(f"{url}/preview").status_code == 409  # no template yet

    source = docx.Document()
    source.sections[0].header.paragraphs[0].text = "HEAD {{ document.reference }}"
    source.add_paragraph("PAYS {{ lease.rent }}")
    table = source.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "NAME", "{{ customer.legal_name }}"
    source.sections[0].footer.paragraphs[0].text = "END"
    out = io.BytesIO()
    source.save(out)
    template(api, data=out.getvalue())
    needs = api.get(f"{url}/preview")
    assert needs.status_code == 400 and "Legal name" in needs.json()["detail"]
    api.put(f"{url}/details", json={"values": {"legal_name": "Test & Sons <Ltd>"}})

    files = {o.path for o in storage.list_objects()}
    activity = api.get(f"{ADMIN}/activity").json()["total"]
    shown = api.get(f"{url}/preview")
    assert shown.status_code == 200, shown.text
    blocks = shown.json()["blocks"]
    assert [b["text"] for b in blocks if b["kind"] == "text"] == [
        "HEAD PREVIEW",
        "PAYS 1,15,500.50",
        "END",
    ]
    assert [b["rows"] for b in blocks if b["kind"] == "table"] == [[["NAME", "Test & Sons <Ltd>"]]]
    assert {o.path for o in storage.list_objects()} == files
    assert api.get(f"{ADMIN}/activity").json()["total"] == activity
    assert db_session.scalar(select(func.count()).select_from(ContractDocument)) == 0

    document = make(api, contract)
    stored = f"{ADMIN}/contract-documents/{document['id']}/preview"
    assert api.get(stored).json()["blocks"][0]["text"] == f"HEAD {document['reference']}"
    for path in (f"{url}/preview", stored):
        assert priya.get(path).status_code == 403


def test_a_changed_file_is_never_used(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    contract = pending_contract(api, hub)
    made = template(api)
    row = db_session.get(ContractTemplate, uuid.UUID(made["id"]))
    good = storage.get(row.object_path)
    storage.put(row.object_path, make_docx(["CHANGED"]), PDF)
    assert "not the one that was recorded" in make(api, contract, 409)["detail"]
    storage.put(row.object_path, good, PDF)
    document = make(api, contract)
    path = db_session.get(ContractDocument, uuid.UUID(document["id"])).object_path
    storage.put(path, make_docx(["CHANGED"]), PDF)
    assert api.get(f"{ADMIN}/contract-documents/{document['id']}/preview").status_code == 409


# --- approved and signed agreements stay ---------------------------------------------------


def test_a_customer_cannot_replace_an_approved_agreement(
    api: TestClient, priya: TestClient, hub: dict, storage: LocalStorage
) -> None:
    contract = approved_contract(api, priya, hub)
    api.patch(f"{V1}/contracts/{contract['id']}", json={"contract_type": "SPACE_LEASE"})
    template(api, "FOR {{ customer.legal_name }}")
    url = f"{CUSTOMER}/contracts/{contract['id']}/agreement"
    priya.put(f"{url}/details", json={"values": {"legal_name": "Name One"}})
    first = priya.post(f"{url}/documents").json()
    step(api, first, "approve")

    priya.put(f"{url}/details", json={"values": {"legal_name": "Name Two"}})
    refused = priya.post(f"{url}/documents")
    assert refused.status_code == 409 and "property team has approved" in refused.json()["detail"]
    assert priya.get(url).json()["can_generate"] is False
    step(api, first, "send")
    assert priya.post(f"{url}/documents").status_code == 409
    assert agreement(api, contract)["documents"][0]["status"] == "SENT_FOR_SIGNATURE"
    # The property team still can; the old one stays in the history.
    second = make(api, contract)
    states = {d["id"]: d["status"] for d in agreement(api, contract)["documents"]}
    assert states == {first["id"]: "SUPERSEDED", second["id"]: "GENERATED"}


def test_generating_while_signing_cannot_replace_the_signed_agreement(
    api: TestClient,
    hub: dict,
    storage: LocalStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The signed copy arrives exactly while a new draft is being made."""
    from app.core.errors import ConflictError
    from app.services import agreements

    contract = pending_contract(api, hub)
    template(api, "RENT {{ lease.rent }}")
    first = make(api, contract)
    step(api, first, "approve")
    api.patch(f"{ADMIN}/contracts/{contract['id']}", json={"monthly_rent": "120000"})
    results: list[str] = []

    def sign() -> None:
        with get_session_factory()() as session:
            try:
                AgreementService(session, None, storage).upload_signed_copy(
                    uuid.UUID(first["id"]),
                    data=SIGNED_PDF,
                    file_name="signed.pdf",
                    signed_on=agreements.business_today(),
                    signers=SIGNERS,
                    notes=None,
                )
                results.append("signed")
            except ConflictError as exc:
                results.append(exc.detail)

    threads: list[threading.Thread] = []
    fill = agreements.fill_template

    def slow(*args):  # noqa: ANN002, ANN202
        threads.append(threading.Thread(target=sign))
        threads[0].start()
        threads[0].join(1.5)
        return fill(*args)

    monkeypatch.setattr(agreements, "fill_template", slow)
    second = make(api, contract)
    threads[0].join(20)
    # Signing waited, then found its document replaced; nothing signed was superseded.
    assert len(results) == 1 and "superseded" in results[0]
    states = {d["id"]: d["status"] for d in agreement(api, contract)["documents"]}
    assert states == {first["id"]: "SUPERSEDED", second["id"]: "GENERATED"}


def test_one_signed_agreement_covers_every_seat(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    made = onboard(api, hub, setup_coworking(api, hub), **TERMS)
    template(api, "SEATS {{ contract.reference }}", "COWORKING_LICENCE")
    seats = db_session.scalars(
        select(TenantOccupancy)
        .where(TenantOccupancy.tenant_id == made["tenant"]["id"])
        .order_by(TenantOccupancy.reference)
    ).all()
    one, two = ({"id": str(seat.id)} for seat in seats)
    db_session.rollback()
    first, other = make(api, one), make(api, two)
    for document in (first, other):
        step(api, document, "approve")
    sign_with_copy(api, first["id"])
    assert "already signed" in sign_with_copy(api, other["id"], expected=409)["detail"]
    for seat in (one, two):
        assert "already signed" in make(api, seat, 409)["detail"]
    assert agreement(api, one)["documents"][0]["status"] == "SIGNED"
    covered = agreement(api, two)
    assert "covers this seat too" in covered["problem"] and covered["can_generate"] is False


# --- bookings ----------------------------------------------------------------------------------


def test_booking_agreements_follow_the_space_and_record_each_step(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    profile_for(api, hub["property"]["id"], **BANK)
    booking = four_hour_booking(api, hub)
    text = "BOOKING {{ agreement_number }}"
    template(api, text, "BOOKING_AGREEMENT", space_types="DEDICATED_WORKSTATION")
    found = plan(api, booking["id"])
    assert found["template"] is None and "type of space" in found["problem"]
    rooms = template(api, text, "BOOKING_AGREEMENT", space_types="CONFERENCE_ROOM,MEETING_ROOM")
    found = plan(api, booking["id"])
    assert found["template"]["id"] == rooms["id"]
    assert found["template_reason"] == "For every property, for this type of space."

    # The preview is checked like generating, and stores nothing.
    url = f"{ADMIN}/bookings/{booking['id']}/agreement"
    body = {"amount": "2000", "gst_treatment": "EXEMPT"}
    shown = api.post(f"{url}/preview", json=body)
    assert shown.status_code == 200, shown.text
    assert shown.json()["blocks"][0]["text"] == "BOOKING PREVIEW"
    assert api.post(f"{url}/preview", json={"amount": "2000"}).status_code == 422
    assert db_session.scalar(select(func.count()).select_from(BookingDocument)) == 0
    db_session.rollback()

    doc = generate(api, booking["id"])
    assert doc["agreement_type"] == "CONFERENCE_ROOM_USAGE"
    assert doc["reference"] == f"CRA-{booking['reference']}"
    one = f"{ADMIN}/booking-documents/{doc['id']}"
    assert api.get(f"{one}/preview").json()["blocks"][0]["text"] == f"BOOKING {doc['reference']}"
    assert api.post(f"{one}/send").status_code == 409  # not approved yet
    assert api.post(f"{one}/approve").status_code == 200
    sent = api.post(f"{one}/send").json()
    assert (sent["status"], sent["lifecycle"]) == ("SENT_FOR_SIGNATURE", "Given for signing")
    assert sent["sent_at"] and api.post(f"{one}/send").status_code == 409
    signed = api.post(
        f"{one}/signed-copy",
        data={
            "signed_on": "2026-11-01",
            "signers": '[{"party": "TENANT", "name": "Test Tenant"},'
            ' {"party": "COMPANY", "name": "Test Co"}]',
        },
        files={"file": ("signed.pdf", SIGNED_PDF, "application/pdf")},
    )
    assert signed.status_code == 201 and signed.json()["status"] == "SIGNED"
    generate(api, booking["id"], expected=409)
    assert api.post(f"{url}/preview", json=body).status_code == 409
    history = api.get(
        f"{ADMIN}/activity", params={"entity_type": "booking_documents", "entity_id": doc["id"]}
    ).json()["items"]
    assert [(h["action_label"], h["entity_label"]) for h in history] == [
        ("Signed copy uploaded", "Booking agreement"),
        ("Given for signing", "Booking agreement"),
        ("Approved", "Booking agreement"),
        ("Generated", "Booking agreement"),
    ]


def test_a_desk_booking_is_not_a_conference_room_agreement(
    api: TestClient, hub: dict, storage: LocalStorage
) -> None:
    from tests.test_automatic_invoices import book

    profile_for(api, hub["property"]["id"], **BANK)
    booking_template(api, ["BOOKING {{ agreement_number }}"])
    tenant = api.post(
        f"{ADMIN}/tenants", json={"name": "Desk Tenant", "email": "desk@sigmanix-test.in"}
    ).json()
    booking = book(api, hub, tenant_id=tenant["id"], status="CONFIRMED")
    doc = generate(api, booking["id"])
    assert doc["agreement_type"] == "SPACE_USAGE"
    assert doc["reference"] == f"BKA-{booking['reference']}"


# --- the file cleanup ----------------------------------------------------------------------------


def test_the_file_cleanup_keeps_every_recorded_file(
    api: TestClient, hub: dict, storage: LocalStorage, db_session: Session
) -> None:
    """It used to miss booking agreements, their signed copies and tenants' signatures."""
    profile_for(api, hub["property"]["id"], **BANK)
    booking_template(api, ["BOOKING {{ agreement_number }}"])
    booking = four_hour_booking(api, hub)
    doc = generate(api, booking["id"])
    storage.put("bookings/test-signed.pdf", SIGNED_PDF, PDF)
    storage.put("tenants/test-signature.png", b"png", "image/png")
    storage.put("abandoned/left.txt", b"x", "text/plain")
    row = db_session.get(BookingDocument, uuid.UUID(doc["id"]))
    assert row.status == DocumentStatus.GENERATED
    row.signed_object_path = "bookings/test-signed.pdf"
    tenant = db_session.get(Tenant, uuid.UUID(booking["tenant_id"]))
    tenant.signature_path = "tenants/test-signature.png"
    tenant.signature_content_type, tenant.signature_size_bytes = "image/png", 3
    tenant.signature_uploaded_at = datetime.now(UTC)
    db_session.commit()
    cleanup = FileService(db_session, storage)
    assert cleanup.purge_orphans(min_age_seconds=-60, dry_run=False) == ["abandoned/left.txt"]
    assert storage.get(row.object_path) and storage.get("bookings/test-signed.pdf")
    assert storage.get("tenants/test-signature.png") == b"png"
