"""Owners, invoice issuers, verification and internal allocations (14 Dec 2026). Admin only."""

import uuid

from fastapi import APIRouter

from app.api.dependencies import CanEditCompany, CanViewAccounts, DbSession
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED
from app.models.property import Property
from app.schemas.company import CompanyProfileRead, Verification
from app.schemas.issuer import (
    AllocationBody,
    AllocationRead,
    BillingReadiness,
    IssuerRead,
    IssuersBody,
    OwnerRead,
    OwnersBody,
    SpaceIssuerBody,
)
from app.services.billing_readiness import readiness
from app.services.company_profiles import CompanyProfileService
from app.services.issuers import IssuerService

router = APIRouter(tags=["Issuers"], responses=PROTECTED)


@router.post(
    "/company-profiles/{profile_id}/verification",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Mark a profile verified (or not) to issue invoices",
)
def verify_profile(
    admin: CanEditCompany, session: DbSession, profile_id: uuid.UUID, body: Verification
) -> CompanyProfileRead:
    """Verified needs its legal name, registered address and PAN. Unverifying needs a note."""
    IssuerService(session, admin).verify(profile_id, body.verified, body.note)
    return CompanyProfileService(session, admin).get(profile_id)


@router.get(
    "/properties/{property_id}/owners",
    response_model=list[OwnerRead],
    responses=NOT_FOUND,
    summary="Who owns the property, and how much",
)
def property_owners(
    admin: CanViewAccounts, session: DbSession, property_id: uuid.UUID
) -> list[OwnerRead]:
    return [
        OwnerRead(
            company_profile_id=o.company_profile_id,
            legal_name=p.legal_name,
            share_percent=o.share_percent,
        )
        for o, p in IssuerService(session, admin).owners(property_id)
    ]


@router.put(
    "/properties/{property_id}/owners",
    response_model=list[OwnerRead],
    responses=NOT_FOUND,
    summary="Set the property's owners (not who invoices)",
)
def set_property_owners(
    admin: CanEditCompany, session: DbSession, property_id: uuid.UUID, body: OwnersBody
) -> list[OwnerRead]:
    service = IssuerService(session, admin)
    service.set_owners(property_id, [o.model_dump() for o in body.owners])
    return property_owners(admin, session, property_id)


def _issuers(session: DbSession, property_id: uuid.UUID, profiles: list) -> list[IssuerRead]:  # noqa: ANN401
    own = session.get(Property, property_id).company_profile_id  # type: ignore[union-attr]
    return [
        IssuerRead(
            company_profile_id=p.id,
            legal_name=p.legal_name,
            brand_names=p.brand_names or [],
            gstin=p.gstin,
            verified=p.verification_status == "VERIFIED",
            is_property_company=p.id == own,
        )
        for p in profiles
    ]


@router.get(
    "/properties/{property_id}/issuers",
    response_model=list[IssuerRead],
    responses=NOT_FOUND,
    summary="Companies allowed to invoice for the property",
)
def property_issuers(
    admin: CanViewAccounts, session: DbSession, property_id: uuid.UUID
) -> list[IssuerRead]:
    return _issuers(session, property_id, IssuerService(session, admin).issuers(property_id))


@router.put(
    "/properties/{property_id}/issuers",
    response_model=list[IssuerRead],
    responses={**NOT_FOUND, **CONFLICT},
    summary="Set the companies allowed to invoice for the property",
)
def set_property_issuers(
    admin: CanEditCompany, session: DbSession, property_id: uuid.UUID, body: IssuersBody
) -> list[IssuerRead]:
    """The property's own company is always kept. A company still a space's default issuer
    cannot be removed."""
    profiles = IssuerService(session, admin).set_issuers(property_id, body.company_profile_ids)
    return _issuers(session, property_id, profiles)


@router.put(
    "/spaces/{space_id}/issuer",
    response_model=SpaceIssuerBody,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Set the company that invoices a space by default",
)
def set_space_issuer(
    admin: CanEditCompany, session: DbSession, space_id: uuid.UUID, body: SpaceIssuerBody
) -> SpaceIssuerBody:
    space = IssuerService(session, admin).set_space_issuer(space_id, body.company_profile_id)
    return SpaceIssuerBody(company_profile_id=space.default_issuer_id)


@router.get(
    "/spaces/{space_id}/allocations",
    response_model=list[AllocationRead],
    responses=NOT_FOUND,
    summary="Internal shares of a space's amount, newest first",
)
def space_allocations(
    admin: CanViewAccounts, session: DbSession, space_id: uuid.UUID
) -> list[AllocationRead]:
    return [
        AllocationRead(
            participant_id=r.participant_id,
            participant_name=name,
            share_percent=r.share_percent,
            effective_from=r.effective_from,
            effective_to=r.effective_to,
        )
        for r, name in IssuerService(session, admin).allocation_rules(space_id)
    ]


@router.put(
    "/spaces/{space_id}/allocations",
    response_model=list[AllocationRead],
    responses={**NOT_FOUND, **CONFLICT},
    summary="Share a space's amount among participants from a date",
)
def set_space_allocations(
    admin: CanEditCompany, session: DbSession, space_id: uuid.UUID, body: AllocationBody
) -> list[AllocationRead]:
    """Internal only: the customer is invoiced once for the full amount; the shares add up
    to 100% and are never invoiced. Earlier shares end the day before."""
    IssuerService(session, admin).set_allocation(
        space_id, body.effective_from, [s.model_dump() for s in body.shares]
    )
    return space_allocations(admin, session, space_id)


@router.get(
    "/properties/{property_id}/billing-readiness",
    response_model=BillingReadiness,
    responses=NOT_FOUND,
    summary="What the property still needs before its invoices can be issued",
)
def billing_readiness(
    admin: CanViewAccounts, session: DbSession, property_id: uuid.UUID
) -> BillingReadiness:
    """Read only: nothing is verified, numbered or filled in."""
    return BillingReadiness.model_validate(readiness(session, property_id))
