"""Automatic invoice drafts (monthly and booking) and the details printed on an invoice

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-01 10:00:00.000000+00:00

Owner request of 1 Dec 2026. Additive: three nullable columns on invoices; no row changes.

* booking_id: the booking a draft was made for; at most one invoice per booking that is
  not cancelled (partial unique index).
* auto_key: names the contract and month an automatic monthly draft is for. Unique for
  good, also once cancelled: a month the team cancelled is not drafted again.
* issued_details: the seller and buyer as printed when the invoice was issued, so a later
  profile or tenant edit never changes it. Empty on drafts and on older invoices.

The downgrade refuses while any invoice uses these columns. Hand-written;
tests/test_migrations.py checks it against the models.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("invoices", sa.Column("booking_id", sa.Uuid(), nullable=True))
    op.add_column("invoices", sa.Column("auto_key", sa.String(length=80), nullable=True))
    op.add_column(
        "invoices",
        sa.Column("issued_details", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_foreign_key(
        op.f("fk_invoices_booking_id_bookings"),
        "invoices",
        "bookings",
        ["booking_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(op.f("uq_invoices_auto_key"), "invoices", ["auto_key"])
    op.create_index(
        "uq_invoices_booking",
        "invoices",
        ["booking_id"],
        unique=True,
        postgresql_where=sa.text("booking_id IS NOT NULL AND status <> 'CANCELLED'"),
    )


def downgrade() -> None:
    used = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT count(*) FROM invoices WHERE booking_id IS NOT NULL"
                " OR auto_key IS NOT NULL OR issued_details IS NOT NULL"
            )
        )
        .scalar()
    )
    if used:
        raise RuntimeError(
            f"Cannot downgrade past 0028: {used} invoice(s) use its columns."
        )
    op.drop_index("uq_invoices_booking", table_name="invoices")
    op.drop_constraint(op.f("uq_invoices_auto_key"), "invoices", type_="unique")
    op.drop_constraint(op.f("fk_invoices_booking_id_bookings"), "invoices", type_="foreignkey")
    op.drop_column("invoices", "issued_details")
    op.drop_column("invoices", "auto_key")
    op.drop_column("invoices", "booking_id")
