"""Member access (16 Dec 2026).

- ``router`` (admin): passes, devices, the access log, tenant members, member information.
- ``client_router``: the signed-in customer's own passes, QR codes and workspace page.
- ``device_router``: doors and their gateways, authenticated by a device key.
- ``public_router``: the website enquiry form.
"""

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Security, status
from fastapi.security import APIKeyHeader

from app.api.dependencies import CurrentAdmin, DbSession, SignedInCustomer
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED, VALIDATION_ERROR, _error
from app.core.errors import UnauthorizedError
from app.core.rate_limit import limit_message, limit_public
from app.models.access import AccessDevice
from app.schemas.access import (
    AccessCodeRead,
    AccessCredentialAdmin,
    AccessEventRead,
    AccessPassRead,
    AdapterInfo,
    CredentialUpdate,
    DeviceCreate,
    DeviceRead,
    DeviceUpdate,
    DeviceWithKey,
    InquiryReceived,
    MemberAdd,
    MemberInfoRead,
    MemberInfoUpdate,
    MemberRead,
    MemberUpdate,
    RevokeIn,
    ScanDecision,
    ScanIn,
    WebsiteInquiry,
    WorkspaceInfo,
)
from app.services import access
from app.services import access_admin as svc
from app.services.access_adapters import ADAPTERS
from app.services.base import require

router = APIRouter(tags=["Member access"], responses=PROTECTED)


# --- passes ----------------------------------------------------------------------------------


@router.get("/access/passes", response_model=list[AccessCredentialAdmin], summary="Access passes")
def list_passes(
    _: CurrentAdmin,
    session: DbSession,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    pass_status: Annotated[
        Literal["UPCOMING", "ACTIVE", "EXPIRED", "REVOKED"] | None, Query(alias="status")
    ] = None,
) -> list[AccessCredentialAdmin]:
    """Passes appear when the member opens Access in the client app, or when an
    administrator prepares them for a tenant."""
    return svc.credentials(session, property_id, tenant_id, pass_status)


@router.post(
    "/tenants/{tenant_id}/access-passes",
    response_model=list[AccessCredentialAdmin],
    responses=NOT_FOUND,
    summary="Prepare passes for a tenant's representative and members",
)
def prepare_passes(
    tenant_id: uuid.UUID, admin: CurrentAdmin, session: DbSession
) -> list[AccessCredentialAdmin]:
    """From the tenant's confirmed bookings and active contracts only. Idempotent."""
    return svc.prepare_tenant(session, admin, tenant_id)


@router.patch(
    "/access/passes/{credential_id}",
    response_model=AccessCredentialAdmin,
    responses=NOT_FOUND,
    summary="Allow or remove after-hours entry and parking",
)
def update_pass(
    credential_id: uuid.UUID, body: CredentialUpdate, admin: CurrentAdmin, session: DbSession
) -> AccessCredentialAdmin:
    return svc.update_credential(session, admin, credential_id, body.model_dump())


@router.post(
    "/access/passes/{credential_id}/revoke",
    response_model=AccessCredentialAdmin,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Revoke a pass at once",
)
def revoke_pass(
    credential_id: uuid.UUID, body: RevokeIn, admin: CurrentAdmin, session: DbSession
) -> AccessCredentialAdmin:
    """The next scan is refused, including codes already on the member's screen."""
    return svc.revoke(session, admin, credential_id, body.reason)


@router.post(
    "/access/passes/{credential_id}/reinstate",
    response_model=AccessCredentialAdmin,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Reinstate a revoked pass",
)
def reinstate_pass(
    credential_id: uuid.UUID, admin: CurrentAdmin, session: DbSession
) -> AccessCredentialAdmin:
    return svc.reinstate(session, admin, credential_id)


# --- devices ---------------------------------------------------------------------------------


@router.get("/access/adapters", response_model=list[AdapterInfo], summary="Device adapters")
def list_adapters(_: CurrentAdmin) -> list[AdapterInfo]:
    return [
        AdapterInfo(
            adapter=a.adapter,
            name=a.name,
            verified=a.verified,
            summary=a.summary,
            capabilities=a.capabilities,
        )
        for a in ADAPTERS.values()
    ]


@router.get("/access/devices", response_model=list[DeviceRead], summary="Access devices")
def list_devices(
    _: CurrentAdmin, session: DbSession, property_id: uuid.UUID | None = None
) -> list[DeviceRead]:
    return svc.devices(session, property_id)


@router.post(
    "/access/devices",
    response_model=DeviceWithKey,
    status_code=status.HTTP_201_CREATED,
    responses=NOT_FOUND,
    summary="Register a device",
)
def create_device(body: DeviceCreate, admin: CurrentAdmin, session: DbSession) -> DeviceWithKey:
    """The device key is shown once; only its hash is kept."""
    return svc.create_device(session, admin, body)


@router.patch(
    "/access/devices/{device_id}",
    response_model=DeviceRead,
    responses=NOT_FOUND,
    summary="Rename, disable or enable a device",
)
def update_device(
    device_id: uuid.UUID, body: DeviceUpdate, admin: CurrentAdmin, session: DbSession
) -> DeviceRead:
    return svc.update_device(session, admin, device_id, body)


@router.post(
    "/access/devices/{device_id}/key",
    response_model=DeviceWithKey,
    responses=NOT_FOUND,
    summary="Replace a device's key",
)
def replace_device_key(
    device_id: uuid.UUID, admin: CurrentAdmin, session: DbSession
) -> DeviceWithKey:
    return svc.replace_key(session, admin, device_id)


@router.post(
    "/access/devices/{device_id}/simulate",
    response_model=ScanDecision,
    responses=NOT_FOUND,
    summary="Simulate a scan at a device",
)
def simulate_scan(
    device_id: uuid.UUID, body: ScanIn, _: CurrentAdmin, session: DbSession
) -> ScanDecision:
    """Runs the real decision for this device and logs it as simulated. Opens no door."""
    device = require(session, AccessDevice, device_id, "Access device")
    decision = access.decide(session, device, body.code, simulated=True)
    return ScanDecision(**decision.__dict__)


@router.get("/access/events", response_model=list[AccessEventRead], summary="Access log")
def list_events(
    _: CurrentAdmin,
    session: DbSession,
    property_id: uuid.UUID | None = None,
    device_id: uuid.UUID | None = None,
    result: Literal["GRANTED", "DENIED"] | None = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[AccessEventRead]:
    return svc.events(session, property_id, device_id, result, limit)


# --- tenant members --------------------------------------------------------------------------


@router.get(
    "/tenants/{tenant_id}/members",
    response_model=list[MemberRead],
    responses=NOT_FOUND,
    summary="A tenant's representative and members",
)
def list_members(tenant_id: uuid.UUID, _: CurrentAdmin, session: DbSession) -> list[MemberRead]:
    return svc.members(session, tenant_id)


@router.post(
    "/tenants/{tenant_id}/members",
    response_model=MemberRead,
    status_code=status.HTTP_201_CREATED,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Add a member by their client app email",
)
def add_member(
    tenant_id: uuid.UUID, body: MemberAdd, admin: CurrentAdmin, session: DbSession
) -> MemberRead:
    """Members get access passes for the tenant's active contracts and the workspace page;
    never the tenant's invoices, payments or contracts. Nobody is emailed."""
    return svc.add_member(session, admin, tenant_id, str(body.email))


@router.patch(
    "/tenant-members/{member_id}",
    response_model=MemberRead,
    responses=NOT_FOUND,
    summary="Suspend or reactivate a member",
)
def update_member(
    member_id: uuid.UUID, body: MemberUpdate, admin: CurrentAdmin, session: DbSession
) -> MemberRead:
    return svc.set_member_status(session, admin, member_id, body.status)


# --- member information ----------------------------------------------------------------------


@router.get(
    "/properties/{property_id}/member-info",
    response_model=MemberInfoRead,
    responses=NOT_FOUND,
    summary="Workspace information for members",
)
def get_member_info(property_id: uuid.UUID, _: CurrentAdmin, session: DbSession) -> MemberInfoRead:
    """The Wi-Fi password is never returned, only whether one is saved."""
    return svc.member_info(session, property_id)


@router.put(
    "/properties/{property_id}/member-info",
    response_model=MemberInfoRead,
    responses=NOT_FOUND,
    summary="Save workspace information for members",
)
def put_member_info(
    property_id: uuid.UUID, body: MemberInfoUpdate, admin: CurrentAdmin, session: DbSession
) -> MemberInfoRead:
    return svc.save_member_info(session, admin, property_id, body)


# --- client ----------------------------------------------------------------------------------

client_router = APIRouter(tags=["Client access"], responses=PROTECTED)


@client_router.get("/access/passes", response_model=list[AccessPassRead], summary="My passes")
def my_passes(user: SignedInCustomer, session: DbSession) -> list[AccessPassRead]:
    """From the customer's confirmed bookings, and the active contracts of a tenant they
    represent or belong to. Ended passes are not listed."""
    return svc.pass_reads(session, user)


@client_router.post(
    "/access/passes/{credential_id}/code",
    response_model=AccessCodeRead,
    responses={**NOT_FOUND, 409: _error("Not valid now (upcoming, ended, revoked or suspended).")},
    summary="A QR code for a pass (valid 60 seconds, opens once)",
)
def my_code(credential_id: uuid.UUID, user: SignedInCustomer, session: DbSession) -> AccessCodeRead:
    code, expires = access.issue_code(session, user, credential_id)
    return AccessCodeRead(
        code=code, expires_at=expires, refresh_after_seconds=access.REFRESH_SECONDS
    )


@client_router.get("/workspace", response_model=list[WorkspaceInfo], summary="My workspace")
def my_workspace(user: SignedInCustomer, session: DbSession) -> list[WorkspaceInfo]:
    return svc.workspace(session, user)


# --- devices ---------------------------------------------------------------------------------

# Doors and gateways are machines, not admin or client users: their endpoints stay out of
# the published admin/client API documents (which list only those two APIs and health).
# Each still requires the device key, declared as an API-key security scheme.
device_key = APIKeyHeader(name="X-Device-Key", auto_error=False, scheme_name="DeviceKey")
DeviceKey = Annotated[str | None, Security(device_key)]

device_router = APIRouter(
    prefix="/devices",
    tags=["Access devices"],
    responses={401: _error("Missing or unknown device key.")},
    dependencies=[Depends(limit_public)],
    include_in_schema=False,
)


def _device(session: DbSession, key: str | None) -> AccessDevice:
    device = access.device_by_key(session, key)
    if device is None:
        raise UnauthorizedError("Unknown device key.")
    return device


@device_router.post("/access/scan", response_model=ScanDecision, summary="Decide a scanned code")
def scan(
    body: ScanIn,
    session: DbSession,
    x_device_key: DeviceKey = None,
) -> ScanDecision:
    """Open the door only on GRANTED. Every scan is logged."""
    decision = access.decide(session, _device(session, x_device_key), body.code)
    return ScanDecision(**decision.__dict__)


@device_router.post(
    "/heartbeat", status_code=status.HTTP_204_NO_CONTENT, summary="Report the device is online"
)
def heartbeat(session: DbSession, x_device_key: DeviceKey = None) -> None:
    from datetime import UTC, datetime

    device = _device(session, x_device_key)
    device.last_seen_at = datetime.now(UTC)
    session.commit()


# --- public website enquiry ------------------------------------------------------------------

public_router = APIRouter(prefix="/public", tags=["Public catalogue"], responses=VALIDATION_ERROR)


@public_router.post(
    "/inquiries",
    response_model=InquiryReceived,
    status_code=status.HTTP_202_ACCEPTED,
    responses={**NOT_FOUND, 429: _error("Too many enquiries; try again later.")},
    summary="Send an enquiry from the website",
)
def website_inquiry(body: WebsiteInquiry, request: Request, session: DbSession) -> InquiryReceived:
    """Public. Becomes a lead for the property team; nothing is held or booked."""
    limit_message(request, str(body.email))
    svc.website_inquiry(session, body)
    return InquiryReceived(
        received=True,
        message="Thank you. The SIGMANIX SPACES team will contact you shortly.",
    )
