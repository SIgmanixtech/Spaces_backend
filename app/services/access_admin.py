"""Administration of member access, workspace information for members, and website
enquiries (16 Dec 2026). Every change is recorded in the activity log."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.access import (
    AccessCredential,
    AccessDevice,
    AccessEvent,
    PropertyMemberInfo,
    TenantMember,
)
from app.models.crm import LeadNote
from app.models.enums import (
    AccessDeviceKind,
    CredentialStatus,
    LeadSource,
    MemberStatus,
    NotificationKind,
    SpaceType,
    UserRole,
)
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant
from app.models.user import AppUser
from app.schemas.access import (
    AccessCredentialAdmin,
    AccessEventRead,
    AccessPassRead,
    DeviceCreate,
    DeviceRead,
    DeviceUpdate,
    DeviceWithKey,
    MemberInfoRead,
    MemberInfoUpdate,
    MemberRead,
    WebsiteInquiry,
    WorkspaceInfo,
)
from app.services import access
from app.services.access_adapters import adapter_for
from app.services.base import commit, log_activity, require

# --- member views ---------------------------------------------------------------------------


def pass_reads(session: Session, user: AppUser) -> list[AccessPassRead]:
    access.ensure_passes(session, user)
    commit(session)
    now = datetime.now(UTC)
    out = []
    for cred, win in access.current_passes(session, user, now):
        name, address, space = access.labels(session, cred)
        info = session.get(PropertyMemberInfo, cred.property_id)
        shown = info if info is not None and info.visible_to_members else None
        out.append(
            AccessPassRead(
                id=cred.id,
                member_name=user.full_name or user.email,
                property_id=cred.property_id,
                property_name=name,
                property_address=address,
                space_name=space,
                source="CONTRACT" if cred.contract_id else "BOOKING",
                reference=win.reference,
                valid_from=win.starts,
                valid_until=win.ends,
                status=access.display_status(cred, win, now),  # type: ignore[arg-type]
                after_hours=cred.after_hours,
                parking=cred.parking,
                opens_at=info.opens_at if info else None,
                closes_at=info.closes_at if info else None,
                access_instructions=shown.access_instructions if shown else None,
            )
        )
    return out


def workspace(session: Session, user: AppUser) -> list[WorkspaceInfo]:
    """Member information for the properties where this person holds a pass that has not
    ended. The Wi-Fi password only while a pass there is valid now."""
    access.ensure_passes(session, user)
    commit(session)
    now = datetime.now(UTC)
    by_property: dict[uuid.UUID, dict] = {}
    for cred, win in access.current_passes(session, user, now):
        if cred.status == CredentialStatus.REVOKED:
            continue
        entry = by_property.setdefault(cred.property_id, {"spaces": [], "active": False})
        _, _, space = access.labels(session, cred)
        if space and space not in entry["spaces"]:
            entry["spaces"].append(space)
        if access.display_status(cred, win, now) == "ACTIVE":
            entry["active"] = True
    out = []
    for property_id, entry in by_property.items():
        prop = session.get(Property, property_id)
        info = session.get(PropertyMemberInfo, property_id)
        if prop is None:
            continue
        shown = info if info is not None and info.visible_to_members else None
        out.append(
            WorkspaceInfo(
                property_id=property_id,
                property_name=prop.name,
                property_address=", ".join(x for x in (prop.address, prop.city) if x),
                spaces=entry["spaces"],
                access_instructions=shown.access_instructions if shown else None,
                wifi_network=shown.wifi_network if shown else None,
                wifi_password=(
                    shown.wifi_password
                    if shown and shown.wifi_password_visible and entry["active"]
                    else None
                ),
                wifi_instructions=shown.wifi_instructions if shown else None,
                ac_available=shown.ac_available if shown else None,
                ac_instructions=shown.ac_instructions if shown else None,
                meeting_rooms=shown.meeting_rooms if shown else None,
                parking=shown.parking if shown else None,
                support_contact=shown.support_contact if shown else None,
                opens_at=shown.opens_at if shown else None,
                closes_at=shown.closes_at if shown else None,
            )
        )
    return out


# --- passes (admin) -------------------------------------------------------------------------


def _cred_admin(session: Session, cred: AccessCredential, now: datetime) -> AccessCredentialAdmin:
    win = access.window(session, cred)
    user = session.get(AppUser, cred.user_id)
    tenant = session.get(Tenant, cred.tenant_id) if cred.tenant_id else None
    name, _, space = access.labels(session, cred)
    return AccessCredentialAdmin(
        id=cred.id,
        user_id=cred.user_id,
        member_name=user.full_name if user else None,
        member_email=user.email if user else None,
        tenant_id=cred.tenant_id,
        tenant_name=tenant.name if tenant else None,
        property_id=cred.property_id,
        property_name=name,
        space_name=space,
        source="CONTRACT" if cred.contract_id else "BOOKING",
        reference=win.reference,
        valid_from=win.starts,
        valid_until=win.ends,
        status=access.display_status(cred, win, now),  # type: ignore[arg-type]
        stored_status=cred.status,
        after_hours=cred.after_hours,
        parking=cred.parking,
        revoked_at=cred.revoked_at,
        revoke_reason=cred.revoke_reason,
        last_used_at=cred.last_used_at,
    )


def credentials(
    session: Session,
    property_id: uuid.UUID | None,
    tenant_id: uuid.UUID | None,
    status: str | None,
) -> list[AccessCredentialAdmin]:
    statement = select(AccessCredential).order_by(AccessCredential.created_at.desc()).limit(500)
    if property_id:
        statement = statement.where(AccessCredential.property_id == property_id)
    if tenant_id:
        statement = statement.where(AccessCredential.tenant_id == tenant_id)
    now = datetime.now(UTC)
    rows = [_cred_admin(session, c, now) for c in session.scalars(statement).all()]
    return [r for r in rows if status is None or r.status == status]


def _cred(session: Session, credential_id: uuid.UUID) -> AccessCredential:
    return require(session, AccessCredential, credential_id, "Access pass")


def update_credential(
    session: Session, actor: AppUser, credential_id: uuid.UUID, values: dict
) -> AccessCredentialAdmin:
    cred = _cred(session, credential_id)
    changes = []
    for key in ("after_hours", "parking"):
        if values.get(key) is not None and getattr(cred, key) != values[key]:
            setattr(cred, key, values[key])
            changes.append(f"{key.replace('_', '-')} {'allowed' if values[key] else 'removed'}")
    if changes:
        log_activity(
            session,
            actor,
            action="access_pass_changed",
            entity_type="access_credentials",
            entity_id=cred.id,
            property_id=cred.property_id,
            message=f"Access pass: {', '.join(changes)}.",
        )
    commit(session)
    return _cred_admin(session, cred, datetime.now(UTC))


def revoke(
    session: Session, actor: AppUser, credential_id: uuid.UUID, reason: str
) -> AccessCredentialAdmin:
    cred = _cred(session, credential_id)
    if cred.status == CredentialStatus.REVOKED:
        raise ConflictError("This pass is already revoked.")
    cred.status = CredentialStatus.REVOKED
    cred.revoked_at = datetime.now(UTC)
    cred.revoked_by = actor.id
    cred.revoke_reason = reason.strip()
    log_activity(
        session,
        actor,
        action="access_pass_revoked",
        entity_type="access_credentials",
        entity_id=cred.id,
        property_id=cred.property_id,
        message=f"Access pass revoked: {reason.strip()}"[:500],
    )
    commit(session)
    return _cred_admin(session, cred, datetime.now(UTC))


def reinstate(session: Session, actor: AppUser, credential_id: uuid.UUID) -> AccessCredentialAdmin:
    cred = _cred(session, credential_id)
    if cred.status != CredentialStatus.REVOKED:
        raise ConflictError("This pass is not revoked.")
    cred.status = CredentialStatus.ACTIVE
    cred.revoked_at = None
    cred.revoked_by = None
    cred.revoke_reason = None
    log_activity(
        session,
        actor,
        action="access_pass_reinstated",
        entity_type="access_credentials",
        entity_id=cred.id,
        property_id=cred.property_id,
        message="Access pass reinstated.",
    )
    commit(session)
    return _cred_admin(session, cred, datetime.now(UTC))


def prepare_tenant(
    session: Session, actor: AppUser, tenant_id: uuid.UUID
) -> list[AccessCredentialAdmin]:
    tenant = require(session, Tenant, tenant_id, "Tenant")
    access.ensure_tenant_passes(session, tenant)
    commit(session)
    return credentials(session, None, tenant.id, None)


# --- devices --------------------------------------------------------------------------------


def device_read(session: Session, device: AccessDevice, now: datetime) -> DeviceRead:
    read = DeviceRead.model_validate(device)
    prop = session.get(Property, device.property_id)
    space = session.get(Space, device.space_id) if device.space_id else None
    read.property_name = prop.name if prop else ""
    read.space_name = space.name if space else None
    read.adapter_verified = adapter_for(device.adapter).verified
    read.health = access.device_health(device, now)
    return read


def devices(session: Session, property_id: uuid.UUID | None) -> list[DeviceRead]:
    statement = select(AccessDevice).order_by(AccessDevice.created_at)
    if property_id:
        statement = statement.where(AccessDevice.property_id == property_id)
    now = datetime.now(UTC)
    return [device_read(session, d, now) for d in session.scalars(statement).all()]


def _space_check(session: Session, property_id: uuid.UUID, space_id: uuid.UUID | None) -> None:
    if space_id is None:
        return
    space = session.get(Space, space_id)
    if space is None or space.property_id != property_id:
        raise BadRequestError("The space is not at this property.")


def create_device(session: Session, actor: AppUser, body: DeviceCreate) -> DeviceWithKey:
    require(session, Property, body.property_id, "Property")
    if body.kind == AccessDeviceKind.SPACE and body.space_id is None:
        raise BadRequestError("A space door needs its space.")
    _space_check(session, body.property_id, body.space_id)
    key, hashed, hint = access.new_device_key()
    device = AccessDevice(
        **body.model_dump(),
        key_hash=hashed,
        key_hint=hint,
        created_by=actor.id,
    )
    session.add(device)
    session.flush()
    log_activity(
        session,
        actor,
        action="access_device_registered",
        entity_type="access_devices",
        entity_id=device.id,
        property_id=device.property_id,
        message=f"Access device {device.name} ({device.kind}, {device.adapter}) registered.",
    )
    commit(session)
    read = device_read(session, device, datetime.now(UTC))
    return DeviceWithKey(**read.model_dump(), device_key=key)


def update_device(
    session: Session, actor: AppUser, device_id: uuid.UUID, body: DeviceUpdate
) -> DeviceRead:
    device = require(session, AccessDevice, device_id, "Access device")
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    for key, value in changes.items():
        setattr(device, key, value)
    if changes:
        log_activity(
            session,
            actor,
            action="access_device_changed",
            entity_type="access_devices",
            entity_id=device.id,
            property_id=device.property_id,
            message=f"Access device {device.name}: {', '.join(sorted(changes))} changed.",
        )
    commit(session)
    return device_read(session, device, datetime.now(UTC))


def replace_key(session: Session, actor: AppUser, device_id: uuid.UUID) -> DeviceWithKey:
    device = require(session, AccessDevice, device_id, "Access device")
    key, hashed, hint = access.new_device_key()
    device.key_hash, device.key_hint = hashed, hint
    log_activity(
        session,
        actor,
        action="access_device_key_replaced",
        entity_type="access_devices",
        entity_id=device.id,
        property_id=device.property_id,
        message=f"Access device {device.name}: key replaced; the old key no longer works.",
    )
    commit(session)
    read = device_read(session, device, datetime.now(UTC))
    return DeviceWithKey(**read.model_dump(), device_key=key)


# --- events ---------------------------------------------------------------------------------


def events(
    session: Session,
    property_id: uuid.UUID | None,
    device_id: uuid.UUID | None,
    result: str | None,
    limit: int,
) -> list[AccessEventRead]:
    statement = select(AccessEvent).order_by(AccessEvent.created_at.desc()).limit(limit)
    if property_id:
        statement = statement.where(AccessEvent.property_id == property_id)
    if device_id:
        statement = statement.where(AccessEvent.device_id == device_id)
    if result:
        statement = statement.where(AccessEvent.result == result)
    out = []
    for e in session.scalars(statement).all():
        prop = session.get(Property, e.property_id) if e.property_id else None
        device = session.get(AccessDevice, e.device_id) if e.device_id else None
        user = session.get(AppUser, e.user_id) if e.user_id else None
        cred = session.get(AccessCredential, e.credential_id) if e.credential_id else None
        reference = access.window(session, cred).reference if cred else None
        out.append(
            AccessEventRead(
                id=e.id,
                created_at=e.created_at,
                property_id=e.property_id,
                property_name=prop.name if prop else None,
                device_id=e.device_id,
                device_name=device.name if device else None,
                credential_id=e.credential_id,
                member_name=(user.full_name or user.email) if user else None,
                reference=reference,
                result=e.result,
                reason=e.reason,
                simulated=e.simulated,
            )
        )
    return out


# --- tenant members -------------------------------------------------------------------------


def members(session: Session, tenant_id: uuid.UUID) -> list[MemberRead]:
    tenant = require(session, Tenant, tenant_id, "Tenant")
    out = []
    if tenant.user_id:
        owner = session.get(AppUser, tenant.user_id)
        if owner is not None:
            out.append(
                MemberRead(
                    id=None,
                    tenant_id=tenant.id,
                    user_id=owner.id,
                    name=owner.full_name or tenant.name,
                    email=owner.email,
                    role="REPRESENTATIVE",
                    status="ACTIVE" if tenant.client_activated_at else "NOT_ACTIVATED",
                    added_at=tenant.client_activated_at,
                )
            )
    for member, user in session.execute(
        select(TenantMember, AppUser)
        .join(AppUser, AppUser.id == TenantMember.user_id)
        .where(TenantMember.tenant_id == tenant.id)
        .order_by(TenantMember.created_at)
    ).all():
        out.append(
            MemberRead(
                id=member.id,
                tenant_id=tenant.id,
                user_id=user.id,
                name=user.full_name,
                email=user.email,
                role="MEMBER",
                status=member.status,
                added_at=member.created_at,
            )
        )
    return out


def add_member(session: Session, actor: AppUser, tenant_id: uuid.UUID, email: str) -> MemberRead:
    """Links an existing customer account. Nobody is emailed; a person without an account
    registers in the client app first."""
    tenant = require(session, Tenant, tenant_id, "Tenant")
    user = session.scalar(select(AppUser).where(func.lower(AppUser.email) == email.lower()))
    if user is None:
        raise NotFoundError(
            "No client app account uses that email. Ask the person to register first."
        )
    if user.role != UserRole.CUSTOMER:
        raise ConflictError("Only client app accounts can be members.")
    if tenant.user_id == user.id:
        raise ConflictError("This account is already the tenant's representative.")
    exists = session.scalar(
        select(TenantMember).where(
            TenantMember.tenant_id == tenant.id, TenantMember.user_id == user.id
        )
    )
    if exists is not None:
        raise ConflictError("This account is already a member of the tenant.")
    member = TenantMember(tenant_id=tenant.id, user_id=user.id, added_by=actor.id)
    session.add(member)
    session.flush()
    log_activity(
        session,
        actor,
        action="tenant_member_added",
        entity_type="tenants",
        entity_id=tenant.id,
        property_id=None,
        message=f"Member {user.email} added to {tenant.name}.",
    )
    commit(session)
    return next(m for m in members(session, tenant.id) if m.id == member.id)


def set_member_status(
    session: Session, actor: AppUser, member_id: uuid.UUID, status: MemberStatus
) -> MemberRead:
    member = require(session, TenantMember, member_id, "Member")
    if member.status != status:
        member.status = status
        user = session.get(AppUser, member.user_id)
        log_activity(
            session,
            actor,
            action="tenant_member_" + ("suspended" if status == "SUSPENDED" else "reactivated"),
            entity_type="tenants",
            entity_id=member.tenant_id,
            property_id=None,
            message=f"Member {user.email if user else member.user_id}: {status.lower()}.",
        )
    commit(session)
    return next(m for m in members(session, member.tenant_id) if m.id == member.id)


# --- member information ---------------------------------------------------------------------


def member_info(session: Session, property_id: uuid.UUID) -> MemberInfoRead:
    require(session, Property, property_id, "Property")
    info = session.get(PropertyMemberInfo, property_id)
    if info is None:
        return MemberInfoRead(property_id=property_id)
    data = {k: getattr(info, k) for k in MemberInfoRead.model_fields if hasattr(info, k)}
    return MemberInfoRead(**data, wifi_password_set=bool(info.wifi_password))


def save_member_info(
    session: Session, actor: AppUser, property_id: uuid.UUID, body: MemberInfoUpdate
) -> MemberInfoRead:
    require(session, Property, property_id, "Property")
    if (body.opens_at is None) != (body.closes_at is None):
        raise BadRequestError("Give both the opening and the closing time, or neither.")
    info = session.get(PropertyMemberInfo, property_id)
    if info is None:
        info = PropertyMemberInfo(property_id=property_id)
        session.add(info)
    values = body.model_dump()
    password = values.pop("wifi_password")
    for key, value in values.items():
        if isinstance(value, str):
            value = value.strip() or None
        setattr(info, key, value)
    if password is not None:
        info.wifi_password = password or None
    info.updated_by = actor.id
    log_activity(
        session,
        actor,
        action="member_info_saved",
        entity_type="properties",
        entity_id=property_id,
        property_id=property_id,
        # Never the password itself.
        message="Member information saved"
        + (" (Wi-Fi password changed)" if password is not None else "")
        + ".",
    )
    commit(session)
    return member_info(session, property_id)


# --- website enquiries ----------------------------------------------------------------------


def website_inquiry(session: Session, body: WebsiteInquiry) -> None:
    """Becomes a CRM lead (source WEBSITE) with the requirements as a note. Nothing is
    held, booked or emailed."""
    if body.website:  # the hidden field: a bot
        return
    from app.services.crm import CrmService
    from app.services.notifications import notify

    prop = None
    if body.property_id is not None:
        prop = session.get(Property, body.property_id)
        if prop is None or not getattr(prop, "is_published", False):
            raise NotFoundError("Property not found.")
    space_type = (
        body.workspace_type if body.workspace_type in {t.value for t in SpaceType} else None
    )
    lead = CrmService(session, None).insert(  # type: ignore[arg-type]
        {
            "source": LeadSource.WEBSITE,
            "contact_name": body.full_name.strip(),
            "company_name": (body.company_name or "").strip() or None,
            "contact_email": str(body.email),
            "contact_phone": body.phone.strip(),
            "property_id": prop.id if prop else None,
            "space_type": space_type,
            "area_sqft": body.area_sqft,
            "desired_start_date": body.start_date,
        },
        how=" from the website enquiry form",
    )
    details = [
        f"Workspace type: {body.workspace_type}" if body.workspace_type else None,
        f"Area required: {body.area_sqft} sq ft" if body.area_sqft else None,
        f"Expected start: {body.start_date.isoformat()}" if body.start_date else None,
        (body.requirements or "").strip() or None,
    ]
    text = "\n".join(x for x in details if x)
    if text:
        session.add(LeadNote(lead_id=lead.id, body=f"Website enquiry\n{text}"))
    notify(
        session,
        NotificationKind.NEW_LEAD,
        title="New website enquiry",
        message=f"Lead {lead.reference} ({body.full_name.strip()}).",
        link=f"/crm/leads/{lead.id}",
        key=f"lead:{lead.id}",
        to=[lead.owner_id],
    )
    commit(session)
