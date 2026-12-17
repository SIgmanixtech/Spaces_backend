"""Agreement statuses and expiry policy, billing policies, reconciliation exceptions

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-17 10:00:00.000000+00:00

17 Dec 2026 (phase 2: agreements, billing engine, reconciliation).

- contract_documents.status gains PARTIALLY_SIGNED (who has signed so far, in
  signature_note) and REJECTED (with rejection_reason). Existing documents keep their
  status. A rejected document is kept; it no longer blocks generating the same details
  again, so the unique index on inputs now skips REJECTED as well as SUPERSEDED.
- agreement_policy: one row; unsigned_expiry_days is empty, so no agreement expires until
  an administrator sets the period (never assumed).
- billing_policies: an administrator's part-month rule (calendar days, fixed 30 days or
  half month, inclusive ends, rounding, maintenance). Created empty; none is approved, and
  no contract or invoice is changed.
- reconciliation_exceptions: differences found between records and their sources, kept
  open until an authorised decision is recorded. Created empty.
- Row level security is enabled on every new table, like the other application tables.

Existing rows are unchanged. Prepared and tested locally; not applied to any shared
database. The downgrade refuses while any document is PARTIALLY_SIGNED or REJECTED.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DOCS = "contract_documents"
OLD_STATUSES = "status IN ('GENERATED', 'APPROVED', 'SENT_FOR_SIGNATURE', 'SIGNED', 'SUPERSEDED')"
NEW_STATUSES = (
    "status IN ('GENERATED', 'APPROVED', 'SENT_FOR_SIGNATURE', 'PARTIALLY_SIGNED', "
    "'SIGNED', 'SUPERSEDED', 'REJECTED')"
)
TABLES = ("agreement_policy", "billing_policies", "reconciliation_exceptions")


def _timestamps() -> list[sa.Column]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def _fk(table: str, column: str, target: str, ondelete: str, nullable: bool = True) -> sa.Column:
    return sa.Column(
        column,
        sa.Uuid(),
        sa.ForeignKey(
            f"{target}.id", ondelete=ondelete, name=op.f(f"fk_{table}_{column}_{target}")
        ),
        nullable=nullable,
    )


def _id(table: str) -> list:
    return [
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
    ]


def _inputs_index(skip: str) -> None:
    op.drop_index("uq_contract_documents_inputs", table_name=DOCS)
    op.create_index(
        "uq_contract_documents_inputs",
        DOCS,
        ["contract_id", "input_hash"],
        unique=True,
        postgresql_where=sa.text(skip),
    )


def upgrade() -> None:
    # --- contract_documents ---------------------------------------------------------------
    op.drop_constraint(op.f("ck_contract_documents_status_valid"), DOCS, type_="check")
    op.create_check_constraint(op.f("ck_contract_documents_status_valid"), DOCS, NEW_STATUSES)
    op.add_column(DOCS, sa.Column("partially_signed_at", sa.DateTime(timezone=True)))
    op.add_column(DOCS, _fk(DOCS, "partially_signed_by", "app_users", "SET NULL"))
    op.add_column(DOCS, sa.Column("signature_note", sa.Text()))
    op.add_column(DOCS, sa.Column("rejected_at", sa.DateTime(timezone=True)))
    op.add_column(DOCS, _fk(DOCS, "rejected_by", "app_users", "SET NULL"))
    op.add_column(DOCS, sa.Column("rejection_reason", sa.Text()))
    op.create_check_constraint(
        op.f("ck_contract_documents_rejected_has_reason"),
        DOCS,
        "status <> 'REJECTED' OR (rejected_at IS NOT NULL AND rejection_reason IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_contract_documents_partial_has_note"),
        DOCS,
        "status <> 'PARTIALLY_SIGNED' OR (partially_signed_at IS NOT NULL"
        " AND signature_note IS NOT NULL)",
    )
    _inputs_index("status NOT IN ('SUPERSEDED', 'REJECTED')")

    # --- agreement_policy -----------------------------------------------------------------
    op.create_table(
        "agreement_policy",
        sa.Column("id", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agreement_policy")),
        sa.Column("unsigned_expiry_days", sa.Integer()),
        _fk("agreement_policy", "updated_by", "app_users", "SET NULL"),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_agreement_policy_single_row")),
        sa.CheckConstraint(
            "unsigned_expiry_days IS NULL OR unsigned_expiry_days BETWEEN 1 AND 365",
            name=op.f("ck_agreement_policy_expiry_days_range"),
        ),
    )

    # --- billing_policies -----------------------------------------------------------------
    op.create_table(
        "billing_policies",
        *_id("billing_policies"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("method", sa.String(20), nullable=False),
        sa.Column("start_inclusive", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("end_inclusive", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("half_month_threshold_days", sa.Integer()),
        sa.Column("rounding", sa.String(20), server_default="NEAREST_PAISA", nullable=False),
        sa.Column(
            "prorate_maintenance", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column("due_days", sa.Integer()),
        sa.Column("status", sa.String(12), server_default="DRAFT", nullable=False),
        sa.Column("notes", sa.Text()),
        _fk("billing_policies", "created_by", "app_users", "SET NULL"),
        _fk("billing_policies", "approved_by", "app_users", "SET NULL"),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        *_timestamps(),
        sa.UniqueConstraint("name", name=op.f("uq_billing_policies_name")),
        sa.CheckConstraint(
            "method IN ('CALENDAR_DAYS', 'FIXED_30_DAYS', 'HALF_MONTH')",
            name=op.f("ck_billing_policies_method_valid"),
        ),
        sa.CheckConstraint(
            "rounding IN ('NEAREST_PAISA', 'NEAREST_RUPEE')",
            name=op.f("ck_billing_policies_rounding_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('DRAFT', 'APPROVED', 'RETIRED')",
            name=op.f("ck_billing_policies_status_valid"),
        ),
        sa.CheckConstraint(
            "(method = 'HALF_MONTH') = (half_month_threshold_days IS NOT NULL)",
            name=op.f("ck_billing_policies_threshold_for_half_month"),
        ),
        sa.CheckConstraint(
            "half_month_threshold_days IS NULL OR half_month_threshold_days BETWEEN 1 AND 30",
            name=op.f("ck_billing_policies_threshold_range"),
        ),
        sa.CheckConstraint(
            "(status <> 'APPROVED' OR approved_at IS NOT NULL) AND (status <> 'DRAFT' OR approved_at IS NULL)",
            name=op.f("ck_billing_policies_approval_dated"),
        ),
    )
    op.create_index(
        "uq_billing_policies_approved",
        "billing_policies",
        ["status"],
        unique=True,
        postgresql_where=sa.text("status = 'APPROVED'"),
    )

    # --- reconciliation_exceptions --------------------------------------------------------
    op.execute("CREATE SEQUENCE exception_reference_seq")
    t = "reconciliation_exceptions"
    op.create_table(
        t,
        *_id(t),
        sa.Column(
            "code",
            sa.String(20),
            server_default=sa.text(
                "('EX-' || to_char(now(), 'YYYY') || '-' "
                "|| lpad(nextval('exception_reference_seq')::text, 6, '0'))"
            ),
            nullable=False,
        ),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("category", sa.String(24), nullable=False),
        sa.Column("details", sa.Text()),
        _fk(t, "property_id", "properties", "RESTRICT"),
        _fk(t, "tenant_id", "tenants", "RESTRICT"),
        _fk(t, "contract_id", "tenant_occupancies", "RESTRICT"),
        _fk(t, "invoice_id", "invoices", "RESTRICT"),
        sa.Column("source_reference", sa.String(200)),
        sa.Column("recorded_amount", sa.Numeric(14, 2)),
        sa.Column("expected_amount", sa.Numeric(14, 2)),
        sa.Column("status", sa.String(12), server_default="OPEN", nullable=False),
        sa.Column("resolution", sa.Text()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        _fk(t, "resolved_by", "app_users", "SET NULL"),
        _fk(t, "created_by", "app_users", "SET NULL"),
        *_timestamps(),
        sa.UniqueConstraint("code", name=op.f("uq_reconciliation_exceptions_code")),
        sa.CheckConstraint(
            "category IN ('RENT_MISMATCH', 'UNDER_BILLED', 'DEPOSIT', 'HISTORICAL_INVOICE', "
            "'MISSING_DATA', 'OTHER')",
            name=op.f("ck_reconciliation_exceptions_category_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('OPEN', 'RESOLVED', 'ACCEPTED')",
            name=op.f("ck_reconciliation_exceptions_status_valid"),
        ),
        sa.CheckConstraint(
            "(status = 'OPEN') = (resolved_at IS NULL)",
            name=op.f("ck_reconciliation_exceptions_resolved_unless_open"),
        ),
        sa.CheckConstraint(
            "status = 'OPEN' OR resolution IS NOT NULL",
            name=op.f("ck_reconciliation_exceptions_decision_recorded"),
        ),
    )
    op.create_index(op.f("ix_reconciliation_exceptions_property_id"), t, ["property_id"])
    op.create_index(op.f("ix_reconciliation_exceptions_tenant_id"), t, ["tenant_id"])

    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    used = bind.execute(
        sa.text(
            "SELECT count(*) FROM contract_documents "
            "WHERE status IN ('PARTIALLY_SIGNED', 'REJECTED')"
        )
    ).scalar()
    if used:
        raise RuntimeError(
            f"{used} agreement document(s) are partially signed or rejected; the downgrade "
            "would lose that. Nothing was changed."
        )
    for table in reversed(TABLES):
        op.drop_table(table)
    op.execute("DROP SEQUENCE exception_reference_seq")
    _inputs_index("status <> 'SUPERSEDED'")
    for name in ("rejected_has_reason", "partial_has_note"):
        op.drop_constraint(op.f(f"ck_contract_documents_{name}"), DOCS, type_="check")
    for column in ("partially_signed_by", "rejected_by"):
        op.drop_constraint(op.f(f"fk_{DOCS}_{column}_app_users"), DOCS, type_="foreignkey")
    for column in (
        "rejection_reason",
        "rejected_by",
        "rejected_at",
        "signature_note",
        "partially_signed_by",
        "partially_signed_at",
    ):
        op.drop_column(DOCS, column)
    op.drop_constraint(op.f("ck_contract_documents_status_valid"), DOCS, type_="check")
    op.create_check_constraint(op.f("ck_contract_documents_status_valid"), DOCS, OLD_STATUSES)
