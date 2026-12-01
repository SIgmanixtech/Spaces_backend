"""Automatic invoice drafts (owner request of 1 Dec 2026, migration 0028).

Nothing here issues an invoice: an admin checks every draft and issues it. No amount is
invented, and no GST is calculated (D6 stays open); a draft's notes say what to check.

Monthly, one draft per ACTIVE contract for the contract month that includes today:
- Months run from the contract's start date, like the first invoice (15 Nov - 14 Dec).
  A several-seat contract is one draft.
- The amount is the agreed monthly rent, as one Space Fee line. A contract that covers
  only part of the month gets no amount (there is no proration rule); an admin enters it.
- Never twice for the same month: a unique key names the contract and month, also once
  cancelled. A month that another invoice may already charge for (a Space Fee, or no
  lines yet) is skipped and reported.

Booking, one draft per confirmed booking, made in the same transaction:
- Space Fee (rent and additional charges) and Maintenance Fee lines from the booking's
  quote; without a quote there are no lines, so it cannot be issued until one is added.
- Cancelling or moving the booking, or changing its tenant, cancels its draft (a booking
  that is still confirmed gets a new one). An issued invoice is never changed: it is
  reported in the activity log.

A draft opens the tenant's account when there is none yet.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.account import Account
from app.models.booking import Booking
from app.models.enums import BookingStatus, ChargeCategory, ContractStatus, InvoiceStatus
from app.models.invoice import Invoice, InvoiceLine
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.invoice import MonthlyDraftsResult, SkippedContract
from app.services.base import commit, flush, log_activity
from app.services.customer_rentals import add_months
from app.services.occupancy import business_today

logger = logging.getLogger("app.invoices")
CENT = Decimal("0.01")
Line = tuple[ChargeCategory, str, Decimal]


def _log(
    session: Session, actor: AppUser | None, action: str, invoice: Invoice, message: str
) -> None:
    log_activity(
        session,
        actor,
        action=action,
        entity_type="invoices",
        entity_id=invoice.id,
        property_id=None,
        message=message,
    )


def open_account(
    session: Session, actor: AppUser | None, tenant_id: uuid.UUID, why: str
) -> uuid.UUID:
    """The tenant's account, opened now if there is none. Never commits."""
    new_id = session.scalar(
        insert(Account)
        .values(tenant_id=tenant_id, created_by=actor.id if actor else None)
        .on_conflict_do_nothing(index_elements=["tenant_id"])
        .returning(Account.id)
    )
    if new_id is None:
        return session.scalars(select(Account.id).where(Account.tenant_id == tenant_id)).one()
    name = session.scalar(select(Tenant.name).where(Tenant.id == tenant_id))
    log_activity(
        session,
        actor,
        action="opened",
        entity_type="accounts",
        entity_id=new_id,
        property_id=None,
        message=f"Account opened for {name}: {why}",
    )
    return new_id


def _add(
    session: Session, actor: AppUser | None, invoice: Invoice, lines: list[Line], why: str
) -> Invoice:
    invoice.created_by = invoice.updated_by = actor.id if actor else None
    session.add(invoice)
    flush(session)
    session.refresh(invoice, ["reference"])
    for position, (category, description, amount) in enumerate(lines):
        session.add(
            InvoiceLine(
                invoice_id=invoice.id,
                category=category.value,
                description=description[:500],
                amount=amount,
                sort_order=position,
            )
        )
    flush(session)
    _log(session, actor, "created", invoice, f"Invoice {invoice.reference} drafted {why}.")
    return invoice


def release_expenses(session: Session, invoice_id: uuid.UUID) -> None:
    """A cancelled invoice's expenses can be invoiced again."""
    session.execute(
        update(InvoiceLine)
        .where(InvoiceLine.invoice_id == invoice_id, InvoiceLine.expense_id.is_not(None))
        .values(expense_released=True)
    )


# --- bookings ---------------------------------------------------------------------------


def _money(value: object) -> Decimal:
    return Decimal(str(value or 0)).quantize(CENT)


def _booking_lines(booking: Booking, where: str) -> tuple[list[Line], list[str]]:
    quote = booking.quote
    if not quote or booking.quoted_total is None:
        return [], ["No price was recorded for this booking. Add the agreed amount."]
    lines = [
        (category, f"{label}: {where}", _money(quote.get(key)))
        for category, label, key in (
            (ChargeCategory.SPACE_FEE, "Space Fee", "rent"),
            (ChargeCategory.SPACE_FEE, "Additional charges", "additional_charges"),
            (ChargeCategory.MAINTENANCE_FEE, "Maintenance Fee", "maintenance"),
        )
        if _money(quote.get(key)) > 0
    ]
    checks: list[str] = []
    currency, tax = booking.quoted_currency or "INR", _money(quote.get("tax"))
    total = sum((line[2] for line in lines), Decimal(0))
    if tax > 0 and quote.get("tax_included"):
        checks.append(f"These amounts already include {currency} {tax} tax.")
    elif tax > 0:
        checks.append(
            f"The customer was quoted {currency} {booking.quoted_total}, which adds "
            f"{currency} {tax} tax. That tax is NOT on this draft."
        )
        total += tax
    if total != _money(booking.quoted_total):
        checks.append(
            f"The lines do not match the quoted total of {currency} {booking.quoted_total}."
        )
    return lines, checks


def _live_booking_invoice(session: Session, booking_id: uuid.UUID) -> Invoice | None:
    return session.scalar(
        select(Invoice)
        .where(Invoice.booking_id == booking_id, Invoice.status != InvoiceStatus.CANCELLED)
        .with_for_update()
    )


def draft_for_booking(session: Session, actor: AppUser | None, booking: Booking) -> Invoice | None:
    """The draft for a confirmed booking, made once. Never commits."""
    if booking.status != BookingStatus.CONFIRMED or booking.tenant_id is None:
        return None
    existing = _live_booking_invoice(session, booking.id)
    if existing is not None:
        return existing
    zone = ZoneInfo(get_settings().business_timezone)
    start, end = booking.start_at.astimezone(zone), booking.end_at.astimezone(zone)
    space = session.scalar(select(Space.name).where(Space.id == booking.space_id))
    until = f"{end:%H:%M}" if end.date() == start.date() else f"{end:%d %b %Y, %H:%M}"
    lines, checks = _booking_lines(booking, f"{space}, {start:%d %b %Y, %H:%M} to {until}")
    invoice = Invoice(
        account_id=open_account(
            session, actor, booking.tenant_id, f"booking {booking.reference} was confirmed."
        ),
        booking_id=booking.id,
        invoice_date=business_today(),
        period_start=start.date(),
        # A booking that ends at midnight does not use the next day.
        period_end=(end - timedelta(microseconds=1)).date(),
        currency=booking.quoted_currency or "INR",
        notes=" ".join(
            [f"Made automatically for booking {booking.reference}. Check it, then issue.", *checks]
        ),
    )
    return _add(session, actor, invoice, lines, f"for booking {booking.reference}")


def booking_changed(session: Session, actor: AppUser | None, booking: Booking, what: str) -> None:
    """The booking was cancelled, moved or given another tenant (``what``): cancel its
    draft, and make a new one if it is still confirmed. Never commits."""
    invoice = _live_booking_invoice(session, booking.id)
    if invoice is not None and invoice.status == InvoiceStatus.ISSUED:
        _log(
            session,
            actor,
            "needs_review",
            invoice,
            f"Booking {booking.reference} was {what} after invoice {invoice.reference} was "
            "issued. The invoice was not changed: check it.",
        )
        return
    if invoice is not None:
        now = datetime.now(UTC)
        reason = f"Booking {booking.reference} was {what}."
        invoice.status = InvoiceStatus.CANCELLED.value
        invoice.issued_at = now  # every invoice that is not a draft has it; issued_by stays empty
        invoice.cancelled_at = now
        invoice.cancel_reason = reason
        release_expenses(session, invoice.id)
        flush(session)
        _log(
            session,
            actor,
            "cancelled",
            invoice,
            f"Draft invoice {invoice.reference} cancelled. {reason}",
        )
    draft_for_booking(session, actor, booking)


# --- monthly ----------------------------------------------------------------------------


def contract_month(anchor: date, on: date) -> tuple[date, date]:
    """The month, counted from ``anchor``, that includes ``on`` (both days inclusive)."""
    n = (on.year - anchor.year) * 12 + on.month - anchor.month
    if add_months(anchor, n) > on:
        n -= 1
    return add_months(anchor, n), add_months(anchor, n + 1) - timedelta(days=1)


def last_maintenance(
    session: Session, contract_ids: list[uuid.UUID], before: date, currency: str
) -> tuple[str, Decimal] | None:
    """The maintenance on the contract's latest earlier invoice: (reference, amount)."""
    day = func.coalesce(Invoice.period_start, Invoice.invoice_date)
    previous = session.scalar(
        select(Invoice)
        .where(
            Invoice.contract_id.in_(contract_ids),
            Invoice.status != InvoiceStatus.CANCELLED,
            Invoice.currency == currency,
            day < before,
        )
        .order_by(day.desc(), Invoice.created_at.desc())
        .limit(1)
    )
    if previous is None:
        return None
    amount = session.scalar(
        select(func.sum(InvoiceLine.amount)).where(
            InvoiceLine.invoice_id == previous.id,
            InvoiceLine.category == ChargeCategory.MAINTENANCE_FEE,
        )
    )
    return (previous.reference, amount) if amount else None


def _may_charge(
    session: Session,
    account_id: uuid.UUID,
    contract_ids: list[uuid.UUID],
    start: date,
    end: date,
) -> Invoice | None:
    """Another invoice that may already charge this contract for part of these dates. One
    without a period counts on its date; one without a contract may be for any of them."""
    first = func.coalesce(Invoice.period_start, Invoice.invoice_date)
    last = func.coalesce(Invoice.period_end, Invoice.period_start, Invoice.invoice_date)
    has_line = exists().where(InvoiceLine.invoice_id == Invoice.id)
    return session.scalar(
        select(Invoice)
        .where(
            Invoice.account_id == account_id,
            Invoice.status != InvoiceStatus.CANCELLED,
            Invoice.booking_id.is_(None),
            or_(Invoice.contract_id.in_(contract_ids), Invoice.contract_id.is_(None)),
            first <= end,
            last >= start,
            or_(has_line.where(InvoiceLine.category == ChargeCategory.SPACE_FEE), ~has_line),
        )
        .order_by(Invoice.created_at)
        .limit(1)
    )


class MonthlyDrafts:
    def __init__(self, session: Session, actor: AppUser | None = None) -> None:
        self.session = session
        self.actor = actor

    def run(self, on: date | None = None) -> MonthlyDraftsResult:
        """Make the drafts that are missing for the current contract months. Safe to repeat
        and to run at the same time. Each contract is saved on its own, so a problem with
        one never stops the others."""
        on = on or business_today()
        result = MonthlyDraftsResult(created=[], already_drafted=0, skipped=[])
        group = func.coalesce(TenantOccupancy.group_id, TenantOccupancy.id)
        keys = list(
            self.session.scalars(
                select(group)
                .where(
                    TenantOccupancy.status == ContractStatus.ACTIVE,
                    TenantOccupancy.start_date <= on,
                    or_(TenantOccupancy.end_date.is_(None), TenantOccupancy.end_date >= on),
                )
                .group_by(group)
                .order_by(func.min(TenantOccupancy.reference))
            )
        )
        self.session.rollback()  # nothing was changed: end the read before locking rows
        for key in keys:
            try:
                self._contract(key, on, result)
                commit(self.session)
            except (SQLAlchemyError, AppError):
                self.session.rollback()
                logger.exception("Monthly draft failed for contract or group %s", key)
                reference = self.session.scalar(
                    select(func.min(TenantOccupancy.reference)).where(group == key)
                )
                self.session.rollback()
                result.skipped.append(
                    SkippedContract(
                        contract_reference=reference or str(key),
                        tenant_name="",
                        reason="It could not be drafted because of an error. Try again.",
                    )
                )
        return result

    def _contract(self, key: uuid.UUID, on: date, result: MonthlyDraftsResult) -> None:
        # Locked and read again: two runs take turns, and see what the first one made.
        rows = list(
            self.session.scalars(
                select(TenantOccupancy)
                .where(func.coalesce(TenantOccupancy.group_id, TenantOccupancy.id) == key)
                .order_by(TenantOccupancy.reference)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        agreed = [c for c in rows if c.status in (ContractStatus.ACTIVE, ContractStatus.TERMINATED)]
        if not agreed:
            return
        start, end = contract_month(min(c.start_date for c in agreed), on)
        members = [
            c
            for c in rows
            if c.status == ContractStatus.ACTIVE
            and c.start_date <= end
            and (c.end_date is None or c.end_date >= start)
        ]
        if not any(
            c.start_date <= on and (c.end_date is None or c.end_date >= on) for c in members
        ):
            return  # ended, or changed, since the list was read
        first = members[0]

        def skip(reason: str) -> None:
            tenant = self.session.scalar(select(Tenant.name).where(Tenant.id == first.tenant_id))
            result.skipped.append(
                SkippedContract(
                    contract_reference=first.reference, tenant_name=tenant or "", reason=reason
                )
            )

        auto_key = f"MONTHLY:{key}:{start.isoformat()}"
        made = self.session.scalar(select(Invoice).where(Invoice.auto_key == auto_key))
        if made is not None:
            if made.status == InvoiceStatus.CANCELLED:
                skip(
                    f"{made.reference} for this month was cancelled, so it is not drafted "
                    "again. Use New invoice if it is still needed."
                )
            else:
                result.already_drafted += 1
            return
        rents = [c.monthly_rent for c in members if c.monthly_rent is not None]
        total = sum(rents, Decimal(0))
        if len(rents) != len(members) or total <= 0:
            return skip("It has no agreed monthly rent.")
        if len({c.currency for c in members}) > 1:
            return skip("Its seats use different currencies.")
        account_id = open_account(
            self.session, self.actor, first.tenant_id, f"contract {first.reference} is active."
        )
        ids = [c.id for c in rows]
        other = _may_charge(self.session, account_id, ids, start, end)
        if other is not None:
            return skip(
                f"{other.reference} may already charge for {start:%d %b %Y} to {end:%d %b %Y}."
            )

        notes = [
            f"Made automatically for contract {first.reference}. Check it, then issue.",
            "The amount is the contract's agreed monthly rent. Check whether that already "
            "includes maintenance or GST.",
        ]
        whole = all(
            c.start_date <= start and (c.end_date is None or c.end_date >= end) for c in members
        )
        lines: list[Line] = []
        if whole:
            what = f"Space Fee, contract {first.reference}"
            if len(members) > 1:
                what += f" ({len(members)} spaces)"
            lines.append(
                (ChargeCategory.SPACE_FEE, f"{what}, {start:%d %b %Y} to {end:%d %b %Y}", total)
            )
        else:
            notes[1] = (
                "The contract covers only part of this month, and there is no rule for part "
                f"months, so no amount was added. The full monthly rent is {first.currency} "
                f"{total}. Enter the agreed amount."
            )
        maintenance = last_maintenance(self.session, ids, start, first.currency)
        if maintenance is not None:
            notes.append(
                f"{maintenance[0]} also charged {first.currency} {maintenance[1]} for "
                "maintenance. It is not on this draft: add the suggestion if it applies."
            )
        today = business_today()
        due = None
        if first.payment_due_day is not None:
            due = start.replace(day=first.payment_due_day)
            if due < start:
                due = add_months(due, 1)
            if due < today:
                due = None
                notes.append("This month's agreed due date has passed. Enter a due date.")
        invoice = Invoice(
            account_id=account_id,
            contract_id=first.id,
            auto_key=auto_key,
            invoice_date=today,
            due_date=due,
            period_start=start,
            period_end=end,
            currency=first.currency,
            notes=" ".join(notes),
        )
        _add(
            self.session,
            self.actor,
            invoice,
            lines,
            f"automatically for contract {first.reference}, {start:%d %b %Y} to {end:%d %b %Y}",
        )
        result.created.append(invoice.reference)


def run_monthly_drafts() -> MonthlyDraftsResult:
    """One run in its own session, for the app's timer and the command line."""
    from app.db.session import get_session_factory

    with get_session_factory()() as session:
        return MonthlyDrafts(session).run()
