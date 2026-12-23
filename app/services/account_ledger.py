"""Company and property account navigation (owner requests of 15 Dec 2026).

Every invoice, classified on the server by its issuing company, property, customer,
Indian financial year (April to March) and billing month: the month of the first day it
bills (period start), else its invoice date. Nothing is stored or generated here; the
grouping is read from the invoices themselves, so it always matches them. Admin only.

The Invoices page opens on properties, then tenants, financial years and months
(`property_summaries`, `tenant_summaries`, `periods`), then one page of invoices
(`ledger_page`). Property, tenant, contract, status, type, year and month are filtered in
the database; payment state and overdue are worked out from the verified payments and
then filtered, as they are not stored.

Overdue (derived, never stored): an issued invoice whose due date has passed in India
and that still has something to pay. A draft, a cancelled or paid invoice, or one without
a due date is never overdue.
"""

from __future__ import annotations

import calendar
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import Select, and_, exists, func, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.errors import BadRequestError
from app.models.account import Account
from app.models.booking import Booking
from app.models.enums import ChargeCategory, ContractStatus, InvoiceStatus, SpaceType
from app.models.invoice import Invoice, InvoiceLine
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.services.invoice_tax import invoice_totals
from app.services.occupancy import business_today
from app.services.payments import invoice_payments

LIMIT = 5000
ZERO = Decimal("0")
MONTHS = ("Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec", "Jan", "Feb", "Mar")
Purpose = Literal["LEASE", "MAINTENANCE"]
SORTS = ("invoice_date", "due_date", "number", "total", "outstanding", "tenant")


def financial_year(day: date) -> str:
    """2026-27 for any day from 1 Apr 2026 to 31 Mar 2027."""
    start = day.year if day.month >= 4 else day.year - 1
    return f"{start}-{(start + 1) % 100:02d}"


def fy_bounds(fy: str) -> tuple[date, date]:
    """1 April to 31 March of a financial year such as 2026-27."""
    try:
        start = int(fy[:4])
        if fy != f"{start}-{(start + 1) % 100:02d}":
            raise ValueError
    except ValueError:
        raise BadRequestError("A financial year looks like 2026-27.") from None
    return date(start, 4, 1), date(start + 1, 3, 31)


def month_bounds(month: str) -> tuple[date, date]:
    try:
        year, mon = (int(x) for x in month.split("-"))
        first = date(year, mon, 1)
    except ValueError:
        raise BadRequestError("A month looks like 2026-12.") from None
    return first, date(year, mon, calendar.monthrange(year, mon)[1])


def overdue_days(
    status: str, due: date | None, outstanding: Decimal, today: date | None = None
) -> int | None:
    """Days overdue, or None when it is not overdue (see the module notes)."""
    today = today or business_today()
    if status != InvoiceStatus.ISSUED or due is None or outstanding <= 0 or due >= today:
        return None
    return (today - due).days


# --- what each invoice comes to -------------------------------------------------------------


@dataclass
class Sums:
    """An invoice's amounts as its saved lines and GST give them (never re-assumed)."""

    status: str
    due_date: date | None
    purpose: Purpose | None
    taxable: Decimal = ZERO
    tax: Decimal = ZERO
    total: Decimal = ZERO
    paid: Decimal = ZERO

    @property
    def outstanding(self) -> Decimal:
        return self.total - self.paid if self.status == InvoiceStatus.ISSUED else ZERO

    @property
    def payment_state(self) -> str | None:
        if self.status != InvoiceStatus.ISSUED:
            return None
        return "PAID" if self.paid >= self.total else "PARTLY_PAID" if self.paid > 0 else "UNPAID"

    def overdue(self, today: date) -> int | None:
        return overdue_days(self.status, self.due_date, self.outstanding, today)


def sums(session: Session, invoices: Sequence[Invoice]) -> dict[uuid.UUID, Sums]:
    """The amounts of many invoices in three queries."""
    from app.services.invoices import _purpose

    ids = [i.id for i in invoices]
    if not ids:
        return {}
    lines: dict[uuid.UUID, list[tuple[str, Decimal]]] = defaultdict(list)
    for invoice_id, category, amount in session.execute(
        select(InvoiceLine.invoice_id, InvoiceLine.category, InvoiceLine.amount).where(
            InvoiceLine.invoice_id.in_(ids)
        )
    ):
        lines[invoice_id].append((category, amount))
    paid, _ = invoice_payments(session, ids)
    out = {}
    for i in invoices:
        mine = lines[i.id]
        parts = invoice_totals([a for _, a in mine], i.gst_treatment, i.gst_rate)
        out[i.id] = Sums(
            status=i.status,
            due_date=i.due_date,
            purpose=_purpose(i, {c for c, _ in mine}),
            taxable=parts.taxable if mine else ZERO,
            tax=(parts.cgst + parts.sgst) if mine else ZERO,
            total=parts.total if mine else ZERO,
            paid=paid[i.id],
        )
    return out


# --- filtering in the database --------------------------------------------------------------

_C = aliased(TenantOccupancy)
_B = aliased(Booking)
_place = func.coalesce(_C.property_id, _B.property_id)
_billing_day = func.coalesce(Invoice.period_start, Invoice.invoice_date)


def _only(category: ChargeCategory, auto_prefix: str) -> Any:
    """A contract's invoice that charges only this (by its lines, or by its key while an
    automatic draft has none yet), as the invoice screens show it."""
    line = select(InvoiceLine.id).where(InvoiceLine.invoice_id == Invoice.id)
    has = exists(line.where(InvoiceLine.category == category.value))
    other = exists(line.where(InvoiceLine.category != category.value))
    none = ~exists(line)
    return and_(
        Invoice.contract_id.is_not(None),
        or_(and_(has, ~other), and_(none, Invoice.auto_key.like(f"{auto_prefix}:%"))),
    )


def filtered(
    *,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    fy: str | None = None,
    month: str | None = None,
    status: str | None = None,
    purpose: Purpose | None = None,
    search: str | None = None,
    origin: str | None = None,
    invoice_dates: tuple[date | None, date | None] = (None, None),
    due_dates: tuple[date | None, date | None] = (None, None),
) -> Select[tuple[Invoice]]:
    from app.services.invoice_drafts import LEASE, MAINTENANCE

    statement = (
        select(Invoice)
        .join(Account, Account.id == Invoice.account_id)
        .outerjoin(_C, _C.id == Invoice.contract_id)
        .outerjoin(_B, _B.id == Invoice.booking_id)
    )
    if property_id:
        statement = statement.where(_place == property_id)
    if tenant_id:
        statement = statement.where(Account.tenant_id == tenant_id)
    if contract_id:
        statement = statement.where(Invoice.contract_id == contract_id)
    if fy:
        first, last = fy_bounds(fy)
        statement = statement.where(_billing_day >= first, _billing_day <= last)
    if month:
        first, last = month_bounds(month)
        statement = statement.where(_billing_day >= first, _billing_day <= last)
    if status:
        statement = statement.where(Invoice.status == status)
    if origin:
        statement = statement.where(Invoice.origin == origin)
    for column, (first, last) in (
        (Invoice.invoice_date, invoice_dates),
        (Invoice.due_date, due_dates),
    ):
        if first and last and first > last:
            raise BadRequestError("The start date must be on or before the end date.")
        if first:
            statement = statement.where(column >= first)
        if last:
            statement = statement.where(column <= last)
    if purpose == "LEASE":
        statement = statement.where(_only(ChargeCategory.SPACE_FEE, LEASE.key))
    elif purpose == "MAINTENANCE":
        statement = statement.where(_only(ChargeCategory.MAINTENANCE_FEE, MAINTENANCE.key))
    if search and search.strip():
        like = f"%{search.strip()}%"
        statement = statement.join(Tenant, Tenant.id == Account.tenant_id).where(
            or_(
                Invoice.reference.ilike(like),
                Invoice.invoice_number.ilike(like),
                Tenant.name.ilike(like),
                Tenant.company_name.ilike(like),
                _C.reference.ilike(like),
            )
        )
    return statement


# --- rows -----------------------------------------------------------------------------------


def rows_for(session: Session, actor: AppUser, invoices: list[Invoice]) -> list[dict[str, Any]]:
    """One ledger row per invoice, in the order given, in a fixed number of queries."""
    from app.services.invoices import InvoiceService

    if not invoices:
        return []
    today = business_today()
    reads = {r.id: r for r in InvoiceService(session, actor)._reads(invoices)}  # noqa: SLF001
    tenants = {
        a: t
        for a, t in session.execute(
            select(Account.id, Tenant)
            .join(Tenant, Tenant.id == Account.tenant_id)
            .where(Account.id.in_({i.account_id for i in invoices}))
        )
        .tuples()
        .all()
    }
    contracts = {
        c.id: c
        for c in session.scalars(
            select(TenantOccupancy).where(
                TenantOccupancy.id.in_({i.contract_id for i in invoices if i.contract_id})
            )
        )
    }
    booking_spaces = dict(
        session.execute(
            select(Booking.id, Booking.space_id).where(
                Booking.id.in_({i.booking_id for i in invoices if i.booking_id})
            )
        )
        .tuples()
        .all()
    )
    space_ids = {c.space_id for c in contracts.values() if c.space_id} | {
        s for s in booking_spaces.values() if s
    }
    spaces = {s.id: s for s in session.scalars(select(Space).where(Space.id.in_(space_ids)))}
    props = dict(
        session.execute(
            select(Property.id, Property.name).where(
                Property.id.in_({r.property_id for r in reads.values() if r.property_id})
            )
        )
        .tuples()
        .all()
    )
    rows = []
    for i in invoices:
        r = reads[i.id]
        tenant = tenants[i.account_id]
        contract = contracts.get(i.contract_id) if i.contract_id else None
        space_id = (
            contract.space_id
            if contract
            else booking_spaces.get(i.booking_id)
            if i.booking_id
            else None
        )
        space = spaces.get(space_id) if space_id else None
        day = i.period_start or i.invoice_date
        kind = tenant.entity_type or ("COMPANY" if tenant.company_name else None)
        customer = tenant.company_name or tenant.name
        late = overdue_days(i.status, i.due_date, r.outstanding, today)
        space_name = (
            f"{space.name} (whole floor)"
            if space and space.space_type == SpaceType.FLOOR and "whole floor" not in space.name
            else space.name
            if space
            else None
        )
        property_name = props.get(r.property_id) if r.property_id else None
        rows.append(
            {
                "invoice_id": i.id,
                "reference": i.reference,
                "invoice_number": i.invoice_number,
                "origin": getattr(i, "origin", "APP"),
                "automatic": r.automatic,
                "status": i.status,
                "payment_state": r.payment_state,
                "company_id": r.issuer_id,
                "company": r.issuer_name,
                "property_id": r.property_id,
                "property": property_name,
                "property_name": property_name,
                "space_id": space_id,
                "space": space_name,
                "space_name": space_name,
                "tenant_id": tenant.id,
                "customer": customer,
                "tenant_name": customer,
                "customer_type": kind,
                "contract_id": i.contract_id,
                "contract": contract.reference if contract else None,
                "purpose": r.purpose,
                "invoice_date": i.invoice_date,
                "issued_at": i.issued_at,
                "due_date": i.due_date,
                "period_start": i.period_start,
                "period_end": i.period_end,
                "financial_year": financial_year(day),
                "month": f"{day:%Y-%m}",
                "currency": i.currency,
                "gst_treatment": i.gst_treatment,
                "gst_rate": i.gst_rate,
                "taxable": r.taxable,
                **_by_category(r.category_totals),
                "cgst": r.cgst,
                "sgst": r.sgst,
                "tax_amount": r.cgst + r.sgst,
                "total": r.total,
                "paid": r.paid,
                "outstanding": r.outstanding,
                "overdue": late is not None,
                "overdue_days": late,
                "overdue_amount": r.outstanding if late is not None else ZERO,
            }
        )
    return rows


def _by_category(totals: Iterable[Any]) -> dict[str, Decimal]:
    """Rent (space fee), maintenance and additional charges (reimbursements), before GST."""
    amounts = {t.category: t.amount for t in totals}
    return {
        "rent": amounts.get(ChargeCategory.SPACE_FEE, ZERO),
        "maintenance": amounts.get(ChargeCategory.MAINTENANCE_FEE, ZERO),
        "additional": amounts.get(ChargeCategory.REIMBURSEMENT_FEE, ZERO),
    }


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
    """Every invoice that matches (up to LIMIT), oldest first. The issuing company of a
    draft is worked out, not stored, so that filter is applied to the rows."""
    statement = filtered(property_id=property_id, tenant_id=tenant_id, fy=fy, month=month)
    invoices = list(
        session.scalars(statement.order_by(Invoice.invoice_date, Invoice.reference).limit(LIMIT))
    )
    rows = rows_for(session, actor, invoices)
    if company_id:
        rows = [r for r in rows if r["company_id"] == company_id]
    return rows


def ledger_page(
    session: Session,
    actor: AppUser,
    *,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    company_id: uuid.UUID | None = None,
    origin: str | None = None,
    fy: str | None = None,
    month: str | None = None,
    invoice_dates: tuple[date | None, date | None] = (None, None),
    due_dates: tuple[date | None, date | None] = (None, None),
    status: str | None = None,
    purpose: Purpose | None = None,
    payment_state: str | None = None,
    overdue: bool | None = None,
    search: str | None = None,
    sort: str = "invoice_date",
    descending: bool = True,
    page: int = 1,
    page_size: int = 25,
) -> dict[str, Any]:
    """One page of invoices with the totals of everything that matches (cancelled ones are
    listed but left out of the totals)."""
    if sort not in SORTS:
        raise BadRequestError(f"Sort by one of: {', '.join(SORTS)}.")
    statement = filtered(
        property_id=property_id,
        tenant_id=tenant_id,
        contract_id=contract_id,
        fy=fy,
        month=month,
        status=status,
        purpose=purpose,
        search=search,
        origin=origin,
        invoice_dates=invoice_dates,
        due_dates=due_dates,
    )
    invoices = list(session.scalars(statement))
    if company_id:
        from app.services.invoices import InvoiceService

        service = InvoiceService(session, actor)
        invoices = [
            i
            for i in invoices
            if service._issuer_of(i)[0] == company_id  # noqa: SLF001
        ]
    today = business_today()
    amounts = sums(session, invoices)
    if payment_state:
        invoices = [i for i in invoices if amounts[i.id].payment_state == payment_state]
    if overdue is not None:
        invoices = [i for i in invoices if (amounts[i.id].overdue(today) is not None) == overdue]

    names: dict[uuid.UUID, str] = {}
    if sort == "tenant":
        names = {
            a: (c or n).lower()
            for a, c, n in session.execute(
                select(Account.id, Tenant.company_name, Tenant.name)
                .join(Tenant, Tenant.id == Account.tenant_id)
                .where(Account.id.in_({i.account_id for i in invoices}))
            )
            .tuples()
            .all()
        }
    far = date.max if not descending else date.min

    def key(i: Invoice) -> tuple:
        s = amounts[i.id]
        value: Any = {
            "invoice_date": i.invoice_date,
            "due_date": i.due_date or far,
            "number": i.invoice_number or i.reference,
            "total": s.total,
            "outstanding": s.outstanding,
            "tenant": names.get(i.account_id, ""),
        }[sort]
        return (value, i.reference)

    invoices.sort(key=key, reverse=descending)
    counted = [amounts[i.id] for i in invoices if i.status != InvoiceStatus.CANCELLED]
    late = [s for s in counted if s.overdue(today) is not None]
    totals = {
        "count": len(invoices),
        "taxable": sum((s.taxable for s in counted), ZERO),
        "tax_amount": sum((s.tax for s in counted), ZERO),
        "total": sum((s.total for s in counted), ZERO),
        "paid": sum((s.paid for s in counted), ZERO),
        "outstanding": sum((s.outstanding for s in counted), ZERO),
        "overdue_count": len(late),
        "overdue_amount": sum((s.outstanding for s in late), ZERO),
        # 23 Dec 2026: counts for the Invoices page's summary cards (cancelled left out).
        "draft_count": sum(1 for s in counted if s.status == InvoiceStatus.DRAFT),
        "issued_count": sum(1 for s in counted if s.status == InvoiceStatus.ISSUED),
        "paid_count": sum(1 for s in counted if s.payment_state == "PAID"),
        "outstanding_count": sum(1 for s in counted if s.outstanding > 0),
    }
    start = (page - 1) * page_size
    return {
        "items": rows_for(session, actor, invoices[start : start + page_size]),
        "total": len(invoices),
        "page": page,
        "page_size": page_size,
        "totals": totals,
    }


# --- the property-first navigation ----------------------------------------------------------


@dataclass
class _Tally:
    invoices: int = 0
    drafts: int = 0
    total: Decimal = ZERO
    outstanding: Decimal = ZERO
    overdue_count: int = 0
    overdue_amount: Decimal = ZERO

    def add(self, s: Sums, today: date) -> None:
        if s.status == InvoiceStatus.CANCELLED:
            return
        self.invoices += 1
        self.drafts += s.status == InvoiceStatus.DRAFT
        self.total += s.total
        self.outstanding += s.outstanding
        if s.overdue(today) is not None:
            self.overdue_count += 1
            self.overdue_amount += s.outstanding

    def state(self) -> str:
        if not self.invoices:
            return "NO_INVOICES"
        if self.overdue_count:
            return "OVERDUE"
        if self.outstanding > 0:
            return "PAYMENT_DUE"
        if self.drafts:
            return "DRAFTS"
        return "SETTLED"

    def out(self) -> dict[str, Any]:
        return {
            "invoice_count": self.invoices,
            "draft_count": self.drafts,
            "total": self.total,
            "outstanding": self.outstanding,
            "overdue_count": self.overdue_count,
            "overdue_amount": self.overdue_amount,
            "billing_status": self.state(),
        }


def _placed(
    session: Session, property_ids: Iterable[uuid.UUID], tenant_id: uuid.UUID | None = None
) -> list[tuple[Invoice, uuid.UUID, uuid.UUID]]:
    """Invoices of these properties, with their property and tenant."""
    statement = (
        select(Invoice, _place, Account.tenant_id)
        .join(Account, Account.id == Invoice.account_id)
        .outerjoin(_C, _C.id == Invoice.contract_id)
        .outerjoin(_B, _B.id == Invoice.booking_id)
        .where(_place.in_(list(property_ids)))
    )
    if tenant_id:
        statement = statement.where(Account.tenant_id == tenant_id)
    return [tuple(r) for r in session.execute(statement).all()]  # type: ignore[misc]


def property_summaries(session: Session) -> list[dict[str, Any]]:
    """Every property that is not archived, with or without invoices (THE 27 included)."""
    properties = list(
        session.scalars(
            select(Property).where(Property.archived_at.is_(None)).order_by(Property.name)
        )
    )
    ids = [p.id for p in properties]
    tenants: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    active: dict[uuid.UUID, int] = defaultdict(int)
    for property_id, tenant_id, status in session.execute(
        select(
            TenantOccupancy.property_id, TenantOccupancy.tenant_id, TenantOccupancy.status
        ).where(
            TenantOccupancy.property_id.in_(ids),
            TenantOccupancy.status != ContractStatus.CANCELLED,
        )
    ):
        tenants[property_id].add(tenant_id)
        active[property_id] += status == ContractStatus.ACTIVE
    placed = _placed(session, ids)
    amounts = sums(session, [i for i, _, _ in placed])
    today = business_today()
    tally: dict[uuid.UUID, _Tally] = defaultdict(_Tally)
    for invoice, property_id, tenant_id in placed:
        tenants[property_id].add(tenant_id)
        tally[property_id].add(amounts[invoice.id], today)
    return [
        {
            "property_id": p.id,
            "code": p.code,
            "name": p.name,
            "status": p.status,
            "location": ", ".join(x for x in (p.locality or p.area_name, p.city) if x),
            "tenant_count": len(tenants[p.id]),
            "active_contracts": active[p.id],
            **tally[p.id].out(),
        }
        for p in properties
    ]


def _space_label(space: Space) -> str:
    if space.space_type == SpaceType.FLOOR and "whole floor" not in space.name:
        return f"{space.name} (whole floor)"
    return space.name


def tenant_summaries(session: Session, property_id: uuid.UUID) -> list[dict[str, Any]]:
    """The tenants of a property: those with a contract there (not cancelled) or an
    invoice for it. Nobody from another property."""
    if session.get(Property, property_id) is None:
        from app.core.errors import NotFoundError

        raise NotFoundError("Property not found.")
    contracts = list(
        session.scalars(
            select(TenantOccupancy)
            .where(
                TenantOccupancy.property_id == property_id,
                TenantOccupancy.status != ContractStatus.CANCELLED,
            )
            .order_by(TenantOccupancy.reference)
        )
    )
    spaces = {
        s.id: s
        for s in session.scalars(
            select(Space).where(Space.id.in_({c.space_id for c in contracts if c.space_id}))
        )
    }
    placed = _placed(session, [property_id])
    tenant_ids = {c.tenant_id for c in contracts} | {t for _, _, t in placed}
    people = {t.id: t for t in session.scalars(select(Tenant).where(Tenant.id.in_(tenant_ids)))}
    amounts = sums(session, [i for i, _, _ in placed])
    today = business_today()
    tally: dict[uuid.UUID, _Tally] = defaultdict(_Tally)
    for invoice, _, tenant_id in placed:
        tally[tenant_id].add(amounts[invoice.id], today)
    mine: dict[uuid.UUID, list[TenantOccupancy]] = defaultdict(list)
    for c in contracts:
        mine[c.tenant_id].append(c)
    out = []
    for tenant_id in tenant_ids:
        t = people[tenant_id]
        held = mine[tenant_id]
        out.append(
            {
                "tenant_id": t.id,
                "name": t.company_name or t.name,
                "customer_type": t.entity_type or ("COMPANY" if t.company_name else None),
                "spaces": sorted(
                    {
                        _space_label(spaces[c.space_id]) if c.space_id else "Whole property"
                        for c in held
                        if c.space_id is None or c.space_id in spaces
                    }
                ),
                "contracts": [c.reference for c in held],
                "active_contracts": sum(c.status == ContractStatus.ACTIVE for c in held),
                **tally[tenant_id].out(),
            }
        )
    return sorted(out, key=lambda r: str(r["name"]).lower())


def periods(session: Session, property_id: uuid.UUID, tenant_id: uuid.UUID) -> list[dict[str, Any]]:
    """A tenant's financial years at a property, newest first, each with its twelve
    months (April first). The years are those of its invoices and of its contracts up to
    today, so a year with a contract but no invoice still shows, with every month empty."""
    today = business_today()
    years: set[str] = set()
    for start, end in session.execute(
        select(TenantOccupancy.start_date, TenantOccupancy.end_date).where(
            TenantOccupancy.property_id == property_id,
            TenantOccupancy.tenant_id == tenant_id,
            TenantOccupancy.status != ContractStatus.CANCELLED,
        )
    ):
        if start > today:
            continue  # not begun: its years come when it does
        first = int(financial_year(start)[:4])
        for year in range(first, int(financial_year(min(end or today, today))[:4]) + 1):
            years.add(f"{year}-{(year + 1) % 100:02d}")
    placed = _placed(session, [property_id], tenant_id)
    amounts = sums(session, [i for i, _, _ in placed])
    by_month: dict[str, _Tally] = defaultdict(_Tally)
    by_year: dict[str, _Tally] = defaultdict(_Tally)
    for invoice, _, _ in placed:
        day = invoice.period_start or invoice.invoice_date
        years.add(financial_year(day))
        by_month[f"{day:%Y-%m}"].add(amounts[invoice.id], today)
        by_year[financial_year(day)].add(amounts[invoice.id], today)
    out = []
    for fy in sorted(years, reverse=True):
        first = int(fy[:4])
        months = []
        for n, label in enumerate(MONTHS):
            year = first if n < 9 else first + 1
            key = f"{year}-{(n + 3) % 12 + 1:02d}"
            months.append({"month": key, "label": label, **by_month[key].out()})
        out.append({"financial_year": fy, **by_year[fy].out(), "months": months})
    return out


# --- monthly billing ------------------------------------------------------------------------


def billing_month(
    session: Session, actor: AppUser, month: str, property_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    """Expected charges against what was billed, issued and paid, per contract active in
    the month (YYYY-MM). Read only: it never makes or issues an invoice.

    Expected amounts are the contract's monthly rent and maintenance as stored, before GST
    (a part month is not prorated here; the invoice shows what was billed). Rent and
    maintenance are kept apart by each invoice's own lines; an invoice that charges both,
    or neither, is counted as `billed_unclassified` and flagged, never guessed.
    `difference` compares like with like: billed before GST minus expected. `billed`,
    `issued`, `paid` and `outstanding` include GST, as the invoices do. Cancelled invoices
    are left out. Each invoice belongs to one contract, so nothing is counted twice."""
    first, last = month_bounds(month)
    today = business_today()
    statement = select(TenantOccupancy).where(
        TenantOccupancy.status.in_((ContractStatus.ACTIVE, ContractStatus.TERMINATED)),
        TenantOccupancy.start_date <= last,
        or_(TenantOccupancy.end_date.is_(None), TenantOccupancy.end_date >= first),
    )
    if property_id:
        statement = statement.where(TenantOccupancy.property_id == property_id)
    contracts = list(session.scalars(statement.order_by(TenantOccupancy.reference)))
    invoices = list(
        session.scalars(
            filtered(property_id=property_id, month=month).where(
                Invoice.contract_id.in_([c.id for c in contracts]),
                Invoice.status != InvoiceStatus.CANCELLED,
            )
        )
    )
    amounts = sums(session, invoices)
    per: dict[uuid.UUID, list[Invoice]] = defaultdict(list)
    for i in invoices:
        per[i.contract_id].append(i)  # type: ignore[index]
    tenants = dict(
        session.execute(
            select(Tenant.id, func.coalesce(Tenant.company_name, Tenant.name)).where(
                Tenant.id.in_({c.tenant_id for c in contracts})
            )
        )
        .tuples()
        .all()
    )
    props = dict(
        session.execute(
            select(Property.id, Property.name).where(
                Property.id.in_({c.property_id for c in contracts})
            )
        )
        .tuples()
        .all()
    )
    spaces = {
        s.id: s
        for s in session.scalars(
            select(Space).where(Space.id.in_({c.space_id for c in contracts if c.space_id}))
        )
    }
    out = []
    for c in contracts:
        mine = [amounts[i.id] for i in per[c.id]]
        issued = [s for s in mine if s.status == InvoiceStatus.ISSUED]
        rent = [s for s in mine if s.purpose == "LEASE"]
        upkeep = [s for s in mine if s.purpose == "MAINTENANCE"]
        other = [s for s in mine if s.purpose is None]
        late = [s for s in issued if s.overdue(today) is not None]

        def total(items: list[Sums], field: str) -> Decimal:
            return sum((getattr(s, field) for s in items), ZERO)

        expected_rent = c.monthly_rent or ZERO
        expected_upkeep = c.maintenance_charge or ZERO
        space = spaces.get(c.space_id) if c.space_id else None
        out.append(
            {
                "contract_id": c.id,
                "contract": c.reference,
                "tenant_id": c.tenant_id,
                "tenant": tenants.get(c.tenant_id, ""),
                "property_id": c.property_id,
                "property": props.get(c.property_id, ""),
                "space": _space_label(space) if space else None,
                "expected_rent": expected_rent,
                "expected_maintenance": expected_upkeep,
                "billed_rent": total(rent, "taxable"),
                "billed_maintenance": total(upkeep, "taxable"),
                "billed_unclassified": total(other, "taxable"),
                "rent_gst": total(rent, "tax"),
                "maintenance_gst": total(upkeep, "tax"),
                "total_gst": total(mine, "tax"),
                "rent_paid": total([s for s in rent if s.status == InvoiceStatus.ISSUED], "paid"),
                "maintenance_paid": total(
                    [s for s in upkeep if s.status == InvoiceStatus.ISSUED], "paid"
                ),
                "billed": total(mine, "total"),
                "billed_before_gst": total(mine, "taxable"),
                "difference": total(mine, "taxable") - expected_rent - expected_upkeep,
                "drafts": sum(1 for s in mine if s.status == InvoiceStatus.DRAFT),
                "invoice_count": len(mine),
                "issued": total(issued, "total"),
                "paid": total(issued, "paid"),
                "outstanding": sum((s.outstanding for s in issued), ZERO),
                "overdue_count": len(late),
                "overdue_amount": sum((s.outstanding for s in late), ZERO),
                "unclassified": bool(other),
            }
        )
    return out
