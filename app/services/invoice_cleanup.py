"""Invoice clean-up (owner request of 14 Dec 2026).

A dry run first: every invoice with its issuer, tenant, property, space, contract, amount,
status and the reasons a draft may be unwanted, and counts by status, tenant, property and
month. Nothing changes in the dry run.

Only a draft made by hand may be deleted, one at a time, after the admin types its
reference to confirm. A draft made automatically for a contract month is cancelled with a
reason instead: deleted, the monthly drafts would make it again. A deleted draft's
reimbursed expenses are freed and the history keeps what it was (reference, tenant,
amount, period). An issued invoice is never deleted: it is cancelled with a reason
(or later corrected by a credit note), so its number and history stay. Nothing is sent,
issued or marked paid here.
"""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.account import Account
from app.models.enums import ContractStatus, InvoiceStatus
from app.models.invoice import Invoice, InvoiceLine
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.services.base import commit, log_activity
from app.services.invoice_drafts import release_expenses


class InvoiceCleanup:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    def preview(self) -> dict[str, Any]:
        from app.services.invoices import InvoiceService

        service = InvoiceService(self.session, self.actor)
        invoices = list(self.session.scalars(select(Invoice).order_by(Invoice.created_at)))
        reads = {r.id: r for r in service._reads(invoices)}  # noqa: SLF001
        tenants = dict(
            self.session.execute(
                select(Account.id, Tenant.name).join(Tenant, Tenant.id == Account.tenant_id)
            ).all()
        )
        contracts = {
            c.id: c
            for c in self.session.scalars(
                select(TenantOccupancy).where(
                    TenantOccupancy.id.in_({i.contract_id for i in invoices if i.contract_id})
                )
            )
        }
        props = dict(self.session.execute(select(Property.id, Property.name)).all())
        spaces = dict(self.session.execute(select(Space.id, Space.name)).all())
        # Same contract, same purpose, same first day: one of them is a duplicate.
        groups: dict[tuple, list[Invoice]] = defaultdict(list)
        for i in invoices:
            if i.status != InvoiceStatus.CANCELLED and i.contract_id and i.period_start:
                groups[(i.contract_id, reads[i.id].purpose, i.period_start)].append(i)
        rows = []
        for i in invoices:
            read = reads[i.id]
            contract = contracts.get(i.contract_id) if i.contract_id else None
            reasons = []
            if i.status == InvoiceStatus.DRAFT:
                same = groups.get((i.contract_id, read.purpose, i.period_start), [])
                if len(same) > 1 and any(o.id != i.id for o in same):
                    others = [o for o in same if o.id != i.id]
                    reasons.append(
                        "Duplicate of " + ", ".join(o.invoice_number or o.reference for o in others)
                    )
                if not read.lines or read.total <= 0:
                    reasons.append("No amount")
                if contract and contract.status in (
                    ContractStatus.CANCELLED,
                    ContractStatus.TERMINATED,
                ):
                    reasons.append(f"Contract {contract.reference} is {contract.status.lower()}")
            rows.append(
                {
                    "id": i.id,
                    "reference": i.reference,
                    "invoice_number": i.invoice_number,
                    "status": i.status,
                    "issuer": read.issuer_name,
                    "tenant": tenants.get(i.account_id, ""),
                    "property": props.get(contract.property_id) if contract else None,
                    "space": spaces.get(contract.space_id)
                    if contract and contract.space_id
                    else None,
                    "contract": contract.reference if contract else None,
                    "purpose": read.purpose,
                    "total": read.total,
                    "invoice_date": i.invoice_date,
                    "period_start": i.period_start,
                    "period_end": i.period_end,
                    "paid": read.paid,
                    "reasons": reasons,
                    "can_delete": i.status == InvoiceStatus.DRAFT and not i.auto_key,
                    "action": (
                        "delete"
                        if i.status == InvoiceStatus.DRAFT and not i.auto_key
                        else "cancel"
                        if i.status == InvoiceStatus.DRAFT
                        else "keep"
                        if i.status == InvoiceStatus.CANCELLED
                        else "cancel or credit note"
                    ),
                }
            )
        status_count = Counter(r["status"] for r in rows)
        drafts = [r for r in rows if r["status"] == InvoiceStatus.DRAFT]
        return {
            "total": len(rows),
            "by_status": dict(status_count),
            "draft_amount": sum((r["total"] for r in drafts), Decimal(0)),
            "tenants": len({r["tenant"] for r in rows}),
            "properties": len({r["property"] for r in rows if r["property"]}),
            "months": sorted(
                {r["period_start"].strftime("%Y-%m") for r in rows if r["period_start"]}
            ),
            "with_payments": sum(1 for r in rows if r["paid"] > 0),
            "rows": rows,
        }

    def delete_draft(self, invoice_id: uuid.UUID, confirm: str) -> None:
        invoice = self.session.scalar(
            select(Invoice).where(Invoice.id == invoice_id).with_for_update()
        )
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.status != InvoiceStatus.DRAFT:
            raise ConflictError(
                f"Invoice {invoice.invoice_number or invoice.reference} is "
                f"{invoice.status.lower()}: only a draft is deleted. Cancel an issued invoice "
                "instead, so its number and history stay."
            )
        if invoice.auto_key:
            raise ConflictError(
                f"Invoice {invoice.reference} was drafted automatically for its contract month: "
                "deleted, it would be drafted again. Cancel it with a reason instead."
            )
        if confirm.strip() != invoice.reference:
            raise BadRequestError(f"Type {invoice.reference} to confirm.")
        tenant = self.session.scalar(
            select(Tenant.name)
            .join(Account, Account.tenant_id == Tenant.id)
            .where(Account.id == invoice.account_id)
        )
        total = sum(
            self.session.scalars(
                select(InvoiceLine.amount).where(InvoiceLine.invoice_id == invoice.id)
            ),
            Decimal(0),
        )
        period = (
            f", {invoice.period_start:%d %b %Y} to {invoice.period_end:%d %b %Y}"
            if invoice.period_start and invoice.period_end
            else ""
        )
        release_expenses(self.session, invoice.id)
        log_activity(
            self.session,
            self.actor,
            action="deleted",
            entity_type="invoices",
            entity_id=invoice.id,
            property_id=None,
            message=f"Draft invoice {invoice.reference} deleted ({tenant}, "
            f"{invoice.currency} {total} before tax{period}). It was never issued.",
        )
        self.session.delete(invoice)
        commit(self.session)
