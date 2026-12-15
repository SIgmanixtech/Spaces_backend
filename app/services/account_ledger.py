"""Company and property account navigation (owner request of 15 Dec 2026).

Every invoice, classified on the server by its issuing company, property, customer,
Indian financial year (April to March) and billing month: the month of the first day it
bills (period start), else its invoice date. Nothing is stored or generated here; the
grouping is read from the invoices themselves, so it always matches them and no month
appears that has no invoice. Admin only.
"""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.account import Account
from app.models.invoice import Invoice
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser

LIMIT = 5000


def financial_year(day: date) -> str:
    """2026-27 for any day from 1 Apr 2026 to 31 Mar 2027."""
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def ledger(
    session: Session,
    actor: AppUser,
    *,
    company_id: uuid.UUID | None = None,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    fy: str | None = None,
    month: str | None = None,
) -> list[dict[str, Any]]:
    from app.services.invoices import InvoiceService

    invoices = list(
        session.scalars(
            select(Invoice).order_by(Invoice.invoice_date, Invoice.reference).limit(LIMIT)
        )
    )
    reads = {r.id: r for r in InvoiceService(session, actor)._reads(invoices)}  # noqa: SLF001
    tenants = {
        a: t
        for a, t in session.execute(
            select(Account.id, Tenant).join(Tenant, Tenant.id == Account.tenant_id)
        ).tuples()
    }
    contracts = {
        c.id: c
        for c in session.scalars(
            select(TenantOccupancy).where(
                TenantOccupancy.id.in_({i.contract_id for i in invoices if i.contract_id})
            )
        )
    }
    props = dict(session.execute(select(Property.id, Property.name)).tuples().all())
    spaces = dict(session.execute(select(Space.id, Space.name)).tuples().all())
    rows = []
    for i in invoices:
        r = reads[i.id]
        tenant = tenants[i.account_id]
        contract = contracts.get(i.contract_id) if i.contract_id else None
        day = i.period_start or i.invoice_date
        kind = tenant.entity_type or ("COMPANY" if tenant.company_name else None)
        row = {
            "invoice_id": i.id,
            "reference": i.reference,
            "invoice_number": i.invoice_number,
            "status": i.status,
            "payment_state": r.payment_state,
            "company_id": r.issuer_id,
            "company": r.issuer_name,
            "property_id": r.property_id,
            "property": props.get(r.property_id) if r.property_id else None,
            "space": spaces.get(contract.space_id) if contract and contract.space_id else None,
            "tenant_id": tenant.id,
            "customer": tenant.company_name or tenant.name,
            "customer_type": kind,
            "contract_id": i.contract_id,
            "contract": contract.reference if contract else None,
            "purpose": r.purpose,
            "invoice_date": i.invoice_date,
            "period_start": i.period_start,
            "period_end": i.period_end,
            "financial_year": financial_year(day),
            "month": f"{day:%Y-%m}",
            "taxable": r.taxable,
            "total": r.total,
            "paid": r.paid,
            "outstanding": r.outstanding,
        }
        if company_id and row["company_id"] != company_id:
            continue
        if property_id and row["property_id"] != property_id:
            continue
        if tenant_id and row["tenant_id"] != tenant_id:
            continue
        if fy and row["financial_year"] != fy:
            continue
        if month and row["month"] != month:
            continue
        rows.append(row)
    return rows


def billing_month(
    session: Session, actor: AppUser, month: str, property_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """Expected charges against what was billed, issued and paid, per contract active in
    the month (YYYY-MM). Read only: it never makes or issues an invoice. Expected amounts
    are the contract's monthly rent and maintenance as stored, before GST (a part month is
    not prorated here; the invoice shows what was billed). `difference` compares like with
    like: billed before GST minus expected. `billed`, `issued`, `paid` and `outstanding`
    include GST, as the invoices do."""
    import calendar

    year, mon = (int(x) for x in month.split("-"))
    first = date(year, mon, 1)
    last = date(year, mon, calendar.monthrange(year, mon)[1])
    contracts = session.scalars(
        select(TenantOccupancy)
        .where(
            TenantOccupancy.status.in_(("ACTIVE", "TERMINATED")),
            TenantOccupancy.start_date <= last,
            (TenantOccupancy.end_date.is_(None)) | (TenantOccupancy.end_date >= first),
        )
        .order_by(TenantOccupancy.reference)
    ).all()
    if property_id:
        contracts = [c for c in contracts if c.property_id == property_id]
    rows = ledger(session, actor, month=month, property_id=property_id)
    tenants = dict(session.execute(select(Tenant.id, Tenant.name)).tuples().all())
    props = dict(session.execute(select(Property.id, Property.name)).tuples().all())
    spaces = dict(session.execute(select(Space.id, Space.name)).tuples().all())
    zero = Decimal("0")
    out = []
    for c in contracts:
        mine = [r for r in rows if r["contract_id"] == c.id and r["status"] != "CANCELLED"]
        issued = [r for r in mine if r["status"] == "ISSUED"]
        out.append(
            {
                "contract_id": c.id,
                "contract": c.reference,
                "tenant_id": c.tenant_id,
                "tenant": tenants.get(c.tenant_id, ""),
                "property": props.get(c.property_id, ""),
                "space": spaces.get(c.space_id) if c.space_id else None,
                "expected_rent": c.monthly_rent or zero,
                "expected_maintenance": c.maintenance_charge or zero,
                "billed": sum((r["total"] for r in mine), zero),
                "billed_before_gst": sum((r["taxable"] for r in mine), zero),
                "difference": sum((r["taxable"] for r in mine), zero)
                - (c.monthly_rent or zero)
                - (c.maintenance_charge or zero),
                "drafts": sum(1 for r in mine if r["status"] == "DRAFT"),
                "issued": sum((r["total"] for r in issued), zero),
                "paid": sum((r["paid"] for r in issued), zero),
                "outstanding": sum((r["outstanding"] for r in issued), zero),
            }
        )
    return out
