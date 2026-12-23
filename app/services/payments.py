"""Payments and their allocation to invoices (BR-019; readiness phase 7, migration 0034).

Rules this module keeps:

* A payment is recorded for a tenant account by an administrator. It is RECORDED (pending
  verification) until an administrator verifies or rejects it; nothing is ever verified by
  itself. A VERIFIED payment that did not stay received is REVERSED, with a reason. Who did
  each step, and when, is kept.
* Allocations say which issued invoices of the same account and currency a payment pays: the
  whole of one, part of one, several, or none yet ("received, not allocated"). An allocation
  is never more than what is left of the payment, nor than what is left to pay on the
  invoice, so no invoice is ever overpaid and no balance goes below zero.
* Only VERIFIED payments count as paid. A RECORDED one is shown as awaiting verification and
  still reserves its part of the invoice, so two records of the same money cannot both be
  allocated. REJECTED and REVERSED payments count for nothing; their allocations stay, as
  history.
* An allocation is removed, never deleted, with a reason. The same bank, UPI or cheque
  reference is refused twice for one tenant account.
* Proof of payment (PDF or image) is kept privately and shown only to administrators. It can
  be replaced only until the payment is verified.
* A payment has a purpose (migration 0043): INVOICE, ADVANCE (applied to invoices later by
  allocation) or SECURITY_DEPOSIT. A security deposit is held for its contract and is never
  allocated to an invoice; what happens to it later is a deposit adjustment (refunded or
  retained, see deposits.py). It is never counted as money received for invoices.

Steps that change what an invoice has left lock the payment, then its invoices in id order,
so two administrators can never allocate the same money twice.
"""

from __future__ import annotations

import hashlib
import uuid
from collections import defaultdict
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.account import Account
from app.models.booking import Booking
from app.models.company import CompanyProfile
from app.models.enums import InvoiceStatus, PaymentMethod, PaymentPurpose, PaymentStatus
from app.models.invoice import DepositAdjustment, Invoice, Payment, PaymentAllocation
from app.models.property import Property
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.repositories.base import paginate_rows, text_search
from app.schemas.common import ListQuery
from app.schemas.invoice import AllocationRead, PaymentRead
from app.services.base import commit, flush, log_activity
from app.services.files import inspect_content
from app.services.occupancy import business_today
from app.storage import ObjectStorage

ZERO = Decimal("0.00")
# Payments that hold their part of an invoice: verified, or waiting to be.
HOLDING = (PaymentStatus.RECORDED.value, PaymentStatus.VERIFIED.value)
PROOF_MAX_BYTES = 10 * 1024 * 1024
PROOF_TYPES = {
    "application/pdf": "pdf",
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
}
LINK_SECONDS = 300


def invoice_payments(
    session: Session, invoice_ids: list[uuid.UUID]
) -> tuple[dict[uuid.UUID, Decimal], dict[uuid.UUID, Decimal]]:
    """For each invoice: what verified payments pay of it, and what recorded ones would."""
    paid: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    waiting: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
    if not invoice_ids:
        return paid, waiting
    for invoice_id, status, amount in session.execute(
        select(PaymentAllocation.invoice_id, Payment.status, func.sum(PaymentAllocation.amount))
        .join(Payment, Payment.id == PaymentAllocation.payment_id)
        .where(
            PaymentAllocation.invoice_id.in_(invoice_ids),
            PaymentAllocation.removed_at.is_(None),
            Payment.status.in_(HOLDING),
        )
        .group_by(PaymentAllocation.invoice_id, Payment.status)
    ):
        (paid if status == PaymentStatus.VERIFIED else waiting)[invoice_id] += amount
    return paid, waiting


def live_allocations(session: Session, invoice_id: uuid.UUID) -> int:
    """Allocations of recorded or verified payments to the invoice."""
    return (
        session.scalar(
            select(func.count())
            .select_from(PaymentAllocation)
            .join(Payment, Payment.id == PaymentAllocation.payment_id)
            .where(
                PaymentAllocation.invoice_id == invoice_id,
                PaymentAllocation.removed_at.is_(None),
                Payment.status.in_(HOLDING),
            )
        )
        or 0
    )


class PaymentService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- helpers ----------------------------------------------------------------------------

    def _log(self, action: str, payment: Payment, message: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type="payments",
            entity_id=payment.id,
            property_id=None,
            message=message[:500],
        )

    def _payment(self, payment_id: uuid.UUID, *, lock: bool = False) -> Payment:
        query = select(Payment).where(Payment.id == payment_id)
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        payment = self.session.scalar(query)
        if payment is None:
            raise NotFoundError("Payment not found.")
        return payment

    def _invoices(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, Invoice]:
        """Locked, in id order (always the same order, so two steps never wait on each
        other in a circle)."""
        return {
            i.id: i
            for i in self.session.scalars(
                select(Invoice)
                .where(Invoice.id.in_(ids))
                .order_by(Invoice.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        }

    def _allocated(self, payment_id: uuid.UUID) -> Decimal:
        return self.session.scalar(
            select(func.coalesce(func.sum(PaymentAllocation.amount), ZERO)).where(
                PaymentAllocation.payment_id == payment_id, PaymentAllocation.removed_at.is_(None)
            )
        )

    def _invoice_left(self, invoice: Invoice) -> Decimal:
        from app.services.invoices import InvoiceService

        total = InvoiceService(self.session, self.actor)._sums([invoice.id])[0][invoice.id]
        paid, waiting = invoice_payments(self.session, [invoice.id])
        return total - paid[invoice.id] - waiting[invoice.id]

    def _allocate(
        self, payment: Payment, wanted: list[dict[str, Any]], invoices: dict[uuid.UUID, Invoice]
    ) -> list[str]:
        """Add allocations; the caller has locked the payment and the invoices."""
        if wanted and payment.purpose == PaymentPurpose.SECURITY_DEPOSIT:
            raise ConflictError(
                f"Payment {payment.reference} is a security deposit: it is held for the "
                "contract and never pays an invoice. Record a refund or retention instead."
            )
        if payment.status not in HOLDING:
            raise ConflictError(
                f"Payment {payment.reference} is {payment.status.lower()}; it pays no invoice."
            )
        left = payment.amount - self._allocated(payment.id)
        made: list[str] = []
        for row in wanted:
            amount = Decimal(row["amount"])
            invoice = invoices.get(row["invoice_id"])
            if invoice is None or invoice.account_id != payment.account_id:
                raise BadRequestError("Allocate only to this tenant account's invoices.")
            number = invoice.invoice_number or invoice.reference
            if invoice.status != InvoiceStatus.ISSUED:
                raise ConflictError(
                    f"Invoice {number} is {invoice.status.lower()}: only an issued "
                    "invoice can be paid."
                )
            if invoice.currency != payment.currency:
                raise BadRequestError(f"Invoice {number} is in {invoice.currency}.")
            if amount <= 0:
                raise BadRequestError("An allocation is more than zero.")
            if amount > left:
                raise ConflictError(
                    f"That is more than is left of payment {payment.reference} "
                    f"({payment.currency} {left})."
                )
            room = self._invoice_left(invoice)
            if amount > room:
                raise ConflictError(
                    f"That is more than is left to pay on {number} ({invoice.currency} {room}, "
                    "counting payments awaiting verification)."
                )
            self.session.add(
                PaymentAllocation(
                    payment_id=payment.id,
                    invoice_id=invoice.id,
                    amount=amount,
                    created_by=self.actor.id,
                )
            )
            try:
                flush(self.session)
            except ConflictError as exc:
                raise ConflictError(
                    f"Payment {payment.reference} already pays {number}. Remove that "
                    "allocation first to change it."
                ) from exc
            left -= amount
            made.append(f"{number} {invoice.currency} {amount}")
        return made

    # --- recording --------------------------------------------------------------------------

    def record(
        self, account_id: uuid.UUID, values: dict[str, Any], allocations: list[dict[str, Any]]
    ) -> PaymentRead:
        account = self.session.get(Account, account_id)
        if account is None:
            raise NotFoundError("Account not found.")
        if values["paid_on"] > business_today():
            raise BadRequestError("The payment date cannot be in the future.")
        ids = [a["invoice_id"] for a in allocations]
        if len(set(ids)) != len(ids):
            raise BadRequestError("An invoice is listed twice.")
        if sum((Decimal(a["amount"]) for a in allocations), ZERO) > values["amount"]:
            raise BadRequestError("The allocations add up to more than the payment.")
        reference = (values.get("external_reference") or "").strip() or None
        if reference:
            duplicate = self.session.scalar(
                select(Payment.reference).where(
                    Payment.account_id == account_id,
                    Payment.method == values["method"],
                    Payment.external_reference == reference,
                    Payment.status != PaymentStatus.REJECTED,
                )
            )
            if duplicate:
                raise ConflictError(
                    f"Payment {duplicate} already has this {values['method'].lower()} reference."
                )
        purpose = PaymentPurpose(values.get("purpose") or PaymentPurpose.INVOICE)
        contract_id, profile_id = values.get("contract_id"), values.get("company_profile_id")
        if purpose == PaymentPurpose.SECURITY_DEPOSIT:
            if allocations:
                raise BadRequestError("A security deposit is held, never allocated to an invoice.")
            if contract_id is None:
                raise BadRequestError("Choose the contract this security deposit is for.")
        if contract_id is not None:
            tenant_of = self.session.scalar(
                select(TenantOccupancy.tenant_id).where(TenantOccupancy.id == contract_id)
            )
            if tenant_of is None or tenant_of != account.tenant_id:
                raise BadRequestError("Choose one of this tenant's contracts.")
        if profile_id is not None and self.session.get(CompanyProfile, profile_id) is None:
            raise BadRequestError("That billing entity does not exist.")
        invoices = self._invoices(set(ids))
        payment = Payment(
            account_id=account_id,
            purpose=purpose,
            contract_id=contract_id,
            company_profile_id=profile_id,
            amount=values["amount"],
            currency=values.get("currency") or "INR",
            paid_on=values["paid_on"],
            method=values["method"],
            external_reference=reference,
            notes=(values.get("notes") or "").strip() or None,
            recorded_by=self.actor.id,
        )
        self.session.add(payment)
        try:
            flush(self.session)
        except ConflictError as exc:  # recorded at the same moment by someone else
            raise ConflictError("A payment with this reference was just recorded.") from exc
        self.session.refresh(payment, ["reference"])
        made = self._allocate(payment, allocations, invoices)
        kind = {
            PaymentPurpose.INVOICE: "Payment",
            PaymentPurpose.ADVANCE: "Advance",
            PaymentPurpose.SECURITY_DEPOSIT: "Security deposit",
        }[purpose]
        self._log(
            "recorded",
            payment,
            f"{kind} {payment.reference} of {payment.currency} {payment.amount} recorded"
            + (
                f" for {', '.join(made)}"
                if made
                else (
                    ", held for the contract"
                    if purpose == PaymentPurpose.SECURITY_DEPOSIT
                    else ", not allocated to an invoice yet"
                )
            )
            + "; it counts once verified.",
        )
        commit(self.session)
        return self.reads([payment])[0]

    def record_for_invoice(self, invoice_id: uuid.UUID, values: dict[str, Any]) -> PaymentRead:
        """The whole payment for one invoice, as before migration 0034."""
        invoice = self.session.get(Invoice, invoice_id)
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.status != InvoiceStatus.ISSUED:
            raise ConflictError("Payments are recorded only against an issued invoice.")
        if values.get("purpose") == PaymentPurpose.SECURITY_DEPOSIT:
            raise BadRequestError("A security deposit never pays an invoice.")
        return self.record(
            invoice.account_id,
            {**values, "currency": invoice.currency},
            [{"invoice_id": invoice.id, "amount": values["amount"]}],
        )

    def allocate(
        self, payment_id: uuid.UUID, invoice_id: uuid.UUID, amount: Decimal
    ) -> PaymentRead:
        payment = self._payment(payment_id, lock=True)
        made = self._allocate(
            payment, [{"invoice_id": invoice_id, "amount": amount}], self._invoices({invoice_id})
        )
        self._log("allocated", payment, f"Payment {payment.reference} allocated to {made[0]}.")
        commit(self.session)
        return self.reads([payment])[0]

    def remove_allocation(self, allocation_id: uuid.UUID, reason: str) -> PaymentRead:
        reason = reason.strip()
        if not reason:
            raise BadRequestError("Give a reason.")
        payment_id = self.session.scalar(
            select(PaymentAllocation.payment_id).where(PaymentAllocation.id == allocation_id)
        )
        if payment_id is None:
            raise NotFoundError("Allocation not found.")
        payment = self._payment(payment_id, lock=True)
        allocation = self.session.scalars(
            select(PaymentAllocation)
            .where(PaymentAllocation.id == allocation_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        if allocation.removed_at is not None:
            raise ConflictError("This allocation was already removed.")
        if payment.status not in HOLDING:
            raise ConflictError(
                f"Payment {payment.reference} is {payment.status.lower()}; its allocations are "
                "kept as history."
            )
        invoice = self._invoices({allocation.invoice_id})[allocation.invoice_id]
        allocation.removed_at = datetime.now(UTC)
        allocation.removed_by = self.actor.id
        allocation.remove_reason = reason
        self._log(
            "allocation_removed",
            payment,
            f"{payment.currency} {allocation.amount} of payment {payment.reference} no longer "
            f"pays {invoice.invoice_number or invoice.reference}. Reason: {reason}",
        )
        commit(self.session)
        return self.reads([payment])[0]

    # --- verification -------------------------------------------------------------------------

    def _step(self, payment_id: uuid.UUID, wanted: PaymentStatus) -> Payment:
        payment = self._payment(payment_id, lock=True)
        if payment.status != wanted:
            raise ConflictError(
                f"Payment {payment.reference} is {payment.status.lower().replace('_', ' ')}."
            )
        return payment

    def verify(self, payment_id: uuid.UUID) -> PaymentRead:
        payment = self._step(payment_id, PaymentStatus.RECORDED)
        payment.status = PaymentStatus.VERIFIED.value
        payment.verified_at = datetime.now(UTC)
        payment.verified_by = self.actor.id
        self._log("verified", payment, f"Payment {payment.reference} verified.")
        commit(self.session)
        return self.reads([payment])[0]

    def reject(self, payment_id: uuid.UUID, reason: str) -> PaymentRead:
        reason = reason.strip()
        if not reason:
            raise BadRequestError("Give a reason.")
        payment = self._step(payment_id, PaymentStatus.RECORDED)
        payment.status = PaymentStatus.REJECTED.value
        payment.rejected_at = datetime.now(UTC)
        payment.rejected_by = self.actor.id
        payment.reject_reason = reason
        self._log("rejected", payment, f"Payment {payment.reference} rejected. Reason: {reason}")
        commit(self.session)
        return self.reads([payment])[0]

    def reverse(self, payment_id: uuid.UUID, reason: str) -> PaymentRead:
        """A verified payment that did not stay received. Its invoices are owed again."""
        reason = reason.strip()
        if not reason:
            raise BadRequestError("Give a reason.")
        payment = self._step(payment_id, PaymentStatus.VERIFIED)
        if self.session.scalar(
            select(func.count())
            .select_from(DepositAdjustment)
            .where(DepositAdjustment.payment_id == payment.id)
        ):
            raise ConflictError(
                f"Part of deposit {payment.reference} was already refunded or retained; "
                "it cannot be reversed."
            )
        payment.status = PaymentStatus.REVERSED.value
        payment.reversed_at = datetime.now(UTC)
        payment.reversed_by = self.actor.id
        payment.reverse_reason = reason
        self._log(
            "reversed",
            payment,
            f"Payment {payment.reference} reversed: it no longer counts as paid. Reason: {reason}",
        )
        commit(self.session)
        return self.reads([payment])[0]

    # --- proof --------------------------------------------------------------------------------

    def set_proof(
        self, payment_id: uuid.UUID, data: bytes, file_name: str | None, storage: ObjectStorage
    ) -> PaymentRead:
        if not data:
            raise BadRequestError("The file is empty.")
        if len(data) > PROOF_MAX_BYTES:
            raise BadRequestError("The proof is larger than 10 MB.")
        content = inspect_content(data)
        if content is None or content.content_type not in PROOF_TYPES:
            raise BadRequestError("Upload the proof as a complete PDF, PNG, JPG or WebP file.")
        payment = self._payment(payment_id, lock=True)
        if payment.status != PaymentStatus.RECORDED:
            raise ConflictError(
                f"Payment {payment.reference} is {payment.status.lower()}: its proof is kept as "
                "it was."
            )
        path = f"payments/{payment.id}/proof-{uuid.uuid4().hex}.{PROOF_TYPES[content.content_type]}"
        storage.put(path, data, content.content_type)
        replaced = payment.proof_path is not None
        try:
            payment.proof_path = path
            payment.proof_file_name = (file_name or "proof")[-255:]
            payment.proof_content_type = content.content_type
            payment.proof_size_bytes = len(data)
            payment.proof_sha256 = hashlib.sha256(data).hexdigest()
            payment.proof_uploaded_at = datetime.now(UTC)
            payment.proof_uploaded_by = self.actor.id
            self._log(
                "proof_replaced" if replaced else "proof_added",
                payment,
                f"Proof of payment {payment.reference} {'replaced' if replaced else 'added'}.",
            )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            storage.delete(path)
            raise
        return self.reads([payment])[0]

    def proof_link(self, payment_id: uuid.UUID, storage: ObjectStorage) -> str:
        payment = self._payment(payment_id)
        if payment.proof_path is None:
            raise NotFoundError("This payment has no proof.")
        return storage.signed_url(payment.proof_path, LINK_SECONDS).url

    # --- reads --------------------------------------------------------------------------------

    def get(self, payment_id: uuid.UUID) -> PaymentRead:
        return self.reads([self._payment(payment_id)])[0]

    def list(
        self,
        query: ListQuery,
        *,
        account_id: uuid.UUID | None = None,
        invoice_id: uuid.UUID | None = None,
        status: PaymentStatus | None = None,
        unallocated: bool = False,
        purpose: PaymentPurpose | None = None,
        company_profile_id: uuid.UUID | None = None,
        tenant_id: uuid.UUID | None = None,
        property_id: uuid.UUID | None = None,
        method: PaymentMethod | None = None,
        paid_from: date | None = None,
        paid_to: date | None = None,
        unplaced: bool = False,
    ) -> tuple[list[PaymentRead], int]:
        """``unplaced``: only payments linked to no property, neither through their contract
        nor through the invoices they are allocated to (24 Dec 2026)."""
        if paid_from and paid_to and paid_from > paid_to:
            raise BadRequestError("The start date must be on or before the end date.")
        statement = (
            select(Payment)
            .join(Account, Account.id == Payment.account_id)
            .join(Tenant, Tenant.id == Account.tenant_id)
        )
        for column, value in (
            (Payment.account_id, account_id),
            (Payment.status, status),
            (Payment.purpose, purpose),
            (Account.tenant_id, tenant_id),
            (Payment.method, method),
        ):
            if value is not None:
                statement = statement.where(column == value)
        if paid_from:
            statement = statement.where(Payment.paid_on >= paid_from)
        if paid_to:
            statement = statement.where(Payment.paid_on <= paid_to)
        if property_id is not None:
            # For a contract on the property, or applied to an invoice of the property.
            statement = statement.where(
                or_(
                    Payment.contract_id.in_(
                        select(TenantOccupancy.id).where(TenantOccupancy.property_id == property_id)
                    ),
                    Payment.id.in_(
                        select(PaymentAllocation.payment_id)
                        .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                        .outerjoin(TenantOccupancy, TenantOccupancy.id == Invoice.contract_id)
                        .outerjoin(Booking, Booking.id == Invoice.booking_id)
                        .where(
                            PaymentAllocation.removed_at.is_(None),
                            func.coalesce(TenantOccupancy.property_id, Booking.property_id)
                            == property_id,
                        )
                    ),
                )
            )
        if unplaced:
            statement = statement.where(
                Payment.contract_id.is_(None),
                Payment.id.not_in(
                    select(PaymentAllocation.payment_id)
                    .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                    .outerjoin(TenantOccupancy, TenantOccupancy.id == Invoice.contract_id)
                    .outerjoin(Booking, Booking.id == Invoice.booking_id)
                    .where(
                        PaymentAllocation.removed_at.is_(None),
                        func.coalesce(TenantOccupancy.property_id, Booking.property_id).is_not(
                            None
                        ),
                    )
                ),
            )
        if company_profile_id is not None:
            # Received by the entity, or applied to one of its invoices: as the balance
            # summary counts them.
            statement = statement.where(
                or_(
                    Payment.company_profile_id == company_profile_id,
                    Payment.id.in_(
                        select(PaymentAllocation.payment_id)
                        .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                        .where(
                            Invoice.issuer_profile_id == company_profile_id,
                            PaymentAllocation.removed_at.is_(None),
                        )
                    ),
                )
            )
        if invoice_id is not None:
            statement = statement.where(
                Payment.id.in_(
                    select(PaymentAllocation.payment_id).where(
                        PaymentAllocation.invoice_id == invoice_id
                    )
                )
            )
        if unallocated:
            used = (
                select(func.coalesce(func.sum(PaymentAllocation.amount), ZERO))
                .where(
                    PaymentAllocation.payment_id == Payment.id,
                    PaymentAllocation.removed_at.is_(None),
                )
                .scalar_subquery()
            )
            statement = statement.where(
                Payment.status.in_(HOLDING),
                used < Payment.amount,
                Payment.purpose != PaymentPurpose.SECURITY_DEPOSIT,
            )
        if query.search:
            numbers = (
                select(PaymentAllocation.payment_id)
                .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
                .where(text_search([Invoice.reference, Invoice.invoice_number], query.search))
            )
            statement = statement.where(
                text_search(
                    [Payment.reference, Payment.external_reference, Tenant.name], query.search
                )
                | Payment.id.in_(numbers)
            )
        statement = statement.order_by(Payment.paid_on.desc(), Payment.created_at.desc())
        rows, total = paginate_rows(self.session, statement, query)
        return self.reads([r[0] for r in rows]), total

    def reads(self, payments: list[Payment]) -> list[PaymentRead]:
        if not payments:
            return []
        ids = [p.id for p in payments]
        allocations: dict[uuid.UUID, list[tuple[PaymentAllocation, str]]] = defaultdict(list)
        for allocation, number in self.session.execute(
            select(PaymentAllocation, func.coalesce(Invoice.invoice_number, Invoice.reference))
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .where(PaymentAllocation.payment_id.in_(ids))
            .order_by(PaymentAllocation.created_at, PaymentAllocation.id)
        ):
            allocations[allocation.payment_id].append((allocation, number))
        tenants = dict(
            self.session.execute(
                select(Account.id, Tenant.name)
                .join(Tenant, Tenant.id == Account.tenant_id)
                .where(Account.id.in_({p.account_id for p in payments}))
            ).all()
        )
        people = {
            u.id: u.full_name or u.email
            for u in self.session.scalars(
                select(AppUser).where(
                    AppUser.id.in_(
                        {
                            x
                            for p in payments
                            for x in (p.recorded_by, p.verified_by, p.rejected_by, p.reversed_by)
                            if x
                        }
                    )
                )
            )
        }
        companies = dict(
            self.session.execute(
                select(CompanyProfile.id, CompanyProfile.legal_name).where(
                    CompanyProfile.id.in_({p.company_profile_id for p in payments} - {None})
                )
            ).all()
        )
        contracts = dict(
            self.session.execute(
                select(TenantOccupancy.id, TenantOccupancy.reference).where(
                    TenantOccupancy.id.in_({p.contract_id for p in payments} - {None})
                )
            ).all()
        )
        places = self._places(payments)
        out = []
        for p in payments:
            rows = [
                AllocationRead(
                    id=a.id,
                    invoice_id=a.invoice_id,
                    invoice_reference=number,
                    amount=a.amount,
                    removed_at=a.removed_at,
                    remove_reason=a.remove_reason,
                    created_at=a.created_at,
                )
                for a, number in allocations[p.id]
            ]
            live = [r for r in rows if r.removed_at is None]
            allocated = sum((r.amount for r in live), ZERO)
            out.append(
                PaymentRead(
                    id=p.id,
                    reference=p.reference,
                    account_id=p.account_id,
                    tenant_name=tenants.get(p.account_id, ""),
                    # Kept for screens that show one invoice: set when it pays exactly one.
                    invoice_id=live[0].invoice_id if len(live) == 1 else None,
                    invoice_reference=live[0].invoice_reference if len(live) == 1 else "",
                    allocations=rows,
                    allocated=allocated,
                    unallocated=p.amount - allocated
                    if p.status in HOLDING and p.purpose != PaymentPurpose.SECURITY_DEPOSIT
                    else ZERO,
                    amount=p.amount,
                    currency=p.currency,
                    paid_on=p.paid_on,
                    method=p.method,
                    purpose=p.purpose,
                    company_profile_id=p.company_profile_id,
                    company_name=companies.get(p.company_profile_id),
                    contract_id=p.contract_id,
                    contract_reference=contracts.get(p.contract_id),
                    property_name=places.get(p.id),
                    external_reference=p.external_reference,
                    status=p.status,
                    notes=p.notes,
                    recorded_by_name=people.get(p.recorded_by),
                    verified_at=p.verified_at,
                    verified_by_name=people.get(p.verified_by),
                    rejected_at=p.rejected_at,
                    rejected_by_name=people.get(p.rejected_by),
                    reject_reason=p.reject_reason,
                    reversed_at=p.reversed_at,
                    reversed_by_name=people.get(p.reversed_by),
                    reverse_reason=p.reverse_reason,
                    has_proof=p.proof_path is not None,
                    proof_file_name=p.proof_file_name,
                    created_at=p.created_at,
                )
            )
        return out

    def _places(self, payments: list[Payment]) -> dict[uuid.UUID, str]:
        """The property of each payment: its contract's, else that of the invoices it pays
        (named only when they are all on one property)."""
        ids = [p.id for p in payments]
        found: dict[uuid.UUID, set[str]] = defaultdict(set)
        for payment_id, name in self.session.execute(
            select(Payment.id, Property.name)
            .join(TenantOccupancy, TenantOccupancy.id == Payment.contract_id)
            .join(Property, Property.id == TenantOccupancy.property_id)
            .where(Payment.id.in_(ids))
        ):
            found[payment_id].add(name)
        place = func.coalesce(TenantOccupancy.property_id, Booking.property_id)
        by_invoices: dict[uuid.UUID, set[str]] = defaultdict(set)
        for payment_id, name in self.session.execute(
            select(PaymentAllocation.payment_id, Property.name)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .outerjoin(TenantOccupancy, TenantOccupancy.id == Invoice.contract_id)
            .outerjoin(Booking, Booking.id == Invoice.booking_id)
            .join(Property, Property.id == place)
            .where(PaymentAllocation.payment_id.in_(ids), PaymentAllocation.removed_at.is_(None))
        ):
            by_invoices[payment_id].add(name)
        for payment_id, names in by_invoices.items():
            found.setdefault(payment_id, names)
        return {k: next(iter(v)) for k, v in found.items() if len(v) == 1}


def account_unallocated(
    session: Session, account_ids: list[uuid.UUID]
) -> dict[tuple[uuid.UUID, str], tuple[Decimal, Decimal]]:
    """Per account and currency: money not allocated to an invoice, (verified, recorded)."""
    used = (
        select(
            PaymentAllocation.payment_id,
            func.sum(PaymentAllocation.amount).label("amount"),
        )
        .where(PaymentAllocation.removed_at.is_(None))
        .group_by(PaymentAllocation.payment_id)
        .subquery()
    )
    out: dict[tuple[uuid.UUID, str], list[Decimal]] = defaultdict(lambda: [ZERO, ZERO])
    for account_id, currency, status, left in session.execute(
        select(
            Payment.account_id,
            Payment.currency,
            Payment.status,
            func.sum(Payment.amount - func.coalesce(used.c.amount, ZERO)),
        )
        .outerjoin(used, used.c.payment_id == Payment.id)
        .where(
            Payment.account_id.in_(account_ids),
            Payment.status.in_(HOLDING),
            # A security deposit is held, not money received for invoices.
            Payment.purpose != PaymentPurpose.SECURITY_DEPOSIT,
        )
        .group_by(Payment.account_id, Payment.currency, Payment.status)
    ):
        out[(account_id, currency)][0 if status == PaymentStatus.VERIFIED else 1] += left
    return {k: (v[0], v[1]) for k, v in out.items()}
