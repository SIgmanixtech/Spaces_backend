"""Historical invoice import (15 Dec 2026, migration 0039)."""

from __future__ import annotations

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

Money = Decimal


class HistoricalInvoiceIn(BaseModel):
    """One invoice exactly as its source document shows it. Nothing is filled in."""

    invoice_number: str = Field(min_length=1, max_length=40, description="As printed.")
    issuer_gstin: str = Field(
        min_length=15, max_length=15, description="The GSTIN of the company that issued it."
    )
    invoice_date: date
    due_date: date | None = None
    period_start: date | None = None
    period_end: date | None = None
    property_code: str = Field(min_length=1, max_length=50, description="e.g. PROP-0003.")
    tenant_name: str = Field(min_length=1, max_length=200, description="As in the tenant list.")
    space_code: str | None = Field(default=None, max_length=50)
    contract_reference: str | None = Field(default=None, max_length=30)
    invoice_type: Literal["LEASE", "MAINTENANCE"]
    description: str | None = Field(default=None, max_length=500)
    taxable: Money = Field(gt=0, max_digits=12, decimal_places=2)
    gst_rate: Money | None = Field(default=None, gt=0, le=100, max_digits=5, decimal_places=2)
    cgst: Money = Field(default=Decimal(0), ge=0, max_digits=12, decimal_places=2)
    sgst: Money = Field(default=Decimal(0), ge=0, max_digits=12, decimal_places=2)
    igst: Money = Field(default=Decimal(0), ge=0, max_digits=12, decimal_places=2)
    total: Money = Field(gt=0, max_digits=12, decimal_places=2)
    payment_status: Literal["UNPAID", "PARTLY_PAID", "PAID", "UNKNOWN"] = Field(
        default="UNKNOWN",
        description="As declared by the source. Kept as a note only: money counts as paid "
        "only through payments recorded and verified here.",
    )
    source_file: str | None = Field(default=None, max_length=255)
    notes: str | None = Field(default=None, max_length=1000)


class HistoricalImport(BaseModel):
    rows: list[HistoricalInvoiceIn] = Field(min_length=1, max_length=500)


class HistoricalCommit(HistoricalImport):
    confirm: Literal["IMPORT"] = Field(description="Type IMPORT to record the valid rows.")


class HistoricalRowResult(BaseModel):
    row: int = Field(description="1 for the first row.")
    invoice_number: str
    status: Literal["VALID", "INVALID", "DUPLICATE"]
    problems: list[str] = Field(description="What stops it from being recorded.")
    warnings: list[str] = Field(description="Recorded anyway; worth a look.")
    issuer: str | None = None
    issuer_verified: bool | None = None
    property: str | None = None
    tenant: str | None = None
    space: str | None = None
    contract: str | None = None
    taxable: Money
    cgst: Money
    sgst: Money
    total: Money
    invoice_id: uuid.UUID | None = Field(default=None, description="Once recorded.")


class HistoricalReport(BaseModel):
    committed: bool
    valid: int
    invalid: int
    duplicate: int
    rows: list[HistoricalRowResult]
