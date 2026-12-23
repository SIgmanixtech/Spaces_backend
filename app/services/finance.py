"""My Accounts' money figures (22 Dec 2026, UI/UX redesign phase 6).

Every figure is worked out from the records themselves, and each can be traced back to them:

* Billed: issued invoices (cancelled ones count for nothing), dated by invoice date. An
  invoice's total is worked out from its lines, as everywhere else (invoice_totals).
* Paid: live allocations of VERIFIED payments to those invoices, dated by the payment date.
  Recorded payments are shown apart as awaiting verification and are not counted.
* Opening balance = billed before the period - paid before it. Closing balance (what is
  outstanding at the end) = opening + billed in the period - paid in it.
* Advance: VERIFIED payments with purpose ADVANCE. Utilised = their live allocations to
  invoices; remaining = received - utilised. Money paid for invoices but not allocated yet
  is shown apart ("received, not yet applied").
* Security deposit: VERIFIED payments with purpose SECURITY_DEPOSIT. Refunded and retained
  come from deposit adjustments; refundable = received - refunded - retained. A deposit never
  pays an invoice and is never part of the balance. The amount agreed in active contracts is
  shown beside it.

Nothing here changes a record except `adjust_deposit`, which adds a deposit adjustment.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.account import Account
from app.models.booking import Booking
from app.models.company import CompanyProfile
from app.models.enums import (
    ContractStatus,
    DepositAdjustmentKind,
    InvoiceStatus,
    PaymentPurpose,
    PaymentStatus,
)
from app.models.invoice import DepositAdjustment, Invoice, InvoiceLine, Payment, PaymentAllocation
from app.models.property import Property
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.common import ListQuery
from app.schemas.finance import (
    DepositAdjustmentRead,
    DepositRow,
    FinanceSummary,
    TenantBalance,
    TransactionRow,
)
from app.services.base import commit, log_activity, page_of
from app.services.invoice_tax import invoice_totals
from app.services.occupancy import business_today

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class Scope:
    """Which records a figure covers. Every filter is optional."""

    company_profile_id: uuid.UUID | None = None
    property_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    contract_id: uuid.UUID | None = None
    date_from: date | None = None
    date_to: date | None = None

    def check(self) -> None:
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise BadRequestError("The start date must be on or before the end date.")


class FinanceService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- scoping ----------------------------------------------------------------------------

    def _invoices(self, scope: Scope) -> Select[Any]:
        """Issued invoices in scope (any date)."""
        statement = (
            select(Invoice)
            .join(Account, Account.id == Invoice.account_id)
            .outerjoin(TenantOccupancy, TenantOccupancy.id == Invoice.contract_id)
            .outerjoin(Booking, Booking.id == Invoice.booking_id)
            .where(Invoice.status == InvoiceStatus.ISSUED)
        )
        if scope.company_profile_id:
            statement = statement.where(Invoice.issuer_profile_id == scope.company_profile_id)
        if scope.property_id:
            statement = statement.where(
                or_(
                    TenantOccupancy.property_id == scope.property_id,
                    Booking.property_id == scope.property_id,
                )
            )
        if scope.tenant_id:
            statement = statement.where(Account.tenant_id == scope.tenant_id)
        if scope.contract_id:
            statement = statement.where(Invoice.contract_id == scope.contract_id)
        return statement

    def _held(self, scope: Scope, purpose: PaymentPurpose) -> Select[Any]:
        """Advance or deposit payments in scope (any status, any date)."""
        statement = (
            select(Payment)
            .join(Account, Account.id == Payment.account_id)
            .outerjoin(TenantOccupancy, TenantOccupancy.id == Payment.contract_id)
            .where(Payment.purpose == purpose)
        )
        if scope.company_profile_id:
            statement = statement.where(Payment.company_profile_id == scope.company_profile_id)
        if scope.property_id:
            statement = statement.where(TenantOccupancy.property_id == scope.property_id)
        if scope.tenant_id:
            statement = statement.where(Account.tenant_id == scope.tenant_id)
        if scope.contract_id:
            statement = statement.where(Payment.contract_id == scope.contract_id)
        return statement

    def _totals(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
        amounts: dict[tuple, list[Decimal]] = defaultdict(list)
        if ids:
            for invoice_id, treatment, rate, amount in self.session.execute(
                select(Invoice.id, Invoice.gst_treatment, Invoice.gst_rate, InvoiceLine.amount)
                .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
                .where(Invoice.id.in_(ids))
            ):
                amounts[(invoice_id, treatment, rate)].append(amount)
        totals: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        for (invoice_id, treatment, rate), lines in amounts.items():
            totals[invoice_id] = invoice_totals(lines, treatment, rate).total
        return totals

    def _allocations(
        self, invoice_ids: list[uuid.UUID]
    ) -> list[tuple[uuid.UUID, str, date, Decimal]]:
        """(invoice, payment status, payment date, amount) of live allocations."""
        if not invoice_ids:
            return []
        return [
            (r[0], r[1], r[2], r[3])
            for r in self.session.execute(
                select(
                    PaymentAllocation.invoice_id,
                    Payment.status,
                    Payment.paid_on,
                    PaymentAllocation.amount,
                )
                .join(Payment, Payment.id == PaymentAllocation.payment_id)
                .where(
                    PaymentAllocation.invoice_id.in_(invoice_ids),
                    PaymentAllocation.removed_at.is_(None),
                )
            )
        ]

    def _adjustments(self, payment_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, Decimal]]:
        out: dict[uuid.UUID, dict[str, Decimal]] = defaultdict(
            lambda: {DepositAdjustmentKind.REFUNDED: ZERO, DepositAdjustmentKind.RETAINED: ZERO}
        )
        if payment_ids:
            for payment_id, kind, amount in self.session.execute(
                select(
                    DepositAdjustment.payment_id,
                    DepositAdjustment.kind,
                    func.sum(DepositAdjustment.amount),
                )
                .where(DepositAdjustment.payment_id.in_(payment_ids))
                .group_by(DepositAdjustment.payment_id, DepositAdjustment.kind)
            ):
                out[payment_id][kind] += amount
        return out

    def _used(self, payment_ids: list[uuid.UUID]) -> dict[uuid.UUID, Decimal]:
        """Live allocations of each payment (an advance's utilised amount)."""
        if not payment_ids:
            return {}
        return dict(
            self.session.execute(
                select(PaymentAllocation.payment_id, func.sum(PaymentAllocation.amount))
                .where(
                    PaymentAllocation.payment_id.in_(payment_ids),
                    PaymentAllocation.removed_at.is_(None),
                )
                .group_by(PaymentAllocation.payment_id)
            ).all()
        )

    # --- the summary --------------------------------------------------------------------------

    def summary(self, scope: Scope) -> FinanceSummary:
        scope.check()
        start, end = scope.date_from, scope.date_to
        invoices = list(self.session.scalars(self._invoices(scope)))
        totals = self._totals([i.id for i in invoices])
        inside = [
            i
            for i in invoices
            if (not start or i.invoice_date >= start) and (not end or i.invoice_date <= end)
        ]
        before = [i for i in invoices if start and i.invoice_date < start]
        billed_before = sum((totals[i.id] for i in before), ZERO)
        billed = sum((totals[i.id] for i in inside), ZERO)
        paid_before = paid = waiting = ZERO
        paid_by_invoice: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        payments_counted = 0
        for invoice_id, status, paid_on, amount in self._allocations([i.id for i in invoices]):
            if end and paid_on > end:
                continue
            if status == PaymentStatus.RECORDED:
                waiting += amount
                continue
            if status != PaymentStatus.VERIFIED:
                continue
            paid_by_invoice[invoice_id] += amount
            payments_counted += 1
            if start and paid_on < start:
                paid_before += amount
            else:
                paid += amount
        opening = billed_before - paid_before
        closing = opening + billed - paid
        upto = [i for i in invoices if not end or i.invoice_date <= end]
        open_invoices = sum(1 for i in upto if paid_by_invoice[i.id] < totals[i.id])

        advances = [
            p
            for p in self.session.scalars(self._held(scope, PaymentPurpose.ADVANCE))
            if p.status == PaymentStatus.VERIFIED and (not end or p.paid_on <= end)
        ]
        used = self._used([p.id for p in advances])
        advance_received = sum((p.amount for p in advances), ZERO)
        advance_used = sum((used.get(p.id, ZERO) for p in advances), ZERO)

        deposits = [
            p
            for p in self.session.scalars(self._held(scope, PaymentPurpose.SECURITY_DEPOSIT))
            if p.status == PaymentStatus.VERIFIED and (not end or p.paid_on <= end)
        ]
        adjusted = self._adjustments([p.id for p in deposits])
        deposit_received = sum((p.amount for p in deposits), ZERO)
        refunded = sum((adjusted[p.id][DepositAdjustmentKind.REFUNDED] for p in deposits), ZERO)
        retained = sum((adjusted[p.id][DepositAdjustmentKind.RETAINED] for p in deposits), ZERO)

        agreed = self.session.execute(
            self._agreed_deposits(scope).with_only_columns(
                func.coalesce(func.sum(TenantOccupancy.security_deposit), ZERO)
            )
        ).scalar_one()
        return FinanceSummary(
            currency="INR",
            date_from=start,
            date_to=end,
            opening_balance=opening,
            billed=billed,
            paid=paid,
            closing_balance=closing,
            outstanding=closing,
            awaiting_verification=waiting,
            invoices_counted=len(inside),
            payments_counted=payments_counted,
            open_invoices=open_invoices,
            advance_received=advance_received,
            advance_utilised=advance_used,
            advance_remaining=advance_received - advance_used,
            deposit_agreed=agreed,
            deposit_received=deposit_received,
            deposit_refunded=refunded,
            deposit_retained=retained,
            deposit_refundable=deposit_received - refunded - retained,
        )

    def balances(self, scope: Scope, query: ListQuery) -> tuple[list[TenantBalance], int]:
        """Each tenant with invoices, advances or deposits in scope, by name. The figures
        are the summary's, worked out per tenant, so the rows add up to the summary."""
        scope.check()
        tenant_ids = set(
            self.session.scalars(
                self._invoices(scope).with_only_columns(Account.tenant_id).distinct()
            )
        )
        for purpose in (PaymentPurpose.ADVANCE, PaymentPurpose.SECURITY_DEPOSIT):
            tenant_ids |= set(
                self.session.scalars(
                    self._held(scope, purpose).with_only_columns(Account.tenant_id).distinct()
                )
            )
        if not tenant_ids:
            return [], 0
        statement = select(Tenant.id, Tenant.company_name, Tenant.name).where(
            Tenant.id.in_(tenant_ids)
        )
        if query.search:
            statement = statement.where(
                or_(
                    Tenant.name.ilike(f"%{query.search.strip()}%"),
                    Tenant.company_name.ilike(f"%{query.search.strip()}%"),
                )
            )
        named = sorted(
            ((t, company or name) for t, company, name in self.session.execute(statement)),
            key=lambda row: (row[1].lower(), str(row[0])),
        )
        start = (query.page - 1) * query.page_size
        rows = []
        for tenant_id, name in named[start : start + query.page_size]:
            figures = self.summary(replace(scope, tenant_id=tenant_id))
            rows.append(
                TenantBalance(**figures.model_dump(), tenant_id=tenant_id, tenant_name=name)
            )
        return rows, len(named)

    def _agreed_deposits(self, scope: Scope) -> Select[Any]:
        statement = select(TenantOccupancy).where(
            TenantOccupancy.status == ContractStatus.ACTIVE,
            TenantOccupancy.security_deposit.is_not(None),
        )
        if scope.property_id:
            statement = statement.where(TenantOccupancy.property_id == scope.property_id)
        if scope.tenant_id:
            statement = statement.where(TenantOccupancy.tenant_id == scope.tenant_id)
        if scope.contract_id:
            statement = statement.where(TenantOccupancy.id == scope.contract_id)
        if scope.company_profile_id:
            statement = statement.join(Property, Property.id == TenantOccupancy.property_id).where(
                Property.company_profile_id == scope.company_profile_id
            )
        return statement

    # --- advances and deposits ----------------------------------------------------------------

    def deposits(
        self,
        scope: Scope,
        query: ListQuery,
        *,
        purpose: PaymentPurpose,
        status: str | None = None,
    ) -> tuple[list[DepositRow], int]:
        """Advances or security deposits, newest first. `status`: OPEN (something left),
        CLOSED (nothing left) or PENDING (awaiting verification)."""
        if purpose == PaymentPurpose.INVOICE:
            raise BadRequestError("Choose advances or security deposits.")
        scope.check()
        statement = self._held(scope, purpose).where(
            Payment.status.in_((PaymentStatus.RECORDED, PaymentStatus.VERIFIED))
        )
        if scope.date_from:
            statement = statement.where(Payment.paid_on >= scope.date_from)
        if scope.date_to:
            statement = statement.where(Payment.paid_on <= scope.date_to)
        if query.search:
            term = f"%{query.search.strip()}%"
            statement = statement.join(Tenant, Tenant.id == Account.tenant_id).where(
                or_(
                    Payment.reference.ilike(term),
                    Payment.external_reference.ilike(term),
                    Tenant.name.ilike(term),
                    TenantOccupancy.reference.ilike(term),
                )
            )
        payments = list(
            self.session.scalars(statement.order_by(Payment.paid_on.desc(), Payment.id))
        )
        rows = self._deposit_rows(payments)
        if status:
            rows = [r for r in rows if r.state == status.upper()]
        return page_of(rows, query)

    def _deposit_rows(self, payments: list[Payment]) -> list[DepositRow]:
        if not payments:
            return []
        ids = [p.id for p in payments]
        used = self._used(ids)
        adjusted = self._adjustments(ids)
        tenants = dict(
            self.session.execute(
                select(Account.id, Tenant.name)
                .join(Tenant, Tenant.id == Account.tenant_id)
                .where(Account.id.in_({p.account_id for p in payments}))
            ).all()
        )
        contracts = {
            c.id: c
            for c in self.session.scalars(
                select(TenantOccupancy).where(
                    TenantOccupancy.id.in_({p.contract_id for p in payments} - {None})
                )
            )
        }
        properties = dict(
            self.session.execute(
                select(Property.id, Property.name).where(
                    Property.id.in_({c.property_id for c in contracts.values()})
                )
            ).all()
        )
        companies = dict(
            self.session.execute(
                select(CompanyProfile.id, CompanyProfile.legal_name).where(
                    CompanyProfile.id.in_({p.company_profile_id for p in payments} - {None})
                )
            ).all()
        )
        out = []
        for p in payments:
            contract = contracts.get(p.contract_id) if p.contract_id else None
            refunded = adjusted[p.id][DepositAdjustmentKind.REFUNDED]
            retained = adjusted[p.id][DepositAdjustmentKind.RETAINED]
            if p.purpose == PaymentPurpose.ADVANCE:
                utilised = used.get(p.id, ZERO)
                remaining = p.amount - utilised
            else:
                utilised = retained
                remaining = p.amount - refunded - retained
            verified = p.status == PaymentStatus.VERIFIED
            out.append(
                DepositRow(
                    payment_id=p.id,
                    reference=p.reference,
                    purpose=p.purpose,
                    payment_status=p.status,
                    state="PENDING" if not verified else ("OPEN" if remaining > 0 else "CLOSED"),
                    account_id=p.account_id,
                    tenant_name=tenants.get(p.account_id, ""),
                    contract_id=p.contract_id,
                    contract_reference=contract.reference if contract else None,
                    property_name=properties.get(contract.property_id) if contract else None,
                    company_profile_id=p.company_profile_id,
                    company_name=companies.get(p.company_profile_id),
                    received_on=p.paid_on,
                    received=p.amount,
                    utilised=utilised,
                    refunded=refunded,
                    remaining=remaining,
                    refundable=remaining if p.purpose == PaymentPurpose.SECURITY_DEPOSIT else ZERO,
                    currency=p.currency,
                )
            )
        return out

    def deposit_history(self, payment_id: uuid.UUID) -> list[DepositAdjustmentRead]:
        payment = self.session.get(Payment, payment_id)
        if payment is None or payment.purpose == PaymentPurpose.INVOICE:
            raise NotFoundError("Advance or deposit not found.")
        people = {
            u.id: u.full_name or u.email
            for u in self.session.scalars(
                select(AppUser).join(DepositAdjustment, DepositAdjustment.created_by == AppUser.id)
            )
        }
        return [
            DepositAdjustmentRead(
                id=a.id,
                kind=a.kind,
                amount=a.amount,
                happened_on=a.happened_on,
                reason=a.reason,
                external_reference=a.external_reference,
                created_by_name=people.get(a.created_by),
                created_at=a.created_at,
            )
            for a in self.session.scalars(
                select(DepositAdjustment)
                .where(DepositAdjustment.payment_id == payment_id)
                .order_by(DepositAdjustment.happened_on, DepositAdjustment.created_at)
            )
        ]

    def adjust_deposit(self, payment_id: uuid.UUID, values: dict[str, Any]) -> DepositRow:
        """Refund part or all of a security deposit, or retain it, with a reason. Never more
        than is left; never before it was received or in the future."""
        payment = self.session.scalar(
            select(Payment).where(Payment.id == payment_id).with_for_update()
        )
        if payment is None or payment.purpose != PaymentPurpose.SECURITY_DEPOSIT:
            raise NotFoundError("Security deposit not found.")
        if payment.status != PaymentStatus.VERIFIED:
            raise ConflictError("Only a verified deposit can be refunded or retained.")
        reason = (values.get("reason") or "").strip()
        if not reason:
            raise BadRequestError("Give a reason.")
        when: date = values["happened_on"]
        if when > business_today():
            raise BadRequestError("The date cannot be in the future.")
        if when < payment.paid_on:
            raise BadRequestError("The date cannot be before the deposit was received.")
        row = self._deposit_rows([payment])[0]
        amount = Decimal(values["amount"])
        if amount > row.remaining:
            raise ConflictError(
                f"Only {payment.currency} {row.remaining} of deposit {payment.reference} is left."
            )
        kind = DepositAdjustmentKind(values["kind"])
        self.session.add(
            DepositAdjustment(
                payment_id=payment.id,
                kind=kind,
                amount=amount,
                happened_on=when,
                reason=reason,
                external_reference=(values.get("external_reference") or "").strip() or None,
                created_by=self.actor.id,
            )
        )
        log_activity(
            self.session,
            self.actor,
            action="deposit_" + kind.lower(),
            entity_type="payments",
            entity_id=payment.id,
            property_id=None,
            message=f"{payment.currency} {amount} of security deposit {payment.reference} "
            f"{'refunded' if kind == DepositAdjustmentKind.REFUNDED else 'retained'} on "
            f"{when.isoformat()}. Reason: {reason}",
        )
        commit(self.session)
        return self._deposit_rows([payment])[0]

    # --- transaction history ------------------------------------------------------------------

    def transactions(self, scope: Scope, query: ListQuery) -> tuple[list[TransactionRow], int]:
        """Invoices issued, payments received and deposit adjustments, newest first."""
        scope.check()
        rows = self._transactions(scope)
        if query.search:
            term = query.search.strip().lower()
            rows = [
                r
                for r in rows
                if term in r.reference.lower()
                or term in (r.tenant_name or "").lower()
                or term in (r.description or "").lower()
            ]
        return page_of(rows, query)

    def _transactions(self, scope: Scope) -> list[TransactionRow]:
        start, end = scope.date_from, scope.date_to

        def inside(d: date) -> bool:
            return (not start or d >= start) and (not end or d <= end)

        invoices = list(self.session.scalars(self._invoices(scope)))
        totals = self._totals([i.id for i in invoices])
        tenants = dict(
            self.session.execute(
                select(Account.id, Tenant.name).join(Tenant, Tenant.id == Account.tenant_id)
            ).all()
        )
        rows: list[TransactionRow] = [
            TransactionRow(
                kind="INVOICE",
                happened_on=i.invoice_date,
                reference=i.invoice_number or i.reference,
                record_id=i.id,
                tenant_name=tenants.get(i.account_id),
                description="Invoice issued",
                debit=totals[i.id],
                credit=ZERO,
                status=i.status,
            )
            for i in invoices
            if inside(i.invoice_date)
        ]
        # Payments that pay these invoices, and advances and deposits in scope.
        ids = [i.id for i in invoices]
        paying = select(PaymentAllocation.payment_id).where(
            PaymentAllocation.invoice_id.in_(ids), PaymentAllocation.removed_at.is_(None)
        )
        held = [
            p.id
            for purpose in (PaymentPurpose.ADVANCE, PaymentPurpose.SECURITY_DEPOSIT)
            for p in self.session.scalars(self._held(scope, purpose))
        ]
        payments = list(
            self.session.scalars(
                select(Payment).where(
                    or_(Payment.id.in_(paying), Payment.id.in_(held))
                    if ids
                    else Payment.id.in_(held),
                    Payment.status != PaymentStatus.REJECTED,
                )
            )
        )
        label = {
            PaymentPurpose.INVOICE: "Payment received",
            PaymentPurpose.ADVANCE: "Advance received",
            PaymentPurpose.SECURITY_DEPOSIT: "Security deposit received",
        }
        for p in payments:
            if not inside(p.paid_on):
                continue
            rows.append(
                TransactionRow(
                    kind="PAYMENT" if p.purpose == PaymentPurpose.INVOICE else p.purpose,
                    happened_on=p.paid_on,
                    reference=p.reference,
                    record_id=p.id,
                    tenant_name=tenants.get(p.account_id),
                    description=label[PaymentPurpose(p.purpose)]
                    + ("" if p.status == PaymentStatus.VERIFIED else f" ({p.status.lower()})"),
                    debit=ZERO,
                    credit=p.amount,
                    status=p.status,
                )
            )
        deposit_ids = [p.id for p in payments if p.purpose == PaymentPurpose.SECURITY_DEPOSIT]
        by_id = {p.id: p for p in payments}
        if deposit_ids:
            for a in self.session.scalars(
                select(DepositAdjustment).where(DepositAdjustment.payment_id.in_(deposit_ids))
            ):
                if not inside(a.happened_on):
                    continue
                payment = by_id[a.payment_id]
                rows.append(
                    TransactionRow(
                        kind="DEPOSIT_" + a.kind,
                        happened_on=a.happened_on,
                        reference=payment.reference,
                        record_id=payment.id,
                        tenant_name=tenants.get(payment.account_id),
                        description=f"Deposit {a.kind.lower()}: {a.reason}",
                        debit=a.amount,
                        credit=ZERO,
                        status="DONE",
                    )
                )
        rows.sort(key=lambda r: (r.happened_on, r.kind != "INVOICE"), reverse=True)
        return rows

    def export_csv(self, scope: Scope) -> str:
        scope.check()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(
            ["Date", "Type", "Reference", "Tenant", "Description", "Debit", "Credit", "Status"]
        )
        for r in self._transactions(scope):
            writer.writerow(
                [
                    r.happened_on.isoformat(),
                    r.kind,
                    r.reference,
                    _cell(r.tenant_name or ""),
                    _cell(r.description or ""),
                    f"{r.debit:.2f}",
                    f"{r.credit:.2f}",
                    r.status,
                ]
            )
        return out.getvalue()


def _cell(value: str) -> str:
    """Spreadsheet-safe text: a leading = + - @ is not read as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value
