"""Property details: full address, management and contact, land area and internal notes

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-01 15:00:00.000000+00:00

Owner request of 1 Dec 2026: the Create Property form asked for most of these and nothing
stored them. Additive: nullable columns on properties; no row changes. The API requires a
country for new properties; existing ones keep none until an admin enters it.

The downgrade refuses while any property uses these columns. Hand-written;
tests/test_migrations.py checks it against the models.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("address_line2", sa.String(length=300)),
    ("landmark", sa.String(length=200)),
    ("locality", sa.String(length=200)),
    ("area_name", sa.String(length=200)),
    ("district", sa.String(length=120)),
    ("country", sa.String(length=100)),
    ("management_type", sa.String(length=32)),
    ("manager_name", sa.String(length=200)),
    ("contact_name", sa.String(length=200)),
    ("contact_phone", sa.String(length=32)),
    ("contact_email", sa.String(length=320)),
    ("land_area_sqft", sa.Numeric(precision=12, scale=2)),
    ("internal_notes", sa.Text()),
)


def upgrade() -> None:
    for name, kind in COLUMNS:
        op.add_column("properties", sa.Column(name, kind, nullable=True))
    op.create_check_constraint(
        op.f("ck_properties_management_type_valid"),
        "properties",
        "management_type IN ('OWNED', 'LEASED', 'MANAGED', 'JOINT_VENTURE')",
    )
    op.create_check_constraint(
        op.f("ck_properties_land_area_sqft_non_negative"), "properties", "land_area_sqft >= 0"
    )


def downgrade() -> None:
    used = " OR ".join(f"{name} IS NOT NULL" for name, _ in COLUMNS)
    count = op.get_bind().execute(
        sa.text(f"SELECT count(*) FROM properties WHERE {used}")
    ).scalar()
    if count:
        raise RuntimeError(f"Cannot downgrade past 0029: {count} property(ies) use its columns.")
    op.drop_constraint(
        op.f("ck_properties_land_area_sqft_non_negative"), "properties", type_="check"
    )
    op.drop_constraint(op.f("ck_properties_management_type_valid"), "properties", type_="check")
    for name, _ in reversed(COLUMNS):
        op.drop_column("properties", name)
