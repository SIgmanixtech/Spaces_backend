"""Billing policies, calculation previews and reconciliation exceptions (migration 0041)."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from pydantic import Field, model_validator

from app.models.enums import (
    BillingMethod,
    BillingPolicyStatus,
    ExceptionCategory,
    ExceptionStatus,
    MoneyRounding,
)
from app.schemas.common import InputSchema, ReadSchema


class BillingPolicyIn(InputSchema):
    name: str = Field(min_length=1, max_length=120)
    method: BillingMethod
    start_inclusive: bool = True
    end_inclusive: bool = True
    half_month_threshold_days: int | None = Field(default=None, ge=1, le=30)
    rounding: MoneyRounding = MoneyRounding.NEAREST_PAISA
    prorate_maintenance: bool = True
    due_days: int | None = Field(default=None, ge=0, le=90)
    notes: str | None = Field(default=None, max_length=2000)

    @model_validator(mode="after")
    def _threshold(self) -> "BillingPolicyIn":
        if (self.method == BillingMethod.HALF_MONTH) != (
            self.half_month_threshold_days is not None
        ):
            raise ValueError(
                "A half-month policy needs its threshold in days; other methods have none."
            )
        return self


class BillingPolicyRead(ReadSchema):
    id: uuid.UUID
    name: str
    method: BillingMethod
    start_inclusive: bool
    end_inclusive: bool
    half_month_threshold_days: int | None
    rounding: MoneyRounding
    prorate_maintenance: bool
    due_days: int | None
    status: BillingPolicyStatus
    notes: str | None
    approved_at: datetime | None
    created_at: datetime
    description: str = ""


class CalculationIn(InputSchema):
    contract_ids: list[uuid.UUID] = Field(min_length=1, max_length=50)
    period_start: date
    period_end: date
    policy_id: uuid.UUID | None = Field(
        default=None, description="A saved policy. Empty: give `policy` to try one unsaved."
    )
    policy: BillingPolicyIn | None = None
    adjustment: Decimal = Field(default=Decimal("0"), max_digits=14, decimal_places=2)
    adjustment_note: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def _one_policy(self) -> "CalculationIn":
        if (self.policy_id is None) == (self.policy is None):
            raise ValueError("Give either policy_id or policy.")
        if self.period_end < self.period_start:
            raise ValueError("The period ends before it starts.")
        if self.adjustment and not (self.adjustment_note or "").strip():
            raise ValueError("Say why the amount is adjusted.")
        return self


class CalculationLine(ReadSchema):
    label: str
    source: dict[str, str]
    days_occupied: int
    days_in_period: int
    factor: Decimal
    full_rent: Decimal
    rent: Decimal
    full_maintenance: Decimal
    maintenance: Decimal
    explanation: list[str]


class CalculationRead(ReadSchema):
    period_start: date
    period_end: date
    policy: str
    policy_approved: bool
    lines: list[CalculationLine]
    adjustments: Decimal
    rent: Decimal
    maintenance: Decimal
    taxable: Decimal
    gst_treatment: str | None
    gst_rate: Decimal | None
    cgst: Decimal
    sgst: Decimal
    round_off: Decimal
    total: Decimal
    due_date: date | None = None
    warnings: list[str]
    explanation: list[str]


class ExceptionIn(InputSchema):
    title: str = Field(min_length=1, max_length=200)
    category: ExceptionCategory
    details: str | None = Field(default=None, max_length=4000)
    property_id: uuid.UUID | None = None
    tenant_id: uuid.UUID | None = None
    contract_id: uuid.UUID | None = None
    invoice_id: uuid.UUID | None = None
    source_reference: str | None = Field(default=None, max_length=200)
    recorded_amount: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)
    expected_amount: Decimal | None = Field(default=None, max_digits=14, decimal_places=2)


class ExceptionDecision(InputSchema):
    status: ExceptionStatus
    resolution: str = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def _closing(self) -> "ExceptionDecision":
        if self.status == ExceptionStatus.OPEN:
            raise ValueError("Record a decision: RESOLVED or ACCEPTED.")
        return self


class ExceptionRead(ReadSchema):
    id: uuid.UUID
    code: str
    title: str
    category: ExceptionCategory
    details: str | None
    property_id: uuid.UUID | None
    tenant_id: uuid.UUID | None
    contract_id: uuid.UUID | None
    invoice_id: uuid.UUID | None
    source_reference: str | None
    recorded_amount: Decimal | None
    expected_amount: Decimal | None
    difference: Decimal | None = None
    status: ExceptionStatus
    resolution: str | None
    resolved_at: datetime | None
    created_at: datetime
    property_name: str | None = None
    tenant_name: str | None = None
    contract_reference: str | None = None
    invoice_number: str | None = None
