"""Automatic invoice drafts (owner request of 1 Dec 2026, migration 0028).

Nothing here issues an invoice: an admin checks every draft and issues it. No amount is
invented; a draft's notes say what to check. A contract's drafts take the GST recorded on
the contract (invoice_tax.py), never any other.

Monthly, for each ACTIVE contract and the billing period that includes today: one draft for
the lease and, when the contract has a maintenance charge, another for maintenance (owner
request of 1 Dec 2026). They are separate invoices, each with its own number:
- Months run from the contract's start date, like the first invoice (15 Nov - 14 Dec).
  A quarterly, half-yearly or yearly contract has periods of 3, 6 or 12 of them. The
  seats of a several-seat contract are billed together.
- The amount is the agreed monthly amount times the months in the period, as one Space
  Fee or Maintenance Fee line. A contract that covers only part of the period gets no
  amount (there is no proration rule); an admin enters it.
- Never twice for the same period: a unique key names the contract, the period's start and
  which of the two it is, also once cancelled. A period that another invoice may already
  charge the same fee for (or one with no lines yet) is skipped and reported.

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
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import AppError
from app.models.account import Account
from app.models.booking import Booking
from app.models.enums import (
    BookingStatus,
    ChargeCategory,
    ContractStatus,
    ContractType,
    InvoiceStatus,
    TaxTreatment,
)
from app.models.invoice import Invoice, InvoiceLine
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.invoice import MonthlyDraftsResult, SkippedContract
from app.services.base import commit, flush, log_activity
from app.services.customer_rentals import add_months
from app.services.invoice_tax import contract_gst, has_gst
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


def account_of(session: Session, tenant_id: uuid.UUID) -> uuid.UUID | None:
    """The tenant's account, if it has one. Never opens one."""
    return session.scalar(select(Account.id).where(Account.tenant_id == tenant_id))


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


# Months in a billing period. Amounts on contracts are always per month.
PERIOD_MONTHS = {None: 1, "MONTHLY": 1, "QUARTERLY": 3, "HALF_YEARLY": 6, "YEARLY": 12}


@dataclass(frozen=True)
class Kind:
    """One of a contract's two invoices. The lease keeps the key drafts had before there
    were two, so a month already drafted is never drafted again."""

    key: str
    category: ChargeCategory
    label: str


LEASE = Kind("MONTHLY", ChargeCategory.SPACE_FEE, "Space Fee")
MAINTENANCE = Kind("MAINT", ChargeCategory.MAINTENANCE_FEE, "Maintenance Fee")


def describe(kind: Kind, contract_type: str | None, space_types: Sequence[str]) -> str:
    """As on the owner's samples: "Lease Services - Private Office", "Maintenance Charges"."""
    if kind is MAINTENANCE:
        return "Maintenance Charges"
    coworking = contract_type == ContractType.COWORKING_LICENCE
    names = dict.fromkeys(t.replace("_", " ").title() for t in space_types)
    return " - ".join(
        ["Coworking Services" if coworking else "Lease Services", *filter(None, [", ".join(names)])]
    )


def charge_description(session: Session, kind: Kind, members: Sequence[TenantOccupancy]) -> str:
    """The wording on this contract's last issued invoice for the same fee, so a change made
    once is kept. Wording with a number in it (a date, a reference) is never reused."""
    previous = session.scalars(
        select(InvoiceLine.description)
        .join(Invoice, Invoice.id == InvoiceLine.invoice_id)
        .where(
            Invoice.contract_id.in_([m.id for m in members]),
            Invoice.status == InvoiceStatus.ISSUED,
            InvoiceLine.category == kind.category.value,
        )
        .order_by(Invoice.issued_at.desc(), InvoiceLine.sort_order)
        .limit(1)
    ).first()
    if previous and not re.search(r"[0-9]", previous):
        return previous
    spaces = session.execute(
        select(Space.space_type, Space.contract_type)
        .where(Space.id.in_({m.space_id for m in members if m.space_id}))
        .order_by(Space.name)
    ).all()
    own = next((m.contract_type for m in members if m.contract_type), None)
    of_space = next((t for _, t in spaces if t), None)
    return describe(kind, own or of_space, [t for t, _ in spaces])


def agreed_due_date(start: date, due_day: int | None) -> date | None:
    """The contract's payment day in this period, unless it has already passed."""
    if due_day is None:
        return None
    due = start.replace(day=due_day)
    if due < start:
        due = add_months(due, 1)
    return due if due >= business_today() else None


def contract_month(anchor: date, on: date, months: int = 1) -> tuple[date, date]:
    """The period of ``months`` months, counted from ``anchor``, that includes ``on`` (both
    days inclusive)."""
    n = (on.year - anchor.year) * 12 + on.month - anchor.month
    if add_months(anchor, n) > on:
        n -= 1
    n -= n % months
    return add_months(anchor, n), add_months(anchor, n + months) - timedelta(days=1)


def agreed_maintenance(members: Sequence[TenantOccupancy]) -> Decimal:
    """Per month, for every seat together; 0 when none is agreed."""
    return sum((m.maintenance_charge for m in members if m.maintenance_charge), Decimal(0))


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
    kind: Kind,
) -> Invoice | None:
    """Another invoice that may already charge this contract this fee for part of these
    dates. One without a period counts on its date; one without a contract may be for any
    of them; one with no lines yet may become either kind, unless it is the automatic
    draft of the other kind."""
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
            or_(
                has_line.where(InvoiceLine.category == kind.category),
                and_(
                    ~has_line,
                    or_(
                        Invoice.auto_key.is_(None),
                        Invoice.auto_key.startswith(f"{kind.key}:"),
                    ),
                ),
            ),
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
        period = contract_period(self.session, key, on, lock=True)
        if period is None:
            return
        if not any(
            c.start_date <= on and (c.end_date is None or c.end_date >= on) for c in period.members
        ):
            return  # ended, or changed, since the list was read
        first = period.members[0]

        def skip(reason: str) -> None:
            tenant = self.session.scalar(select(Tenant.name).where(Tenant.id == first.tenant_id))
            result.skipped.append(
                SkippedContract(
                    contract_reference=first.reference, tenant_name=tenant or "", reason=reason
                )
            )

        for kind in (LEASE, MAINTENANCE):
            if kind is MAINTENANCE and agreed_maintenance(period.members) <= 0:
                continue  # none agreed
            reason = self._draft(kind, period, result)
            if reason:
                skip(f"{kind.label}: {reason}")

    def _draft(self, kind: Kind, period: ContractPeriod, result: MonthlyDraftsResult) -> str | None:
        """One of the contract's drafts, or why it was not made."""
        made = self.session.scalar(select(Invoice).where(Invoice.auto_key == period.auto_key(kind)))
        if made is not None:
            if made.status != InvoiceStatus.CANCELLED:
                result.already_drafted += 1
                return None
            return (
                f"{made.reference} for {period.dates} was cancelled, so it is not drafted "
                "again. Use New invoice if it is still needed."
            )
        first = period.members[0]
        plan = plan_draft(self.session, kind, period, account_of(self.session, first.tenant_id))
        if isinstance(plan, str):
            return plan
        plan.notes.insert(
            0, f"Made automatically for contract {first.reference}. Check it, then issue."
        )
        invoice = save_plan(
            self.session,
            self.actor,
            plan,
            business_today(),
            f"automatically for contract {first.reference}, {kind.label}, {period.dates}",
        )
        result.created.append(invoice.reference)
        return None


@dataclass
class ContractPeriod:
    """A contract (or seat group) and one of its billing periods."""

    key: uuid.UUID
    rows: list[TenantOccupancy]
    members: list[TenantOccupancy]
    start: date
    end: date
    months: int

    @property
    def dates(self) -> str:
        return f"{self.start:%d %b %Y} to {self.end:%d %b %Y}"

    def auto_key(self, kind: Kind) -> str:
        """Unique even once cancelled: a period's fee is drafted once, automatically or by
        hand."""
        return f"{kind.key}:{self.key}:{self.start.isoformat()}"


def contract_period(
    session: Session, key: uuid.UUID, on: date, *, lock: bool = False
) -> ContractPeriod | None:
    """The billing period of the contract (or seat group ``key``) that includes ``on``, with
    the active seats in it; None when none is active then. Periods run from the first
    start date, 1, 3, 6 or 12 months long as the contract's billing frequency says."""
    query = (
        select(TenantOccupancy)
        .where(func.coalesce(TenantOccupancy.group_id, TenantOccupancy.id) == key)
        .order_by(TenantOccupancy.reference)
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    rows = list(session.scalars(query))
    agreed = [c for c in rows if c.status in (ContractStatus.ACTIVE, ContractStatus.TERMINATED)]
    if not agreed:
        return None
    # Every seat has the same frequency; an active one has the current one.
    current = next((c for c in agreed if c.status == ContractStatus.ACTIVE), agreed[0])
    months = PERIOD_MONTHS[current.billing_frequency]
    start, end = contract_month(min(c.start_date for c in agreed), on, months)
    members = [
        c
        for c in rows
        if c.status == ContractStatus.ACTIVE
        and c.start_date <= end
        and (c.end_date is None or c.end_date >= start)
    ]
    if not members:
        return None
    return ContractPeriod(key, rows, members, start, end, months)


def escalations(contract: TenantOccupancy, day: date) -> int:
    """How many times the contract's rent has escalated by ``day``: once every interval,
    counted from its start date. 0 without an agreed escalation."""
    interval = contract.escalation_interval_months
    if contract.escalation_percent is None or not interval or day < contract.start_date:
        return 0
    start = contract.start_date
    months = (day.year - start.year) * 12 + day.month - start.month
    if add_months(start, months) > day:
        months -= 1
    return months // interval


def escalated(amount: Decimal, percent: Decimal, times: int) -> Decimal:
    """``amount`` raised by ``percent`` ``times`` times, each on the amount before it
    (compounding), rounded to the paisa each time as a rent schedule would print it."""
    for _ in range(times):
        amount = (amount * (100 + percent) / 100).quantize(CENT, ROUND_HALF_UP)
    return amount


@dataclass(frozen=True)
class AgreedRent:
    monthly: Decimal | None  # per month for every seat together; None: a seat has no rent
    notes: list[str]
    escalates_on: date | None  # an escalation that takes effect inside the period


def agreed_rent(members: Sequence[TenantOccupancy], start: date, end: date) -> AgreedRent:
    """The agreed monthly rent for the period, with each seat's recorded escalation."""
    if any(m.monthly_rent is None for m in members):
        return AgreedRent(None, [], None)
    total, notes, inside = Decimal(0), [], None
    for m in members:
        times = escalations(m, start)
        rent = escalated(m.monthly_rent, m.escalation_percent or Decimal(0), times)  # type: ignore[arg-type]
        total += rent
        if times:
            notes.append(
                f"{m.reference}: rent {m.currency} {m.monthly_rent} escalated {times} time(s) by "
                f"{m.escalation_percent}% (every {m.escalation_interval_months} months from "
                f"{m.start_date:%d %b %Y}), now {m.currency} {rent} a month."
            )
        if escalations(m, end) != times:
            day = add_months(m.start_date, (times + 1) * m.escalation_interval_months)  # type: ignore[operator]
            inside = min(inside, day) if inside else day
    return AgreedRent(total, notes, inside)


@dataclass
class DraftPlan:
    """What a contract's draft for one fee and period would be: worked out the same way for
    the automatic drafts and for an admin's generated invoice. Nothing is saved."""

    kind: Kind
    period: ContractPeriod
    monthly: Decimal
    lines: list[Line]
    notes: list[str]
    gst_treatment: str | None
    gst_rate: Decimal | None
    due_date: date | None

    @property
    def amount(self) -> Decimal | None:
        return sum((x[2] for x in self.lines), Decimal(0)) if self.lines else None


def plan_draft(
    session: Session, kind: Kind, period: ContractPeriod, account_id: uuid.UUID | None
) -> DraftPlan | str:
    """The draft for ``kind`` in ``period``, or why there can be none. ``account_id`` is the
    tenant's account, to find another invoice that may already charge the period (None:
    the tenant has no account, so there is none)."""
    members, start, end, months = period.members, period.start, period.end, period.months
    first = members[0]
    dates = period.dates
    rent = agreed_rent(members, start, end)
    monthly = (rent.monthly or Decimal(0)) if kind is LEASE else agreed_maintenance(members)
    if kind is LEASE and monthly <= 0:
        return "it has no agreed monthly rent."
    if kind is MAINTENANCE and monthly <= 0:
        return "it has no agreed maintenance charge."
    if len({c.currency for c in members}) > 1:
        return "its seats use different currencies."
    if account_id is not None:
        ids = [c.id for c in period.rows]
        other = _may_charge(session, account_id, ids, start, end, kind)
        if other is not None:
            return f"{other.reference} may already charge for {dates}."

    amount = monthly * months
    times = f" ({months} months at {first.currency} {monthly})" if months > 1 else ""
    notes: list[str] = []
    whole = all(
        c.start_date <= start and (c.end_date is None or c.end_date >= end) for c in members
    )
    lines: list[Line] = []
    if kind is LEASE and rent.escalates_on is not None:
        notes.append(
            f"The rent escalates on {rent.escalates_on:%d %b %Y}, inside this period, and there "
            "is no rule for splitting it, so no amount was added. Enter the agreed amount."
        )
    elif whole:
        what = charge_description(session, kind, members)
        lines.append((kind.category, what, amount))
        seats = f", {len(members)} spaces together" if len(members) > 1 else ""
        notes.append(f"The amount is the contract's agreed amount for {dates}{times}{seats}.")
    else:
        span = "month" if months == 1 else f"{months}-month period"
        notes.append(
            f"The contract covers only part of this {span}, and there is no rule for "
            f"that, so no amount was added. The full amount is {first.currency} {amount}. "
            "Enter the agreed amount."
        )
    if kind is LEASE:
        notes += rent.notes
    maintenance = agreed_maintenance(members)
    if kind is MAINTENANCE:
        notes.append("The rent has its own invoice.")
    elif maintenance > 0:
        notes.append("Maintenance has its own invoice. Check the rent does not include it.")
    else:
        notes.append("Check whether the rent already includes maintenance.")
        last = last_maintenance(session, [c.id for c in period.rows], start, first.currency)
        if last is not None:
            notes.append(
                f"{last[0]} also charged {first.currency} {last[1]} for maintenance, but "
                "the contract has no maintenance charge. Add one, or add the suggestion if "
                "it applies."
            )
    treatment, rate = contract_gst(first)
    if has_gst(treatment):
        how = "includes" if treatment == TaxTreatment.INCLUDED else "adds"
        notes.append(f"As on the contract, this {how} {rate}% GST, shown as CGST and SGST.")
    elif treatment is None:
        notes.append("The contract does not say whether GST applies, so there is none here.")
    due = agreed_due_date(start, first.payment_due_day)
    if first.payment_due_day is not None and due is None:
        notes.append("This period's agreed due date has passed. Enter a due date.")
    return DraftPlan(kind, period, monthly, lines, notes, treatment, rate, due)


def save_plan(
    session: Session,
    actor: AppUser | None,
    plan: DraftPlan,
    invoice_date: date,
    why: str,
    issuer_profile_id: uuid.UUID | None = None,
    by_admin: bool = False,
) -> Invoice:
    """The plan as a draft, opening the tenant's account if needed. Never commits, never
    issues."""
    period, first = plan.period, plan.period.members[0]
    account_id = open_account(
        session, actor, first.tenant_id, f"contract {first.reference} is active."
    )
    invoice = Invoice(
        account_id=account_id,
        contract_id=first.id,
        auto_key=period.auto_key(plan.kind),
        invoice_date=invoice_date,
        due_date=plan.due_date if plan.due_date and plan.due_date >= invoice_date else None,
        period_start=period.start,
        period_end=period.end,
        currency=first.currency,
        gst_treatment=plan.gst_treatment,
        gst_rate=plan.gst_rate,
        issuer_profile_id=issuer_profile_id,
        generated_by_admin=by_admin,
        notes=" ".join(plan.notes),
    )
    return _add(session, actor, invoice, plan.lines, why)


def run_monthly_drafts() -> MonthlyDraftsResult:
    """One run in its own session, for the app's timer and the command line."""
    from app.db.session import get_session_factory

    with get_session_factory()() as session:
        return MonthlyDrafts(session).run()
