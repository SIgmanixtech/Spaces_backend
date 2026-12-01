"""Contract charges: monthly maintenance, billing frequency, and the agreed GST

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-01 18:00:00.000000+00:00

Owner request of 1 Dec 2026 (readiness phase 4, and separate lease and maintenance
invoices). Additive: nullable columns on tenant_occupancies; no row changes. A contract
without them works as before: billed monthly, with no maintenance of its own.

* maintenance_charge: per month, apart from the rent.
* billing_frequency: empty means monthly.
* gst_treatment and gst_rate: recorded as agreed; no invoice calculates GST (D6 is open).
  A rate is given exactly when GST is included or added.

The downgrade refuses while any contract uses these columns. Hand-written;
tests/test_migrations.py checks it against the models.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0030"
down_revision: str | None = "0029"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T = "tenant_occupancies"
COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("maintenance_charge", sa.Numeric(precision=12, scale=2)),
    ("billing_frequency", sa.String(length=16)),
    ("gst_treatment", sa.String(length=16)),
    ("gst_rate", sa.Numeric(precision=5, scale=2)),
)
CHECKS = {
    "billing_frequency_valid": (
        "billing_frequency IN ('MONTHLY', 'QUARTERLY', 'HALF_YEARLY', 'YEARLY')"
    ),
    "gst_treatment_valid": "gst_treatment IN ('EXEMPT', 'INCLUDED', 'ADDITIONAL')",
    "maintenance_not_negative": "maintenance_charge IS NULL OR maintenance_charge >= 0",
    "gst_rate_range": "gst_rate IS NULL OR (gst_rate >= 0 AND gst_rate <= 100)",
    "gst_rate_with_treatment": (
        "(COALESCE(gst_treatment, 'EXEMPT') <> 'EXEMPT') = (gst_rate IS NOT NULL)"
    ),
}


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column(T, sa.Column(name, kind, nullable=True))
    for name, rule in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_{T}_{name}"), T, rule)


def downgrade() -> None:
    used = " OR ".join(f"{name} IS NOT NULL" for name, _ in COLUMNS)
    count = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {T} WHERE {used}")).scalar()
    if count:
        raise RuntimeError(f"Cannot downgrade past 0030: {count} contract(s) use its columns.")
    for name in reversed(CHECKS):
        op.drop_constraint(op.f(f"ck_{T}_{name}"), T, type_="check")
    for name, _ in reversed(COLUMNS):
        op.drop_column(T, name)
