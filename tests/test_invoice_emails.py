# ruff: noqa: F811  (pytest fixtures shared from other test modules)
"""Each invoice emailed to its tenant with its PDF (owner request of 5 Dec 2026). Resend is
replaced by a fake here: nothing is ever sent. Every name and address is invented."""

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
    monkeypatch.setattr(settings, "invoice_emails_enabled", True)
    monkeypatch.setattr(settings, "email_redirect_to", None)
    return fake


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


def test_an_issued_invoice_is_emailed_to_its_tenant_with_its_pdf(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, db_session: Session
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    issued = issue(api, lease)
    assert (issued["emailed_to"], issued["email_problem"]) == ("o***@acme.example", None)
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
    assert headers["Idempotency-Key"] == f"invoice-{lease['id']}-issued"
    entries = history(db_session, lease["id"])
    assert ("emailed" in [a for a, _ in entries]) and not any(
        "ops@acme.example" in m or KEY in m for _, m in entries
    )


def test_nothing_is_sent_when_switched_off_and_drafts_are_never_sent(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, monkeypatch: pytest.MonkeyPatch
) -> None:
    seller(api, hub)
    made = drafts(api, hub)
    refused = api.post(f"{ADMIN}/invoices/{made['LEASE']['id']}/email")
    assert refused.status_code == 409 and "issued" in refused.json()["detail"]
    monkeypatch.setattr(get_settings(), "invoice_emails_enabled", False)
    issued = issue(api, made["LEASE"])
    assert issued["emailed_to"] is None and resend.sent == []
    # Still possible by hand.
    sent = api.post(f"{ADMIN}/invoices/{made['LEASE']['id']}/email").json()
    assert sent == {"emailed_to": "o***@acme.example", "problem": None}
    assert resend.sent[0]["headers"]["Idempotency-Key"].startswith(
        f"invoice-{made['LEASE']['id']}-again-"
    )


def test_staging_sends_every_email_to_the_test_address(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "email_redirect_to", "inbox@example.com")
    seller(api, hub)
    issue(api, drafts(api, hub)["LEASE"])
    [mail] = resend.sent
    assert mail["json"]["to"] == ["inbox@example.com"]
    assert mail["json"]["subject"].startswith("[Test, for ops@acme.example] Invoice ")


def test_a_failed_email_keeps_the_invoice_issued_and_can_be_sent_again(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, db_session: Session
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    resend.status = 422
    issued = issue(api, lease)
    assert issued["status"] == "ISSUED" and issued["emailed_to"] is None
    assert "Resend refused the email (422)" in issued["email_problem"]
    assert read(api, lease)["status"] == "ISSUED"
    resend.status = 200
    again = api.post(f"{ADMIN}/invoices/{lease['id']}/email").json()
    assert again["emailed_to"] == "o***@acme.example"
    actions = [a for a, _ in history(db_session, lease["id"])]
    assert actions.index("email_failed") < actions.index("emailed")
    # The admin who issued it is told on the bell (7 Dec 2026).
    bell = api.get(f"{ADMIN}/notifications").json()["items"]
    failed = [n for n in bell if n["kind"] == "INVOICE_EMAIL_FAILED"]
    assert len(failed) == 1 and "Resend refused" in failed[0]["message"]


def test_a_tenant_without_an_email_is_not_emailed_and_the_admin_is_told(
    api: TestClient, hub: dict, storage: object, resend: FakeResend
) -> None:
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    tenant_id = api.get(f"{ADMIN}/tenants").json()["items"][0]["id"]
    cleared = api.patch(f"{ADMIN}/tenants/{tenant_id}", json={"email": None})
    assert cleared.status_code == 200, cleared.text
    issued = issue(api, lease)
    assert issued["emailed_to"] is None and "no email address" in issued["email_problem"]
    assert resend.sent == []


def test_without_a_key_nothing_can_be_emailed(
    api: TestClient, hub: dict, storage: object, resend: FakeResend, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "resend_api_key", None)
    seller(api, hub)
    lease = drafts(api, hub)["LEASE"]
    assert issue(api, lease)["emailed_to"] is None
    refused = api.post(f"{ADMIN}/invoices/{lease['id']}/email")
    assert refused.status_code == 409 and "not set up" in refused.json()["detail"]
    assert resend.sent == []
