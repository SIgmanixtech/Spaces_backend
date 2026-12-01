"""Tax invoices: GST on an invoice, its own number series, SAC codes and a signature

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-01 23:00:00.000000+00:00

Owner request of 1 Dec 2026: invoices laid out like the owner's two samples, one for the
lease and one for maintenance, with CGST and SGST. Additive; no row changes, and no
invoice gets GST or a new number by itself.

* invoices.gst_treatment and gst_rate: the GST to work out. Empty (every existing invoice)
  means none, so its total stays the sum of its lines.
* invoices.invoice_number, number_gstin: the tax invoice number (INV 26-27-065), given when
  it is issued and never used twice for a GSTIN. reference stays the internal one.
* invoice_series: the last number used by each GSTIN in each financial year. Row level
  security keeps it out of Supabase's Data API.
* company_profiles: the SAC codes to print, and the signature image.
* invoices.seller_signature_path: the signature image as it was when issued.

The downgrade refuses while it would lose any of this. Hand-written;
tests/test_migrations.py checks it against the models.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INVOICES, PROFILES, SERIES = "invoices", "company_profiles", "invoice_series"
INVOICE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("gst_treatment", sa.String(length=16)),
    ("gst_rate", sa.Numeric(precision=5, scale=2)),
    ("invoice_number", sa.String(length=16)),
    ("number_gstin", sa.String(length=15)),
    ("seller_signature_path", sa.String(length=500)),
)
PROFILE_COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("lease_sac_code", sa.String(length=6)),
    ("maintenance_sac_code", sa.String(length=6)),
    ("signature_path", sa.String(length=500)),
)
INVOICE_CHECKS = {
    "gst_treatment_valid": "gst_treatment IN ('EXEMPT', 'INCLUDED', 'ADDITIONAL')",
    "gst_rate_range": "gst_rate IS NULL OR (gst_rate > 0 AND gst_rate <= 100)",
    "gst_rate_with_treatment": (
        "(COALESCE(gst_treatment, 'EXEMPT') <> 'EXEMPT') = (gst_rate IS NOT NULL)"
    ),
    "number_with_gstin": "(invoice_number IS NULL) = (number_gstin IS NULL)",
    "number_once_issued": "invoice_number IS NULL OR status <> 'DRAFT'",
}
PROFILE_CHECKS = {
    "lease_sac_code_format": "lease_sac_code IS NULL OR lease_sac_code ~ '^[0-9]{6}$'",
    "maintenance_sac_code_format": (
        "maintenance_sac_code IS NULL OR maintenance_sac_code ~ '^[0-9]{6}$'"
    ),
}


def upgrade() -> None:
    for table, columns, checks in (
        (INVOICES, INVOICE_COLUMNS, INVOICE_CHECKS),
        (PROFILES, PROFILE_COLUMNS, PROFILE_CHECKS),
    ):
        for name, kind in columns:
            op.add_column(table, sa.Column(name, kind, nullable=True))
        for name, rule in checks.items():
            op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, rule)
    op.create_unique_constraint(
        "uq_invoices_number", INVOICES, ["number_gstin", "invoice_number"]
    )
    op.create_table(
        SERIES,
        sa.Column("gstin", sa.String(length=15), nullable=False),
        sa.Column("financial_year", sa.String(length=5), nullable=False),
        sa.Column("last_number", sa.Integer(), nullable=False),
        sa.CheckConstraint("last_number >= 0", name=op.f("ck_invoice_series_not_negative")),
        sa.CheckConstraint(
            "financial_year ~ '^[0-9]{2}-[0-9]{2}$'",
            name=op.f("ck_invoice_series_financial_year_format"),
        ),
        sa.PrimaryKeyConstraint("gstin", "financial_year", name=op.f("pk_invoice_series")),
    )
    # Supabase serves the public schema through its Data API. Without this, anyone with the
    # public key could change the numbers. No policies: only the owner (the API) uses it.
    op.execute(f"ALTER TABLE {SERIES} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    used = " OR ".join(f"{name} IS NOT NULL" for name, _ in INVOICE_COLUMNS)
    set_up = " OR ".join(f"{name} IS NOT NULL" for name, _ in PROFILE_COLUMNS)
    count = (
        op.get_bind()
        .execute(
            sa.text(
                f"SELECT (SELECT count(*) FROM {INVOICES} WHERE {used})"
                f" + (SELECT count(*) FROM {PROFILES} WHERE {set_up})"
                f" + (SELECT count(*) FROM {SERIES})"
            )
        )
        .scalar()
    )
    if count:
        raise RuntimeError(
            f"Cannot downgrade past 0032: {count} record(s) hold GST, tax invoice numbers, "
            "SAC codes or a signature."
        )
    op.drop_table(SERIES)
    op.drop_constraint("uq_invoices_number", INVOICES, type_="unique")
    for table, columns, checks in (
        (PROFILES, PROFILE_COLUMNS, PROFILE_CHECKS),
        (INVOICES, INVOICE_COLUMNS, INVOICE_CHECKS),
    ):
        for name in reversed(checks):
            op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
        for name, _ in reversed(columns):
            op.drop_column(table, name)
