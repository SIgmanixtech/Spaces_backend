"""Owners, invoice issuers and internal allocations (owner request of 14 Dec 2026)."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import InputSchema, ReadSchema


class OwnerShare(InputSchema):
    company_profile_id: uuid.UUID
    share_percent: Decimal = Field(gt=0, le=100, max_digits=5, decimal_places=2)


class OwnersBody(InputSchema):
    owners: list[OwnerShare] = Field(max_length=20, description="Shares add up to 100% at most.")


class OwnerRead(ReadSchema):
    company_profile_id: uuid.UUID
    legal_name: str
    share_percent: Decimal


class IssuersBody(InputSchema):
    company_profile_ids: list[uuid.UUID] = Field(
        max_length=20, description="The property's own company is always kept."
    )


class IssuerRead(ReadSchema):
    company_profile_id: uuid.UUID
    legal_name: str
    brand_names: list[str]
    gstin: str | None
    verified: bool
    is_property_company: bool = Field(description="The property's own company (its licensor).")


class SpaceIssuerBody(InputSchema):
    company_profile_id: uuid.UUID | None = Field(
        description="One of the property's invoicing companies; null for the property's own."
    )


class ParticipantShare(InputSchema):
    participant_id: uuid.UUID
    share_percent: Decimal = Field(gt=0, le=100, max_digits=5, decimal_places=2)


class AllocationBody(InputSchema):
    effective_from: date
    shares: list[ParticipantShare] = Field(
        max_length=10,
        description="Adding up to 100%; empty for no internal allocation from that date.",
    )


class AllocationRead(ReadSchema):
    participant_id: uuid.UUID
    participant_name: str
    share_percent: Decimal
    effective_from: date
    effective_to: date | None


class ReadinessCheck(BaseModel):
    area: Literal["PROPERTY", "ISSUER", "SPACE", "CONTRACT", "TENANT"]
    subject: str
    item: str
    ok: bool
    blocking: bool = Field(description="True: invoices cannot be issued until it is fixed.")
    detail: str
    where: str = Field(description="Where an administrator fixes it.")


class BillingReadiness(BaseModel):
    """What a property still needs before its invoices can be issued. Read only."""

    property_id: uuid.UUID
    property: str
    financial_year: str
    ready: bool
    blocking_count: int
    checks: list[ReadinessCheck]
