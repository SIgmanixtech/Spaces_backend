# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Each invoice emailed to its tenant with its PDF (owner request of 5 Dec 2026), only when
an admin sends it (14 Dec 2026: issuing never does). Resend is replaced by a fake here:
nothing is ever sent. Every name and address is invented."""

import base64
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.activity import ActivityLog
from app.services import email as email_module
from tests.test_client_api import hub  # noqa: F401
from tests.test_tax_invoices import ADMIN, drafts, read, seller, storage  # noqa: F401

KEY = "re_test_not_a_real_key"


class FakeResend:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.status = 200

    def __call__(self, url: str, *, json: dict, headers: dict, timeout: float) -> httpx.Response:
        self.sent.append({"url": url, "json": json, "headers": headers})
        request = httpx.Request("POST", url)
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "Invalid `to`"}, request=request)
        return httpx.Response(200, json={"id": f"email-{len(self.sent)}"}, request=request)


@pytest.fixture
def resend(monkeypatch: pytest.MonkeyPatch) -> FakeResend:
    fake = FakeResend()
    monkeypatch.setattr(email_module.httpx, "post", fake)
    settings = get_settings()
    monkeypatch.setattr(settings, "resend_api_key", SecretStr(KEY))
    monkeypatch.setattr(settings, "email_redirect_to", None)
    return fake


def email(api: TestClient, invoice: dict, code: int = 200) -> dict:
    response = api.post(f"{ADMIN}/invoices/{invoice['id']}/email")
    assert response.status_code == code, response.text
    return response.json()


def issue(api: TestClient, invoice: dict) -> dict:
    response = api.post(f"{ADMIN}/invoices/{invoice['id']}/issue")
    assert response.status_code == 200, response.text
    return response.json()


def history(db_session: Session, invoice_id: str) -> list[tuple[str, str]]:
    db_session.expire_all()
    return [
        (a, m)
        for a, m in db_session.execute(
            select(ActivityLog.action, ActivityLog.message)
            .where(ActivityLog.entity_id == uuid.UUID(invoice_id))
            .order_by(ActivityLog.created_at)
        )
    ]


def test_issuing_never_emails_and_the_button_sends_the_pdf_once(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, db_session: Session
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    assert email(api, lease, 409)["detail"].startswith("Only an issued invoice")  # a draft
    issued = issue(api, lease)
    assert resend.sent == [] and issued["email_status"] == "NOT_SENT"  # issuing sends nothing
    assert email(api, lease) == {"emailed_to": "o***@acme.example", "problem": None}
    [mail] = resend.sent
    body, headers = mail["json"], mail["headers"]
    assert body["to"] == ["ops@acme.example"]
    assert body["from"] == get_settings().email_from
    assert body["subject"].startswith(f"Invoice {issued['invoice_number']} from ")
    assert body["reply_to"] == "seller@example.com"
    assert f"for ₹{float(issued['total']):,.2f}" in body["text"]
    [attachment] = body["attachments"]
    assert attachment["filename"] == f"{issued['invoice_number']}.pdf"
    assert base64.b64decode(attachment["content"]).startswith(b"%PDF")
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert headers["Idempotency-Key"] == f"invoice-{lease['id']}-attempt-1"
    now = read(api, lease)
    assert (now["email_status"], now["email_recipient"], now["email_attempts"]) == (
        "SENT",
        "o***@acme.example",
        1,
    )
    assert now["email_sent_at"] and now["email_error"] is None
    # A second click straight after sends nothing more.
    assert "a moment ago" in email(api, lease, 409)["detail"] and len(resend.sent) == 1
    entries = history(db_session, lease["id"])
    assert ("emailed" in [a for a, _ in entries]) and not any(
        "ops@acme.example" in m or KEY in m for _, m in entries
    )


def test_staging_sends_every_email_to_the_test_address(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "email_redirect_to", "inbox@example.com")
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    issue(api, lease)
    email(api, lease)
    [mail] = resend.sent
    assert mail["json"]["to"] == ["inbox@example.com"]
    assert mail["json"]["subject"].startswith("[Test, for ops@acme.example] Invoice ")


def test_a_failed_email_is_recorded_and_can_be_retried(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, db_session: Session
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    issue(api, lease)
    resend.status = 422
    failed = email(api, lease)
    assert failed["emailed_to"] is None and "Resend refused the email (422)" in failed["problem"]
    now = read(api, lease)
    assert (now["status"], now["email_status"]) == ("ISSUED", "FAILED")
    assert "Resend refused" in now["email_error"]
    resend.status = 200
    assert email(api, lease)["emailed_to"] == "o***@acme.example"
    now = read(api, lease)
    assert (now["email_status"], now["email_attempts"], now["email_error"]) == ("SENT", 2, None)
    actions = [a for a, _ in history(db_session, lease["id"])]
    assert actions.index("email_failed") < actions.index("emailed")
    bell = api.get(f"{ADMIN}/notifications").json()["items"]
    failed_bell = [n for n in bell if n["kind"] == "INVOICE_EMAIL_FAILED"]
    assert len(failed_bell) == 1 and "Resend refused" in failed_bell[0]["message"]


def test_a_tenant_without_an_email_is_not_emailed_and_the_admin_is_told(
    api: TestClient, hub: dict, storage: object, resend: FakeResend
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    tenant_id = api.get(f"{ADMIN}/tenants").json()["items"][0]["id"]
    cleared = api.patch(f"{ADMIN}/tenants/{tenant_id}", json={"email": None})
    assert cleared.status_code == 200, cleared.text
    issue(api, lease)
    sent = email(api, lease)
    assert sent["emailed_to"] is None and "no email address" in sent["problem"]
    assert read(api, lease)["email_status"] == "FAILED" and resend.sent == []


def test_without_a_key_nothing_can_be_emailed(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "resend_api_key", None)
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    issue(api, lease)
    assert "not set up" in email(api, lease, 409)["detail"]
    assert resend.sent == []
