"""Invoices and payments for tenant accounts (BR-009, BR-018, BR-019, BR-029).

Built without the open billing decisions (D5-D7), so nothing is invented:
- An admin creates each invoice for an account (optionally one contract). Lines are the
  three charge categories (BR-009); amounts are as entered. A Space Fee line can be
  suggested from the contract's agreed rent, and Reimbursement Fee lines come only from
  reviewed expenses, each invoiced at most once (BR-029). No tax, frequency, due-date rule,
  late fee or discount is calculated; the total is the sum of the lines (BR-018).
- 1 Dec 2026 (migration 0032): an invoice can have GST, at the rate recorded on its
  contract or entered. Its total then adds it, rounded to the rupee (invoice_tax.py).
- Payments are recorded for an account and count only once verified (BR-019). Since
  migration 0034 their allocations say which issued invoices they pay: one, several, part of
  one, or none yet. Neither an invoice nor a payment is ever allocated more than it has.
- Security deposits and advances are not invoiced or paid here (BR-010, BR-030).
- Drafts are also made automatically, monthly and for bookings (1 Dec 2026, migration
  0028; app/services/invoice_drafts.py). An admin still checks and issues each one.
References: INV-YYYY-NNNNNN and PAY-YYYY-NNNNNN (D7's proposed format). A tax invoice also
gets its own number when it is issued (INV 26-27-065).
"""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Sequence,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    ChargeCategory,
    DepositAdjustmentKind,
    InvoiceStatus,
    PaymentMethod,
    PaymentPurpose,
    PaymentStatus,
    TaxTreatment,
)
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin, enum_check

invoice_reference_seq = Sequence("invoice_reference_seq", metadata=Base.metadata)
payment_reference_seq = Sequence("payment_reference_seq", metadata=Base.metadata)


class Invoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "invoices"
    __table_args__ = (
        enum_check("status", InvoiceStatus),
        CheckConstraint("currency ~ '^[A-Z]{3}$'", name="currency_code"),
        CheckConstraint("due_date IS NULL OR due_date >= invoice_date", name="due_after_date"),
        CheckConstraint(
            "period_end IS NULL OR period_start IS NULL OR period_end >= period_start",
            name="period_ordered",
        ),
        CheckConstraint("(status = 'DRAFT') = (issued_at IS NULL)", name="issued_unless_draft"),
        CheckConstraint(
            "email_status IN ('NOT_SENT', 'SENT', 'FAILED')", name="email_status_valid"
        ),
        CheckConstraint(
            "(status = 'CANCELLED') = (cancelled_at IS NOT NULL AND cancel_reason IS NOT NULL)",
            name="cancellation_recorded",
        ),
        enum_check("gst_treatment", TaxTreatment),
        CheckConstraint(
            "gst_rate IS NULL OR (gst_rate > 0 AND gst_rate <= 100)", name="gst_rate_range"
        ),
        CheckConstraint(
            "(COALESCE(gst_treatment, 'EXEMPT') <> 'EXEMPT') = (gst_rate IS NOT NULL)",
            name="gst_rate_with_treatment",
        ),
        CheckConstraint(
            "(invoice_number IS NULL) = (number_gstin IS NULL)", name="number_with_gstin"
        ),
        CheckConstraint("invoice_number IS NULL OR status <> 'DRAFT'", name="number_once_issued"),
        CheckConstraint("origin IN ('APP', 'HISTORICAL')", name="origin_valid"),
        CheckConstraint("issued_pdf_path IS NULL OR status <> 'DRAFT'", name="pdf_once_issued"),
        CheckConstraint(
            "origin <> 'HISTORICAL' OR (status <> 'DRAFT' AND invoice_number IS NOT NULL"
            " AND auto_key IS NULL AND booking_id IS NULL)",
            name="historical_as_issued",
        ),
        # The billing month the Invoices page filters on (migration 0039).
        Index("ix_invoices_billing_day", text("(COALESCE(period_start, invoice_date))")),
        # A seller's tax invoice number is never used twice, also once cancelled.
        UniqueConstraint("number_gstin", "invoice_number", name="uq_invoices_number"),
        # A booking has at most one invoice that is not cancelled (migration 0028).
        Index(
            "uq_invoices_booking",
            "booking_id",
            unique=True,
            postgresql_where=text("booking_id IS NOT NULL AND status <> 'CANCELLED'"),
        ),
    )

    reference: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
        server_default=text(
            "('INV-' || to_char(now(), 'YYYY') || '-' "
            "|| lpad(nextval('invoice_reference_seq')::text, 6, '0'))"
        ),
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="RESTRICT"), index=True
    )
    # The booking an automatic draft was made for.
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="RESTRICT")
    )
    # The contract and month an automatic monthly draft is for; unique even once cancelled.
    auto_key: Mapped[str | None] = mapped_column(String(80), unique=True)
    # The tax invoice number, given when it is issued, and the GSTIN whose series it is in.
    invoice_number: Mapped[str | None] = mapped_column(String(40))
    number_gstin: Mapped[str | None] = mapped_column(String(15))
    # Empty: no GST is worked out, as for every invoice before migration 0032.
    gst_treatment: Mapped[str | None] = mapped_column(String(16))
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # The seller's signature image as it was when issued.
    seller_signature_path: Mapped[str | None] = mapped_column(String(500))
    # The seller's logo as it was when issued, and the PDF saved then (migration 0042).
    seller_logo_path: Mapped[str | None] = mapped_column(String(500))
    issued_pdf_path: Mapped[str | None] = mapped_column(String(500))
    # Made by an admin with "Generate from contract": it has a period key like the automatic
    # drafts (so neither makes the same period twice) but is not shown as automatic.
    generated_by_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # Seller, buyer and property as printed, kept when the invoice is issued.
    issued_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=InvoiceStatus.DRAFT.value, index=True
    )
    invoice_date: Mapped[date] = mapped_column(Date, nullable=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    period_start: Mapped[date | None] = mapped_column(Date)
    period_end: Mapped[date | None] = mapped_column(Date)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    notes: Mapped[str | None] = mapped_column(Text)
    issued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    issued_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancel_reason: Mapped[str | None] = mapped_column(Text)
    # The company chosen to issue it (14 Dec 2026): otherwise the space's default issuer,
    # otherwise the property's company. Kept with the issued details once issued.
    issuer_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), index=True
    )
    # APP, or HISTORICAL: issued before this app and recorded with its original number
    # (migration 0039). A historical invoice is never issued, numbered or emailed here.
    origin: Mapped[str] = mapped_column(String(12), nullable=False, server_default="APP")
    # What the source document says (declared payment status, file name, import batch).
    source_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    # The original PDF of a historical invoice, in private storage.
    source_file_path: Mapped[str | None] = mapped_column(String(500))
    # Email to the tenant, only when an admin sends it: NOT_SENT, SENT or FAILED.
    email_status: Mapped[str] = mapped_column(String(10), nullable=False, server_default="NOT_SENT")
    email_recipient: Mapped[str | None] = mapped_column(String(320))
    email_sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    email_error: Mapped[str | None] = mapped_column(String(500))
    email_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class InvoiceSeries(Base):
    """The last tax invoice number used by a GSTIN in a financial year (migration 0032)."""

    __tablename__ = "invoice_series"
    __table_args__ = (
        CheckConstraint("last_number >= 0", name="not_negative"),
        CheckConstraint("financial_year ~ '^[0-9]{2}-[0-9]{2}$'", name="financial_year_format"),
    )

    gstin: Mapped[str] = mapped_column(String(15), primary_key=True)
    financial_year: Mapped[str] = mapped_column(String(5), primary_key=True)
    last_number: Mapped[int] = mapped_column(Integer, nullable=False)


class InvoiceLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One charge. A Reimbursement Fee line may carry the reviewed expense it bills; that
    expense is invoiced at most once (released again only when the invoice is cancelled)."""

    __tablename__ = "invoice_lines"
    __table_args__ = (
        enum_check("category", ChargeCategory),
        CheckConstraint("amount >= 0", name="amount_not_negative"),
        CheckConstraint(
            "expense_id IS NULL OR category = 'REIMBURSEMENT_FEE'", name="expense_is_reimbursement"
        ),
        Index(
            "uq_invoice_lines_expense",
            "expense_id",
            unique=True,
            postgresql_where=text("expense_id IS NOT NULL AND NOT expense_released"),
        ),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    expense_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("reimbursement_expenses.id", ondelete="RESTRICT")
    )
    expense_released: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))


class Payment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "payments"
    __table_args__ = (
        enum_check("status", PaymentStatus),
        enum_check("method", PaymentMethod),
        enum_check("purpose", PaymentPurpose),
        CheckConstraint("amount > 0", name="amount_positive"),
        # A reversed payment was verified first, and keeps when (migration 0034).
        CheckConstraint(
            "(status IN ('VERIFIED', 'REVERSED')) = (verified_at IS NOT NULL)",
            name="verification_recorded",
        ),
        CheckConstraint(
            "(status = 'REJECTED') = (rejected_at IS NOT NULL AND reject_reason IS NOT NULL)",
            name="rejection_recorded",
        ),
        CheckConstraint(
            "(status = 'REVERSED') = (reversed_at IS NOT NULL AND reverse_reason IS NOT NULL)",
            name="reversal_recorded",
        ),
        CheckConstraint(
            "status <> 'REVERSED' OR verified_at IS NOT NULL", name="reversed_after_verified"
        ),
        CheckConstraint(
            "(proof_path IS NULL) = (proof_sha256 IS NULL)"
            " AND (proof_path IS NULL) = (proof_uploaded_at IS NULL)",
            name="proof_complete",
        ),
        # The same bank / UPI / cheque reference is refused twice for one tenant account
        # (BR-019; per invoice before migration 0034).
        Index(
            "uq_payments_external_reference",
            "account_id",
            "method",
            "external_reference",
            unique=True,
            postgresql_where=text("external_reference IS NOT NULL AND status <> 'REJECTED'"),
        ),
    )

    reference: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
        server_default=text(
            "('PAY-' || to_char(now(), 'YYYY') || '-' "
            "|| lpad(nextval('payment_reference_seq')::text, 6, '0'))"
        ),
    )
    account_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    paid_on: Mapped[date] = mapped_column(Date, nullable=False)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
    # INVOICE, ADVANCE or SECURITY_DEPOSIT (migration 0043); see PaymentPurpose.
    purpose: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=PaymentPurpose.INVOICE.value
    )
    # The billing entity whose account received it, and the contract an advance or deposit
    # is for (migration 0043). Optional: an invoice payment's entity is its invoices' issuer.
    company_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), index=True
    )
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="RESTRICT"), index=True
    )
    external_reference: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=PaymentStatus.RECORDED.value, index=True
    )
    notes: Mapped[str | None] = mapped_column(Text)
    recorded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    reject_reason: Mapped[str | None] = mapped_column(Text)
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reversed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    reverse_reason: Mapped[str | None] = mapped_column(Text)
    # Proof of payment (a PDF or image), administrators only.
    proof_path: Mapped[str | None] = mapped_column(String(500), unique=True)
    proof_file_name: Mapped[str | None] = mapped_column(String(255))
    proof_content_type: Mapped[str | None] = mapped_column(String(40))
    proof_size_bytes: Mapped[int | None] = mapped_column(Integer)
    proof_sha256: Mapped[str | None] = mapped_column(String(64))
    proof_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    proof_uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class PaymentAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """How much of a payment pays one invoice (migration 0034). Removed, never deleted: a
    removed allocation keeps who removed it, when and why. A payment counts towards an
    invoice only while it is VERIFIED and the allocation is not removed."""

    __tablename__ = "payment_allocations"
    __table_args__ = (
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("(removed_at IS NULL) = (remove_reason IS NULL)", name="removal_recorded"),
        Index(
            "uq_payment_allocations_live",
            "payment_id",
            "invoice_id",
            unique=True,
            postgresql_where=text("removed_at IS NULL"),
        ),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    remove_reason: Mapped[str | None] = mapped_column(Text)


class DepositAdjustment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Part of a security deposit refunded to the tenant or retained (migration 0043), with
    the date and the reason. Never deleted. A deposit never pays an invoice."""

    __tablename__ = "deposit_adjustments"
    __table_args__ = (
        enum_check("kind", DepositAdjustmentKind),
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint("length(trim(reason)) > 0", name="reason_given"),
        Index("ix_deposit_adjustments_payment", "payment_id"),
    )

    payment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("payments.id", ondelete="RESTRICT"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    happened_on: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    external_reference: Mapped[str | None] = mapped_column(String(100))
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class InvoiceAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A participant's internal share of an issued invoice's space amount (14 Dec 2026):
    taken from the space's allocation rules on the first day billed, never an invoice and
    never owed by the customer. The shares of one invoice add up to its taxable amount."""

    __tablename__ = "invoice_allocations"
    __table_args__ = (
        UniqueConstraint("invoice_id", "participant_id", name="uq_invoice_allocations_share"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_range"),
        CheckConstraint("amount >= 0", name="amount_not_negative"),
    )

    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="CASCADE"), nullable=False, index=True
    )
    space_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("spaces.id", ondelete="SET NULL"))
    participant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    participant_name: Mapped[str] = mapped_column(String(200), nullable=False)
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    base_amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
