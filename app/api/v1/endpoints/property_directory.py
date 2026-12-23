"""Property-first views for My Accounts (24 Dec 2026): Contracts & Agreements, Tenant
Accounts, Payments and the billing entities' linked properties. Read only."""

import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query

from app.api.dependencies import CanViewAccounts, CanViewPayments, DbSession, ListParams
from app.api.responses import NOT_FOUND, PROTECTED
from app.models.enums import PaymentMethod, PaymentPurpose, PaymentStatus
from app.schemas.common import Page
from app.schemas.invoice import PaymentRead
from app.schemas.property_directory import (
    DirectoryProperty,
    DirectoryTenant,
    EntityLink,
    Occupancy,
    PaymentPayer,
    PaymentPlace,
)
from app.services.payments import PaymentService
from app.services.property_directory import PropertyDirectory

router = APIRouter(prefix="/property-directory", tags=["My Accounts"], responses=PROTECTED)


@router.get(
    "/properties",
    response_model=list[DirectoryProperty],
    summary="Properties with their companies and contracts",
)
def properties(
    user: CanViewAccounts, session: DbSession, search: str | None = None
) -> list[DirectoryProperty]:
    return PropertyDirectory(session, user).properties(search)


@router.get(
    "/properties/{property_id}/tenants",
    response_model=list[DirectoryTenant],
    responses=NOT_FOUND,
    summary="A property's tenants, with contacts, spaces, contracts and agreements",
)
def tenants(
    user: CanViewAccounts,
    session: DbSession,
    property_id: uuid.UUID,
    search: str | None = None,
    occupancy: Occupancy | None = None,
) -> list[DirectoryTenant]:
    """Every tenant with a contract or booking at the property, whatever its agreement
    status. CRM leads are not listed."""
    return PropertyDirectory(session, user).tenants(property_id, search=search, occupancy=occupancy)


@router.get(
    "/entity-links",
    response_model=list[EntityLink],
    summary="Which billing entities are linked to which property",
)
def entity_links(user: CanViewAccounts, session: DbSession) -> list[EntityLink]:
    return PropertyDirectory(session, user).entity_links()


@router.get(
    "/payment-places",
    response_model=list[PaymentPlace],
    summary="Payments per property, and those linked to none",
)
def payment_places(user: CanViewPayments, session: DbSession) -> list[PaymentPlace]:
    return PropertyDirectory(session, user).payment_places()


@router.get(
    "/payment-payers",
    response_model=list[PaymentPayer],
    responses=NOT_FOUND,
    summary="Who paid, for one property or for payments linked to none",
)
def payment_payers(
    user: CanViewPayments,
    session: DbSession,
    property_id: Annotated[
        uuid.UUID | None, Query(description="Omit for payments linked to no property.")
    ] = None,
    search: str | None = None,
) -> list[PaymentPayer]:
    return PropertyDirectory(session, user).payment_payers(property_id, search)


@router.get(
    "/payments",
    response_model=Page[PaymentRead],
    summary="Payment records of one payer at one property (or linked to none)",
)
def payments(
    user: CanViewPayments,
    session: DbSession,
    query: ListParams,
    tenant_id: uuid.UUID | None = None,
    property_id: Annotated[
        uuid.UUID | None, Query(description="Omit, with unplaced, for no property.")
    ] = None,
    unplaced: bool = False,
    status: PaymentStatus | None = None,
    purpose: PaymentPurpose | None = None,
    method: PaymentMethod | None = None,
    paid_from: date | None = None,
    paid_to: date | None = None,
) -> Page[PaymentRead]:
    """The same records, rules and figures as the payments list; nothing is copied."""
    items, total = PaymentService(session, user).list(
        query,
        tenant_id=tenant_id,
        property_id=property_id,
        unplaced=unplaced,
        status=status,
        purpose=purpose,
        method=method,
        paid_from=paid_from,
        paid_to=paid_to,
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)
