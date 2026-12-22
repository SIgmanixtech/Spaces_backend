"""Company profiles (Phase 4B): the legal entity that owns properties and signs their
agreements (the licensor or lessor). Several properties may share one profile; a property
has at most one (properties.company_profile_id). Generating an agreement copies the
profile's values into the document, so later edits never change a generated or signed
agreement. Admin only. No Aadhaar.

Migration 0037 (owner request of 14 Dec 2026): a profile is a company or a person;
``brand_names`` are names it trades under (Sigmanix Tech Solutions for Sigmanix Ventures),
never a separate legal entity; it issues invoices only once its legal and tax details are
marked verified. Properties record their owners (property_owners) apart from the
companies allowed to invoice for them (property_issuers), and a space may have a default
issuer. Allocation participants (Madhu, Shiva Juluri) are profiles too; their shares of a
space are internal (space_allocations), never invoices."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.mixins import TimestampMixin, UUIDPrimaryKeyMixin


class CompanyProfile(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "company_profiles"
    __table_args__ = (
        CheckConstraint(
            "bank_ifsc IS NULL OR bank_ifsc ~ '^[A-Z]{4}0[A-Z0-9]{6}$'", name="bank_ifsc_format"
        ),
        CheckConstraint(
            "lease_sac_code IS NULL OR lease_sac_code ~ '^[0-9]{6}$'",
            name="lease_sac_code_format",
        ),
        CheckConstraint(
            "maintenance_sac_code IS NULL OR maintenance_sac_code ~ '^[0-9]{6}$'",
            name="maintenance_sac_code_format",
        ),
        CheckConstraint("entity_type IN ('COMPANY', 'INDIVIDUAL')", name="entity_type_valid"),
        CheckConstraint(
            "verification_status IN ('UNVERIFIED', 'VERIFIED')", name="verification_status_valid"
        ),
        CheckConstraint(
            "(verification_status = 'VERIFIED') = (verified_at IS NOT NULL)", name="verified_when"
        ),
    )

    legal_name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    registered_address: Mapped[str | None] = mapped_column(String(500))
    signatory_name: Mapped[str | None] = mapped_column(String(200))
    signatory_designation: Mapped[str | None] = mapped_column(String(120))
    signatory_address: Mapped[str | None] = mapped_column(String(500))
    gstin: Mapped[str | None] = mapped_column(String(15))
    pan: Mapped[str | None] = mapped_column(String(10))
    cin: Mapped[str | None] = mapped_column(String(21))
    # Contact and bank details printed on agreements (17 Nov 2026): kept here only, so
    # every document takes them from one place. The licensor's account, never a member's.
    phone: Mapped[str | None] = mapped_column(String(32))
    email: Mapped[str | None] = mapped_column(String(320))
    bank_name: Mapped[str | None] = mapped_column(String(120))
    bank_account_name: Mapped[str | None] = mapped_column(String(200))
    bank_account_number: Mapped[str | None] = mapped_column(String(34))
    bank_ifsc: Mapped[str | None] = mapped_column(String(11))
    bank_branch: Mapped[str | None] = mapped_column(String(120))
    upi_id: Mapped[str | None] = mapped_column(String(100))
    # For tax invoices (migration 0032): the SAC codes to print, and the signature image.
    # An image that was replaced stays stored while an issued invoice prints it.
    lease_sac_code: Mapped[str | None] = mapped_column(String(6))
    maintenance_sac_code: Mapped[str | None] = mapped_column(String(6))
    signature_path: Mapped[str | None] = mapped_column(String(500))
    # The logo printed on its invoices (migration 0042); kept while an issued invoice prints it.
    logo_path: Mapped[str | None] = mapped_column(String(500))
    notes: Mapped[str | None] = mapped_column(Text)
    entity_type: Mapped[str] = mapped_column(String(12), nullable=False, server_default="COMPANY")
    brand_names: Mapped[list[str]] = mapped_column(
        ARRAY(String(200)), nullable=False, server_default="{}"
    )
    verification_status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default="UNVERIFIED"
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    verification_note: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    updated_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class PropertyOwner(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Who owns a property and how much of it (the legal owner, not who invoices)."""

    __tablename__ = "property_owners"
    __table_args__ = (
        UniqueConstraint("property_id", "company_profile_id", name="uq_property_owners_owner"),
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_range"),
    )

    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)


class PropertyIssuer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A company allowed to issue invoices for a property's spaces."""

    __tablename__ = "property_issuers"
    __table_args__ = (
        UniqueConstraint("property_id", "company_profile_id", name="uq_property_issuers_issuer"),
    )

    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="CASCADE"), nullable=False, index=True
    )
    company_profile_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), nullable=False
    )


class SpaceAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An internal share of a space's amount for a participant (Madhu, Shiva Juluri), from
    a date. The shares of a space on any day add up to 100%. Never an invoice: it does not
    change what the customer is billed."""

    __tablename__ = "space_allocations"
    __table_args__ = (
        CheckConstraint("share_percent > 0 AND share_percent <= 100", name="share_range"),
        CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from", name="dates_in_order"
        ),
        Index("ix_space_allocations_space_from", "space_id", "effective_from"),
    )

    space_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("spaces.id", ondelete="CASCADE"), nullable=False
    )
    participant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("company_profiles.id", ondelete="RESTRICT"), nullable=False
    )
    share_percent: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    effective_from: Mapped[date] = mapped_column(Date, nullable=False)
    effective_to: Mapped[date | None] = mapped_column(Date)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
