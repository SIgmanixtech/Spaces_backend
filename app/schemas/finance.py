"""My Accounts' money figures, advances and deposits, and transaction history."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field

from app.models.enums import DepositAdjustmentKind, PaymentPurpose, PaymentStatus
from app.schemas.common import InputSchema, ReadSchema


class FinanceSummary(ReadSchema):
    """Worked out from issued invoices, verified payments and their allocations, and deposit
    adjustments; see app/services/finance.py."""

    currency: str
    date_from: date | None
    date_to: date | None
    opening_balance: Decimal = Field(description="Billed before the period - paid before it.")
    billed: Decimal = Field(description="Issued invoices dated in the period.")
    paid: Decimal = Field(description="Verified payments to invoices, dated in the period.")
    closing_balance: Decimal = Field(description="Opening + billed - paid.")
    outstanding: Decimal = Field(description="Owed at the end of the period (closing balance).")
    awaiting_verification: Decimal = Field(description="Recorded payments, not counted yet.")
    invoices_counted: int
    payments_counted: int
    open_invoices: int
    advance_received: Decimal
    advance_utilised: Decimal = Field(description="Allocated to invoices.")
    advance_remaining: Decimal
    deposit_agreed: Decimal = Field(description="Security deposits in active contracts.")
    deposit_received: Decimal
    deposit_refunded: Decimal
    deposit_retained: Decimal
    deposit_refundable: Decimal


class TenantBalance(FinanceSummary):
    """One tenant's figures, worked out exactly as the summary (same scope and dates)."""

    tenant_id: uuid.UUID
    tenant_name: str


class DepositRow(ReadSchema):
    payment_id: uuid.UUID
    reference: str
    purpose: PaymentPurpose
    payment_status: PaymentStatus
    state: Literal["PENDING", "OPEN", "CLOSED"] = Field(
        description="PENDING: awaiting verification. OPEN: something left. CLOSED: nothing left."
    )
    account_id: uuid.UUID
    tenant_name: str
    contract_id: uuid.UUID | None
    contract_reference: str | None
    property_name: str | None
    company_profile_id: uuid.UUID | None
    company_name: str | None
    received_on: date
    received: Decimal
    utilised: Decimal = Field(
        description="Advance: allocated to invoices. Deposit: retained (kept by the owner)."
    )
    refunded: Decimal
    remaining: Decimal
    refundable: Decimal = Field(description="What can still be refunded (deposits only).")
    currency: str


class DepositAdjustmentCreate(InputSchema):
    kind: DepositAdjustmentKind
    amount: Decimal = Field(gt=0, max_digits=12, decimal_places=2)
    happened_on: date
    reason: str = Field(min_length=1, max_length=2000)
    external_reference: str | None = Field(default=None, max_length=100)


class DepositAdjustmentRead(ReadSchema):
    id: uuid.UUID
    kind: DepositAdjustmentKind
    amount: Decimal
    happened_on: date
    reason: str
    external_reference: str | None
    created_by_name: str | None
    created_at: datetime


class TransactionRow(ReadSchema):
    kind: str = Field(
        description="INVOICE, PAYMENT, ADVANCE, SECURITY_DEPOSIT, DEPOSIT_REFUNDED or "
        "DEPOSIT_RETAINED."
    )
    happened_on: date
    reference: str
    record_id: uuid.UUID = Field(description="The invoice or payment it comes from.")
    tenant_name: str | None
    description: str | None
    debit: Decimal
    credit: Decimal
    status: str
