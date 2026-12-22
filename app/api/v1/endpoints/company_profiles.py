"""Company profiles (Phase 4B): the legal entity that owns properties and signs their
agreements. Administrators only; never exposed to the client app."""

import uuid

from fastapi import APIRouter, UploadFile

from app.api.dependencies import CurrentAdmin, DbSession
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.api.v1.endpoints.files import Storage
from app.schemas.agreement import LinkRead
from app.schemas.company import (
    CompanyProfileCreate,
    CompanyProfileRead,
    CompanyProfileUpdate,
    NextInvoiceNumber,
    ProfileProperties,
)
from app.services.company_profiles import CompanyProfileService
from app.services.tenant_signature import LINK_SECONDS, SIGNATURE_MAX_BYTES

router = APIRouter(prefix="/company-profiles", tags=["Company profiles"], responses=PROTECTED)
BAD = {400: _error("A property id does not exist.")}


@router.get("", response_model=list[CompanyProfileRead], summary="List company profiles")
def list_profiles(admin: CurrentAdmin, session: DbSession) -> list[CompanyProfileRead]:
    return CompanyProfileService(session, admin).list()


@router.post(
    "", response_model=CompanyProfileRead, status_code=201, summary="Create a company profile"
)
def create_profile(
    admin: CurrentAdmin, session: DbSession, body: CompanyProfileCreate
) -> CompanyProfileRead:
    return CompanyProfileService(session, admin).create(body.model_dump())


@router.get(
    "/{profile_id}",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="A company profile",
)
def get_profile(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return CompanyProfileService(session, admin).get(profile_id)


@router.patch(
    "/{profile_id}",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Update a company profile",
)
def update_profile(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID, body: CompanyProfileUpdate
) -> CompanyProfileRead:
    """Agreements already generated keep the values they were made with."""
    return CompanyProfileService(session, admin).update(
        profile_id, body.model_dump(exclude_unset=True)
    )


@router.put(
    "/{profile_id}/next-invoice-number",
    response_model=CompanyProfileRead,
    responses={
        **NOT_FOUND,
        400: _error("The profile has no GSTIN."),
        409: _error("That number is already used."),
    },
    summary="Set the next tax invoice number of this financial year",
)
def set_next_invoice_number(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID, body: NextInvoiceNumber
) -> CompanyProfileRead:
    """Continues the numbers already used outside the app. It only goes up."""
    return CompanyProfileService(session, admin).set_next_number(profile_id, body.next_number)


@router.get(
    "/{profile_id}/signature",
    response_model=LinkRead,
    responses=NOT_FOUND,
    summary="A short-lived link to the signature printed on invoices",
)
def get_profile_signature(
    admin: CurrentAdmin, session: DbSession, storage: Storage, profile_id: uuid.UUID
) -> LinkRead:
    url = CompanyProfileService(session, admin).signature_link(profile_id, storage)
    return LinkRead(url=url, expires_in=LINK_SECONDS)


@router.put(
    "/{profile_id}/signature",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, 400: _error("Not a PNG or JPG image, or larger than 2 MB.")},
    summary="Add or replace the signature printed on invoices",
)
def put_profile_signature(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    profile_id: uuid.UUID,
    signature: UploadFile,
) -> CompanyProfileRead:
    """PNG or JPG, at most 2 MB. Printed on invoices issued from now on; invoices already
    issued keep theirs."""
    return CompanyProfileService(session, admin).set_signature(
        profile_id, signature.file.read(SIGNATURE_MAX_BYTES + 1), storage
    )


@router.delete(
    "/{profile_id}/signature",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Stop printing the signature on new invoices",
)
def delete_profile_signature(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return CompanyProfileService(session, admin).remove_signature(profile_id)


@router.get(
    "/{profile_id}/logo",
    response_model=LinkRead,
    responses=NOT_FOUND,
    summary="A short-lived link to the logo printed on invoices",
)
def get_profile_logo(
    admin: CurrentAdmin, session: DbSession, storage: Storage, profile_id: uuid.UUID
) -> LinkRead:
    url = CompanyProfileService(session, admin).logo_link(profile_id, storage)
    return LinkRead(url=url, expires_in=LINK_SECONDS)


@router.put(
    "/{profile_id}/logo",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, 400: _error("Not a PNG or JPG image, or larger than 2 MB.")},
    summary="Add or replace the logo printed on invoices",
)
def put_profile_logo(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    profile_id: uuid.UUID,
    logo: UploadFile,
) -> CompanyProfileRead:
    """PNG or JPG, at most 2 MB. Printed on invoices issued from now on; invoices already
    issued keep theirs."""
    return CompanyProfileService(session, admin).set_logo(
        profile_id, logo.file.read(SIGNATURE_MAX_BYTES + 1), storage
    )


@router.delete(
    "/{profile_id}/logo",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Stop printing the logo on new invoices",
)
def delete_profile_logo(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return CompanyProfileService(session, admin).remove_logo(profile_id)


@router.put(
    "/{profile_id}/properties",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, **BAD},
    summary="Set the properties this profile owns",
)
def set_properties(
    admin: CurrentAdmin, session: DbSession, profile_id: uuid.UUID, body: ProfileProperties
) -> CompanyProfileRead:
    return CompanyProfileService(session, admin).set_properties(profile_id, body.property_ids)
