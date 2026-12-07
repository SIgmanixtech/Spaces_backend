"""Admin notifications: the bell in the admin app

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-07 10:00:00.000000+00:00

Owner request of 7 Dec 2026. One row per admin it is for, each read and cleared by that
admin; a notification about the same thing appears once per admin (recipient, dedupe_key).
Row level security is on for the new table (see 0033). The downgrade drops the table: it
holds only reminders, which the checks would make again; nothing else depends on it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

T = "notifications"
KINDS = (
    "'NEW_LEAD', 'BOOKING_REQUEST', 'CONTRACT_REQUEST', 'HOLD_EXTENSION', 'FOLLOW_UP_DUE', "
    "'LEAD_CHECK_BACK', 'CONTRACT_ENDING', 'HOLD_ENDING', 'INVOICE_EMAIL_FAILED'"
)


def upgrade() -> None:
    op.create_table(
        T,
        sa.Column("recipient_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("link", sa.String(300)),
        sa.Column("dedupe_key", sa.String(200), nullable=False),
        sa.Column("read_at", sa.DateTime(timezone=True)),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(f"kind IN ({KINDS})", name=op.f(f"ck_{T}_kind_valid")),
        sa.ForeignKeyConstraint(
            ["recipient_id"], ["app_users.id"],
            name=op.f(f"fk_{T}_recipient_id_app_users"), ondelete="CASCADE",
        ),  # fmt: skip
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{T}")),
        sa.UniqueConstraint(
            "recipient_id", "dedupe_key", name=op.f("uq_notifications_once_per_admin")
        ),
    )
    op.create_index(
        "ix_notifications_recipient_unread", T, ["recipient_id", "read_at", "created_at"]
    )
    op.execute(f"ALTER TABLE {T} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    op.drop_index("ix_notifications_recipient_unread", table_name=T)
    op.drop_table(T)
