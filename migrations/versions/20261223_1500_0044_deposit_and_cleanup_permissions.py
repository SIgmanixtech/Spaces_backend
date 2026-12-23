"""View-deposits and invoice clean-up permissions

Revision ID: 0044
Revises: 0043
Create Date: 2026-12-23 15:00:00.000000+00:00

23 Dec 2026 (admin redesign, phase 9). Two permissions become separate grants:

- VIEW_DEPOSITS: see advances and security deposits (before, anyone who could view My
  Accounts saw them).
- CLEAN_UP_INVOICES: open Invoice clean-up and delete a draft made by hand (before, part of
  MANAGE_INVOICES).

Nobody loses access: team members who manage deposits are given VIEW_DEPOSITS, and those
who manage invoices are given CLEAN_UP_INVOICES. Only the permissions column of STAFF users
changes; no other table is touched. The downgrade removes the two values again.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0044"
down_revision: str | None = "0043"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = (
    "VIEW_ACCOUNTS",
    "VIEW_BANK_DETAILS",
    "EDIT_COMPANY_DETAILS",
    "EDIT_BANK_DETAILS",
    "MANAGE_INVOICES",
    "VIEW_PAYMENTS",
    "RECORD_PAYMENTS",
    "MANAGE_DEPOSITS",
    "VIEW_REPORTS",
    "EXPORT_REPORTS",
)
AFTER = (*BEFORE, "VIEW_DEPOSITS", "CLEAN_UP_INVOICES")


def _known(values: tuple[str, ...]) -> None:
    op.drop_constraint(op.f("ck_app_users_permissions_known"), "app_users", type_="check")
    op.create_check_constraint(
        op.f("ck_app_users_permissions_known"),
        "app_users",
        "permissions <@ ARRAY[" + ", ".join(f"'{p}'" for p in values) + "]::varchar[]",
    )


def _grant(holder: str, extra: str) -> None:
    op.execute(
        f"UPDATE app_users SET permissions = array_append(permissions, '{extra}') "
        f"WHERE role = 'STAFF' AND '{holder}' = ANY(permissions) "
        f"AND NOT ('{extra}' = ANY(permissions))"
    )


def upgrade() -> None:
    _known(AFTER)
    _grant("MANAGE_DEPOSITS", "VIEW_DEPOSITS")
    _grant("MANAGE_INVOICES", "CLEAN_UP_INVOICES")


def downgrade() -> None:
    for value in ("VIEW_DEPOSITS", "CLEAN_UP_INVOICES"):
        op.execute(
            f"UPDATE app_users SET permissions = array_remove(permissions, '{value}') "
            f"WHERE '{value}' = ANY(permissions)"
        )
    _known(BEFORE)
