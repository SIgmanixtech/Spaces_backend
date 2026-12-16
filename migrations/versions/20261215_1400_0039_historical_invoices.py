"""Historical invoices and the billing-month index

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-15 14:00:00.000000+00:00

15 Dec 2026 (audit follow-up). Invoices issued before this app can be recorded with their
original numbers, without touching the live number series:

- invoices.origin: APP (made here, the default for every existing row) or HISTORICAL.
- invoices.source_details: what the source document says (declared payment status, file
  name, import batch). invoices.source_file_path: the original PDF, if attached.
- A historical invoice is always recorded as issued, with its number, and is never an
  automatic draft or a booking's invoice.
- invoice_number widens from 16 to 40 characters for numbers such as 26-27-PI5-104.
- ix_invoices_billing_day: the billing month (period start, else invoice date) used by the
  Invoices page filters.

Existing rows are unchanged (origin APP). Prepared and tested locally; not applied to any
shared database. The downgrade refuses while any historical invoice, or a number longer
than 16 characters, exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column("origin", sa.String(12), server_default=sa.text("'APP'"), nullable=False),
    )
    op.add_column("invoices", sa.Column("source_details", postgresql.JSONB()))
    op.add_column("invoices", sa.Column("source_file_path", sa.String(500)))
    op.alter_column(
        "invoices", "invoice_number", type_=sa.String(40), existing_type=sa.String(16)
    )
    op.create_check_constraint(
        op.f("ck_invoices_origin_valid"), "invoices", "origin IN ('APP', 'HISTORICAL')"
    )
    op.create_check_constraint(
        op.f("ck_invoices_historical_as_issued"),
        "invoices",
        "origin <> 'HISTORICAL' OR (status <> 'DRAFT' AND invoice_number IS NOT NULL"
        " AND auto_key IS NULL AND booking_id IS NULL)",
    )
    op.create_index(
        "ix_invoices_billing_day",
        "invoices",
        [sa.text("(COALESCE(period_start, invoice_date))")],
    )


def downgrade() -> None:
    bind = op.get_bind()
    historical = bind.scalar(sa.text("SELECT count(*) FROM invoices WHERE origin = 'HISTORICAL'"))
    if historical:
        raise RuntimeError(
            f"Refusing to downgrade 0039: {historical} historical invoices would be lost."
        )
    long = bind.scalar(sa.text("SELECT count(*) FROM invoices WHERE length(invoice_number) > 16"))
    if long:
        raise RuntimeError(
            f"Refusing to downgrade 0039: {long} invoice numbers are longer than 16 characters."
        )
    op.drop_index("ix_invoices_billing_day", table_name="invoices")
    op.drop_constraint(op.f("ck_invoices_historical_as_issued"), "invoices", type_="check")
    op.drop_constraint(op.f("ck_invoices_origin_valid"), "invoices", type_="check")
    op.alter_column(
        "invoices", "invoice_number", type_=sa.String(16), existing_type=sa.String(40)
    )
    op.drop_column("invoices", "source_file_path")
    op.drop_column("invoices", "source_details")
    op.drop_column("invoices", "origin")
