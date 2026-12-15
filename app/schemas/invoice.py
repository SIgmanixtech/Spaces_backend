"""Invoices, payments, balances, deposits, and spaces and bookings across accounts.
Admin only. Amounts are as entered; nothing is calculated except sums of lines and of
verified payments, and GST at the rate on the invoice."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import ClassVar, Literal, Self

from pydantic import Field, model_validator

from app.models.enums import (
    ChargeCategory,
    InvoiceStatus,
    PaymentMethod,
    PaymentStatus,
    TaxTreatment,
)
from app.schemas.common import InputSchema, ReadSchema, UpdateSchema

_Amount = Field(ge=0, max_digits=12, decimal_places=2)


class InvoiceCreate(InputSchema):
    account_id: uuid.UUID
    contract_id: uuid.UUID | None = Field(default=None, description="One of the account's.")
    invoice_date: date
    due_date: date | None = Field(default=None, description="As agreed; never calculated.")
    period_start: date | None = None
    period_end: date | None = None
    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    notes: str | None = Field(default=None, max_length=5000)
    gst_treatment: TaxTreatment | None = Field(
        default=None, description="Empty: as recorded on the contract, if any."
    )
    gst_rate: Decimal | None = Field(
        default=None,
        gt=0,
        le=100,
        max_digits=5,
        decimal_places=2,
        description="Only with INCLUDED or ADDITIONAL. Never assumed.",
    )

    @model_validator(mode="after")
    def _dates(self) -> Self:
        if self.due_date and self.due_date < self.invoice_date:
            raise ValueError("The due date cannot be before the invoice date.")
        if self.period_start and self.period_end and self.period_end < self.period_start:
            raise ValueError("The period cannot end before it starts.")
        return self


class InvoiceUpdate(UpdateSchema):
    """Only a draft."""

    required_fields: ClassVar[frozenset[str]] = frozenset({"invoice_date", "currency"})

    contract_id: uuid.UUID | None = None
    issuer_profile_id: uuid.UUID | None = Field(
        default=None,
        description="The company to issue it (14 Dec 2026): one allowed for its property. "
        "Null: the space's default issuer, else the property's company.",
    )
    invoice_date: date | None = None
    due_date: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    notes: str | None = Field(default=None, max_length=5000)
    gst_treatment: TaxTreatment | None = Field(
        default=None, description="Null: no GST is worked out."
    )
    gst_rate: Decimal | None = Field(
        default=None,
        gt=0,
        le=100,
        max_digits=5,
        decimal_places=2,
        description="Only with INCLUDED or ADDITIONAL. Never assumed.",
    )


class InvoiceLineInput(InputSchema):
    category: ChargeCategory
    description: str = Field(min_length=1, max_length=500)
    amount: Decimal = _Amount
    expense_id: uuid.UUID | None = Field(
        default=None, description="A reviewed expense (Reimbursement Fee lines only)."
    )


class InvoiceLines(InputSchema):
    lines: list[InvoiceLineInput] = Field(max_length=100)


class Reason(InputSchema):
    reason: str = Field(min_length=1, max_length=1000)


class InvoiceLineRead(ReadSchema):
    id: uuid.UUID
    category: ChargeCategory
    description: str
    amount: Decimal
    expense_id: uuid.UUID | None


class CategoryTotal(ReadSchema):
    category: ChargeCategory
    amount: Decimal


class InvoiceRead(ReadSchema):
    id: uuid.UUID
    reference: str
    invoice_number: str | None = Field(
        default=None,
        description="The tax invoice number, given when it is issued, e.g. INV 26-27-065.",
    )
    gst_treatment: TaxTreatment | None = None
    gst_rate: Decimal | None = None
    taxable: Decimal = Field(default=Decimal(0), description="The charges before GST.")
    cgst: Decimal = Decimal(0)
    sgst: Decimal = Decimal(0)
    round_off: Decimal = Field(
        default=Decimal(0), description="Already in the total, to make it whole rupees."
    )
    issue_problems: list[str] = Field(
        default_factory=list,
        description="One draft only (not in lists): what stops it from being issued.",
    )
    property_id: uuid.UUID | None = Field(
        default=None, description="The property of its contract or booking."
    )
    issuer_id: uuid.UUID | None = Field(
        default=None, description="The issuing company (chosen, default, or as issued)."
    )
    issuer_name: str | None = None
    email_status: Literal["NOT_SENT", "SENT", "FAILED"] = "NOT_SENT"
    email_recipient: str | None = Field(default=None, description="Masked.")
    email_sent_at: datetime | None = None
    email_error: str | None = None
    email_attempts: int = 0
    allocations: list["InvoiceAllocationRead"] = Field(
        default_factory=list,
        description="Internal shares of the taxable amount (issued invoices only). Never "
        "invoiced; the customer owes the invoice total only.",
    )
    emailed_to: str | None = Field(
        default=None,
        description="Only in the reply to issuing: the tenant's address it was emailed to, masked.",
    )
    email_problem: str | None = Field(
        default=None, description="Only in the reply to issuing: why it was not emailed."
    )
    account_id: uuid.UUID
    tenant_name: str
    contract_id: uuid.UUID | None
    contract_reference: str | None
    booking_id: uuid.UUID | None
    booking_reference: str | None
    automatic: Literal["MONTHLY", "BOOKING"] | None = Field(
        description="How the draft was made automatically; null when an admin made it."
    )
    purpose: Literal["LEASE", "MAINTENANCE"] | None = Field(
        description="For a contract's invoice that charges only rent or only maintenance."
    )
    status: InvoiceStatus
    payment_state: Literal["UNPAID", "PARTLY_PAID", "PAID"] | None = Field(
        description="Issued invoices only; from verified payments."
    )
    invoice_date: date
    due_date: date | None
    period_start: date | None
    period_end: date | None
    currency: str
    notes: str | None
    lines: list[InvoiceLineRead]
    category_totals: list[CategoryTotal] = Field(description="Each category separately.")
    total: Decimal = Field(
        description="The sum of the lines; with GST, what is to be paid, in whole rupees."
    )
    paid: Decimal = Field(description="Verified payments.")
    awaiting_verification: Decimal
    outstanding: Decimal = Field(description="Total minus verified payments.")
    issued_at: datetime | None
    cancelled_at: datetime | None
    cancel_reason: str | None
    created_at: datetime
    updated_at: datetime


class SkippedContract(ReadSchema):
    contract_reference: str
    tenant_name: str
    reason: str


class MonthlyDraftsResult(ReadSchema):
    created: list[str] = Field(description="References of the new drafts.")
    already_drafted: int = Field(description="Drafts already made for the current periods.")
    skipped: list[SkippedContract] = Field(description="Not drafted, and why.")


class LineSuggestion(ReadSchema):
    category: ChargeCategory
    description: str
    amount: Decimal
    expense_id: uuid.UUID | None
    source: str = Field(description="Where it comes from (the contract, a reviewed expense).")


class AllocationInput(InputSchema):
    invoice_id: uuid.UUID
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)


class AllocationRead(ReadSchema):
    id: uuid.UUID
    invoice_id: uuid.UUID
    invoice_reference: str = Field(description="The printed number, else the reference.")
    amount: Decimal
    removed_at: datetime | None = Field(description="Removed allocations are kept as history.")
    remove_reason: str | None
    created_at: datetime


class PaymentCreate(InputSchema):
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    paid_on: date
    method: PaymentMethod
    external_reference: str | None = Field(
        default=None, max_length=100, description="Bank / UPI reference or cheque number."
    )
    notes: str | None = Field(default=None, max_length=2000)


class AccountPaymentCreate(PaymentCreate):
    """A payment for an account, allocated now to some of its issued invoices, or later."""

    currency: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    allocations: list[AllocationInput] = Field(default_factory=list, max_length=50)


class Allocate(AllocationInput):
    pass


class PaymentRead(ReadSchema):
    id: uuid.UUID
    reference: str
    account_id: uuid.UUID
    tenant_name: str
    invoice_id: uuid.UUID | None = Field(
        description="When it pays exactly one invoice; see allocations otherwise."
    )
    invoice_reference: str
    allocations: list[AllocationRead] = Field(default_factory=list)
    allocated: Decimal = Field(default=Decimal(0), description="Allocations not removed.")
    unallocated: Decimal = Field(
        default=Decimal(0), description="Not allocated yet (recorded or verified payments)."
    )
    amount: Decimal
    currency: str
    paid_on: date
    method: PaymentMethod
    external_reference: str | None
    status: PaymentStatus = Field(
        description="RECORDED: pending verification, not counted. VERIFIED: counted. "
        "REJECTED: never counted. REVERSED: counted no longer."
    )
    notes: str | None
    recorded_by_name: str | None = None
    verified_at: datetime | None
    verified_by_name: str | None = None
    rejected_at: datetime | None
    rejected_by_name: str | None = None
    reject_reason: str | None
    reversed_at: datetime | None = None
    reversed_by_name: str | None = None
    reverse_reason: str | None = None
    has_proof: bool = False
    proof_file_name: str | None = None
    created_at: datetime


class BalanceRead(ReadSchema):
    """Per account and currency. Deposits are shown apart: held, never netted (BR-030)."""

    account_id: uuid.UUID
    tenant_name: str
    currency: str
    invoiced: Decimal = Field(description="Issued invoices.")
    paid: Decimal = Field(description="Verified payments.")
    awaiting_verification: Decimal
    outstanding: Decimal
    open_invoices: int
    deposits_held: Decimal = Field(description="Agreed in approved contracts; not netted.")
    unallocated_received: Decimal = Field(
        default=Decimal(0),
        description="Verified payments not allocated to an invoice. Not taken off outstanding.",
    )
    unallocated_pending: Decimal = Field(
        default=Decimal(0), description="Recorded payments, not verified or allocated yet."
    )


class DepositRow(ReadSchema):
    account_id: uuid.UUID
    tenant_name: str
    contract_id: uuid.UUID
    contract_reference: str
    contract_status: str
    property_name: str
    amount: Decimal
    currency: str


class SpaceBookingRow(ReadSchema):
    account_id: uuid.UUID
    tenant_name: str
    kind: Literal["CONTRACT", "BOOKING"]
    reference: str
    property_name: str
    space_name: str | None
    starts: date
    ends: date | None
    status: str


class InvoiceEmailResult(ReadSchema):
    emailed_to: str | None = Field(description="The tenant's address, masked; none if not sent.")
    problem: str | None = Field(description="Why it was not sent.")


class InvoiceAllocationRead(ReadSchema):
    participant_id: uuid.UUID
    participant_name: str
    share_percent: Decimal
    base_amount: Decimal
    amount: Decimal


InvoiceRead.model_rebuild()


class CleanupRow(ReadSchema):
    id: uuid.UUID
    reference: str
    invoice_number: str | None
    status: InvoiceStatus
    issuer: str | None
    tenant: str
    property: str | None
    space: str | None
    contract: str | None
    purpose: str | None
    total: Decimal
    invoice_date: date
    period_start: date | None
    period_end: date | None
    paid: Decimal
    reasons: list[str] = Field(description="Why a draft may be unwanted; empty when none found.")
    can_delete: bool = Field(description="Only a draft made by hand.")
    action: Literal["delete", "cancel", "keep", "cancel or credit note"]


class CleanupPreview(ReadSchema):
    """A dry run: nothing is changed."""

    total: int
    by_status: dict[str, int]
    draft_amount: Decimal = Field(description="The drafts' totals, added up.")
    tenants: int
    properties: int
    months: list[str] = Field(description="Billing months covered, YYYY-MM.")
    with_payments: int
    rows: list[CleanupRow]


class DeleteDraft(InputSchema):
    confirm: str = Field(min_length=1, max_length=40, description="The draft's reference.")


class LedgerRow(ReadSchema):
    """One invoice, classified for company and property account navigation."""

    invoice_id: uuid.UUID
    reference: str
    invoice_number: str | None
    status: InvoiceStatus
    payment_state: str | None
    company_id: uuid.UUID | None = Field(description="The issuing company.")
    company: str | None
    property_id: uuid.UUID | None
    property: str | None
    space: str | None
    tenant_id: uuid.UUID
    customer: str
    customer_type: Literal["COMPANY", "INDIVIDUAL"] | None
    contract_id: uuid.UUID | None
    contract: str | None
    purpose: str | None
    invoice_date: date
    period_start: date | None
    period_end: date | None
    financial_year: str = Field(description="April to March, e.g. 2026-27.")
    month: str = Field(description="Billing month, YYYY-MM, from the period start.")
    taxable: Decimal = Field(description="Before GST.")
    total: Decimal
    paid: Decimal
    outstanding: Decimal


class BillingRow(ReadSchema):
    """One contract's month: expected charges against what was billed, issued and paid."""

    contract_id: uuid.UUID
    contract: str
    tenant_id: uuid.UUID
    tenant: str
    property: str
    space: str | None
    expected_rent: Decimal
    expected_maintenance: Decimal
    billed: Decimal = Field(description="Drafts and issued invoices for the month, not cancelled.")
    billed_before_gst: Decimal = Field(description="The same invoices before GST.")
    difference: Decimal = Field(
        description="Billed before GST minus expected rent and maintenance. Negative: under-billed."
    )
    drafts: int
    issued: Decimal
    paid: Decimal = Field(description="Verified payments on its issued invoices.")
    outstanding: Decimal
