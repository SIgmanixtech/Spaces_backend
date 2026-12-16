"""Each invoice emailed to its tenant, with its PDF (owner request of 5 Dec 2026).

Sent only when an admin asks (14 Dec 2026: issuing no longer sends it), and again on a
retry. Only an issued invoice is sent; a draft or cancelled one never is. The email goes
to the tenant's email address, replies go to the issuer's email on the invoice. The
invoice keeps its email status (sent, failed), the address, when, the error and how many
attempts; each is also in its history with the address masked. Two clicks in a row send
once: the invoice row is locked while sending, and a send within two minutes of a
successful one is refused. The wording uses only what is on the invoice.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models.account import Account
from app.models.enums import InvoiceStatus
from app.models.invoice import Invoice
from app.models.tenant import Tenant
from app.models.user import AppUser
from app.services.base import commit, log_activity
from app.services.email import Attachment, EmailError, mask, send
from app.services.invoice_pdf import invoice_details
from app.storage import ObjectStorage


@dataclass(frozen=True)
class EmailOutcome:
    sent_to: str | None  # masked
    problem: str | None


RESEND_AFTER = timedelta(minutes=2)


def _money(currency: str, amount: object) -> str:
    return f"{'₹' if currency == 'INR' else currency + ' '}{float(str(amount)):,.2f}"


def email_invoice(
    session: Session,
    actor: AppUser,
    invoice_id: uuid.UUID,
    storage: Callable[[], ObjectStorage],
    *,
    again: bool = False,
) -> EmailOutcome:
    from app.services.invoices import InvoiceService

    service = InvoiceService(session, actor)
    invoice = session.scalar(select(Invoice).where(Invoice.id == invoice_id).with_for_update())
    if invoice is None or invoice.status != InvoiceStatus.ISSUED:
        raise ConflictError("Only an issued invoice is emailed.")
    if invoice.origin == "HISTORICAL":
        raise ConflictError("A historical invoice was issued before this app and is not emailed.")
    if (
        invoice.email_status == "SENT"
        and invoice.email_sent_at is not None
        and datetime.now(UTC) - invoice.email_sent_at < RESEND_AFTER
    ):
        raise ConflictError("It was emailed a moment ago. Wait a little before sending it again.")
    invoice.email_attempts += 1
    read = service.get(invoice_id)
    tenant = session.scalar(
        select(Tenant)
        .join(Account, Account.tenant_id == Tenant.id)
        .where(Account.id == invoice.account_id)
    )
    name = invoice.invoice_number or invoice.reference

    def record(action: str, message: str) -> None:
        log_activity(
            session,
            actor,
            action=action,
            entity_type="invoices",
            entity_id=invoice.id,
            property_id=None,
            message=f"Invoice {name}: {message}",
        )
        if action != "emailed":
            from app.models.enums import NotificationKind
            from app.services.notifications import notify

            notify(
                session,
                NotificationKind.INVOICE_EMAIL_FAILED,
                title="Invoice not emailed",
                message=f"Invoice {name} {message}"[:500],
                link="/accounts/invoices",
                key=f"invoice-email:{invoice.id}:{datetime.now(UTC).isoformat()}",
                to=[actor.id],
            )
        commit(session)

    address = (tenant.email or "").strip() if tenant else ""
    if not address:
        problem = "The tenant has no email address. Add one on the tenant, then send again."
        invoice.email_status, invoice.email_error = "FAILED", problem
        record("email_skipped", "not emailed: the tenant has no email address.")
        return EmailOutcome(None, problem)
    details = invoice_details(session, invoice) or {}
    seller = details.get("seller") or {}
    seller_name = seller.get("legal_name") or "SIGMANIX SPACES"
    lines = [
        f"Dear {tenant.company_name or tenant.name},",  # type: ignore[union-attr]
        "",
        f"Please find attached invoice {name} dated {read.invoice_date:%d %b %Y} for "
        f"{_money(read.currency, read.total)}"
        + (f", due by {read.due_date:%d %b %Y}" if read.due_date else "")
        + ".",
    ]
    if read.period_start and read.period_end:
        lines.append(f"It is for {read.period_start:%d %b %Y} to {read.period_end:%d %b %Y}.")
    lines += ["", "For any question about it, reply to this email.", "", seller_name]
    try:
        filename, pdf = service.pdf(invoice_id, storage)
        sent_id = send(
            to=address,
            subject=f"Invoice {name} from {seller_name}",
            text="\n".join(lines),
            idempotency_key=f"invoice-{invoice.id}-attempt-{invoice.email_attempts}",
            attachments=(Attachment(f"{filename}.pdf", pdf),),
            reply_to=seller.get("email") or None,
        )
    except (EmailError, ConflictError) as exc:
        invoice.email_status, invoice.email_recipient = "FAILED", address
        invoice.email_error = str(exc)[:500]
        record("email_failed", f"not emailed to {mask(address)}: {exc}"[:400])
        return EmailOutcome(None, str(exc))
    invoice.email_status, invoice.email_recipient = "SENT", address
    invoice.email_sent_at, invoice.email_error = datetime.now(UTC), None
    record("emailed", f"emailed to the tenant at {mask(address)} (Resend {sent_id[:12]}).")
    return EmailOutcome(mask(address), None)
