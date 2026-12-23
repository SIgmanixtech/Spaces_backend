"""Company profiles (Phase 4B): the legal entity that owns properties and signs their
agreements; "My Accounts" in the admin app (22 Dec 2026). Administrators, and team members
with the matching permission. Bank details are masked for anyone without VIEW_BANK_DETAILS,
and changed only with EDIT_BANK_DETAILS. Never exposed to the client app."""

import uuid

from fastapi import APIRouter, UploadFile

from app.api.dependencies import (
    CanEditCompany,
    CanManageInvoices,
    CanViewAccounts,
    DbSession,
)
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.api.v1.endpoints.files import Storage
from app.core.errors import BadRequestError, ForbiddenError
from app.models.enums import Permission
from app.models.user import AppUser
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
BANK_FIELDS = (
    "bank_name",
    "bank_account_name",
    "bank_account_number",
    "bank_ifsc",
    "bank_branch",
    "upi_id",
)


def _mask(value: str | None, keep: int) -> str | None:
    if not value:
        return value
    return "•" * max(len(value) - keep, 2) + value[-keep:]


def _refuse_masked(values: dict) -> None:
    """A masked number sent back (from a page that showed only its end) would replace the
    real one with dots: refused, so the full details must be typed."""
    for field in BANK_FIELDS:
        value = values.get(field)
        if isinstance(value, str) and "•" in value:
            raise BadRequestError("Enter the full bank details; a masked value cannot be saved.")


def shown(profile: CompanyProfileRead, user: AppUser) -> CompanyProfileRead:
    """The profile as `user` may see it: without VIEW_BANK_DETAILS the account number, IFSC
    and UPI id show only their last characters (enough to recognise, not to use)."""
    if user.can(Permission.VIEW_BANK_DETAILS):
        return profile
    return profile.model_copy(
        update={
            "bank_account_number": _mask(profile.bank_account_number, 4),
            "bank_ifsc": _mask(profile.bank_ifsc, 4),
            "upi_id": _mask(profile.upi_id, 3),
            "bank_details_hidden": True,
        }
    )


@router.get("", response_model=list[CompanyProfileRead], summary="List company profiles")
def list_profiles(user: CanViewAccounts, session: DbSession) -> list[CompanyProfileRead]:
    return [shown(p, user) for p in CompanyProfileService(session, user).list()]


@router.post(
    "", response_model=CompanyProfileRead, status_code=201, summary="Create a company profile"
)
def create_profile(
    user: CanEditCompany, session: DbSession, body: CompanyProfileCreate
) -> CompanyProfileRead:
    values = body.model_dump()
    if any(values.get(f) for f in BANK_FIELDS) and not user.can(Permission.EDIT_BANK_DETAILS):
        raise ForbiddenError("Entering bank details needs the Edit bank details permission.")
    _refuse_masked(values)
    return shown(CompanyProfileService(session, user).create(values), user)


@router.get(
    "/{profile_id}",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="A company profile",
)
def get_profile(
    user: CanViewAccounts, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return shown(CompanyProfileService(session, user).get(profile_id), user)


@router.patch(
    "/{profile_id}",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Update a company profile",
)
def update_profile(
    user: CanEditCompany, session: DbSession, profile_id: uuid.UUID, body: CompanyProfileUpdate
) -> CompanyProfileRead:
    """Agreements already generated keep the values they were made with. Bank fields need
    EDIT_BANK_DETAILS too."""
    values = body.model_dump(exclude_unset=True)
    if any(f in values for f in BANK_FIELDS) and not user.can(Permission.EDIT_BANK_DETAILS):
        raise ForbiddenError("Changing bank details needs the Edit bank details permission.")
    _refuse_masked(values)
    return shown(CompanyProfileService(session, user).update(profile_id, values), user)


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
    user: CanManageInvoices, session: DbSession, profile_id: uuid.UUID, body: NextInvoiceNumber
) -> CompanyProfileRead:
    """Continues the numbers already used outside the app. It only goes up."""
    return shown(
        CompanyProfileService(session, user).set_next_number(profile_id, body.next_number), user
    )


@router.get(
    "/{profile_id}/signature",
    response_model=LinkRead,
    responses=NOT_FOUND,
    summary="A short-lived link to the signature printed on invoices",
)
def get_profile_signature(
    user: CanViewAccounts, session: DbSession, storage: Storage, profile_id: uuid.UUID
) -> LinkRead:
    url = CompanyProfileService(session, user).signature_link(profile_id, storage)
    return LinkRead(url=url, expires_in=LINK_SECONDS)


@router.put(
    "/{profile_id}/signature",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, 400: _error("Not a PNG or JPG image, or larger than 2 MB.")},
    summary="Add or replace the signature printed on invoices",
)
def put_profile_signature(
    user: CanEditCompany,
    session: DbSession,
    storage: Storage,
    profile_id: uuid.UUID,
    signature: UploadFile,
) -> CompanyProfileRead:
    """PNG or JPG, at most 2 MB. Printed on invoices issued from now on; invoices already
    issued keep theirs."""
    profile = CompanyProfileService(session, user).set_signature(
        profile_id, signature.file.read(SIGNATURE_MAX_BYTES + 1), storage
    )
    return shown(profile, user)


@router.put(
    "/{profile_id}/signature/from/{source_id}",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, 400: _error("The other profile has no signature image.")},
    summary="Use another profile's signature image",
)
def share_profile_signature(
    user: CanEditCompany, session: DbSession, profile_id: uuid.UUID, source_id: uuid.UUID
) -> CompanyProfileRead:
    """The same stored image as the other profile, printed on this profile's invoices from
    now on. The other profile keeps its signature; each keeps its own signatory details."""
    profile = CompanyProfileService(session, user).share_signature(profile_id, source_id)
    return shown(profile, user)


@router.delete(
    "/{profile_id}/signature",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Stop printing the signature on new invoices",
)
def delete_profile_signature(
    user: CanEditCompany, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return shown(CompanyProfileService(session, user).remove_signature(profile_id), user)


@router.get(
    "/{profile_id}/logo",
    response_model=LinkRead,
    responses=NOT_FOUND,
    summary="A short-lived link to the logo printed on invoices",
)
def get_profile_logo(
    user: CanViewAccounts, session: DbSession, storage: Storage, profile_id: uuid.UUID
) -> LinkRead:
    url = CompanyProfileService(session, user).logo_link(profile_id, storage)
    return LinkRead(url=url, expires_in=LINK_SECONDS)


@router.put(
    "/{profile_id}/logo",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, 400: _error("Not a PNG or JPG image, or larger than 2 MB.")},
    summary="Add or replace the logo printed on invoices",
)
def put_profile_logo(
    user: CanEditCompany,
    session: DbSession,
    storage: Storage,
    profile_id: uuid.UUID,
    logo: UploadFile,
) -> CompanyProfileRead:
    """PNG or JPG, at most 2 MB. Printed on invoices issued from now on; invoices already
    issued keep theirs."""
    profile = CompanyProfileService(session, user).set_logo(
        profile_id, logo.file.read(SIGNATURE_MAX_BYTES + 1), storage
    )
    return shown(profile, user)


@router.delete(
    "/{profile_id}/logo",
    response_model=CompanyProfileRead,
    responses=NOT_FOUND,
    summary="Stop printing the logo on new invoices",
)
def delete_profile_logo(
    user: CanEditCompany, session: DbSession, profile_id: uuid.UUID
) -> CompanyProfileRead:
    return shown(CompanyProfileService(session, user).remove_logo(profile_id), user)


@router.put(
    "/{profile_id}/properties",
    response_model=CompanyProfileRead,
    responses={**NOT_FOUND, **BAD},
    summary="Set the properties this profile owns",
)
def set_properties(
    user: CanEditCompany, session: DbSession, profile_id: uuid.UUID, body: ProfileProperties
) -> CompanyProfileRead:
    profile = CompanyProfileService(session, user).set_properties(profile_id, body.property_ids)
    return shown(profile, user)
