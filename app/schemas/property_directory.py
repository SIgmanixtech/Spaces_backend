"""Property-first views for My Accounts (24 Dec 2026): properties with their companies,
contracts and payments, each property's tenants, and which billing entities are linked to
which property. Read only; every figure is counted from the records themselves."""

import uuid
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field

from app.models.enums import DocumentStatus
from app.schemas.common import ReadSchema
from app.schemas.contract import ContractState

Occupancy = Literal["OCCUPYING", "UPCOMING", "PENDING", "ENDED", "BOOKING_ONLY"]


class DirectoryProperty(ReadSchema):
    property_id: uuid.UUID
    name: str
    code: str | None
    city: str
    status: str
    companies: int = Field(description="Tenants with a contract or booking at the property.")
    contracts: int
    active_contracts: int


class DirectoryTenant(ReadSchema):
    tenant_id: uuid.UUID
    name: str
    company_name: str | None
    entity_type: str | None
    contact_person: str | None
    email: str | None
    phone: str | None
    spaces: list[str]
    contracts: int
    contract_statuses: list[ContractState]
    agreement_status: DocumentStatus | None = Field(
        description="Of the newest contract at this property; null when it has no agreement yet."
    )
    occupancy: Occupancy
    bookings: int
    account_id: uuid.UUID | None


class EntityLink(ReadSchema):
    """One billing entity and one property, when they are linked in any way."""

    property_id: uuid.UUID
    property_name: str
    property_code: str | None
    company_profile_id: uuid.UUID
    legal_name: str
    owner: bool = Field(description="The property's own company (its licensor).")
    owner_share: Decimal | None = Field(description="Recorded ownership share, if any.")
    issuer: bool = Field(description="Allowed to issue the property's invoices.")
    default_spaces: int = Field(description="Spaces that it invoices by default.")


class PaymentPlace(ReadSchema):
    """Payments per property; property_id null: not linked to any property."""

    property_id: uuid.UUID | None
    name: str
    code: str | None
    payments: int
    tenants: int
    received: Decimal = Field(description="Verified payments.")


class PaymentPayer(ReadSchema):
    tenant_id: uuid.UUID
    name: str
    company_name: str | None
    email: str | None
    phone: str | None
    payments: int
    received: Decimal = Field(description="Verified payments.")
    awaiting: Decimal = Field(description="Recorded, not yet verified.")
    unallocated: Decimal = Field(description="Verified and not allocated to an invoice.")
    last_paid_on: date | None
