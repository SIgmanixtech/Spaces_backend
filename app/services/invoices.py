"""Invoices and payments for tenant accounts (BR-009, BR-018, BR-019, BR-029, BR-030).

Nothing financial is decided here (D5-D7 stay open):
- Lines are the three charge categories, amounts as entered. Suggestions come only from
  approved contract terms (the agreed monthly rent) and reviewed expenses; the admin
  chooses. No frequency, due-date rule, late fee or discount. Total = sum of lines, plus
  GST when the invoice has it: as recorded on the contract, or entered (invoice_tax.py).
- A reviewed expense reaches at most one invoice, at its reviewed total (its amount plus
  the tax its agreed term gives, as on the Reimbursements screen); cancelling the invoice
  releases it.
- Monthly and booking drafts are also made automatically (app/services/invoice_drafts.py).
- DRAFT -> ISSUED -> CANCELLED (reason; only while no payment is recorded or verified).
- Payments (app/services/payments.py, migration 0034): recorded for an account and allocated
  to its issued invoices; RECORDED -> VERIFIED (counted) or REJECTED, and VERIFIED ->
  REVERSED. Never more than an invoice has left; the same reference once per account.
- Deposits and advances are never invoiced, paid or netted here.
History goes to the activity log (entity types "invoices" and "payments").
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any, Literal

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.account import Account
from app.models.booking import Booking
from app.models.company import CompanyProfile
from app.models.enums import (
    BookingStatus,
    ChargeCategory,
    ContractStatus,
    InvoiceStatus,
    ReimbursementStatus,
)
from app.models.invoice import Invoice, InvoiceAllocation, InvoiceLine
from app.models.property import Property
from app.models.reimbursement import ReimbursementExpense, ReimbursementExpenseType
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.repositories.base import paginate_rows, text_search
from app.schemas.common import ListQuery
from app.schemas.invoice import (
    BalanceRead,
    CategoryTotal,
    DepositRow,
    InvoiceAllocationRead,
    InvoiceLineRead,
    InvoiceRead,
    LineSuggestion,
    PaymentRead,
    SpaceBookingRow,
)
from app.services.accounts import AccountService
from app.services.base import commit, flush, log_activity
from app.services.contracts import ContractService, group_members
from app.services.email import mask
from app.services.invoice_drafts import (
    LEASE,
    MAINTENANCE,
    agreed_maintenance,
    charge_description,
    last_maintenance,
    release_expenses,
)
from app.services.invoice_pdf import (
    invoice_details,
    invoice_pdf,
    invoice_place,
    resolve_issuer,
    seller_problems,
    seller_signature,
)
from app.services.invoice_tax import (
    check_invoice_gst,
    contract_gst,
    financial_year,
    has_gst,
    invoice_totals,
    issue_problems,
    take_number,
)
from app.services.issuers import allocate, allocation_problems, issuer_problems, permitted_ids
from app.services.occupancy import business_today
from app.services.payments import (
    PaymentService,
    account_unallocated,
    invoice_payments,
    live_allocations,
)
from app.services.reimbursements import tax_on
from app.storage import ObjectStorage, StorageError

NO_SELLER_TO_ISSUE = "Link a company profile to the property: it is the seller."
NO_SIGNATURE = (
    "Missing: the seller's signature (company profile). Upload it under Contracts > Company "
    "Profiles; every invoice is signed with it."
)

CATEGORY_LABEL = {
    ChargeCategory.SPACE_FEE: "Space Fee",
    ChargeCategory.MAINTENANCE_FEE: "Maintenance Fee",
    ChargeCategory.REIMBURSEMENT_FEE: "Reimbursement Fee",
}
ZERO = Decimal("0.00")


def _purpose(invoice: Invoice, categories: set[str]) -> Literal["LEASE", "MAINTENANCE"] | None:
    """Its lines decide; an automatic draft with none yet is known by its key."""
    if invoice.contract_id is None:
        return None
    if categories == {ChargeCategory.SPACE_FEE.value}:
        return "LEASE"
    if categories == {ChargeCategory.MAINTENANCE_FEE.value}:
        return "MAINTENANCE"
    if not categories and invoice.auto_key:
        return "MAINTENANCE" if invoice.auto_key.startswith(f"{MAINTENANCE.key}:") else "LEASE"
    return None


def _expense_total(expense: ReimbursementExpense) -> Decimal:
    """The reviewed expense's total as the Reimbursements screen shows it."""
    return tax_on(expense.amount, expense.tax_treatment, expense.tax_rate)[1]


def issue_blockers(
    session: Session,
    invoice: Invoice,
    categories: set[str],
    contract: TenantOccupancy | None,
    details: dict[str, Any] | None,
    tenant_id: uuid.UUID | None = None,
) -> list[str]:
    """Everything that stops ``invoice`` being issued, for a saved invoice and for a preview
    alike (``tenant_id`` for one that is not saved yet). Nothing is filled in."""
    out = issue_problems(session, invoice, categories, contract, details)
    # Every issued invoice carries the seller's uploaded signature, and only that image
    # (owner request of 3 Dec 2026): never issued unsigned, never with a typed stand-in.
    if details is None:
        if NO_SELLER_TO_ISSUE not in out:
            out.append(NO_SELLER_TO_ISSUE)
    else:
        # 22 Dec 2026: the issuer's name, address and bank account, with or without GST.
        out += seller_problems(details["seller"])
        if seller_signature(session, invoice, tenant_id) is None:
            out.append(NO_SIGNATURE)
    # 14 Dec 2026: a verified issuer allowed for the property, and allocations that can
    # be shared out.
    property_id, _ = invoice_place(session, invoice)
    out += issuer_problems(session, resolve_issuer(session, invoice, tenant_id), property_id)
    out += allocation_problems(session, invoice)
    return list(dict.fromkeys(out))


def open_expenses(
    session: Session, contract_ids: list[uuid.UUID], currency: str
) -> list[LineSuggestion]:
    """The contracts' reviewed expenses not yet on an invoice: the approved additional
    charges, each at its reviewed total."""
    taken = select(InvoiceLine.expense_id).where(
        InvoiceLine.expense_id.is_not(None), InvoiceLine.expense_released.is_(False)
    )
    types = dict(
        session.execute(select(ReimbursementExpenseType.id, ReimbursementExpenseType.name)).all()
    )
    return [
        LineSuggestion(
            category=ChargeCategory.REIMBURSEMENT_FEE,
            description=f"{types.get(expense.expense_type_id, 'Reimbursement')}, "
            f"{expense.period_start:%d %b %Y} to {expense.period_end:%d %b %Y}",
            amount=_expense_total(expense),
            expense_id=expense.id,
            source="Reviewed expense (amount and its agreed tax)",
        )
        for expense in session.scalars(
            select(ReimbursementExpense)
            .where(
                ReimbursementExpense.contract_id.in_(contract_ids),
                ReimbursementExpense.status == ReimbursementStatus.REVIEWED,
                ReimbursementExpense.currency == currency,
                ReimbursementExpense.id.not_in(taken),
            )
            .order_by(ReimbursementExpense.period_start, ReimbursementExpense.id)
        )
    ]


class InvoiceService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- helpers ----------------------------------------------------------------------------

    def _log(self, entity: str, action: str, entity_id: uuid.UUID, message: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type=entity,
            entity_id=entity_id,
            property_id=None,
            message=message[:500],
        )

    def _account(self, account_id: uuid.UUID) -> tuple[Account, Tenant]:
        AccountService(self.session, self.actor).ensure()
        found = self.session.execute(
            select(Account, Tenant)
            .join(Tenant, Tenant.id == Account.tenant_id)
            .where(Account.id == account_id)
        ).first()
        if found is None:
            raise NotFoundError("Account not found.")
        return found[0], found[1]

    def _invoice(self, invoice_id: uuid.UUID, lock: bool = False) -> Invoice:
        statement = select(Invoice).where(Invoice.id == invoice_id)
        if lock:
            statement = statement.with_for_update()
        invoice = self.session.scalar(statement)
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        return invoice

    def _contract_of(self, tenant: Tenant, contract_id: uuid.UUID | None) -> TenantOccupancy | None:
        if contract_id is None:
            return None
        contract = self.session.get(TenantOccupancy, contract_id)
        if contract is None or contract.tenant_id != tenant.id:
            raise BadRequestError("The contract must be one of this account's contracts.")
        return contract

    def _draft(self, invoice: Invoice) -> None:
        if invoice.status != InvoiceStatus.DRAFT:
            raise ConflictError(
                f"Invoice {invoice.reference} is {invoice.status.lower()}; only a draft changes."
            )

    def _sums(self, ids: list[uuid.UUID]) -> tuple[dict, dict, dict]:
        totals: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        paid: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        waiting: dict[uuid.UUID, Decimal] = defaultdict(lambda: ZERO)
        if not ids:
            return totals, paid, waiting
        amounts: dict[tuple, list[Decimal]] = defaultdict(list)
        for invoice_id, treatment, rate, amount in self.session.execute(
            select(Invoice.id, Invoice.gst_treatment, Invoice.gst_rate, InvoiceLine.amount)
            .join(InvoiceLine, InvoiceLine.invoice_id == Invoice.id)
            .where(Invoice.id.in_(ids))
        ):
            amounts[(invoice_id, treatment, rate)].append(amount)
        for (invoice_id, treatment, rate), lines in amounts.items():
            totals[invoice_id] = invoice_totals(lines, treatment, rate).total
        counted, pending = invoice_payments(self.session, ids)
        paid.update(counted)
        waiting.update(pending)
        return totals, paid, waiting

    def _reads(self, invoices: list[Invoice]) -> list[InvoiceRead]:
        if not invoices:
            return []
        from app.services.account_ledger import overdue_days

        today = business_today()
        ids = [i.id for i in invoices]
        totals, paid, waiting = self._sums(ids)
        lines: dict[uuid.UUID, list[InvoiceLine]] = defaultdict(list)
        for line in self.session.scalars(
            select(InvoiceLine)
            .where(InvoiceLine.invoice_id.in_(ids))
            .order_by(InvoiceLine.sort_order, InvoiceLine.created_at, InvoiceLine.id)
        ):
            lines[line.invoice_id].append(line)
        tenants = dict(
            self.session.execute(
                select(Account.id, Tenant.name)
                .join(Tenant, Tenant.id == Account.tenant_id)
                .where(Account.id.in_({i.account_id for i in invoices}))
            ).all()
        )
        contract_rows = self.session.execute(
            select(
                TenantOccupancy.id, TenantOccupancy.reference, TenantOccupancy.property_id
            ).where(TenantOccupancy.id.in_({i.contract_id for i in invoices if i.contract_id}))
        ).all()
        contracts = {r[0]: r[1] for r in contract_rows}
        places = {r[0]: r[2] for r in contract_rows}
        places |= dict(
            self.session.execute(
                select(Booking.id, Booking.property_id).where(
                    Booking.id.in_({i.booking_id for i in invoices if i.booking_id})
                )
            ).all()
        )
        bookings = dict(
            self.session.execute(
                select(Booking.id, Booking.reference).where(
                    Booking.id.in_({i.booking_id for i in invoices if i.booking_id})
                )
            ).all()
        )
        shares: dict[uuid.UUID, list[InvoiceAllocation]] = defaultdict(list)
        for row in self.session.scalars(
            select(InvoiceAllocation)
            .where(InvoiceAllocation.invoice_id.in_(ids))
            .order_by(InvoiceAllocation.participant_name)
        ):
            shares[row.invoice_id].append(row)
        out = []
        for i in invoices:
            total = totals[i.id]
            issuer = self._issuer_of(i)
            parts = invoice_totals(
                [line.amount for line in lines[i.id]], i.gst_treatment, i.gst_rate
            )
            by_category: dict[str, Decimal] = defaultdict(lambda: ZERO)
            for line in lines[i.id]:
                by_category[line.category] += line.amount
            outstanding = (total - paid[i.id]) if i.status == InvoiceStatus.ISSUED else ZERO
            late = overdue_days(i.status, i.due_date, outstanding, today)
            state = None
            if i.status == InvoiceStatus.ISSUED:
                state = (
                    "PAID" if paid[i.id] >= total else "PARTLY_PAID" if paid[i.id] > 0 else "UNPAID"
                )
            out.append(
                InvoiceRead(
                    id=i.id,
                    reference=i.reference,
                    invoice_number=i.invoice_number,
                    gst_treatment=i.gst_treatment,
                    gst_rate=i.gst_rate,
                    taxable=parts.taxable,
                    cgst=parts.cgst,
                    sgst=parts.sgst,
                    round_off=parts.round_off,
                    account_id=i.account_id,
                    tenant_name=tenants.get(i.account_id, ""),
                    contract_id=i.contract_id,
                    contract_reference=contracts.get(i.contract_id) if i.contract_id else None,
                    booking_id=i.booking_id,
                    booking_reference=bookings.get(i.booking_id) if i.booking_id else None,
                    automatic="BOOKING"
                    if i.booking_id
                    else "MONTHLY"
                    if i.auto_key and not i.generated_by_admin
                    else None,
                    purpose=_purpose(i, {line.category for line in lines[i.id]}),
                    status=i.status,
                    payment_state=state,
                    invoice_date=i.invoice_date,
                    due_date=i.due_date,
                    period_start=i.period_start,
                    period_end=i.period_end,
                    currency=i.currency,
                    notes=i.notes,
                    lines=[InvoiceLineRead.model_validate(line) for line in lines[i.id]],
                    category_totals=[
                        CategoryTotal(category=c, amount=by_category[c.value])
                        for c in ChargeCategory
                        if c.value in by_category
                    ],
                    total=total,
                    paid=paid[i.id],
                    awaiting_verification=waiting[i.id],
                    outstanding=(total - paid[i.id]) if i.status == InvoiceStatus.ISSUED else ZERO,
                    issued_at=i.issued_at,
                    cancelled_at=i.cancelled_at,
                    cancel_reason=i.cancel_reason,
                    tax_amount=parts.cgst + parts.sgst,
                    overdue=late is not None,
                    overdue_days=late,
                    origin=i.origin,  # type: ignore[arg-type]
                    source_details=i.source_details,
                    has_original_pdf=bool(i.source_file_path),
                    created_at=i.created_at,
                    updated_at=i.updated_at,
                    property_id=places.get(i.contract_id or i.booking_id),  # type: ignore[arg-type]
                    issuer_id=issuer[0],
                    issuer_name=issuer[1],
                    email_status=i.email_status,  # type: ignore[arg-type]
                    email_recipient=mask(i.email_recipient) if i.email_recipient else None,
                    email_sent_at=i.email_sent_at,
                    email_error=i.email_error,
                    email_attempts=i.email_attempts,
                    allocations=[
                        InvoiceAllocationRead(
                            participant_id=a.participant_id,
                            participant_name=a.participant_name,
                            share_percent=a.share_percent,
                            base_amount=a.base_amount,
                            amount=a.amount,
                        )
                        for a in shares[i.id]
                    ],
                )
            )
        return out

    def _issuer_of(self, invoice: Invoice) -> tuple[uuid.UUID | None, str | None]:
        """As issued (kept on the invoice), or who would issue a draft now."""
        if invoice.issued_details:
            name = (invoice.issued_details.get("seller") or {}).get("legal_name")
            return invoice.issuer_profile_id, name
        seller = resolve_issuer(self.session, invoice)
        return (seller.id, seller.legal_name) if seller else (None, None)

    # --- invoices ---------------------------------------------------------------------------

    def invoices(
        self,
        query: ListQuery,
        *,
        account_id: uuid.UUID | None = None,
        status: InvoiceStatus | None = None,
        issuer_profile_id: uuid.UUID | None = None,
        unpaid: bool = False,
    ) -> tuple[list[InvoiceRead], int]:
        """`unpaid`: issued invoices with something left to pay (verified payments only)."""
        AccountService(self.session, self.actor).ensure()
        statement = (
            select(Invoice)
            .join(Account, Account.id == Invoice.account_id)
            .join(Tenant, Tenant.id == Account.tenant_id)
        )
        if account_id is not None:
            statement = statement.where(Invoice.account_id == account_id)
        if status is not None:
            statement = statement.where(Invoice.status == status)
        if issuer_profile_id is not None:
            statement = statement.where(Invoice.issuer_profile_id == issuer_profile_id)
        if query.search:
            statement = statement.where(
                text_search(
                    [
                        Invoice.reference,
                        Invoice.invoice_number,
                        Tenant.name,
                        Tenant.company_name,
                    ],
                    query.search,
                )
            )
        statement = statement.order_by(Invoice.invoice_date.desc(), Invoice.created_at.desc())
        if unpaid:
            issued = list(
                self.session.scalars(statement.where(Invoice.status == InvoiceStatus.ISSUED))
            )
            totals, paid, _ = self._sums([i.id for i in issued])
            owed = [i for i in issued if paid[i.id] < totals[i.id]]
            start = (query.page - 1) * query.page_size
            return self._reads(owed[start : start + query.page_size]), len(owed)
        rows, total = paginate_rows(self.session, statement, query)
        return self._reads([r[0] for r in rows]), total

    def get(self, invoice_id: uuid.UUID) -> InvoiceRead:
        invoice = self._invoice(invoice_id)
        read = self._reads([invoice])[0]
        if invoice.status == InvoiceStatus.DRAFT:
            read.issue_problems = self._problems(invoice)
        return read

    def _problems(self, invoice: Invoice) -> list[str]:
        return issue_blockers(
            self.session,
            invoice,
            set(
                self.session.scalars(
                    select(InvoiceLine.category).where(InvoiceLine.invoice_id == invoice.id)
                )
            ),
            self.session.get(TenantOccupancy, invoice.contract_id) if invoice.contract_id else None,
            invoice_details(self.session, invoice),
        )

    def pdf(
        self, invoice_id: uuid.UUID, storage: Callable[[], ObjectStorage] | None = None
    ) -> tuple[str, bytes]:
        """Any invoice as a PDF; a draft or cancelled one is marked as such. ``storage`` is
        needed only for an issued invoice with a signature, which is never left out."""
        invoice = self._invoice(invoice_id)
        if invoice.origin == "HISTORICAL":
            # Only the original document is ever shown: never a copy made up here.
            if not invoice.source_file_path:
                raise ConflictError(
                    "This historical invoice has no copy of the original attached. Attach the "
                    "original PDF to see it."
                )
            try:
                if storage is None:
                    raise StorageError("File storage is not configured.")
                return invoice.invoice_number or invoice.reference, storage().get(
                    invoice.source_file_path
                )
            except StorageError as exc:
                raise ConflictError("The original PDF could not be read. Try again later.") from exc
        name = invoice.invoice_number or invoice.reference
        # An issued invoice is served exactly as it was saved when issued (22 Dec 2026).
        if invoice.status == InvoiceStatus.ISSUED and invoice.issued_pdf_path:
            return name, self._stored(storage, invoice.issued_pdf_path, "saved PDF")
        return name, self._render(invoice, storage)

    def _stored(self, storage: Callable[[], ObjectStorage] | None, path: str, what: str) -> bytes:
        try:
            if storage is None:
                raise StorageError("File storage is not configured.")
            return storage().get(path)
        except StorageError as exc:
            raise ConflictError(
                f"The {what} of this invoice could not be read. Try again later."
            ) from exc

    def _render(self, invoice: Invoice, storage: Callable[[], ObjectStorage] | None) -> bytes:
        """The PDF drawn from the invoice: an issued (or cancelled) one from what was kept
        when it was issued, a draft from the issuer's profile now."""
        signature = logo = None
        if invoice.seller_signature_path and invoice.status == InvoiceStatus.ISSUED:
            signature = self._stored(storage, invoice.seller_signature_path, "signature")
        if invoice.status == InvoiceStatus.DRAFT:
            issuer = resolve_issuer(self.session, invoice)
            logo_path = issuer.logo_path if issuer else None
            if logo_path and storage is not None:  # a draft is still shown without it
                logo = self._stored(storage, logo_path, "logo")
        elif invoice.seller_logo_path:
            logo = self._stored(storage, invoice.seller_logo_path, "logo")
        return invoice_pdf(self.session, invoice, self._reads([invoice])[0], signature, logo)

    def create(self, values: dict[str, Any]) -> InvoiceRead:
        account, tenant = self._account(values["account_id"])
        contract = self._contract_of(tenant, values.get("contract_id"))
        if values.get("gst_treatment") is None and values.get("gst_rate") is None:
            treatment, rate = contract_gst(contract)
            values = {**values, "gst_treatment": treatment, "gst_rate": rate}
        check_invoice_gst(values.get("gst_treatment"), values.get("gst_rate"))
        invoice = Invoice(**values, created_by=self.actor.id, updated_by=self.actor.id)
        self.session.add(invoice)
        flush(self.session)
        self.session.refresh(invoice, ["reference"])
        self._log(
            "invoices",
            "created",
            invoice.id,
            f"Invoice {invoice.reference} drafted for {tenant.name}.",
        )
        commit(self.session)
        return self.get(invoice.id)

    def update(self, invoice_id: uuid.UUID, values: dict[str, Any]) -> InvoiceRead:
        invoice = self._invoice(invoice_id, lock=True)
        self._draft(invoice)
        account, tenant = self._account(invoice.account_id)
        if "contract_id" in values:
            self._contract_of(tenant, values["contract_id"])
        changed = [k for k, v in values.items() if getattr(invoice, k) != v]
        if values.get("issuer_profile_id") is not None:
            chosen = values["issuer_profile_id"]
            property_id, _ = invoice_place(self.session, invoice)
            if property_id is None:
                raise BadRequestError("Choose the contract first: it says which property this is.")
            if chosen not in permitted_ids(self.session, property_id):
                raise ConflictError("That company is not allowed to invoice for this property.")
        for key in changed:
            setattr(invoice, key, values[key])
        if invoice.due_date and invoice.due_date < invoice.invoice_date:
            raise BadRequestError("The due date cannot be before the invoice date.")
        if (
            invoice.period_start
            and invoice.period_end
            and invoice.period_end < invoice.period_start
        ):
            raise BadRequestError("The period cannot end before it starts.")
        check_invoice_gst(invoice.gst_treatment, invoice.gst_rate)
        if changed:
            invoice.updated_by = self.actor.id
            self._log(
                "invoices",
                "updated",
                invoice.id,
                f"Invoice {invoice.reference} updated: {', '.join(changed)}.",
            )
        commit(self.session)
        return self.get(invoice.id)

    def set_lines(self, invoice_id: uuid.UUID, lines: list[dict[str, Any]]) -> InvoiceRead:
        invoice = self._invoice(invoice_id, lock=True)
        self._draft(invoice)
        account, tenant = self._account(invoice.account_id)
        contract_ids = set(
            self.session.scalars(
                select(TenantOccupancy.id).where(TenantOccupancy.tenant_id == tenant.id)
            )
        )
        expense_ids = [line["expense_id"] for line in lines if line.get("expense_id")]
        if len(set(expense_ids)) != len(expense_ids):
            raise BadRequestError("An expense is listed twice.")
        expenses = {
            e.id: e
            for e in self.session.scalars(
                select(ReimbursementExpense).where(ReimbursementExpense.id.in_(expense_ids))
            )
        }
        taken = set(
            self.session.scalars(
                select(InvoiceLine.expense_id).where(
                    InvoiceLine.expense_id.in_(expense_ids),
                    InvoiceLine.invoice_id != invoice.id,
                    InvoiceLine.expense_released.is_(False),
                )
            )
        )
        for line in lines:
            category = ChargeCategory(line["category"])
            expense_id = line.get("expense_id")
            if expense_id is None:
                continue
            if category != ChargeCategory.REIMBURSEMENT_FEE:
                raise BadRequestError("Only a Reimbursement Fee line can bill an expense.")
            expense = expenses.get(expense_id)
            if expense is None or expense.contract_id not in contract_ids:
                raise BadRequestError("The expense must belong to one of this account's contracts.")
            if expense.status != ReimbursementStatus.REVIEWED:
                raise BadRequestError("Only a reviewed expense can be invoiced.")
            if expense_id in taken:
                raise ConflictError("That expense is already on another invoice.")
            if expense.currency != invoice.currency:
                raise BadRequestError("The expense is in another currency than the invoice.")
            if Decimal(line["amount"]) != _expense_total(expense):
                raise BadRequestError(
                    "A reimbursed expense is billed at its reviewed total "
                    f"({expense.currency} {_expense_total(expense)})."
                )
        for old in self.session.scalars(
            select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id)
        ):
            self.session.delete(old)
        flush(self.session)
        for position, line in enumerate(lines):
            self.session.add(
                InvoiceLine(
                    invoice_id=invoice.id,
                    category=line["category"],
                    description=line["description"].strip(),
                    amount=line["amount"],
                    expense_id=line.get("expense_id"),
                    sort_order=position,
                )
            )
        invoice.updated_by = self.actor.id
        self._log(
            "invoices",
            "lines_set",
            invoice.id,
            f"Invoice {invoice.reference}: {len(lines)} line(s) set.",
        )
        commit(self.session)
        return self.get(invoice.id)

    def split(self, invoice_id: uuid.UUID, other_issuer_id: uuid.UUID) -> list[InvoiceRead]:
        """Share a draft half and half between its biller and another allowed biller: this
        draft keeps one half, a new draft for the other biller gets the other half. Each
        line is halved to the paisa (any odd paisa stays on this draft), so the two always
        add up to what this draft billed. Nothing is issued or sent."""
        invoice = self._invoice(invoice_id, lock=True)
        self._draft(invoice)
        _, tenant = self._account(invoice.account_id)
        if invoice.booking_id is not None:
            raise ConflictError("A booking has one invoice; it cannot be split between billers.")
        property_id, _ = invoice_place(self.session, invoice)
        if property_id is None:
            raise BadRequestError("Choose the contract first: it says which property this is.")
        current, current_name = self._issuer_of(invoice)
        if current is None:
            raise BadRequestError("Choose this invoice's biller first.")
        if other_issuer_id == current:
            raise BadRequestError("Choose a different biller for the other half.")
        if other_issuer_id not in permitted_ids(self.session, property_id):
            raise ConflictError("That company is not allowed to invoice for this property.")
        lines = list(
            self.session.scalars(
                select(InvoiceLine)
                .where(InvoiceLine.invoice_id == invoice.id)
                .order_by(InvoiceLine.sort_order)
            )
        )
        if not lines:
            raise ConflictError("Add the lines first; then split the invoice.")
        if any(line.expense_id for line in lines):
            raise ConflictError(
                "A reimbursed expense is billed whole; take it off before splitting."
            )
        copy = Invoice(
            account_id=invoice.account_id,
            contract_id=invoice.contract_id,
            invoice_date=invoice.invoice_date,
            due_date=invoice.due_date,
            period_start=invoice.period_start,
            period_end=invoice.period_end,
            currency=invoice.currency,
            notes=invoice.notes,
            gst_treatment=invoice.gst_treatment,
            gst_rate=invoice.gst_rate,
            issuer_profile_id=other_issuer_id,
            created_by=self.actor.id,
            updated_by=self.actor.id,
        )
        self.session.add(copy)
        flush(self.session)
        self.session.refresh(copy, ["reference"])
        invoice.issuer_profile_id = current  # fixed, so a later default change cannot move it
        invoice.updated_by = self.actor.id
        for line in lines:
            other = (line.amount / 2).quantize(Decimal("0.01"), ROUND_DOWN)
            line.amount = line.amount - other
            self.session.add(
                InvoiceLine(
                    invoice_id=copy.id,
                    category=line.category,
                    description=line.description,
                    amount=other,
                    sort_order=line.sort_order,
                )
            )
        other_name = self.session.scalar(
            select(CompanyProfile.legal_name).where(CompanyProfile.id == other_issuer_id)
        )
        message = (
            f"Invoice {invoice.reference} for {tenant.name} split half and half: "
            f"{current_name} keeps {invoice.reference}, {other_name} bills {copy.reference}."
        )
        self._log("invoices", "split", invoice.id, message)
        self._log("invoices", "created", copy.id, message)
        commit(self.session)
        return [self.get(invoice.id), self.get(copy.id)]

    def suggestions(self, invoice_id: uuid.UUID) -> list[LineSuggestion]:
        """From approved contract terms and reviewed expenses only; nothing is added until
        the admin saves the lines."""
        invoice = self._invoice(invoice_id)
        account, tenant = self._account(invoice.account_id)
        # An automatic draft already has its charge, and the other one has an invoice of its
        # own; offering either again invites charging twice.
        automatic = invoice.auto_key is not None
        for_maintenance = automatic and invoice.auto_key.startswith(f"{MAINTENANCE.key}:")
        saved = (
            set(
                self.session.scalars(
                    select(InvoiceLine.category).where(InvoiceLine.invoice_id == invoice.id)
                )
            )
            if automatic
            else set()
        )
        out: list[LineSuggestion] = []
        if invoice.contract_id:
            contract = self.session.get(TenantOccupancy, invoice.contract_id)
            members = group_members(self.session, contract) if contract else []
            rents = [m.monthly_rent for m in members]
            if (
                contract
                and ChargeCategory.SPACE_FEE not in saved
                and not for_maintenance
                and contract.status == ContractStatus.ACTIVE
                and all(r is not None for r in rents)
                and rents
            ):
                out.append(
                    LineSuggestion(
                        category=ChargeCategory.SPACE_FEE,
                        description=charge_description(self.session, LEASE, members),
                        amount=sum(rents),  # type: ignore[arg-type]
                        expense_id=None,
                        source=f"Contract {contract.reference}: agreed monthly rent",
                    )
                )
            # The agreed charge, or (only when there is none) what was charged last time.
            agreed = agreed_maintenance(members)
            amount, source = agreed, ""
            if agreed > 0 and contract:
                source = f"Contract {contract.reference}: agreed monthly maintenance"
            elif contract:
                previous = last_maintenance(
                    self.session,
                    [m.id for m in members],
                    invoice.period_start or invoice.invoice_date,
                    invoice.currency,
                )
                if previous is not None:
                    amount = previous[1]
                    source = f"As charged on {previous[0]}; check it still applies"
            separate = automatic and not for_maintenance and agreed > 0
            if contract and source and not separate and ChargeCategory.MAINTENANCE_FEE not in saved:
                out.append(
                    LineSuggestion(
                        category=ChargeCategory.MAINTENANCE_FEE,
                        description=charge_description(self.session, MAINTENANCE, members),
                        amount=amount,
                        expense_id=None,
                        source=source,
                    )
                )
        contract_ids = (
            [invoice.contract_id]
            if invoice.contract_id
            else list(
                self.session.scalars(
                    select(TenantOccupancy.id).where(TenantOccupancy.tenant_id == tenant.id)
                )
            )
        )
        out += open_expenses(self.session, contract_ids, invoice.currency)
        return out

    def issue(
        self, invoice_id: uuid.UUID, storage: Callable[[], ObjectStorage] | None = None
    ) -> InvoiceRead:
        """Issue a draft (the admin's approval), with the issuer's details, signature and
        logo kept as they are now, and its PDF saved. Never emails it."""
        invoice = self._invoice(invoice_id, lock=True)
        self._draft(invoice)
        totals, _, _ = self._sums([invoice.id])
        lines = self.session.scalar(
            select(func.count())
            .select_from(InvoiceLine)
            .where(InvoiceLine.invoice_id == invoice.id)
        )
        if not lines or totals[invoice.id] <= 0:
            raise ConflictError("Add at least one line with an amount before issuing.")
        problems = self._problems(invoice)
        if problems:
            raise ConflictError("Before this invoice is issued: " + " ".join(problems))
        details = invoice_details(self.session, invoice)
        signature = seller_signature(self.session, invoice)
        if details is None or signature is None:  # checked above; never issued unsigned
            raise ConflictError(f"Before this invoice is issued: {NO_SIGNATURE}")
        if has_gst(invoice.gst_treatment):
            gstin = details["seller"]["gstin"]
            number = take_number(self.session, gstin, financial_year(invoice.invoice_date))
            invoice.number_gstin, invoice.invoice_number = gstin, number
        invoice.status = InvoiceStatus.ISSUED.value
        invoice.issued_at = datetime.now(UTC)
        invoice.issued_by = self.actor.id
        invoice.issued_details = details
        invoice.seller_signature_path = signature
        issuer = resolve_issuer(self.session, invoice)
        invoice.issuer_profile_id = issuer.id  # type: ignore[union-attr]
        invoice.seller_logo_path = issuer.logo_path if issuer else None
        parts = invoice_totals(
            list(
                self.session.scalars(
                    select(InvoiceLine.amount).where(InvoiceLine.invoice_id == invoice.id)
                )
            ),
            invoice.gst_treatment,
            invoice.gst_rate,
        )
        allocate(self.session, invoice, parts.taxable)
        self._log(
            "invoices",
            "issued",
            invoice.id,
            f"Invoice {invoice.reference} issued"
            + (f" as {invoice.invoice_number}" if invoice.invoice_number else "")
            + f": {invoice.currency} {totals[invoice.id]}.",
        )
        flush(self.session)
        saved = self._save_pdf(invoice, storage)
        try:
            commit(self.session)
        except BaseException:
            if saved is not None:
                storage().delete(saved)  # type: ignore[misc]
            raise
        return self.get(invoice.id)

    def _save_pdf(
        self, invoice: Invoice, storage: Callable[[], ObjectStorage] | None
    ) -> str | None:
        """Draw the issued invoice and keep the file, so it is always served as issued.
        Without file storage (never on a server) nothing is saved and it is drawn again."""
        if storage is None:
            return None
        data = self._render(invoice, storage)
        path = f"invoices/{invoice.id}/issued-{uuid.uuid4().hex}.pdf"
        try:
            storage().put(path, data, "application/pdf")
        except StorageError as exc:
            self.session.rollback()
            raise ConflictError(
                "The invoice PDF could not be saved, so it was not issued. Try again."
            ) from exc
        invoice.issued_pdf_path = path
        return path

    def cancel(self, invoice_id: uuid.UUID, reason: str) -> InvoiceRead:
        invoice = self._invoice(invoice_id, lock=True)
        reason = reason.strip()
        if not reason:
            raise BadRequestError("Give a reason.")
        if invoice.status == InvoiceStatus.CANCELLED:
            raise ConflictError(f"Invoice {invoice.reference} is already cancelled.")
        if invoice.origin == "HISTORICAL":
            raise ConflictError(
                "A historical invoice is kept as it was issued and is not cancelled here."
            )
        if live_allocations(self.session, invoice.id):
            raise ConflictError(
                "Recorded or verified payments pay this invoice. Remove those allocations, or "
                "reject the unverified payments, first."
            )
        invoice.status = InvoiceStatus.CANCELLED.value
        invoice.issued_at = invoice.issued_at or datetime.now(UTC)
        invoice.cancelled_at = datetime.now(UTC)
        invoice.cancel_reason = reason
        release_expenses(self.session, invoice.id)
        self._log(
            "invoices",
            "cancelled",
            invoice.id,
            f"Invoice {invoice.reference} cancelled. Reason: {reason}",
        )
        commit(self.session)
        return self.get(invoice.id)

    # --- payments (app/services/payments.py) -------------------------------------------------

    def record_payment(self, invoice_id: uuid.UUID, values: dict[str, Any]) -> PaymentRead:
        return PaymentService(self.session, self.actor).record_for_invoice(invoice_id, values)

    # --- across accounts --------------------------------------------------------------------

    def _accounts(self, account_id: uuid.UUID | None) -> list[tuple[Account, Tenant]]:
        AccountService(self.session, self.actor).ensure()
        statement = (
            select(Account, Tenant)
            .join(Tenant, Tenant.id == Account.tenant_id)
            .order_by(func.lower(Tenant.name), Account.id)
        )
        if account_id is not None:
            statement = statement.where(Account.id == account_id)
        return [(a, t) for a, t in self.session.execute(statement)]

    def balances(self, account_id: uuid.UUID | None = None) -> list[BalanceRead]:
        accounts = self._accounts(account_id)
        ids = [a.id for a, _ in accounts]
        if not ids:
            return []
        invoices = list(
            self.session.scalars(
                select(Invoice).where(
                    Invoice.account_id.in_(ids), Invoice.status == InvoiceStatus.ISSUED
                )
            )
        )
        totals, paid, waiting = self._sums([i.id for i in invoices])
        rows: dict[tuple[uuid.UUID, str], dict[str, Any]] = {}

        def row(account: uuid.UUID, currency: str) -> dict[str, Any]:
            return rows.setdefault(
                (account, currency),
                {"invoiced": ZERO, "paid": ZERO, "waiting": ZERO, "open": 0, "deposits": ZERO},
            )

        for i in invoices:
            r = row(i.account_id, i.currency)
            r["invoiced"] += totals[i.id]
            r["paid"] += paid[i.id]
            r["waiting"] += waiting[i.id]
            r["open"] += int(paid[i.id] < totals[i.id])
        tenant_of = {a.id: t for a, t in accounts}
        account_of = {t.id: a.id for a, t in accounts}
        for tenant_id, currency, deposit in self.session.execute(
            select(
                TenantOccupancy.tenant_id,
                TenantOccupancy.currency,
                TenantOccupancy.security_deposit,
            ).where(
                TenantOccupancy.tenant_id.in_(account_of),
                TenantOccupancy.status == ContractStatus.ACTIVE,
                TenantOccupancy.security_deposit.is_not(None),
            )
        ):
            row(account_of[tenant_id], currency)["deposits"] += deposit
        for a, _ in accounts:
            row(a.id, "INR")  # every account shows, even with nothing invoiced yet
        # Received but not allocated: shown apart, never taken off what is owed.
        unallocated = account_unallocated(self.session, ids)
        for key in unallocated:
            row(*key)
        return [
            BalanceRead(
                account_id=account,
                tenant_name=tenant_of[account].name,
                currency=currency,
                invoiced=r["invoiced"],
                paid=r["paid"],
                awaiting_verification=r["waiting"],
                outstanding=r["invoiced"] - r["paid"],
                open_invoices=r["open"],
                deposits_held=r["deposits"],
                unallocated_received=unallocated.get((account, currency), (ZERO, ZERO))[0],
                unallocated_pending=unallocated.get((account, currency), (ZERO, ZERO))[1],
            )
            for (account, currency), r in sorted(
                rows.items(), key=lambda kv: (tenant_of[kv[0][0]].name.lower(), kv[0][1])
            )
        ]

    def deposits(self, account_id: uuid.UUID | None = None) -> list[DepositRow]:
        accounts = self._accounts(account_id)
        account_of = {t.id: (a.id, t.name) for a, t in accounts}
        if not account_of:
            return []
        contracts = list(
            self.session.scalars(
                select(TenantOccupancy)
                .where(
                    TenantOccupancy.tenant_id.in_(account_of),
                    TenantOccupancy.status == ContractStatus.ACTIVE,
                    TenantOccupancy.security_deposit.is_not(None),
                )
                .order_by(TenantOccupancy.start_date.desc(), TenantOccupancy.id)
            )
        )
        reads = {r.id: r for r in ContractService(self.session, self.actor).to_read(contracts)}
        return [
            DepositRow(
                account_id=account_of[c.tenant_id][0],
                tenant_name=account_of[c.tenant_id][1],
                contract_id=c.id,
                contract_reference=c.reference,
                contract_status=reads[c.id].status,
                property_name=reads[c.id].property_name,
                amount=c.security_deposit,  # type: ignore[arg-type]
                currency=c.currency,
            )
            for c in contracts
        ]

    def spaces_and_bookings(self, account_id: uuid.UUID | None = None) -> list[SpaceBookingRow]:
        accounts = self._accounts(account_id)
        account_of = {t.id: (a.id, t.name) for a, t in accounts}
        if not account_of:
            return []
        contracts = list(
            self.session.scalars(
                select(TenantOccupancy).where(TenantOccupancy.tenant_id.in_(account_of))
            )
        )
        rows: list[SpaceBookingRow] = []
        for r in ContractService(self.session, self.actor).to_read(contracts):
            if r.status == ContractStatus.ACTIVE and r.holds_inventory:
                rows.append(
                    SpaceBookingRow(
                        account_id=account_of[r.tenant_id][0],
                        tenant_name=account_of[r.tenant_id][1],
                        kind="CONTRACT",
                        reference=r.reference,
                        property_name=r.property_name,
                        space_name=r.space_name,
                        starts=r.start_date,
                        ends=r.end_date,
                        status=r.status,
                    )
                )
        today = business_today()
        for booking, prop, space in self.session.execute(
            select(Booking, Property.name, Space.name)
            .join(Property, Property.id == Booking.property_id)
            .outerjoin(Space, Space.id == Booking.space_id)
            .where(
                Booking.tenant_id.in_(account_of),
                Booking.status != BookingStatus.CANCELLED,
                or_(Booking.end_at.is_(None), func.date(Booking.end_at) >= today),
            )
            .order_by(Booking.start_at)
        ):
            rows.append(
                SpaceBookingRow(
                    account_id=account_of[booking.tenant_id][0],
                    tenant_name=account_of[booking.tenant_id][1],
                    kind="BOOKING",
                    reference=booking.reference,
                    property_name=prop,
                    space_name=space,
                    starts=booking.start_at.date(),
                    ends=booking.end_at.date() if booking.end_at else None,
                    status=booking.status,
                )
            )
        rows.sort(key=lambda r: (r.tenant_name.lower(), r.starts))
        return rows
