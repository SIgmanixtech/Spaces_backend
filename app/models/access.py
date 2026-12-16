"""Member access (16 Dec 2026): tenant members, member-only property information, access
passes (QR), registered door devices and the access event log.

- ``TenantMember``: another customer account allowed to use a tenant's workspace. The
  tenant's own account (``tenants.user_id``) is the company representative; members get
  access passes and workspace information only, never the tenant's money or contracts.
- ``PropertyMemberInfo``: Wi-Fi, AC, parking, entry instructions and the property's
  ordinary access hours. Shown only to members holding a current pass at the property.
- ``AccessCredential``: one pass per member and booking, or member and contract. It holds
  no secret: the QR code is a short-lived signed code fetched from the server, so a
  screenshot stops working within a minute and a used code cannot be used again.
- ``AccessDevice``: a door, gate or reader registered for a property. Devices (or their
  gateway) authenticate with a key whose SHA-256 hash is stored, never the key.
- ``AccessEvent``: every decision, granted or denied, with its reason. The table refuses
  UPDATE and DELETE (a trigger in migration 0040), so the log cannot be rewritten.
"""

import uuid
from datetime import datetime, time

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    Time,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    AccessDeviceAdapter,
    AccessDeviceKind,
    AccessDeviceStatus,
    AccessResult,
    CredentialStatus,
    MemberStatus,
)
from app.models.mixins import CreatedAtMixin, TimestampMixin, UUIDPrimaryKeyMixin, enum_check


class TenantMember(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "tenant_members"
    __table_args__ = (
        enum_check("status", MemberStatus),
        UniqueConstraint("tenant_id", "user_id", name="uq_tenant_members_once"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=MemberStatus.ACTIVE.value
    )
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class PropertyMemberInfo(TimestampMixin, Base):
    __tablename__ = "property_member_info"
    __table_args__ = (
        CheckConstraint("(opens_at IS NULL) = (closes_at IS NULL)", name="hours_both_or_neither"),
    )

    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="CASCADE"), primary_key=True
    )
    # Members see this page only when it is switched on.
    visible_to_members: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    access_instructions: Mapped[str | None] = mapped_column(Text)
    wifi_network: Mapped[str | None] = mapped_column(String(100))
    # Operational credential: never in public or admin list responses, only to members with
    # a pass that is valid now, and only when wifi_password_visible is on.
    wifi_password: Mapped[str | None] = mapped_column(String(200))
    wifi_password_visible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    wifi_instructions: Mapped[str | None] = mapped_column(Text)
    ac_available: Mapped[bool | None] = mapped_column(Boolean)
    ac_instructions: Mapped[str | None] = mapped_column(Text)
    meeting_rooms: Mapped[str | None] = mapped_column(Text)
    parking: Mapped[str | None] = mapped_column(Text)
    support_contact: Mapped[str | None] = mapped_column(String(300))
    # Ordinary access hours in the business time zone. None: no limit by time of day.
    opens_at: Mapped[time | None] = mapped_column(Time)
    closes_at: Mapped[time | None] = mapped_column(Time)
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class AccessCredential(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_credentials"
    __table_args__ = (
        enum_check("status", CredentialStatus),
        CheckConstraint("(booking_id IS NULL) <> (contract_id IS NULL)", name="one_entitlement"),
        CheckConstraint("status <> 'REVOKED' OR revoked_at IS NOT NULL", name="revoked_has_time"),
        UniqueConstraint("user_id", "booking_id", name="uq_access_credentials_booking"),
        UniqueConstraint("user_id", "contract_id", name="uq_access_credentials_contract"),
        Index("ix_access_credentials_property_status", "property_id", "status"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), index=True
    )
    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="CASCADE"), nullable=False
    )
    space_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("spaces.id", ondelete="SET NULL"))
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="CASCADE")
    )
    contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="CASCADE")
    )
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=CredentialStatus.ACTIVE.value
    )
    # Set by an administrator: entry outside the property's ordinary hours, and parking.
    after_hours: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    parking: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    revoke_reason: Mapped[str | None] = mapped_column(String(300))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccessDevice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "access_devices"
    __table_args__ = (
        enum_check("kind", AccessDeviceKind),
        enum_check("status", AccessDeviceStatus),
        enum_check("adapter", AccessDeviceAdapter),
        CheckConstraint("kind <> 'SPACE' OR space_id IS NOT NULL", name="space_door_has_space"),
    )

    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="CASCADE"), nullable=False, index=True
    )
    space_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("spaces.id", ondelete="SET NULL"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    kind: Mapped[str] = mapped_column(String(12), nullable=False)
    adapter: Mapped[str] = mapped_column(String(16), nullable=False)
    vendor: Mapped[str | None] = mapped_column(String(60))
    model: Mapped[str | None] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default=AccessDeviceStatus.ACTIVE.value
    )
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_hint: Mapped[str] = mapped_column(String(8), nullable=False)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notes: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class AccessEvent(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "access_events"
    __table_args__ = (
        enum_check("result", AccessResult),
        Index("ix_access_events_property_time", "property_id", "created_at"),
        # A code opens a door once (replay protection).
        Index(
            "uq_access_events_code_once",
            "code_hash",
            unique=True,
            postgresql_where=text("result = 'GRANTED'"),
        ),
    )

    property_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("properties.id", ondelete="SET NULL")
    )
    device_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("access_devices.id", ondelete="SET NULL"), index=True
    )
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("access_credentials.id", ondelete="SET NULL"), index=True
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    booking_id: Mapped[uuid.UUID | None] = mapped_column()
    contract_id: Mapped[uuid.UUID | None] = mapped_column()
    result: Mapped[str] = mapped_column(String(8), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    code_hash: Mapped[str | None] = mapped_column(String(64))
    simulated: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
