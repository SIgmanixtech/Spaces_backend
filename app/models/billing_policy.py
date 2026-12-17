"""Billing policies and reconciliation exceptions (migration 0041).

BillingPolicy: the administrator's rule for part months (billing_calc.py). Only a policy an
administrator APPROVED is the agreed rule; nothing applies one to a contract or invoice by
itself, and existing drafts are never recalculated.

ReconciliationException: a difference found between records and their source (a deed, an
issued invoice, an agreement). It reports amounts as found and never changes them; an
administrator records the authorised decision.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    Sequence,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    BillingMethod,
    BillingPolicyStatus,
    ExceptionCategory,
    ExceptionStatus,
    MoneyRounding,
)
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin, enum_check

exception_reference_seq = Sequence("exception_reference_seq", metadata=Base.metadata)


class BillingPolicy(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "billing_policies"
    __table_args__ = (
        enum_check("method", BillingMethod),
        enum_check("rounding", MoneyRounding),
        enum_check("status", BillingPolicyStatus),
        CheckConstraint(
            "(method = 'HALF_MONTH') = (half_month_threshold_days IS NOT NULL)",
            name="threshold_for_half_month",
        ),
        CheckConstraint(
            "half_month_threshold_days IS NULL OR half_month_threshold_days BETWEEN 1 AND 30",
            name="threshold_range",
        ),
        CheckConstraint(
            "(status <> 'APPROVED' OR approved_at IS NOT NULL)"
            " AND (status <> 'DRAFT' OR approved_at IS NULL)",
            name="approval_dated",
        ),
        # One agreed rule at a time.
        Index(
            "uq_billing_policies_approved",
            "status",
            unique=True,
            postgresql_where=text("status = 'APPROVED'"),
        ),
    )

    name: Mapped[str] = mapped_column(String(120), nullable=False, unique=True)
    method: Mapped[str] = mapped_column(String(20), nullable=False)
    start_inclusive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    end_inclusive: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    half_month_threshold_days: Mapped[int | None] = mapped_column(Integer)
    rounding: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=MoneyRounding.NEAREST_PAISA.value
    )
    prorate_maintenance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("true")
    )
    # Due date: days after the invoice date. Empty: the contract's own due day.
    due_days: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=BillingPolicyStatus.DRAFT.value
    )
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    approved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ReconciliationException(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "reconciliation_exceptions"
    __table_args__ = (
        enum_check("category", ExceptionCategory),
        enum_check("status", ExceptionStatus),
        CheckConstraint("(status = 'OPEN') = (resolved_at IS NULL)", name="resolved_unless_open"),
        CheckConstraint("status = 'OPEN' OR resolution IS NOT NULL", name="decision_recorded"),
    )

    code: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
        server_default=text(
            "('EX-' || to_char(now(), 'YYYY') || '-' "
            "|| lpad(nextval('exception_reference_seq')::text, 6, '0'))"
        ),
    )
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    category: Mapped[str] = mapped_column(String(24), nullable=False)
    details: Mapped[str | None] = mapped_column(Text)
    property_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("properties.id", ondelete="RESTRICT"), index=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), index=True
    )
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="RESTRICT")
    )
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("invoices.id", ondelete="RESTRICT")
    )
    source_reference: Mapped[str | None] = mapped_column(String(200))
    recorded_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    expected_amount: Mapped[Decimal | None] = mapped_column(Numeric(14, 2))
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=ExceptionStatus.OPEN.value
    )
    resolution: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolved_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
