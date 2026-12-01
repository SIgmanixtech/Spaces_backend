import uuid
from decimal import Decimal

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, Numeric, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import ManagementType, PropertyStatus
from app.models.mixins import ArchivableMixin, TimestampMixin, UUIDPrimaryKeyMixin, enum_check


class Property(UUIDPrimaryKeyMixin, TimestampMixin, ArchivableMixin, Base):
    __tablename__ = "properties"
    __table_args__ = (
        enum_check("status", PropertyStatus),
        enum_check("management_type", ManagementType),
        CheckConstraint("land_area_sqft >= 0", name="land_area_sqft_non_negative"),
        CheckConstraint("latitude BETWEEN -90 AND 90", name="latitude_range"),
        CheckConstraint("longitude BETWEEN -180 AND 180", name="longitude_range"),
        CheckConstraint("floor_count >= 0", name="floor_count_non_negative"),
        CheckConstraint("capacity >= 0", name="capacity_non_negative"),
        CheckConstraint("area_sqft >= 0", name="area_sqft_non_negative"),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    # The short code the property team uses ("SH", "N1"). Optional; unique when given.
    code: Mapped[str | None] = mapped_column(String(50), unique=True)
    property_type: Mapped[str] = mapped_column(String(50), nullable=False)
    category: Mapped[str] = mapped_column(String(50), nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    address: Mapped[str] = mapped_column(String(500), nullable=False)
    city: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(120), nullable=False)
    postal_code: Mapped[str] = mapped_column(String(20), nullable=False)
    # Migration 0029. Rows made before it have no country until an admin enters one.
    address_line2: Mapped[str | None] = mapped_column(String(300))
    landmark: Mapped[str | None] = mapped_column(String(200))
    locality: Mapped[str | None] = mapped_column(String(200))
    area_name: Mapped[str | None] = mapped_column(String(200))
    district: Mapped[str | None] = mapped_column(String(120))
    country: Mapped[str | None] = mapped_column(String(100))
    # Management, contact and notes are for administrators only: never in the client app.
    management_type: Mapped[str | None] = mapped_column(String(32))
    manager_name: Mapped[str | None] = mapped_column(String(200))
    contact_name: Mapped[str | None] = mapped_column(String(200))
    contact_phone: Mapped[str | None] = mapped_column(String(32))
    contact_email: Mapped[str | None] = mapped_column(String(320))
    internal_notes: Mapped[str | None] = mapped_column(Text)
    land_area_sqft: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    latitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal | None] = mapped_column(Numeric(9, 6))
    building_info: Mapped[str | None] = mapped_column(Text)
    floor_count: Mapped[int | None] = mapped_column(Integer)
    capacity: Mapped[int | None] = mapped_column(Integer)
    area_sqft: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    availability_notes: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=PropertyStatus.ACTIVE.value, index=True
    )
    # Shown to customers in the client app. New and existing properties start unpublished.
    is_published: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    # The legal entity that owns the property and signs its agreements (Phase 4B). Set
    # from the Company Profile page; several properties may share one profile.
    company_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), index=True
    )
