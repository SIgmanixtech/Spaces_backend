"""Payments: allocation to invoices, reversal, proof, and who rejected them

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-02 10:00:00.000000+00:00

Owner request of 2 Dec 2026 (readiness phase 7).

* payment_allocations: how much of a payment pays which invoice. A payment may pay several
  invoices, part of one, or none yet (received, not allocated). A removed allocation is kept,
  with who removed it, when and why. Every existing payment gets one allocation of its whole
  amount to its invoice, so no invoice's paid amount changes.
* payments.invoice_id goes: the allocations say it now.
* payments: REVERSED (a verified payment that did not stay received, e.g. a bounced cheque),
  with who, when and why; who rejected one; and the proof of payment (a PDF or image).
* The same bank, UPI or cheque reference is refused twice for one tenant account, where it
  was refused twice for one invoice. The upgrade refuses if existing payments already break
  that, and names them, instead of changing any.

Row level security is on for the new table (see 0033). The downgrade refuses while anything
here would be lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T, A = "payments", "payment_allocations"
OLD_STATUSES = "status IN ('RECORDED', 'VERIFIED', 'REJECTED')"
NEW_STATUSES = "status IN ('RECORDED', 'VERIFIED', 'REJECTED', 'REVERSED')"
COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("rejected_by", sa.Uuid()),
    ("reversed_at", sa.DateTime(timezone=True)),
    ("reversed_by", sa.Uuid()),
    ("reverse_reason", sa.Text()),
    ("proof_path", sa.String(500)),
    ("proof_file_name", sa.String(255)),
    ("proof_content_type", sa.String(40)),
    ("proof_size_bytes", sa.Integer()),
    ("proof_sha256", sa.String(64)),
    ("proof_uploaded_at", sa.DateTime(timezone=True)),
    ("proof_uploaded_by", sa.Uuid()),
)
USERS = ("rejected_by", "reversed_by", "proof_uploaded_by")
OLD_VERIFIED = "(status = 'VERIFIED') = (verified_at IS NOT NULL)"
NEW_VERIFIED = "(status IN ('VERIFIED', 'REVERSED')) = (verified_at IS NOT NULL)"
CHECKS = {
    "reversal_recorded": (
        "(status = 'REVERSED') = (reversed_at IS NOT NULL AND reverse_reason IS NOT NULL)"
    ),
    "reversed_after_verified": "status <> 'REVERSED' OR verified_at IS NOT NULL",
    "proof_complete": (
        "(proof_path IS NULL) = (proof_sha256 IS NULL)"
        " AND (proof_path IS NULL) = (proof_uploaded_at IS NULL)"
    ),
}


def upgrade() -> None:
    bind = op.get_bind()
    clashes = bind.execute(
        sa.text(
            "SELECT string_agg(reference, ', ' ORDER BY reference) FROM payments p"
            " WHERE external_reference IS NOT NULL AND status <> 'REJECTED' AND EXISTS ("
            "  SELECT 1 FROM payments q WHERE q.id <> p.id AND q.account_id = p.account_id"
            "  AND q.method = p.method AND q.external_reference = p.external_reference"
            "  AND q.status <> 'REJECTED')"
        )
    ).scalar()
    if clashes:
        raise RuntimeError(
            "Cannot upgrade to 0034: these payments share a bank, UPI or cheque reference "
            f"within one tenant account: {clashes}. Check them first; nothing was changed."
        )
    op.create_table(
        A,
        sa.Column("payment_id", sa.Uuid(), nullable=False),
        sa.Column("invoice_id", sa.Uuid(), nullable=False),
        sa.Column("amount", sa.Numeric(precision=12, scale=2), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("removed_by", sa.Uuid(), nullable=True),
        sa.Column("remove_reason", sa.Text(), nullable=True),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("amount > 0", name=op.f("ck_payment_allocations_amount_positive")),
        sa.CheckConstraint(
            "(removed_at IS NULL) = (remove_reason IS NULL)",
            name=op.f("ck_payment_allocations_removal_recorded"),
        ),
        sa.ForeignKeyConstraint(
            ["payment_id"], ["payments.id"], name=op.f("fk_payment_allocations_payment_id_payments"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["invoices.id"], name=op.f("fk_payment_allocations_invoice_id_invoices"),
            ondelete="RESTRICT",
        ),
        *(
            sa.ForeignKeyConstraint(
                [c], ["app_users.id"], name=op.f(f"fk_payment_allocations_{c}_app_users"),
                ondelete="SET NULL",
            )
            for c in ("created_by", "removed_by")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_payment_allocations")),
    )
    op.create_index(op.f("ix_payment_allocations_payment_id"), A, ["payment_id"])
    op.create_index(op.f("ix_payment_allocations_invoice_id"), A, ["invoice_id"])
    op.create_index(
        "uq_payment_allocations_live", A, ["payment_id", "invoice_id"], unique=True,
        postgresql_where=sa.text("removed_at IS NULL"),
    )
    op.execute(f"ALTER TABLE {A} ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"INSERT INTO {A} (id, payment_id, invoice_id, amount, created_by, created_at)"
        " SELECT gen_random_uuid(), id, invoice_id, amount, recorded_by, created_at FROM payments"
    )

    for name, kind in COLUMNS:
        op.add_column(T, sa.Column(name, kind, nullable=True))
    for name in USERS:
        op.create_foreign_key(
            op.f(f"fk_{T}_{name}_app_users"), T, "app_users", [name], ["id"], ondelete="SET NULL"
        )
    op.drop_constraint(op.f(f"ck_{T}_status_valid"), T, type_="check")
    op.create_check_constraint(op.f(f"ck_{T}_status_valid"), T, NEW_STATUSES)
    op.drop_constraint(op.f(f"ck_{T}_verification_recorded"), T, type_="check")
    op.create_check_constraint(op.f(f"ck_{T}_verification_recorded"), T, NEW_VERIFIED)
    for name, rule in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_{T}_{name}"), T, rule)
    op.create_unique_constraint(op.f(f"uq_{T}_proof_path"), T, ["proof_path"])
    op.drop_index("uq_payments_external_reference", table_name=T)
    op.create_index(
        "uq_payments_external_reference", T, ["account_id", "method", "external_reference"],
        unique=True,
        postgresql_where=sa.text("external_reference IS NOT NULL AND status <> 'REJECTED'"),
    )
    op.drop_constraint(op.f(f"fk_{T}_invoice_id_invoices"), T, type_="foreignkey")
    op.drop_index(op.f(f"ix_{T}_invoice_id"), table_name=T)
    op.drop_column(T, "invoice_id")


def downgrade() -> None:
    bind = op.get_bind()
    lost = bind.execute(
        sa.text(
            "SELECT (SELECT count(*) FROM payments p WHERE status = 'REVERSED'"
            "  OR proof_path IS NOT NULL OR rejected_by IS NOT NULL"
            "  OR (SELECT count(*) FROM payment_allocations a WHERE a.payment_id = p.id) <> 1"
            "  OR NOT EXISTS (SELECT 1 FROM payment_allocations a WHERE a.payment_id = p.id"
            "   AND a.removed_at IS NULL AND a.amount = p.amount))"
        )
    ).scalar()
    if lost:
        raise RuntimeError(
            f"Cannot downgrade past 0034: {lost} payment(s) are reversed, have proof, were "
            "rejected by a named user, or do not pay exactly one invoice in full."
        )
    op.add_column(T, sa.Column("invoice_id", sa.Uuid(), nullable=True))
    op.execute(
        f"UPDATE {T} p SET invoice_id = a.invoice_id FROM {A} a WHERE a.payment_id = p.id"
    )
    op.alter_column(T, "invoice_id", existing_type=sa.Uuid(), nullable=False)
    op.create_index(op.f(f"ix_{T}_invoice_id"), T, ["invoice_id"])
    op.create_foreign_key(
        op.f(f"fk_{T}_invoice_id_invoices"), T, "invoices", ["invoice_id"], ["id"],
        ondelete="RESTRICT",
    )
    op.drop_index("uq_payments_external_reference", table_name=T)
    op.create_index(
        "uq_payments_external_reference", T, ["invoice_id", "method", "external_reference"],
        unique=True,
        postgresql_where=sa.text("external_reference IS NOT NULL AND status <> 'REJECTED'"),
    )
    op.drop_constraint(op.f(f"uq_{T}_proof_path"), T, type_="unique")
    for name in reversed(CHECKS):
        op.drop_constraint(op.f(f"ck_{T}_{name}"), T, type_="check")
    op.drop_constraint(op.f(f"ck_{T}_verification_recorded"), T, type_="check")
    op.create_check_constraint(op.f(f"ck_{T}_verification_recorded"), T, OLD_VERIFIED)
    op.drop_constraint(op.f(f"ck_{T}_status_valid"), T, type_="check")
    op.create_check_constraint(op.f(f"ck_{T}_status_valid"), T, OLD_STATUSES)
    for name in USERS:
        op.drop_constraint(op.f(f"fk_{T}_{name}_app_users"), T, type_="foreignkey")
    for name, _ in reversed(COLUMNS):
        op.drop_column(T, name)
    op.drop_table(A)
