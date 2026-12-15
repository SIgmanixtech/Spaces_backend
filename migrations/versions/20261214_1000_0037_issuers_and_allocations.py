"""Invoice issuers, property owners, internal allocations, invoice email status, tenant details

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-14 10:00:00.000000+00:00

Owner request of 14 Dec 2026.

* company_profiles: a company or a person; the brand names it trades under; whether its
  legal and tax details are verified (only a verified profile issues invoices). A profile
  already linked to a property was issuing invoices before this existed, so it starts
  VERIFIED with a note asking for its details to be confirmed; every other starts
  UNVERIFIED.
* property_owners: who owns a property and how much, apart from who invoices.
* property_issuers: the companies allowed to invoice for a property. Filled from each
  property's current company, so nothing changes until an admin adds more.
* spaces.default_issuer_id, invoices.issuer_profile_id: the issuer a space uses, and the
  one an invoice was given.
* space_allocations, invoice_allocations: internal shares of a space's amount for
  participants such as Madhu and Shiva Juluri. Never invoices; the customer's invoice and
  what they owe do not change.
* invoices: email status, recipient, when, the error and the number of attempts. Invoices
  are no longer emailed automatically when issued.
* tenants: a person or a company, father's name, billing address, emergency contact and
  verification status. Nothing is guessed for existing tenants.

Row level security is on for every new table (see 0033). The downgrade refuses while
anything here would be lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CP = "company_profiles"
NOTE = (
    "Marked verified by migration 0037 on 14 Dec 2026: it was already the invoicing "
    "company of a property. Confirm its legal, tax and bank details."
)


def _stamps() -> list[sa.Column]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _fk(table: str, column: str, target: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        [column], [f"{target}.id"], name=op.f(f"fk_{table}_{column}_{target}"), ondelete=ondelete
    )


def upgrade() -> None:
    # --- company profiles -----------------------------------------------------------------
    op.add_column(
        CP, sa.Column("entity_type", sa.String(12), server_default="COMPANY", nullable=False)
    )
    op.add_column(
        CP,
        sa.Column(
            "brand_names", postgresql.ARRAY(sa.String(200)), server_default="{}", nullable=False
        ),
    )
    op.add_column(
        CP,
        sa.Column(
            "verification_status", sa.String(12), server_default="UNVERIFIED", nullable=False
        ),
    )
    op.add_column(CP, sa.Column("verified_at", sa.DateTime(timezone=True)))
    op.add_column(CP, sa.Column("verified_by", sa.Uuid()))
    op.add_column(CP, sa.Column("verification_note", sa.Text()))
    op.create_foreign_key(
        op.f(f"fk_{CP}_verified_by_app_users"), CP, "app_users", ["verified_by"], ["id"],
        ondelete="SET NULL",
    )  # fmt: skip
    op.execute(
        sa.text(
            "UPDATE company_profiles SET verification_status = 'VERIFIED', verified_at = now(), "
            "verification_note = :note WHERE id IN "
            "(SELECT company_profile_id FROM properties WHERE company_profile_id IS NOT NULL)"
        ).bindparams(note=NOTE)
    )
    op.create_check_constraint(
        op.f(f"ck_{CP}_entity_type_valid"), CP, "entity_type IN ('COMPANY', 'INDIVIDUAL')"
    )
    op.create_check_constraint(
        op.f(f"ck_{CP}_verification_status_valid"),
        CP,
        "verification_status IN ('UNVERIFIED', 'VERIFIED')",
    )
    op.create_check_constraint(
        op.f(f"ck_{CP}_verified_when"),
        CP,
        "(verification_status = 'VERIFIED') = (verified_at IS NOT NULL)",
    )

    # --- owners and issuers of a property --------------------------------------------------
    op.create_table(
        "property_owners",
        sa.Column("property_id", sa.Uuid(), nullable=False),
        sa.Column("company_profile_id", sa.Uuid(), nullable=False),
        sa.Column("share_percent", sa.Numeric(5, 2), nullable=False),
        *_stamps(),
        sa.CheckConstraint(
            "share_percent > 0 AND share_percent <= 100",
            name=op.f("ck_property_owners_share_range"),
        ),
        _fk("property_owners", "property_id", "properties", "CASCADE"),
        _fk("property_owners", "company_profile_id", CP, "RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_property_owners")),
        sa.UniqueConstraint(
            "property_id", "company_profile_id", name=op.f("uq_property_owners_owner")
        ),
    )
    op.create_index(op.f("ix_property_owners_property_id"), "property_owners", ["property_id"])
    op.create_table(
        "property_issuers",
        sa.Column("property_id", sa.Uuid(), nullable=False),
        sa.Column("company_profile_id", sa.Uuid(), nullable=False),
        *_stamps(),
        _fk("property_issuers", "property_id", "properties", "CASCADE"),
        _fk("property_issuers", "company_profile_id", CP, "RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_property_issuers")),
        sa.UniqueConstraint(
            "property_id", "company_profile_id", name=op.f("uq_property_issuers_issuer")
        ),
    )
    op.create_index(op.f("ix_property_issuers_property_id"), "property_issuers", ["property_id"])
    op.execute(
        "INSERT INTO property_issuers (id, property_id, company_profile_id) "
        "SELECT gen_random_uuid(), id, company_profile_id FROM properties "
        "WHERE company_profile_id IS NOT NULL"
    )

    # --- the issuer of a space and of an invoice ---------------------------------------------
    op.add_column("spaces", sa.Column("default_issuer_id", sa.Uuid()))
    op.create_foreign_key(
        op.f("fk_spaces_default_issuer_id_company_profiles"), "spaces", CP,
        ["default_issuer_id"], ["id"], ondelete="SET NULL",
    )  # fmt: skip
    op.add_column("invoices", sa.Column("issuer_profile_id", sa.Uuid()))
    op.create_foreign_key(
        op.f("fk_invoices_issuer_profile_id_company_profiles"), "invoices", CP,
        ["issuer_profile_id"], ["id"], ondelete="RESTRICT",
    )  # fmt: skip
    op.create_index(op.f("ix_invoices_issuer_profile_id"), "invoices", ["issuer_profile_id"])
    op.add_column(
        "invoices",
        sa.Column("email_status", sa.String(10), server_default="NOT_SENT", nullable=False),
    )
    op.add_column("invoices", sa.Column("email_recipient", sa.String(320)))
    op.add_column("invoices", sa.Column("email_sent_at", sa.DateTime(timezone=True)))
    op.add_column("invoices", sa.Column("email_error", sa.String(500)))
    op.add_column(
        "invoices",
        sa.Column("email_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.create_check_constraint(
        op.f("ck_invoices_email_status_valid"),
        "invoices",
        "email_status IN ('NOT_SENT', 'SENT', 'FAILED')",
    )

    # --- internal allocations --------------------------------------------------------------
    op.create_table(
        "space_allocations",
        sa.Column("space_id", sa.Uuid(), nullable=False),
        sa.Column("participant_id", sa.Uuid(), nullable=False),
        sa.Column("share_percent", sa.Numeric(5, 2), nullable=False),
        sa.Column("effective_from", sa.Date(), nullable=False),
        sa.Column("effective_to", sa.Date()),
        sa.Column("created_by", sa.Uuid()),
        *_stamps(),
        sa.CheckConstraint(
            "share_percent > 0 AND share_percent <= 100",
            name=op.f("ck_space_allocations_share_range"),
        ),
        sa.CheckConstraint(
            "effective_to IS NULL OR effective_to >= effective_from",
            name=op.f("ck_space_allocations_dates_in_order"),
        ),
        _fk("space_allocations", "space_id", "spaces", "CASCADE"),
        _fk("space_allocations", "participant_id", CP, "RESTRICT"),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["app_users.id"],
            name=op.f("fk_space_allocations_created_by_app_users"),
            ondelete="SET NULL",
        ),  # fmt: skip
        sa.PrimaryKeyConstraint("id", name=op.f("pk_space_allocations")),
    )
    op.create_index(
        "ix_space_allocations_space_from", "space_allocations", ["space_id", "effective_from"]
    )
    op.create_table(
        "invoice_allocations",
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("space_id", sa.Uuid()),
        sa.Column("participant_id", sa.Uuid(), nullable=False),
        sa.Column("participant_name", sa.String(200), nullable=False),
        sa.Column("share_percent", sa.Numeric(5, 2), nullable=False),
        sa.Column("base_amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        *_stamps(),
        sa.CheckConstraint(
            "share_percent > 0 AND share_percent <= 100",
            name=op.f("ck_invoice_allocations_share_range"),
        ),
        sa.CheckConstraint("amount >= 0", name=op.f("ck_invoice_allocations_amount_not_negative")),
        _fk("invoice_allocations", "invoice_id", "invoices", "CASCADE"),
        _fk("invoice_allocations", "space_id", "spaces", "SET NULL"),
        _fk("invoice_allocations", "participant_id", CP, "RESTRICT"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invoice_allocations")),
        sa.UniqueConstraint(
            "invoice_id", "participant_id", name=op.f("uq_invoice_allocations_share")
        ),
    )
    op.create_index(
        op.f("ix_invoice_allocations_invoice_id"), "invoice_allocations", ["invoice_id"]
    )

    # --- tenant details ---------------------------------------------------------------------
    for name, kind in (
        ("entity_type", sa.String(12)),
        ("father_name", sa.String(200)),
        ("billing_address", sa.String(500)),
        ("emergency_contact", sa.String(200)),
    ):
        op.add_column("tenants", sa.Column(name, kind))
    op.add_column(
        "tenants",
        sa.Column(
            "verification_status", sa.String(12), server_default="UNVERIFIED", nullable=False
        ),
    )
    op.create_check_constraint(
        op.f("ck_tenants_entity_type_valid"),
        "tenants",
        "entity_type IS NULL OR entity_type IN ('COMPANY', 'INDIVIDUAL')",
    )
    op.create_check_constraint(
        op.f("ck_tenants_verification_status_valid"),
        "tenants",
        "verification_status IN ('UNVERIFIED', 'VERIFIED')",
    )

    for table in (
        "property_owners",
        "property_issuers",
        "space_allocations",
        "invoice_allocations",
    ):
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    held = {
        "owners": bind.scalar(sa.text("SELECT count(*) FROM property_owners")),
        "space allocations": bind.scalar(sa.text("SELECT count(*) FROM space_allocations")),
        "invoice allocations": bind.scalar(sa.text("SELECT count(*) FROM invoice_allocations")),
        "invoices with an issuer": bind.scalar(
            sa.text("SELECT count(*) FROM invoices WHERE issuer_profile_id IS NOT NULL")
        ),
        "spaces with a default issuer": bind.scalar(
            sa.text("SELECT count(*) FROM spaces WHERE default_issuer_id IS NOT NULL")
        ),
        "extra issuers": bind.scalar(
            sa.text(
                "SELECT count(*) FROM property_issuers i JOIN properties p ON p.id = i.property_id"
                " WHERE p.company_profile_id IS DISTINCT FROM i.company_profile_id"
            )
        ),
        "emailed invoices": bind.scalar(
            sa.text("SELECT count(*) FROM invoices WHERE email_status <> 'NOT_SENT'")
        ),
        "tenants with new details": bind.scalar(
            sa.text(
                "SELECT count(*) FROM tenants WHERE entity_type IS NOT NULL OR father_name IS NOT"
                " NULL OR billing_address IS NOT NULL OR emergency_contact IS NOT NULL OR"
                " verification_status <> 'UNVERIFIED'"
            )
        ),
        "profiles verified by an admin": bind.scalar(
            sa.text("SELECT count(*) FROM company_profiles WHERE verified_by IS NOT NULL")
        ),
        "brand names": bind.scalar(
            sa.text("SELECT count(*) FROM company_profiles WHERE brand_names <> '{}'")
        ),
    }
    lost = {k: v for k, v in held.items() if v}
    if lost:
        raise RuntimeError(
            "Not downgraded: these would be lost: " + ", ".join(f"{v} {k}" for k, v in lost.items())
        )
    for name in ("verification_status_valid", "entity_type_valid"):
        op.drop_constraint(op.f(f"ck_tenants_{name}"), "tenants", type_="check")
    for name in (
        "verification_status",
        "emergency_contact",
        "billing_address",
        "father_name",
        "entity_type",
    ):
        op.drop_column("tenants", name)
    op.drop_index(op.f("ix_invoice_allocations_invoice_id"), table_name="invoice_allocations")
    op.drop_table("invoice_allocations")
    op.drop_index("ix_space_allocations_space_from", table_name="space_allocations")
    op.drop_table("space_allocations")
    op.drop_constraint(op.f("ck_invoices_email_status_valid"), "invoices", type_="check")
    for name in (
        "email_attempts",
        "email_error",
        "email_sent_at",
        "email_recipient",
        "email_status",
    ):
        op.drop_column("invoices", name)
    op.drop_index(op.f("ix_invoices_issuer_profile_id"), table_name="invoices")
    op.drop_constraint(
        op.f("fk_invoices_issuer_profile_id_company_profiles"), "invoices", type_="foreignkey"
    )
    op.drop_column("invoices", "issuer_profile_id")
    op.drop_constraint(
        op.f("fk_spaces_default_issuer_id_company_profiles"), "spaces", type_="foreignkey"
    )
    op.drop_column("spaces", "default_issuer_id")
    op.drop_index(op.f("ix_property_issuers_property_id"), table_name="property_issuers")
    op.drop_table("property_issuers")
    op.drop_index(op.f("ix_property_owners_property_id"), table_name="property_owners")
    op.drop_table("property_owners")
    for name in ("verified_when", "verification_status_valid", "entity_type_valid"):
        op.drop_constraint(op.f(f"ck_{CP}_{name}"), CP, type_="check")
    op.drop_constraint(op.f(f"fk_{CP}_verified_by_app_users"), CP, type_="foreignkey")
    for name in (
        "verification_note", "verified_by", "verified_at", "verification_status", "brand_names",
        "entity_type",
    ):  # fmt: skip
        op.drop_column(CP, name)
