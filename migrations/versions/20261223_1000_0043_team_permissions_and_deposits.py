"""Account team permissions; advance and security-deposit payments

Revision ID: 0043
Revises: 0042
Create Date: 2026-12-23 10:00:00.000000+00:00

22 Dec 2026 (UI/UX redesign, phases 6 and 7).

- app_users.role may be STAFF: a team member of the admin app (for example the Accounts
  team) who may do only what an administrator granted. app_users.permissions lists those
  permissions; only known values, and only on STAFF users (administrators have all,
  customers none). Every existing user keeps its role and gets no permission.
- payments.purpose: INVOICE (paying invoices, as every payment until now), ADVANCE (paid
  ahead, applied to invoices later by allocation) or SECURITY_DEPOSIT (held, refundable;
  never allocated to an invoice). Every existing payment is INVOICE, so no balance changes.
- payments.company_profile_id: the billing entity whose account received the money, and
  payments.contract_id: the contract an advance or deposit is for. Both optional and empty
  on every existing payment (an invoice payment's entity is its invoices' issuer).
- deposit_adjustments: what happened to a security deposit received: REFUNDED to the
  tenant, or RETAINED (kept, for example against damage or unpaid dues), each with a date
  and a reason. A deposit is never turned into rent or an invoice payment. Row level
  security is on, like every table.

The downgrade refuses while any team member, advance, deposit payment or adjustment exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

PERMISSIONS = (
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
PURPOSES = ("INVOICE", "ADVANCE", "SECURITY_DEPOSIT")
KINDS = ("REFUNDED", "RETAINED")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.drop_constraint(op.f("ck_app_users_role_valid"), "app_users", type_="check")
    op.create_check_constraint(
        op.f("ck_app_users_role_valid"), "app_users", "role IN ('ADMIN', 'CUSTOMER', 'STAFF')"
    )
    op.add_column(
        "app_users",
        sa.Column(
            "permissions",
            sa.ARRAY(sa.String(40)),
            server_default=sa.text("'{}'::varchar[]"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f("ck_app_users_permissions_known"),
        "app_users",
        "permissions <@ ARRAY[" + ", ".join(f"'{p}'" for p in PERMISSIONS) + "]::varchar[]",
    )
    op.create_check_constraint(
        op.f("ck_app_users_permissions_only_staff"),
        "app_users",
        "role = 'STAFF' OR cardinality(permissions) = 0",
    )

    op.add_column(
        "payments",
        sa.Column("purpose", sa.String(20), server_default=sa.text("'INVOICE'"), nullable=False),
    )
    op.create_check_constraint(op.f("ck_payments_purpose_valid"), "payments", _in("purpose", PURPOSES))
    op.add_column("payments", sa.Column("company_profile_id", sa.Uuid()))
    op.add_column("payments", sa.Column("contract_id", sa.Uuid()))
    op.create_foreign_key(
        op.f("fk_payments_company_profile_id_company_profiles"),
        "payments",
        "company_profiles",
        ["company_profile_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_foreign_key(
        op.f("fk_payments_contract_id_tenant_occupancies"),
        "payments",
        "tenant_occupancies",
        ["contract_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_payments_company_profile_id", "payments", ["company_profile_id"])
    op.create_index("ix_payments_contract_id", "payments", ["contract_id"])

    now = sa.func.now()
    op.create_table(
        "deposit_adjustments",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("happened_on", sa.Date(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("external_reference", sa.String(100)),
        sa.Column("created_by", sa.Uuid()),
        sa.CheckConstraint(_in("kind", KINDS), name=op.f("ck_deposit_adjustments_kind_valid")),
        sa.CheckConstraint("amount > 0", name=op.f("ck_deposit_adjustments_amount_positive")),
        sa.CheckConstraint(
            "length(trim(reason)) > 0", name=op.f("ck_deposit_adjustments_reason_given")
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"],
            ["payments.id"],
            name=op.f("fk_deposit_adjustments_payment_id_payments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["app_users.id"],
            name=op.f("fk_deposit_adjustments_created_by_app_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_deposit_adjustments")),
    )
    op.create_index("ix_deposit_adjustments_payment", "deposit_adjustments", ["payment_id"])
    op.execute("ALTER TABLE deposit_adjustments ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    used = bind.scalar(
        sa.text(
            "SELECT (SELECT count(*) FROM app_users WHERE role = 'STAFF')"
            " + (SELECT count(*) FROM payments WHERE purpose <> 'INVOICE'"
            " OR company_profile_id IS NOT NULL OR contract_id IS NOT NULL)"
            " + (SELECT count(*) FROM deposit_adjustments)"
        )
    )
    if used:
        raise RuntimeError(
            f"{used} team member(s), advance or deposit payment(s) or deposit adjustment(s) "
            "exist; remove them before downgrading. Nothing was changed."
        )
    op.drop_index("ix_deposit_adjustments_payment", table_name="deposit_adjustments")
    op.drop_table("deposit_adjustments")
    op.drop_index("ix_payments_contract_id", table_name="payments")
    op.drop_index("ix_payments_company_profile_id", table_name="payments")
    op.drop_constraint(
        op.f("fk_payments_contract_id_tenant_occupancies"), "payments", type_="foreignkey"
    )
    op.drop_constraint(
        op.f("fk_payments_company_profile_id_company_profiles"), "payments", type_="foreignkey"
    )
    op.drop_column("payments", "contract_id")
    op.drop_column("payments", "company_profile_id")
    op.drop_constraint(op.f("ck_payments_purpose_valid"), "payments", type_="check")
    op.drop_column("payments", "purpose")
    op.drop_constraint(op.f("ck_app_users_permissions_only_staff"), "app_users", type_="check")
    op.drop_constraint(op.f("ck_app_users_permissions_known"), "app_users", type_="check")
    op.drop_column("app_users", "permissions")
    op.drop_constraint(op.f("ck_app_users_role_valid"), "app_users", type_="check")
    op.create_check_constraint(
        op.f("ck_app_users_role_valid"), "app_users", "role IN ('ADMIN', 'CUSTOMER')"
    )
