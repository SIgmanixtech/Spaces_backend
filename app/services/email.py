"""Email through Resend (owner request of 5 Dec 2026).

One function, ``send``. The API key comes from the settings and is never logged, returned
or put in an error message. With EMAIL_REDIRECT_TO set, every email goes to that address
instead (for staging), its subject naming who it was meant for. Each send has an
idempotency key, so a retry of the same email is not sent twice.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

import httpx

from app.core.config import get_settings

RESEND_URL = "https://api.resend.com/emails"
TIMEOUT_SECONDS = 20


class EmailError(Exception):
    """The email was not sent. The message is safe to show and to log."""


@dataclass(frozen=True)
class Attachment:
    filename: str
    content: bytes


def mask(address: str) -> str:
    """p***@acme.in: enough to tell addresses apart in the history, not the whole one."""
    local, _, domain = address.partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def configured() -> bool:
    return get_settings().resend_api_key is not None


def send(
    *,
    to: str,
    subject: str,
    text: str,
    idempotency_key: str,
    attachments: tuple[Attachment, ...] = (),
    reply_to: str | None = None,
) -> str:
    """Sends one email and returns Resend's id for it. Raises EmailError."""
    settings = get_settings()
    if settings.resend_api_key is None:
        raise EmailError("Email is not set up (no Resend key).")
    recipient = to
    if settings.email_redirect_to:
        recipient = settings.email_redirect_to
        subject = f"[Test, for {to}] {subject}"
    body: dict[str, object] = {
        "from": settings.email_from,
        "to": [recipient],
        "subject": subject,
        "text": text,
    }
    if reply_to:
        body["reply_to"] = reply_to
    if attachments:
        body["attachments"] = [
            {"filename": a.filename, "content": base64.b64encode(a.content).decode()}
            for a in attachments
        ]
    try:
        response = httpx.post(
            RESEND_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {settings.resend_api_key.get_secret_value()}",
                "Idempotency-Key": idempotency_key[:256],
            },
            timeout=TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise EmailError(f"Resend could not be reached ({type(exc).__name__}).") from None
    if response.status_code >= 300:
        try:
            reason = str(response.json().get("message", ""))[:200]
        except ValueError:
            reason = ""
        raise EmailError(f"Resend refused the email ({response.status_code}). {reason}".strip())
    return str(response.json().get("id", ""))
