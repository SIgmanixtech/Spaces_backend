import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Numeric,
    Sequence,
    SmallInteger,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, ExcludeConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    BillingFrequency,
    ContractCategory,
    ContractStatus,
    ContractType,
    TaxTreatment,
    TenantStatus,
)
from app.models.mixins import ArchivableMixin, TimestampMixin, UUIDPrimaryKeyMixin, enum_check

contract_reference_seq = Sequence("contract_reference_seq", metadata=Base.metadata)


class Tenant(UUIDPrimaryKeyMixin, TimestampMixin, ArchivableMixin, Base):
    """A tenant's identity. Where and when they occupy space is TenantOccupancy."""

    __tablename__ = "tenants"
    __table_args__ = (
        enum_check("status", TenantStatus),
        CheckConstraint(
            "entity_type IS NULL OR entity_type IN ('COMPANY', 'INDIVIDUAL')",
            name="entity_type_valid",
        ),
        CheckConstraint(
            "verification_status IN ('UNVERIFIED', 'VERIFIED')", name="verification_status_valid"
        ),
        CheckConstraint(
            "client_activated_at IS NULL OR client_invited_at IS NOT NULL",
            name="activated_after_invited",
        ),
        CheckConstraint(
            "(signature_path IS NULL) = (signature_content_type IS NULL)"
            " AND (signature_path IS NULL) = (signature_size_bytes IS NULL)"
            " AND (signature_path IS NULL) = (signature_uploaded_at IS NULL)",
            name="signature_complete",
        ),
        CheckConstraint(
            "signature_content_type IS NULL"
            " OR signature_content_type IN ('image/png', 'image/jpeg')",
            name="signature_type",
        ),
        CheckConstraint(
            "personal_pan IS NULL OR personal_pan ~ '^[A-Z]{5}[0-9]{4}[A-Z]$'",
            name="personal_pan_format",
        ),
    )

    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    company_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320), index=True)
    phone: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=TenantStatus.ACTIVE.value
    )
    notes: Mapped[str | None] = mapped_column(Text)
    # The customer account that owns this tenant record in the client app. Set when the
    # property team invites the tenant; never taken from a request body. One account,
    # one tenant.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL"), unique=True
    )
    # Client app access: invited by the property team (only with a completed contract
    # and an email), then activated when the tenant sets a password. Only activated
    # tenants can use the client app.
    client_invited_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    client_activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Legal and signatory details (Phase 4A), all optional. Admin only: never in client-app
    # responses, and history names a changed field without its value. No Aadhaar.
    registered_address: Mapped[str | None] = mapped_column(String(500))
    signatory_name: Mapped[str | None] = mapped_column(String(200))
    signatory_designation: Mapped[str | None] = mapped_column(String(120))
    signatory_address: Mapped[str | None] = mapped_column(String(500))
    gstin: Mapped[str | None] = mapped_column(String(15))
    pan: Mapped[str | None] = mapped_column(String(10))
    cin: Mapped[str | None] = mapped_column(String(21))
    # The member's own PAN (17 Nov 2026), never the company's (that is ``pan``).
    personal_pan: Mapped[str | None] = mapped_column(String(10))
    # 14 Dec 2026: a person or a company; for a person, the father's name; where bills go;
    # an emergency contact; and whether the identity details were checked.
    entity_type: Mapped[str | None] = mapped_column(String(12))
    father_name: Mapped[str | None] = mapped_column(String(200))
    billing_address: Mapped[str | None] = mapped_column(String(500))
    emergency_contact: Mapped[str | None] = mapped_column(String(200))
    verification_status: Mapped[str] = mapped_column(
        String(12), nullable=False, server_default="UNVERIFIED"
    )
    # A PNG or JPEG image of the signature (14 Nov 2026), stored privately; read only
    # through a short-lived signed link, by administrators. A signature asset only: it never
    # marks a contract or agreement as signed.
    signature_path: Mapped[str | None] = mapped_column(String(500), unique=True)
    signature_content_type: Mapped[str | None] = mapped_column(String(40))
    signature_size_bytes: Mapped[int | None] = mapped_column(Integer)
    signature_uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    signature_uploaded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )


class TenantOccupancy(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A contract: one period during which a tenant holds a property or one of its spaces.

    ``end_date`` is inclusive; NULL means the contract is ongoing. A NULL
    ``space_id`` means the tenant holds the property as a whole.

    Only ACTIVE and TERMINATED contracts hold inventory (see ``status``). A held
    space is also recorded in ``allocations``, which is what keeps it, and every
    space inside it, from being booked or contracted by anyone else. Terminating
    a contract moves ``end_date`` to the termination date and keeps the agreed
    one in ``original_end_date``; records are never deleted to release a space.
    """

    __tablename__ = "tenant_occupancies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["space_id", "property_id"],
            ["spaces.id", "spaces.property_id"],
            ondelete="RESTRICT",
        ),
        CheckConstraint("end_date IS NULL OR end_date >= start_date", name="dates_ordered"),
        enum_check("status", ContractStatus),
        enum_check("contract_type", ContractType),
        CheckConstraint(
            "(monthly_rent IS NULL OR monthly_rent >= 0)"
            " AND (security_deposit IS NULL OR security_deposit >= 0)",
            name="amounts_not_negative",
        ),
        CheckConstraint(
            "(status = 'TERMINATED') = (terminated_at IS NOT NULL)", name="termination_recorded"
        ),
        CheckConstraint(
            "(status = 'CANCELLED') = (cancelled_at IS NOT NULL)", name="cancellation_recorded"
        ),
        # A space has at most one holding contract on any given day. The allocation
        # claims guard the space hierarchy as a whole; this stays as a second check.
        ExcludeConstraint(
            ("space_id", "="),
            (text("daterange(start_date, end_date, '[]')"), "&&"),
            where=text("space_id IS NOT NULL AND status IN ('ACTIVE', 'TERMINATED')"),
            using="gist",
            name="ex_tenant_occupancies_space_dates",
        ),
        # Phase B2/B3 (migration 0022).
        enum_check("category", ContractCategory),
        CheckConstraint(
            "main_contract_id IS NULL OR category = 'PARKING'", name="main_only_for_parking"
        ),
        CheckConstraint("main_contract_id IS NULL OR main_contract_id <> id", name="not_own_main"),
        CheckConstraint(
            "escalation_percent IS NULL OR (escalation_percent > 0 AND escalation_percent <= 100)",
            name="escalation_percent_range",
        ),
        CheckConstraint(
            "escalation_interval_months IS NULL OR "
            "(escalation_interval_months >= 1 AND escalation_interval_months <= 120)",
            name="escalation_interval_range",
        ),
        CheckConstraint(
            "(escalation_percent IS NULL) = (escalation_interval_months IS NULL)",
            name="escalation_complete",
        ),
        CheckConstraint(
            "renews_contract_id IS NULL OR renews_contract_id <> id", name="not_own_renewal"
        ),
        CheckConstraint(
            "(expected_headcount IS NULL OR expected_headcount > 0)"
            " AND (occupants IS NULL OR occupants > 0)",
            name="counts_positive",
        ),
        CheckConstraint(
            "payment_due_day IS NULL OR payment_due_day BETWEEN 1 AND 28", name="due_day_range"
        ),
        CheckConstraint(
            "tds_percent IS NULL OR (tds_percent >= 0 AND tds_percent <= 100)", name="tds_range"
        ),
        # Migration 0030.
        enum_check("billing_frequency", BillingFrequency),
        enum_check("gst_treatment", TaxTreatment),
        CheckConstraint(
            "maintenance_charge IS NULL OR maintenance_charge >= 0",
            name="maintenance_not_negative",
        ),
        CheckConstraint(
            "gst_rate IS NULL OR (gst_rate >= 0 AND gst_rate <= 100)", name="gst_rate_range"
        ),
        CheckConstraint(
            "(COALESCE(gst_treatment, 'EXEMPT') <> 'EXEMPT') = (gst_rate IS NOT NULL)",
            name="gst_rate_with_treatment",
        ),
        Index(
            "ix_tenant_occupancies_main_contract_id",
            "main_contract_id",
            postgresql_where=text("main_contract_id IS NOT NULL"),
        ),
        Index(
            "uq_tenant_occupancies_renews",
            "renews_contract_id",
            unique=True,
            postgresql_where=text("renews_contract_id IS NOT NULL AND status <> 'CANCELLED'"),
        ),
        Index(
            "ix_tenant_occupancies_hold_until",
            "hold_until",
            postgresql_where=text("status = 'PENDING' AND hold_until IS NOT NULL"),
        ),
        Index(
            "ix_tenant_occupancies_ending",
            "end_date",
            postgresql_where=text("status = 'ACTIVE' AND end_date IS NOT NULL"),
        ),
        Index("ix_tenant_occupancies_category", "category"),
        # A booking becomes at most one live contract (D12.3).
        Index(
            "uq_tenant_occupancies_booking",
            "booking_id",
            unique=True,
            postgresql_where=text("booking_id IS NOT NULL AND status <> 'CANCELLED'"),
        ),
    )

    reference: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
        server_default=text(
            "('CT-' || to_char(now(), 'YYYY') || '-' "
            "|| lpad(nextval('contract_reference_seq')::text, 6, '0'))"
        ),
    )
    # Defaults to ACTIVE so the occupancy endpoints keep creating contracts that hold at once.
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=ContractStatus.ACTIVE.value, index=True
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    property_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("properties.id", ondelete="RESTRICT"), nullable=False, index=True
    )
    space_id: Mapped[uuid.UUID | None] = mapped_column()
    booking_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("bookings.id", ondelete="SET NULL")
    )
    # A contract for several seats is one row per seat sharing one id. The rows are
    # approved, rejected and withdrawn together and read as one contract.
    group_id: Mapped[uuid.UUID | None] = mapped_column(index=True)
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date | None] = mapped_column(Date)
    # The agreed last day, kept when termination brings end_date forward.
    original_end_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    monthly_rent: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    security_deposit: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(3), nullable=False, server_default="INR")
    terms: Mapped[str | None] = mapped_column(Text)
    # Set by an administrator (or taken from the space): which agreement this is.
    contract_type: Mapped[str | None] = mapped_column(String(32))
    # Details the customer supplied for the agreement (legal name, address...).
    customer_details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cancellation_reason: Mapped[str | None] = mapped_column(Text)
    terminated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    termination_reason: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    # Phase 4B: the accepted proposal this contract was made from, and the values an
    # admin entered for the template's own fields ({key: text}), plus "other_charges".
    proposal_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("proposals.id", ondelete="RESTRICT"), index=True
    )
    contract_fields: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    # --- Phase B2/B3 (owner decisions of 2 Nov 2026; migration 0022) ---------------------
    # What the agreement is for (D8). NULL on contracts made before categories (D8.6).
    category: Mapped[str | None] = mapped_column(String(16))
    # A Parking contract linked to its main contract (D8.4); NULL when standalone (D8.5).
    main_contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="RESTRICT")
    )
    # The contract this one renews (LC-2): a new contract from the day after it ends.
    renews_contract_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenant_occupancies.id", ondelete="RESTRICT")
    )
    # A PENDING contract that holds its space keeps it until this day, inclusive (D12.4-6).
    hold_until: Mapped[date | None] = mapped_column(Date)
    # A customer asking for more time: the day asked for and why, until the team decides.
    hold_extension_requested_until: Mapped[date | None] = mapped_column(Date)
    hold_extension_reason: Mapped[str | None] = mapped_column(Text)
    # D10.1-D10.2: category details, recorded as given and printed on the agreement.
    expected_headcount: Mapped[int | None] = mapped_column(Integer)
    occupants: Mapped[int | None] = mapped_column(Integer)
    government_department: Mapped[str | None] = mapped_column(String(200))
    government_order_reference: Mapped[str | None] = mapped_column(String(100))
    vehicle_registration: Mapped[str | None] = mapped_column(String(20))
    # D10.8: printed on the agreement only; text, so no unit or calculation is assumed.
    lock_in_period: Mapped[str | None] = mapped_column(String(100))
    notice_period: Mapped[str | None] = mapped_column(String(100))
    # Coworking agreements (17 Nov 2026), as the administrator enters them per contract:
    # the day of the month the fee is due, and the TDS the member deducts (empty: none).
    payment_due_day: Mapped[int | None] = mapped_column(SmallInteger)
    tds_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # Migration 0030. Maintenance is per month, apart from the rent; like the rent, a
    # several-seat contract's is the sum of its rows. An empty frequency means monthly.
    # GST is recorded as agreed and never calculated on an invoice (D6 is open).
    maintenance_charge: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    billing_frequency: Mapped[str | None] = mapped_column(String(16))
    gst_treatment: Mapped[str | None] = mapped_column(String(16))
    gst_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    # Migration 0042: the agreed rent escalation, compounding every interval counted from the
    # start date (5% every 12 months). Both empty: the rent never escalates.
    escalation_percent: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    escalation_interval_months: Mapped[int | None] = mapped_column(SmallInteger)


TENANT_DOCUMENT_TYPES = (
    "PAN_CARD",
    "AADHAAR",
    "GST_CERTIFICATE",
    "INCORPORATION_CERTIFICATE",
    "ADDRESS_PROOF",
    "PHOTO",
    "AUTHORISATION_LETTER",
    "SIGNED_AGREEMENT",
    "OTHER",
)
TENANT_DOCUMENT_STATUSES = ("PENDING", "RECEIVED", "VERIFIED", "REJECTED")


class TenantDocument(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """One entry of a tenant's document register (Phase 2, 15 Dec 2026): a document
    expected or received, with an optional private file. Only the last four characters of
    an identity number are kept; the full number is never stored."""

    __tablename__ = "tenant_documents"
    __table_args__ = (
        CheckConstraint(
            "document_type IN (" + ", ".join(f"'{t}'" for t in TENANT_DOCUMENT_TYPES) + ")",
            name="document_type_known",
        ),
        CheckConstraint(
            "status IN (" + ", ".join(f"'{s}'" for s in TENANT_DOCUMENT_STATUSES) + ")",
            name="status_known",
        ),
        CheckConstraint("number_last4 IS NULL OR length(number_last4) <= 4", name="last4_only"),
        CheckConstraint(
            "(storage_path IS NULL) = (size_bytes IS NULL)"
            " AND (size_bytes IS NULL OR size_bytes > 0)",
            name="file_complete",
        ),
        CheckConstraint(
            "status <> 'VERIFIED' OR (verified_at IS NOT NULL AND storage_path IS NOT NULL)",
            name="verified_has_file",
        ),
        Index("ix_tenant_documents_tenant", "tenant_id", "document_type"),
    )

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False
    )
    document_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str | None] = mapped_column(String(200))
    number_last4: Mapped[str | None] = mapped_column(String(4))
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'PENDING'")
    )
    expiry_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    storage_path: Mapped[str | None] = mapped_column(String(500))
    file_name: Mapped[str | None] = mapped_column(String(255))
    content_type: Mapped[str | None] = mapped_column(String(100))
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    uploaded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("app_users.id", ondelete="SET NULL")
    )
