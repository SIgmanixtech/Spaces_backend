"""Tenant document register

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-15 10:00:00.000000+00:00

Phase 2, 15 Dec 2026. tenant_documents: the documents expected or received from each
tenant (PAN card, Aadhaar, GST certificate and so on), with an optional private file and a
verification status. Only the last four characters of an identity number are kept. A
document is VERIFIED only with a file and a verification time.

Prepared and tested locally; not applied to any shared database. Row level security is on
(see 0033). The downgrade refuses while any register entry exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TYPES = (
    "PAN_CARD",
    "AADHAAR",
    "GST_CERTIFICATE",
    "INCORPORATION_CERTIFICATE",
    "ADDRESS_PROOF",
    "PHOTO",
    "AUTHORISATION_LETTER",
    "SIGNED_AGREEMENT",
    "OTHER",
)
STATUSES = ("PENDING", "RECEIVED", "VERIFIED", "REJECTED")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    now = sa.func.now()
    op.create_table(
        "tenant_documents",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=now, nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("document_type", sa.String(32), nullable=False),
        sa.Column("title", sa.String(200)),
        sa.Column("number_last4", sa.String(4)),
        sa.Column("status", sa.String(16), server_default=sa.text("'PENDING'"), nullable=False),
        sa.Column("expiry_date", sa.Date()),
        sa.Column("notes", sa.Text()),
        sa.Column("storage_path", sa.String(500)),
        sa.Column("file_name", sa.String(255)),
        sa.Column("content_type", sa.String(100)),
        sa.Column("size_bytes", sa.Integer()),
        sa.Column("uploaded_at", sa.DateTime(timezone=True)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("verified_by", sa.Uuid()),
        sa.Column("created_by", sa.Uuid()),
        sa.CheckConstraint(
            _in("document_type", TYPES), name=op.f("ck_tenant_documents_document_type_known")
        ),
        sa.CheckConstraint(_in("status", STATUSES), name=op.f("ck_tenant_documents_status_known")),
        sa.CheckConstraint(
            "number_last4 IS NULL OR length(number_last4) <= 4",
            name=op.f("ck_tenant_documents_last4_only"),
        ),
        sa.CheckConstraint(
            "(storage_path IS NULL) = (size_bytes IS NULL)"
            " AND (size_bytes IS NULL OR size_bytes > 0)",
            name=op.f("ck_tenant_documents_file_complete"),
        ),
        sa.CheckConstraint(
            "status <> 'VERIFIED' OR (verified_at IS NOT NULL AND storage_path IS NOT NULL)",
            name=op.f("ck_tenant_documents_verified_has_file"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_tenant_documents_tenant_id_tenants"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["verified_by"],
            ["app_users.id"],
            name=op.f("fk_tenant_documents_verified_by_app_users"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["created_by"],
            ["app_users.id"],
            name=op.f("fk_tenant_documents_created_by_app_users"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tenant_documents")),
    )
    op.create_index(
        "ix_tenant_documents_tenant", "tenant_documents", ["tenant_id", "document_type"]
    )
    op.execute("ALTER TABLE tenant_documents ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    held = op.get_bind().scalar(sa.text("SELECT count(*) FROM tenant_documents"))
    if held:
        raise RuntimeError(
            f"Refusing to downgrade 0038: {held} tenant document entries would be lost."
        )
    op.drop_index("ix_tenant_documents_tenant", table_name="tenant_documents")
    op.drop_table("tenant_documents")
