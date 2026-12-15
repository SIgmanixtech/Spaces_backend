"""Tenant document register (Phase 2, 15 Dec 2026): entries, private files, verification,
and identity numbers kept as their last four characters only."""

from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.activity import ActivityLog
from app.models.tenant import TenantDocument
from app.services.tenant_documents import last4
from app.storage import LocalStorage
from tests.test_resources import V1
from tests.test_tenant_onboarding import files, png  # noqa: F401, F811

TENANTS = f"{V1}/admin/tenants"
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


def docs_of(api: TestClient) -> tuple[str, str]:
    tenant = api.post(TENANTS, json={"name": "Doc Person"}).json()["id"]
    return tenant, f"{TENANTS}/{tenant}/documents"


def test_only_the_last_four_characters_of_a_number_are_ever_kept(
    api: TestClient,
    db_session: Session,
    files: LocalStorage,  # noqa: F811
) -> None:
    assert last4("1234 5678 9012") == "9012" and last4("abcde1234f") == "234F"
    assert last4(None) is None and last4(" - ") is None
    tenant, url = docs_of(api)
    made = api.post(url, json={"document_type": "AADHAAR", "document_number": "1234 5678 9012"})
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["number_masked"] == "••••9012" and body["status"] == "PENDING"
    assert "123456789012" not in made.text and "1234 5678" not in made.text
    stored = db_session.scalars(select(TenantDocument)).one()
    assert stored.number_last4 == "9012"
    logged = " ".join(db_session.scalars(select(ActivityLog.message)).all())
    assert "9012" not in logged and "5678" not in logged
    assert api.get(url).json()[0]["id"] == body["id"]


def test_a_file_makes_it_received_then_verified_and_a_verified_one_is_kept(
    api: TestClient,
    files: LocalStorage,  # noqa: F811
) -> None:
    _, url = docs_of(api)
    doc = api.post(url, json={"document_type": "PAN_CARD", "document_number": "ABCDE1234F"}).json()
    one = f"{url}/{doc['id']}"
    assert api.post(f"{one}/verify").status_code == 400  # nothing to verify yet
    assert api.patch(one, json={"status": "RECEIVED"}).status_code == 400
    assert api.get(f"{one}/file").status_code == 404
    bad = api.put(f"{one}/file", files={"file": ("x.txt", b"hello", "text/plain")})
    assert bad.status_code == 400
    up = api.put(f"{one}/file", files={"file": ("pan.pdf", PDF, "application/pdf")})
    assert up.status_code == 200, up.text
    assert (up.json()["status"], up.json()["has_file"]) == ("RECEIVED", True)
    link = api.get(f"{one}/file").json()
    assert link["expires_in"] == 300 and link["content_type"] == "application/pdf"
    assert "storage_path" not in up.json()
    verified = api.post(f"{one}/verify").json()
    assert verified["status"] == "VERIFIED" and verified["verified_at"]
    again = api.put(f"{one}/file", files={"file": ("p.png", png(), "image/png")})
    assert again.status_code == 409
    assert api.patch(one, json={"notes": "x"}).status_code == 409
    assert api.delete(one).status_code == 409
    assert api.patch(one, json={"status": "VERIFIED"}).status_code == 422


def test_an_unverified_entry_can_be_removed_with_its_file(
    api: TestClient,
    files: LocalStorage,  # noqa: F811
) -> None:
    _, url = docs_of(api)
    doc = api.post(url, json={"document_type": "PHOTO"}).json()
    one = f"{url}/{doc['id']}"
    assert api.put(f"{one}/file", files={"file": ("me.png", png(), "image/png")}).status_code == 200
    assert api.delete(one).status_code == 204
    assert api.get(url).json() == []
    assert list(files.root.rglob("*.png")) == []
    assert api.get(f"{TENANTS}/00000000-0000-0000-0000-000000000000/documents").status_code == 404


def test_only_administrators_reach_the_register(
    api: TestClient,
    db_session: Session,
    signing_key: object,
    files: LocalStorage,  # noqa: F811
) -> None:
    from app.main import app
    from tests.test_customer_self_service import customer

    tenant, url = docs_of(api)
    doc = api.post(url, json={"document_type": "PAN_CARD"}).json()
    paths = [url, f"{url}/{doc['id']}/file", f"/api/v1/tenants/{tenant}/documents"]
    with TestClient(app) as anonymous:
        for path in paths:
            assert anonymous.get(path).status_code == 401, path
    _, client = customer(db_session, signing_key, "doc-customer@example.com")
    for path in paths:
        assert client.get(path).status_code == 403, path
    assert client.post(f"{url}/{doc['id']}/verify").status_code == 403


def test_removing_a_tenant_with_documents_archives_it_and_keeps_them(
    api: TestClient,
    files: LocalStorage,  # noqa: F811
) -> None:
    tenant, url = docs_of(api)
    api.post(url, json={"document_type": "GST_CERTIFICATE"})
    removed = api.delete(f"{TENANTS}/{tenant}")
    assert removed.status_code == 200, removed.text
    assert removed.json()["outcome"] == "ARCHIVED"
    assert len(api.get(url).json()) == 1


def test_files_are_checked_by_content_kept_private_and_every_step_is_audited(
    api: TestClient,
    db_session: Session,
    files: LocalStorage,  # noqa: F811
) -> None:
    tenant, url = docs_of(api)
    doc = api.post(url, json={"document_type": "ADDRESS_PROOF"}).json()
    one = f"{url}/{doc['id']}"
    disguised = api.put(
        f"{one}/file", files={"file": ("proof.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")}
    )
    truncated = api.put(
        f"{one}/file", files={"file": ("cut.pdf", b"%PDF-1.4\n1 0 obj", "application/pdf")}
    )
    huge = api.put(
        f"{one}/file",
        files={"file": ("big.pdf", PDF + b" " * (10 * 1024 * 1024), "application/pdf")},
    )
    assert (disguised.status_code, truncated.status_code, huge.status_code) == (400, 400, 400)
    assert api.get(url).json()[0]["has_file"] is False  # nothing was stored
    assert list(files.root.rglob("*.*")) == []
    up = api.put(f"{one}/file", files={"file": ("../../etc/proof.pdf", PDF, "application/pdf")})
    assert up.json()["file_name"] == "proof.pdf"  # display name only
    [stored] = [p for p in files.root.rglob("*") if p.is_file()]
    rel = stored.relative_to(files.root).as_posix()
    assert rel.startswith(f"tenants/{tenant}/documents/{doc['id']}-") and rel.endswith(".pdf")
    assert stored.read_bytes() == PDF
    assert rel not in api.get(url).text  # the storage path is never returned
    link = api.get(f"{one}/file").json()
    assert link["expires_in"] == 300
    api.post(f"{one}/verify")
    actions = db_session.scalars(
        select(ActivityLog.action)
        .where(ActivityLog.entity_id == tenant_uuid(tenant))
        .order_by(ActivityLog.created_at)
    ).all()
    assert [a for a in actions if a.startswith("document_")] == [
        "document_registered",
        "document_uploaded",
        "document_verified",
    ]


def tenant_uuid(value: str) -> object:
    import uuid

    return uuid.UUID(value)


def test_a_link_works_for_five_minutes_only_and_cannot_be_altered(
    api: TestClient,
    monkeypatch: object,
    files: LocalStorage,  # noqa: F811
) -> None:
    import time

    _, url = docs_of(api)
    doc = api.post(url, json={"document_type": "PAN_CARD"}).json()
    one = f"{url}/{doc['id']}"
    api.put(f"{one}/file", files={"file": ("pan.pdf", PDF, "application/pdf")})
    link = api.get(f"{one}/file").json()["url"].replace("http://testserver", "")
    with TestClient(api.app) as anyone:  # the link itself is the only key
        assert anyone.get(link).content == PDF
        assert anyone.get(link.replace("signature=", "signature=0")).status_code == 404
        real = time.time
        monkeypatch.setattr(time, "time", lambda: real() + 301)  # type: ignore[attr-defined]
        assert anyone.get(link).status_code == 404


def test_one_tenants_documents_cannot_be_reached_through_another_tenant(
    api: TestClient,
    files: LocalStorage,  # noqa: F811
) -> None:
    _, mine = docs_of(api)
    _, theirs = docs_of(api)
    doc = api.post(mine, json={"document_type": "PAN_CARD"}).json()
    api.put(f"{mine}/{doc['id']}/file", files={"file": ("pan.pdf", PDF, "application/pdf")})
    other = f"{theirs}/{doc['id']}"
    assert api.get(f"{other}/file").status_code == 404
    assert api.post(f"{other}/verify").status_code == 404
    assert api.patch(other, json={"notes": "x"}).status_code == 404
    assert api.delete(other).status_code == 404
    up = api.put(f"{other}/file", files={"file": ("x.pdf", PDF, "application/pdf")})
    assert up.status_code == 404
    assert api.get(theirs).json() == []
    assert api.get(mine).json()[0]["status"] == "RECEIVED"
