"""Invoices, payments, balances, deposits, and spaces and bookings across tenant accounts.
Administrators only. Amounts and dates are as entered; nothing is calculated except sums of
lines and of verified payments, and GST at the rate on the invoice. Deposits and advances
are never invoiced or paid here."""

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Response, UploadFile

from app.api.dependencies import (
    CanCleanUpInvoices,
    CanManageInvoices,
    CanRecordPayments,
    CanViewAccounts,
    CanViewDeposits,
    CanViewPayments,
    DbSession,
    ListParams,
)
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.api.v1.endpoints.files import Storage, StorageFactory
from app.core.errors import ConflictError
from app.models.enums import InvoiceStatus, PaymentMethod, PaymentPurpose, PaymentStatus
from app.schemas.agreement import LinkRead
from app.schemas.common import Page
from app.schemas.invoice import (
    AccountPaymentCreate,
    Allocate,
    BalanceRead,
    BillingRow,
    CleanupPreview,
    DeleteDraft,
    DepositRow,
    InvoiceCreate,
    InvoiceEmailResult,
    InvoiceGenerate,
    InvoiceLines,
    InvoicePreview,
    InvoiceRead,
    InvoiceSplit,
    InvoiceUpdate,
    LedgerPage,
    LedgerRow,
    LineSuggestion,
    MonthlyDraftsResult,
    PaymentCreate,
    PaymentRead,
    PropertyInvoiceSummary,
    Reason,
    SpaceBookingRow,
    TenantInvoiceSummary,
    YearTally,
)
from app.services.account_ledger import (
    SORTS,
    billing_month,
    ledger,
    ledger_page,
    periods,
    property_summaries,
    tenant_summaries,
)
from app.services.email import configured as email_configured
from app.services.invoice_cleanup import InvoiceCleanup
from app.services.invoice_drafts import MonthlyDrafts
from app.services.invoice_emails import email_invoice
from app.services.invoice_generation import InvoiceGeneration
from app.services.invoices import InvoiceService
from app.services.payments import LINK_SECONDS, PROOF_MAX_BYTES, PaymentService

router = APIRouter(tags=["Accounts billing"], responses=PROTECTED)
STEP = {409: _error("Not allowed in the current status; the message says why.")}
NO_PDF = {409: _error("The PDF cannot be made yet; the message says why.")}
BAD = {400: _error("A value breaks a rule (account, contract, expense, dates).")}


def pdf_response(reference: str, data: bytes) -> Response:
    return Response(
        content=data,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{reference}.pdf"',
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/invoices", response_model=Page[InvoiceRead], summary="Invoices")
def list_invoices(
    admin: CanViewAccounts,
    session: DbSession,
    query: ListParams,
    account_id: uuid.UUID | None = None,
    status: InvoiceStatus | None = None,
    issuer_profile_id: uuid.UUID | None = None,
    unpaid: bool = False,
) -> Page[InvoiceRead]:
    """Newest first. `search` matches the reference, tenant and company. `issuer_profile_id`:
    issued by that billing entity. `unpaid`: issued, with something left to pay."""
    items, total = InvoiceService(session, admin).invoices(
        query,
        account_id=account_id,
        status=status,
        issuer_profile_id=issuer_profile_id,
        unpaid=unpaid,
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.post(
    "/invoices",
    response_model=InvoiceRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD},
    summary="Draft an invoice",
)
def create_invoice(
    admin: CanManageInvoices, session: DbSession, body: InvoiceCreate
) -> InvoiceRead:
    return InvoiceService(session, admin).create(body.model_dump())


@router.post(
    "/invoices/generate/preview",
    response_model=InvoicePreview,
    responses={**NOT_FOUND, **STEP},
    summary="Work out an invoice from a contract, without saving it",
)
def preview_generated_invoice(
    admin: CanManageInvoices, session: DbSession, body: InvoiceGenerate
) -> InvoicePreview:
    """The amounts, GST, total and the issuer's full details, as the draft would have them,
    and what would stop it being issued. Saves nothing."""
    return InvoiceGeneration(session, admin).preview(body)


@router.post(
    "/invoices/generate",
    response_model=InvoiceRead,
    status_code=201,
    responses={**NOT_FOUND, **STEP},
    summary="Make the draft invoice for a contract, fee and billing period",
)
def generate_invoice(
    admin: CanManageInvoices, session: DbSession, body: InvoiceGenerate
) -> InvoiceRead:
    """Worked out as the automatic drafts are; a period's fee is drafted once. Never
    issued or emailed: an admin issues it."""
    return InvoiceGeneration(session, admin).create(body)


@router.post(
    "/invoices/monthly-drafts",
    response_model=MonthlyDraftsResult,
    summary="Make the missing monthly drafts now",
)
def make_monthly_drafts(admin: CanManageInvoices, session: DbSession) -> MonthlyDraftsResult:
    """One draft per active contract for its current month; safe to repeat. Contracts
    that were not drafted are listed with the reason. Nothing is issued."""
    return MonthlyDrafts(session, admin).run()


@router.get(
    "/invoices/{invoice_id}/pdf",
    response_class=Response,
    responses={**NOT_FOUND, 200: {"content": {"application/pdf": {}}}, **NO_PDF},
    summary="An invoice as a PDF",
)
def invoice_pdf(
    admin: CanViewAccounts, session: DbSession, storage: StorageFactory, invoice_id: uuid.UUID
) -> Response:
    """A draft or cancelled invoice is marked as such on every page."""
    return pdf_response(*InvoiceService(session, admin).pdf(invoice_id, storage))


@router.get(
    "/account-ledger",
    response_model=list[LedgerRow],
    summary="Invoices by company, property, customer, financial year and month",
)
def account_ledger(
    admin: CanViewAccounts,
    session: DbSession,
    company_id: uuid.UUID | None = None,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    financial_year: str | None = None,
    month: str | None = None,
) -> list[LedgerRow]:
    """Read from the invoices: a month with no invoice never appears."""
    return [
        LedgerRow.model_validate(r)
        for r in ledger(
            session,
            admin,
            company_id=company_id,
            property_id=property_id,
            tenant_id=tenant_id,
            fy=financial_year,
            month=month,
        )
    ]


@router.get(
    "/invoice-ledger",
    response_model=LedgerPage,
    summary="One page of invoices, filtered on the server, with the totals of all that match",
)
def invoice_ledger(
    admin: CanViewAccounts,
    session: DbSession,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    company_id: Annotated[
        uuid.UUID | None, Query(description="The issuing billing entity (worked out for drafts).")
    ] = None,
    origin: Annotated[
        Literal["APP", "HISTORICAL"] | None,
        Query(description="APP: made in this app. HISTORICAL: recorded from before it."),
    ] = None,
    financial_year: Annotated[str | None, Query(pattern=r"^[0-9]{4}-[0-9]{2}$")] = None,
    month: Annotated[str | None, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")] = None,
    invoice_date_from: date | None = None,
    invoice_date_to: date | None = None,
    due_date_from: date | None = None,
    due_date_to: date | None = None,
    status: InvoiceStatus | None = None,
    purpose: Literal["LEASE", "MAINTENANCE"] | None = None,
    payment_state: Literal["UNPAID", "PARTLY_PAID", "PAID"] | None = None,
    overdue: bool | None = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    sort: Annotated[str, Query(pattern="^(" + "|".join(SORTS) + ")$")] = "invoice_date",
    descending: bool = True,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
) -> LedgerPage:
    """Read only. Overdue: issued, past its due date in India and not fully paid."""
    return LedgerPage.model_validate(
        ledger_page(
            session,
            admin,
            property_id=property_id,
            tenant_id=tenant_id,
            contract_id=contract_id,
            company_id=company_id,
            origin=origin,
            fy=financial_year,
            month=month,
            invoice_dates=(invoice_date_from, invoice_date_to),
            due_dates=(due_date_from, due_date_to),
            status=status,
            purpose=purpose,
            payment_state=payment_state,
            overdue=overdue,
            search=search,
            sort=sort,
            descending=descending,
            page=page,
            page_size=page_size,
        )
    )


@router.get(
    "/invoice-navigator/properties",
    response_model=list[PropertyInvoiceSummary],
    summary="Invoices page, level 1: every property, with or without invoices",
)
def navigator_properties(
    admin: CanViewAccounts, session: DbSession
) -> list[PropertyInvoiceSummary]:
    return [PropertyInvoiceSummary.model_validate(r) for r in property_summaries(session)]


@router.get(
    "/invoice-navigator/properties/{property_id}/tenants",
    response_model=list[TenantInvoiceSummary],
    responses=NOT_FOUND,
    summary="Invoices page, level 2: the tenants of a property, through contracts or invoices",
)
def navigator_tenants(
    admin: CanViewAccounts, session: DbSession, property_id: uuid.UUID
) -> list[TenantInvoiceSummary]:
    return [TenantInvoiceSummary.model_validate(r) for r in tenant_summaries(session, property_id)]


@router.get(
    "/invoice-navigator/properties/{property_id}/tenants/{tenant_id}/periods",
    response_model=list[YearTally],
    summary="Invoices page, levels 3 and 4: financial years (April to March) and months",
)
def navigator_periods(
    admin: CanViewAccounts, session: DbSession, property_id: uuid.UUID, tenant_id: uuid.UUID
) -> list[YearTally]:
    return [YearTally.model_validate(r) for r in periods(session, property_id, tenant_id)]


@router.get(
    "/billing-month",
    response_model=list[BillingRow],
    summary="Expected charges against billed, issued and paid, per contract, for a month",
)
def billing_month_view(
    admin: CanViewAccounts,
    session: DbSession,
    month: Annotated[str, Query(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")],
    property_id: uuid.UUID | None = None,
) -> list[BillingRow]:
    """Read only: opening a month never makes or issues an invoice."""
    return [BillingRow.model_validate(r) for r in billing_month(session, admin, month, property_id)]


@router.get(
    "/invoices/cleanup-preview",
    response_model=CleanupPreview,
    summary="Every invoice, and which drafts may be unwanted (a dry run)",
)
def invoice_cleanup_preview(admin: CanCleanUpInvoices, session: DbSession) -> CleanupPreview:
    """Nothing changes. Only a draft made by hand can be deleted; an automatic draft is
    cancelled with a reason; an issued invoice is cancelled, never deleted."""
    return CleanupPreview.model_validate(InvoiceCleanup(session, admin).preview())


@router.post(
    "/invoices/{invoice_id}/delete",
    status_code=204,
    responses={**NOT_FOUND, **STEP},
    summary="Delete a draft made by hand (type its reference to confirm)",
)
def delete_draft_invoice(
    admin: CanCleanUpInvoices, session: DbSession, invoice_id: uuid.UUID, body: DeleteDraft
) -> Response:
    InvoiceCleanup(session, admin).delete_draft(invoice_id, body.confirm)
    return Response(status_code=204)


@router.get(
    "/invoices/{invoice_id}", response_model=InvoiceRead, responses=NOT_FOUND, summary="An invoice"
)
def get_invoice(admin: CanViewAccounts, session: DbSession, invoice_id: uuid.UUID) -> InvoiceRead:
    return InvoiceService(session, admin).get(invoice_id)


@router.patch(
    "/invoices/{invoice_id}",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Edit a draft invoice",
)
def update_invoice(
    admin: CanManageInvoices, session: DbSession, invoice_id: uuid.UUID, body: InvoiceUpdate
) -> InvoiceRead:
    return InvoiceService(session, admin).update(invoice_id, body.model_dump(exclude_unset=True))


@router.put(
    "/invoices/{invoice_id}/lines",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Set a draft invoice's lines",
)
def set_lines(
    admin: CanManageInvoices, session: DbSession, invoice_id: uuid.UUID, body: InvoiceLines
) -> InvoiceRead:
    """Space Fee, Maintenance Fee and Reimbursement Fee lines, amounts as entered. A
    Reimbursement Fee line may bill a reviewed expense, once, at its reviewed amount."""
    return InvoiceService(session, admin).set_lines(
        invoice_id, [line.model_dump() for line in body.lines]
    )


@router.get(
    "/invoices/{invoice_id}/suggestions",
    response_model=list[LineSuggestion],
    responses=NOT_FOUND,
    summary="Lines suggested from the contract and reviewed expenses",
)
def suggestions(
    admin: CanManageInvoices, session: DbSession, invoice_id: uuid.UUID
) -> list[LineSuggestion]:
    """Read-only: the contract's agreed monthly rent and reviewed expenses not yet invoiced."""
    return InvoiceService(session, admin).suggestions(invoice_id)


@router.post(
    "/invoices/{invoice_id}/issue",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **STEP},
    summary="Issue a draft invoice",
)
def issue_invoice(
    admin: CanManageInvoices, session: DbSession, storage: StorageFactory, invoice_id: uuid.UUID
) -> InvoiceRead:
    """The admin's approval. Saves its PDF; never emails it (14 Dec 2026): an admin sends it
    with /email."""
    return InvoiceService(session, admin).issue(invoice_id, storage)


@router.post(
    "/invoices/{invoice_id}/email",
    response_model=InvoiceEmailResult,
    responses={**NOT_FOUND, **STEP},
    summary="Email an issued invoice to its tenant (again)",
)
def email_invoice_again(
    admin: CanManageInvoices, session: DbSession, storage: StorageFactory, invoice_id: uuid.UUID
) -> InvoiceEmailResult:
    """The PDF to the tenant's email address. Recorded in the invoice's history."""
    if not email_configured():
        raise ConflictError("Email is not set up on this server.")
    InvoiceService(session, admin).get(invoice_id)  # 404 when it does not exist
    outcome = email_invoice(session, admin, invoice_id, storage, again=True)
    return InvoiceEmailResult(emailed_to=outcome.sent_to, problem=outcome.problem)


@router.post(
    "/invoices/{invoice_id}/split",
    response_model=list[InvoiceRead],
    responses={**NOT_FOUND, **STEP},
    summary="Split a draft half and half between two billers",
)
def split_invoice(
    admin: CanManageInvoices, session: DbSession, invoice_id: uuid.UUID, body: InvoiceSplit
) -> list[InvoiceRead]:
    """This draft keeps half; a new draft for the other biller gets the other half. The two
    add up to the original. Nothing is issued or sent."""
    return InvoiceService(session, admin).split(invoice_id, body.issuer_profile_id)


@router.post(
    "/invoices/{invoice_id}/cancel",
    response_model=InvoiceRead,
    responses={**NOT_FOUND, **STEP},
    summary="Cancel an invoice (with a reason)",
)
def cancel_invoice(
    admin: CanManageInvoices, session: DbSession, invoice_id: uuid.UUID, body: Reason
) -> InvoiceRead:
    """Not while a payment is recorded or verified. Releases billed expenses."""
    return InvoiceService(session, admin).cancel(invoice_id, body.reason)


@router.post(
    "/invoices/{invoice_id}/payments",
    response_model=PaymentRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Record a payment against an invoice",
)
def record_payment(
    admin: CanRecordPayments, session: DbSession, invoice_id: uuid.UUID, body: PaymentCreate
) -> PaymentRead:
    """It counts once verified. Never more than is left to pay; a reference only once."""
    return InvoiceService(session, admin).record_payment(invoice_id, body.model_dump())


@router.get("/payments", response_model=Page[PaymentRead], summary="Payments")
def list_payments(
    admin: CanViewPayments,
    session: DbSession,
    query: ListParams,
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
) -> Page[PaymentRead]:
    """``unallocated``: recorded or verified payments with money not allocated yet (never a
    security deposit). ``purpose``: invoice payments, advances or security deposits."""
    items, total = PaymentService(session, admin).list(
        query,
        account_id=account_id,
        invoice_id=invoice_id,
        status=status,
        unallocated=unallocated,
        purpose=purpose,
        company_profile_id=company_profile_id,
        tenant_id=tenant_id,
        property_id=property_id,
        method=method,
        paid_from=paid_from,
        paid_to=paid_to,
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.post(
    "/payments/{payment_id}/verify",
    response_model=PaymentRead,
    responses={**NOT_FOUND, **STEP},
    summary="Verify a recorded payment",
)
def verify_payment(
    admin: CanRecordPayments, session: DbSession, payment_id: uuid.UUID
) -> PaymentRead:
    return PaymentService(session, admin).verify(payment_id)


@router.post(
    "/payments/{payment_id}/reject",
    response_model=PaymentRead,
    responses={**NOT_FOUND, **STEP},
    summary="Reject a recorded payment (with a reason)",
)
def reject_payment(
    admin: CanRecordPayments, session: DbSession, payment_id: uuid.UUID, body: Reason
) -> PaymentRead:
    return PaymentService(session, admin).reject(payment_id, body.reason)


@router.post(
    "/accounts/{account_id}/payments",
    response_model=PaymentRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Record a payment for an account, allocated now or later",
)
def record_account_payment(
    admin: CanRecordPayments, session: DbSession, account_id: uuid.UUID, body: AccountPaymentCreate
) -> PaymentRead:
    """It counts once verified. Allocations never exceed the payment or what an invoice has
    left; money not allocated is kept apart and never taken off what is owed."""
    values = body.model_dump(exclude={"allocations"})
    return PaymentService(session, admin).record(
        account_id, values, [a.model_dump() for a in body.allocations]
    )


@router.get(
    "/payments/{payment_id}", response_model=PaymentRead, responses=NOT_FOUND, summary="A payment"
)
def get_payment(admin: CanViewPayments, session: DbSession, payment_id: uuid.UUID) -> PaymentRead:
    return PaymentService(session, admin).get(payment_id)


@router.post(
    "/payments/{payment_id}/allocations",
    response_model=PaymentRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Allocate part of a payment to an invoice",
)
def allocate_payment(
    admin: CanRecordPayments, session: DbSession, payment_id: uuid.UUID, body: Allocate
) -> PaymentRead:
    return PaymentService(session, admin).allocate(payment_id, body.invoice_id, body.amount)


@router.post(
    "/payment-allocations/{allocation_id}/remove",
    response_model=PaymentRead,
    responses={**NOT_FOUND, **STEP},
    summary="Remove an allocation (with a reason); it is kept as history",
)
def remove_allocation(
    admin: CanRecordPayments, session: DbSession, allocation_id: uuid.UUID, body: Reason
) -> PaymentRead:
    return PaymentService(session, admin).remove_allocation(allocation_id, body.reason)


@router.post(
    "/payments/{payment_id}/reverse",
    response_model=PaymentRead,
    responses={**NOT_FOUND, **STEP},
    summary="Reverse a verified payment that did not stay received (with a reason)",
)
def reverse_payment(
    admin: CanRecordPayments, session: DbSession, payment_id: uuid.UUID, body: Reason
) -> PaymentRead:
    """Its invoices are owed again. It is never deleted."""
    return PaymentService(session, admin).reverse(payment_id, body.reason)


@router.put(
    "/payments/{payment_id}/proof",
    response_model=PaymentRead,
    responses={**NOT_FOUND, **STEP, 400: _error("Not a PDF or image, or larger than 10 MB.")},
    summary="Add or replace the proof of payment (until it is verified)",
)
def put_payment_proof(
    admin: CanRecordPayments,
    session: DbSession,
    storage: Storage,
    payment_id: uuid.UUID,
    file: UploadFile,
) -> PaymentRead:
    return PaymentService(session, admin).set_proof(
        payment_id, file.file.read(PROOF_MAX_BYTES + 1), file.filename, storage
    )


@router.get(
    "/payments/{payment_id}/proof",
    response_model=LinkRead,
    responses=NOT_FOUND,
    summary="A short-lived link to the proof of payment",
)
def get_payment_proof(
    admin: CanViewPayments, session: DbSession, storage: Storage, payment_id: uuid.UUID
) -> LinkRead:
    return LinkRead(
        url=PaymentService(session, admin).proof_link(payment_id, storage), expires_in=LINK_SECONDS
    )


@router.get("/billing/balances", response_model=list[BalanceRead], summary="Balances by account")
def balances(
    admin: CanViewAccounts, session: DbSession, account_id: uuid.UUID | None = None
) -> list[BalanceRead]:
    """Issued minus verified, per account and currency. Deposits are shown apart."""
    return InvoiceService(session, admin).balances(account_id)


@router.get("/billing/deposits", response_model=list[DepositRow], summary="Security deposits")
def deposits(
    admin: CanViewDeposits, session: DbSession, account_id: uuid.UUID | None = None
) -> list[DepositRow]:
    """Agreed in approved contracts; held for the tenant, never revenue (BR-030)."""
    return InvoiceService(session, admin).deposits(account_id)


@router.get(
    "/billing/spaces-bookings",
    response_model=list[SpaceBookingRow],
    summary="Spaces held and current bookings by account",
)
def spaces_and_bookings(
    admin: CanViewAccounts, session: DbSession, account_id: uuid.UUID | None = None
) -> list[SpaceBookingRow]:
    return InvoiceService(session, admin).spaces_and_bookings(account_id)
