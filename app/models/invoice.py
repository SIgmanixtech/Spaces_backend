"""Invoices and payments for tenant accounts (BR-009, BR-018, BR-019, BR-029).

Built without the open billing decisions (D5-D7), so nothing is invented:
- An admin creates each invoice for an account (optionally one contract). Lines are the
  three charge categories (BR-009); amounts are as entered. A Space Fee line can be
  suggested from the contract's agreed rent, and Reimbursement Fee lines come only from
  reviewed expenses, each invoiced at most once (BR-029). No tax, frequency, due-date rule,
  late fee or discount is calculated; the total is the sum of the lines (BR-018).
- 1 Dec 2026 (migration 0032): an invoice can have GST, at the rate recorded on its
  contract or entered. Its total then adds it, rounded to the rupee (invoice_tax.py).
- Payments are recorded against one issued invoice and count only once verified (BR-019);
  the same reference is refused twice, and payments never exceed the invoice total.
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
    InvoiceStatus,
    PaymentMethod,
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
    invoice_number: Mapped[str | None] = mapped_column(String(16))
    number_gstin: Mapped[str | None] = mapped_column(String(15))
    # Empty: no GST is worked out, as for every invoice before migration 0032.
    gst_treatment: Mapped[str | None] = mapped_column(String(16))
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # The seller's signature image as it was when issued.
    seller_signature_path: Mapped[str | None] = mapped_column(String(500))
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
        CheckConstraint("amount > 0", name="amount_positive"),
        CheckConstraint(
            "(status = 'VERIFIED') = (verified_at IS NOT NULL)", name="verification_recorded"
        ),
        CheckConstraint(
            "(status = 'REJECTED') = (rejected_at IS NOT NULL AND reject_reason IS NOT NULL)",
            name="rejection_recorded",
        ),
        # The same bank / UPI / cheque reference is refused twice for one invoice (BR-019).
        Index(
            "uq_payments_external_reference",
            "invoice_id",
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
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("invoices.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    paid_on: Mapped[date] = mapped_column(Date, nullable=False)
    method: Mapped[str] = mapped_column(String(16), nullable=False)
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
    reject_reason: Mapped[str | None] = mapped_column(Text)
