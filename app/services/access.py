"""Member access (16 Dec 2026): passes, QR codes, door decisions and the access log.

Entitlement comes only from records the property team controls:

- a CONFIRMED booking gives its booker a pass from 15 minutes before the start to the end;
- an ACTIVE contract gives the tenant's own account and its ACTIVE members a pass from the
  first day to the last (00:00 business time), subject to the property's ordinary hours
  unless an administrator allows after-hours entry on that pass.

The QR code is never the pass itself: it is a code signed by the server that expires
after 60 seconds and opens a door once. It carries the pass id, a random nonce and the
expiry, and nothing about the person. Every decision is checked here, on the server, with
the server's clock; the phone's clock and screen are never trusted. Every scan is logged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ConflictError, NotFoundError, ServiceUnavailableError
from app.models.access import (
    AccessCredential,
    AccessDevice,
    AccessEvent,
    PropertyMemberInfo,
    TenantMember,
)
from app.models.booking import Booking
from app.models.enums import (
    AccessDeviceKind,
    AccessDeviceStatus,
    AccessResult,
    BookingChannel,
    BookingStatus,
    ContractStatus,
    CredentialStatus,
    MemberStatus,
    TenantStatus,
    UserRole,
)
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.services.base import commit
from app.services.hierarchy import chain, parent_map

CODE_SECONDS = 60
REFRESH_SECONDS = 20
EARLY_ENTRY = timedelta(minutes=15)
_PREFIX = "SMX1"
_FALLBACK_KEY = secrets.token_bytes(32)


# --- signing ---------------------------------------------------------------------------------


def _key() -> bytes | None:
    settings = get_settings()
    if settings.access_signing_key is not None:
        value = settings.access_signing_key.get_secret_value()
        if len(value) >= 32:
            return value.encode()
    return None if settings.is_production else _FALLBACK_KEY


def qr_available() -> bool:
    return _key() is not None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_code(credential_id: uuid.UUID, now: datetime) -> tuple[str, datetime]:
    key = _key()
    if key is None:
        raise ServiceUnavailableError("QR access is not configured on this server.")
    expires = now + timedelta(seconds=CODE_SECONDS)
    body = _b64(
        json.dumps(
            {
                "c": str(credential_id),
                "n": _b64(secrets.token_bytes(16)),
                "e": int(expires.timestamp()),
            },
            separators=(",", ":"),
        ).encode()
    )
    mac = _b64(hmac.new(key, f"{_PREFIX}.{body}".encode(), hashlib.sha256).digest())
    return f"{_PREFIX}.{body}.{mac}", expires


@dataclass(frozen=True)
class Code:
    credential_id: uuid.UUID
    nonce_hash: str
    expires: datetime


def read_code(code: str) -> Code | None:
    """The code's contents if the signature is ours; None for anything else."""
    key = _key()
    parts = code.strip().split(".")
    if key is None or len(parts) != 3 or parts[0] != _PREFIX:
        return None
    expected = _b64(hmac.new(key, f"{_PREFIX}.{parts[1]}".encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, parts[2]):
        return None
    try:
        data = json.loads(_unb64(parts[1]))
        return Code(
            credential_id=uuid.UUID(data["c"]),
            nonce_hash=hashlib.sha256(str(data["n"]).encode()).hexdigest(),
            expires=datetime.fromtimestamp(int(data["e"]), UTC),
        )
    except (ValueError, KeyError, TypeError):
        return None


# --- time ------------------------------------------------------------------------------------


def _zone() -> ZoneInfo:
    return ZoneInfo(get_settings().business_timezone)


def _midnight(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=_zone())


def within_hours(now: datetime, opens: time | None, closes: time | None) -> bool:
    """Ordinary hours in the property's (business) time zone; a range may cross midnight."""
    if opens is None or closes is None or opens == closes:
        return True
    local = now.astimezone(_zone()).time()
    if opens < closes:
        return opens <= local < closes
    return local >= opens or local < closes


# --- entitlement -----------------------------------------------------------------------------


@dataclass
class Window:
    starts: datetime | None
    ends: datetime | None
    problem: str | None  # a denial reason when the booking or contract no longer entitles
    reference: str | None
    is_contract: bool


def window(session: Session, cred: AccessCredential) -> Window:
    if cred.booking_id is not None:
        booking = session.get(Booking, cred.booking_id)
        if booking is None or booking.status != BookingStatus.CONFIRMED:
            return Window(
                None, None, "BOOKING_NOT_CONFIRMED", booking.reference if booking else None, False
            )
        return Window(
            booking.start_at - EARLY_ENTRY, booking.end_at, None, booking.reference, False
        )
    contract = session.get(TenantOccupancy, cred.contract_id)
    if contract is None or contract.status != ContractStatus.ACTIVE:
        return Window(
            None, None, "CONTRACT_NOT_ACTIVE", contract.reference if contract else None, True
        )
    ends = _midnight(contract.end_date + timedelta(days=1)) if contract.end_date else None
    return Window(_midnight(contract.start_date), ends, None, contract.reference, True)


def display_status(cred: AccessCredential, win: Window, now: datetime) -> str:
    if cred.status == CredentialStatus.REVOKED:
        return "REVOKED"
    if win.problem is not None or (win.ends is not None and now >= win.ends):
        return "EXPIRED"
    if win.starts is not None and now < win.starts:
        return "UPCOMING"
    return "ACTIVE"


def _tenant_usable(tenant: Tenant | None) -> bool:
    return (
        tenant is not None and tenant.status == TenantStatus.ACTIVE and tenant.archived_at is None
    )


def holder_problem(session: Session, cred: AccessCredential) -> str | None:
    """Whether the person may still use the pass: their account, and for a contract pass
    their place in the tenant (the tenant's own account or an active member)."""
    user = session.get(AppUser, cred.user_id)
    if user is None or not user.is_active or user.role != UserRole.CUSTOMER:
        return "MEMBER_SUSPENDED"
    if cred.contract_id is None:
        return None
    tenant = session.get(Tenant, cred.tenant_id) if cred.tenant_id else None
    if not _tenant_usable(tenant):
        return "MEMBER_SUSPENDED"
    assert tenant is not None
    if tenant.user_id == user.id:
        return None if tenant.client_activated_at is not None else "MEMBER_SUSPENDED"
    member = session.scalar(
        select(TenantMember).where(
            TenantMember.tenant_id == tenant.id, TenantMember.user_id == user.id
        )
    )
    return (
        None if member is not None and member.status == MemberStatus.ACTIVE else "MEMBER_SUSPENDED"
    )


def door_allows(session: Session, device: AccessDevice, cred: AccessCredential) -> str | None:
    if device.kind in (AccessDeviceKind.ENTRANCE, AccessDeviceKind.COMMON):
        return None
    if device.kind == AccessDeviceKind.PARKING:
        return None if cred.parking else "NO_PARKING"
    if cred.space_id is None or device.space_id is None:
        return "WRONG_DOOR"
    if device.space_id == cred.space_id:
        return None
    parents = parent_map(session, [device.space_id, cred.space_id])
    # The door of a space that contains the member's space (the floor they walk through),
    # or of a space inside it (a cabin on the floor they lease).
    if device.space_id in chain(parents, cred.space_id) or cred.space_id in chain(
        parents, device.space_id
    ):
        return None
    return "WRONG_DOOR"


# --- passes for a member --------------------------------------------------------------------


def _member_tenants(session: Session, user: AppUser) -> list[Tenant]:
    owned = session.scalars(select(Tenant).where(Tenant.user_id == user.id)).all()
    joined = session.scalars(
        select(Tenant)
        .join(TenantMember, TenantMember.tenant_id == Tenant.id)
        .where(TenantMember.user_id == user.id, TenantMember.status == MemberStatus.ACTIVE)
    ).all()
    out: list[Tenant] = []
    for tenant in [*owned, *joined]:
        if not _tenant_usable(tenant) or tenant in out:
            continue
        if tenant.user_id == user.id and tenant.client_activated_at is None:
            continue
        out.append(tenant)
    return out


def _ensure(session: Session, values: dict) -> None:
    key = "booking_id" if values.get("booking_id") else "contract_id"
    session.execute(
        insert(AccessCredential)
        .values(id=uuid.uuid4(), **values)
        .on_conflict_do_nothing(index_elements=["user_id", key])
    )


def ensure_passes(session: Session, user: AppUser, now: datetime | None = None) -> None:
    """Create the passes this person is entitled to now or later. Idempotent."""
    if user.role != UserRole.CUSTOMER or not user.is_active:
        return
    now = now or datetime.now(UTC)
    today = now.astimezone(_zone()).date()
    own = session.scalar(select(Tenant).where(Tenant.user_id == user.id))
    # The same rule as the customer's own bookings list: their tenant's, or ones they made.
    made = and_(Booking.created_by == user.id, Booking.channel == BookingChannel.CUSTOMER)
    mine = or_(Booking.tenant_id == own.id, made) if own is not None else made
    for booking in session.scalars(
        select(Booking).where(mine, Booking.status == BookingStatus.CONFIRMED, Booking.end_at > now)
    ).all():
        _ensure(
            session,
            {
                "user_id": user.id,
                "tenant_id": booking.tenant_id,
                "property_id": booking.property_id,
                "space_id": booking.space_id,
                "booking_id": booking.id,
            },
        )
    tenants = _member_tenants(session, user)
    if tenants:
        for contract in session.scalars(
            select(TenantOccupancy).where(
                TenantOccupancy.tenant_id.in_([t.id for t in tenants]),
                TenantOccupancy.status == ContractStatus.ACTIVE,
                or_(TenantOccupancy.end_date.is_(None), TenantOccupancy.end_date >= today),
            )
        ).all():
            _ensure(
                session,
                {
                    "user_id": user.id,
                    "tenant_id": contract.tenant_id,
                    "property_id": contract.property_id,
                    "space_id": contract.space_id,
                    "contract_id": contract.id,
                },
            )
    session.flush()


def ensure_tenant_passes(session: Session, tenant: Tenant) -> None:
    """For the tenant's own account and every active member (the admin's Prepare passes)."""
    users = [tenant.user_id] if tenant.user_id else []
    users += session.scalars(
        select(TenantMember.user_id).where(
            TenantMember.tenant_id == tenant.id, TenantMember.status == MemberStatus.ACTIVE
        )
    ).all()
    for user_id in users:
        user = session.get(AppUser, user_id)
        if user is not None:
            ensure_passes(session, user)


def current_passes(
    session: Session, user: AppUser, now: datetime
) -> list[tuple[AccessCredential, Window]]:
    """This person's passes that have not ended, revoked ones included (shown as revoked)."""
    out = []
    for cred in session.scalars(
        select(AccessCredential)
        .where(AccessCredential.user_id == user.id)
        .order_by(AccessCredential.created_at)
    ).all():
        win = window(session, cred)
        if win.problem is not None or (win.ends is not None and now >= win.ends):
            continue
        if cred.status == CredentialStatus.ACTIVE and holder_problem(session, cred):
            continue
        out.append((cred, win))
    return out


def own_pass(session: Session, user: AppUser, credential_id: uuid.UUID) -> AccessCredential:
    cred = session.get(AccessCredential, credential_id)
    if cred is None or cred.user_id != user.id:
        raise NotFoundError("Access pass not found.")
    return cred


def issue_code(session: Session, user: AppUser, credential_id: uuid.UUID) -> tuple[str, datetime]:
    cred = own_pass(session, user, credential_id)
    now = datetime.now(UTC)
    win = window(session, cred)
    status = display_status(cred, win, now)
    if status == "ACTIVE" and holder_problem(session, cred):
        status = "SUSPENDED"
    if status != "ACTIVE":
        messages = {
            "REVOKED": "This pass was revoked by the property team.",
            "EXPIRED": "This pass has ended.",
            "UPCOMING": "This pass is not valid yet.",
            "SUSPENDED": "Your access is suspended. Contact the property team.",
        }
        raise ConflictError(messages[status])
    return sign_code(cred.id, now)


# --- door decisions -------------------------------------------------------------------------


@dataclass
class Decision:
    result: str
    reason: str
    event_id: uuid.UUID
    valid_until: datetime | None = None


def _record(session: Session, device: AccessDevice, simulated: bool, **values) -> AccessEvent:
    event = AccessEvent(
        property_id=device.property_id, device_id=device.id, simulated=simulated, **values
    )
    session.add(event)
    session.flush()
    return event


def decide(
    session: Session, device: AccessDevice, code: str, *, simulated: bool = False
) -> Decision:
    """The server's decision for a code scanned at a device. Always logged and committed."""
    now = datetime.now(UTC)
    if not simulated:
        device.last_seen_at = now

    def deny(
        reason: str, cred: AccessCredential | None = None, nonce: str | None = None
    ) -> Decision:
        event = _record(
            session,
            device,
            simulated,
            result=AccessResult.DENIED,
            reason=reason,
            credential_id=cred.id if cred else None,
            user_id=cred.user_id if cred else None,
            booking_id=cred.booking_id if cred else None,
            contract_id=cred.contract_id if cred else None,
            code_hash=nonce,
        )
        commit(session)
        return Decision(AccessResult.DENIED, reason, event.id)

    if device.status != AccessDeviceStatus.ACTIVE:
        return deny("DEVICE_DISABLED")
    parsed = read_code(code)
    if parsed is None:
        return deny("INVALID_CODE")
    cred = session.get(AccessCredential, parsed.credential_id)
    if cred is None:
        return deny("INVALID_CODE")
    if now >= parsed.expires:
        return deny("CODE_EXPIRED", cred, parsed.nonce_hash)
    if cred.property_id != device.property_id:
        return deny("WRONG_PROPERTY", cred, parsed.nonce_hash)
    if cred.status == CredentialStatus.REVOKED:
        return deny("REVOKED", cred, parsed.nonce_hash)
    problem = holder_problem(session, cred)
    if problem:
        return deny(problem, cred, parsed.nonce_hash)
    win = window(session, cred)
    if win.problem:
        return deny(win.problem, cred, parsed.nonce_hash)
    if win.starts is not None and now < win.starts:
        return deny("NOT_YET_VALID", cred, parsed.nonce_hash)
    if win.ends is not None and now >= win.ends:
        return deny("PASS_EXPIRED", cred, parsed.nonce_hash)
    door = door_allows(session, device, cred)
    if door:
        return deny(door, cred, parsed.nonce_hash)
    if win.is_contract and not cred.after_hours:
        info = session.get(PropertyMemberInfo, cred.property_id)
        if info is not None and not within_hours(now, info.opens_at, info.closes_at):
            return deny("OUTSIDE_HOURS", cred, parsed.nonce_hash)
    try:
        with session.begin_nested():
            event = _record(
                session,
                device,
                simulated,
                result=AccessResult.GRANTED,
                reason="OK",
                credential_id=cred.id,
                user_id=cred.user_id,
                booking_id=cred.booking_id,
                contract_id=cred.contract_id,
                code_hash=parsed.nonce_hash,
            )
    except IntegrityError:
        return deny("CODE_ALREADY_USED", cred, None)
    cred.last_used_at = now
    commit(session)
    return Decision(AccessResult.GRANTED, "OK", event.id, win.ends)


# --- devices ---------------------------------------------------------------------------------


def new_device_key() -> tuple[str, str, str]:
    """(key shown once, its SHA-256 hash, a hint of its last four characters)."""
    key = "smxd_" + secrets.token_urlsafe(32)
    return key, hash_key(key), key[-4:]


def hash_key(key: str) -> str:
    return hashlib.sha256(key.strip().encode()).hexdigest()


def device_by_key(session: Session, key: str | None) -> AccessDevice | None:
    if not key:
        return None
    return session.scalar(select(AccessDevice).where(AccessDevice.key_hash == hash_key(key)))


OFFLINE_AFTER = timedelta(minutes=5)


def device_health(device: AccessDevice, now: datetime) -> str:
    if device.status != AccessDeviceStatus.ACTIVE:
        return "DISABLED"
    if device.last_seen_at is None:
        return "NEVER_SEEN"
    return "ONLINE" if now - device.last_seen_at <= OFFLINE_AFTER else "OFFLINE"


def labels(session: Session, cred: AccessCredential) -> tuple[str, str, str | None]:
    prop = session.get(Property, cred.property_id)
    space = session.get(Space, cred.space_id) if cred.space_id else None
    address = ", ".join(x for x in (prop.address, prop.city) if x) if prop else ""
    return (prop.name if prop else "", address, space.name if space else None)
