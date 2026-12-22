"""Invoice generation: rent escalation, issuer logo, saved issued PDF

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-22 10:00:00.000000+00:00

22 Dec 2026 (manual and automatic invoice generation share one calculation).

- tenant_occupancies.escalation_percent and escalation_interval_months: the rent
  escalation agreed on the contract (for example 5% every 12 months from the start date).
  Both empty, or both set. Empty on every existing contract, so no amount changes until an
  administrator records the agreed escalation.
- company_profiles.logo_path: the issuer's logo image, printed on its invoices.
- invoices.seller_logo_path: the logo as it was when the invoice was issued, like
  seller_signature_path, so a later logo change never changes an issued invoice.
- invoices.issued_pdf_path: the PDF saved when the invoice is issued; served as it was.
- invoices.generated_by_admin: made with "Generate from contract". Such an invoice has the
  same period key as an automatic draft, so a period's fee is drafted once either way, but
  it is not shown as automatic. False on every existing invoice.

No new table. Existing rows are unchanged. The downgrade refuses while any of the new
columns holds a value.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

CONTRACTS = "tenant_occupancies"


def upgrade() -> None:
    op.add_column(CONTRACTS, sa.Column("escalation_percent", sa.Numeric(5, 2)))
    op.add_column(CONTRACTS, sa.Column("escalation_interval_months", sa.SmallInteger()))
    op.create_check_constraint(
        op.f("ck_tenant_occupancies_escalation_percent_range"),
        CONTRACTS,
        "escalation_percent IS NULL OR (escalation_percent > 0 AND escalation_percent <= 100)",
    )
    op.create_check_constraint(
        op.f("ck_tenant_occupancies_escalation_interval_range"),
        CONTRACTS,
        "escalation_interval_months IS NULL OR "
        "(escalation_interval_months >= 1 AND escalation_interval_months <= 120)",
    )
    op.create_check_constraint(
        op.f("ck_tenant_occupancies_escalation_complete"),
        CONTRACTS,
        "(escalation_percent IS NULL) = (escalation_interval_months IS NULL)",
    )
    op.add_column("company_profiles", sa.Column("logo_path", sa.String(500)))
    op.add_column("invoices", sa.Column("seller_logo_path", sa.String(500)))
    op.add_column("invoices", sa.Column("issued_pdf_path", sa.String(500)))
    op.add_column(
        "invoices",
        sa.Column(
            "generated_by_admin", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
    )
    op.create_check_constraint(
        op.f("ck_invoices_pdf_once_issued"),
        "invoices",
        "issued_pdf_path IS NULL OR status <> 'DRAFT'",
    )


def downgrade() -> None:
    bind = op.get_bind()
    used = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM tenant_occupancies WHERE escalation_percent IS NOT NULL)"
            " + (SELECT count(*) FROM company_profiles WHERE logo_path IS NOT NULL)"
            " + (SELECT count(*) FROM invoices"
            "    WHERE seller_logo_path IS NOT NULL OR issued_pdf_path IS NOT NULL"
            "    OR generated_by_admin)"
        )
    ).scalar()
    if used:
        raise RuntimeError(
            f"{used} row(s) use the escalation, logo or saved-PDF columns; the downgrade would "
            "lose them. Nothing was changed."
        )
    op.drop_constraint(op.f("ck_invoices_pdf_once_issued"), "invoices", type_="check")
    op.drop_column("invoices", "generated_by_admin")
    op.drop_column("invoices", "issued_pdf_path")
    op.drop_column("invoices", "seller_logo_path")
    op.drop_column("company_profiles", "logo_path")
    for name in ("complete", "interval_range", "percent_range"):
        name = f"ck_tenant_occupancies_escalation_{name}"
        op.drop_constraint(op.f(name), CONTRACTS, type_="check")
    op.drop_column(CONTRACTS, "escalation_interval_months")
    op.drop_column(CONTRACTS, "escalation_percent")
