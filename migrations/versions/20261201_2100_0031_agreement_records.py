"""Agreement records: references, who approved and sent them, and templates by space type

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-01 21:00:00.000000+00:00

Owner request of 1 Dec 2026 (readiness phase 5). No document or template file changes.

* contract_documents.reference: a unique reference for every agreement document
  (AG-2026-000001). Existing documents get one, oldest first; their files do not change.
* contract_documents.approved_by and sent_by: who approved it and who gave it for signing.
  Empty on existing documents (the activity log still names the user).
* Generating again with details used by a superseded document is allowed: only documents
  that are not superseded must differ.
* contract_templates.space_types: the space types a template is for. Empty (every existing
  template) means any type, as before. It is part of a template's version and active scope.
* booking_documents: a step for "given for signing" (sent_at, sent_by), and SPACE_USAGE for
  bookings of anything but a conference, meeting or training room. Existing rows keep
  their type.

The downgrade refuses while it would lose any of this. Hand-written;
tests/test_migrations.py checks it against the models.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NO_PROPERTY = "'00000000-0000-0000-0000-000000000000'::uuid"
DOCS, TEMPLATES, BOOKINGS = "contract_documents", "contract_templates", "booking_documents"
OLD_STATUSES = "status IN ('GENERATED', 'APPROVED', 'SIGNED', 'SUPERSEDED')"
NEW_STATUSES = "status IN ('GENERATED', 'APPROVED', 'SENT_FOR_SIGNATURE', 'SIGNED', 'SUPERSEDED')"
OLD_TYPES = "agreement_type IN ('CONFERENCE_ROOM_USAGE')"
NEW_TYPES = "agreement_type IN ('CONFERENCE_ROOM_USAGE', 'SPACE_USAGE')"


def _user_column(table: str, name: str) -> None:
    op.add_column(table, sa.Column(name, sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f(f"fk_{table}_{name}_app_users"),
        table,
        "app_users",
        [name],
        ["id"],
        ondelete="SET NULL",
    )


def _drop_user_column(table: str, name: str) -> None:
    op.drop_constraint(op.f(f"fk_{table}_{name}_app_users"), table, type_="foreignkey")
    op.drop_column(table, name)


def _replace_check(table: str, name: str, rule: str) -> None:
    op.drop_constraint(op.f(f"ck_{table}_{name}"), table, type_="check")
    op.create_check_constraint(op.f(f"ck_{table}_{name}"), table, rule)


def _template_indexes(*extra: str) -> None:
    """One ACTIVE template, and one of each version, for every scope."""
    scope = [
        "contract_type",
        sa.text("coalesce(category, '')"),
        sa.text(f"coalesce(property_id, {NO_PROPERTY})"),
        *extra,
    ]
    op.drop_index("uq_contract_templates_version", table_name=TEMPLATES)
    op.drop_index("uq_contract_templates_active", table_name=TEMPLATES)
    op.create_index("uq_contract_templates_version", TEMPLATES, [*scope, "version"], unique=True)
    op.create_index(
        "uq_contract_templates_active",
        TEMPLATES,
        scope,
        unique=True,
        postgresql_where=sa.text("status = 'ACTIVE'"),
    )


def upgrade() -> None:
    op.execute("CREATE SEQUENCE agreement_reference_seq")
    op.add_column(DOCS, sa.Column("reference", sa.String(20), nullable=True))
    op.execute(
        "UPDATE contract_documents d SET reference ="
        " 'AG-' || to_char(o.created_at, 'YYYY') || '-' || lpad(o.n::text, 6, '0')"
        " FROM (SELECT s.id, s.created_at, nextval('agreement_reference_seq') AS n"
        " FROM (SELECT id, created_at FROM contract_documents ORDER BY created_at, id) s) o"
        " WHERE d.id = o.id"
    )
    op.alter_column(
        DOCS,
        "reference",
        existing_type=sa.String(20),
        nullable=False,
        server_default=sa.text(
            "('AG-' || to_char(now(), 'YYYY') || '-' "
            "|| lpad(nextval('agreement_reference_seq')::text, 6, '0'))"
        ),
    )
    op.create_unique_constraint(op.f("uq_contract_documents_reference"), DOCS, ["reference"])
    _user_column(DOCS, "approved_by")
    _user_column(DOCS, "sent_by")
    op.drop_constraint("uq_contract_documents_inputs", DOCS, type_="unique")
    op.create_index(
        "uq_contract_documents_inputs",
        DOCS,
        ["contract_id", "input_hash"],
        unique=True,
        postgresql_where=sa.text("status <> 'SUPERSEDED'"),
    )

    op.add_column(
        TEMPLATES,
        sa.Column(
            "space_types",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        op.f(f"ck_{TEMPLATES}_space_types_list"), TEMPLATES, "jsonb_typeof(space_types) = 'array'"
    )
    _template_indexes("space_types")

    op.alter_column(
        BOOKINGS,
        "status",
        existing_type=sa.String(16),
        type_=sa.String(24),
        existing_nullable=False,
        existing_server_default="GENERATED",
    )
    _replace_check(BOOKINGS, "status_valid", NEW_STATUSES)
    _replace_check(BOOKINGS, "agreement_type_valid", NEW_TYPES)
    op.add_column(BOOKINGS, sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True))
    _user_column(BOOKINGS, "sent_by")


def downgrade() -> None:
    count = (
        op.get_bind()
        .execute(
            sa.text(
                f"SELECT (SELECT count(*) FROM {DOCS})"
                f" + (SELECT count(*) FROM {TEMPLATES} WHERE space_types <> '[]'::jsonb)"
                f" + (SELECT count(*) FROM {BOOKINGS} WHERE agreement_type = 'SPACE_USAGE'"
                " OR status = 'SENT_FOR_SIGNATURE' OR sent_at IS NOT NULL)"
            )
        )
        .scalar()
    )
    if count:
        raise RuntimeError(
            f"Cannot downgrade past 0031: {count} agreement or template record(s) would lose "
            "their reference, space types or signing step."
        )
    _drop_user_column(BOOKINGS, "sent_by")
    op.drop_column(BOOKINGS, "sent_at")
    _replace_check(BOOKINGS, "agreement_type_valid", OLD_TYPES)
    _replace_check(BOOKINGS, "status_valid", OLD_STATUSES)
    op.alter_column(
        BOOKINGS,
        "status",
        existing_type=sa.String(24),
        type_=sa.String(16),
        existing_nullable=False,
        existing_server_default="GENERATED",
    )

    _template_indexes()
    op.drop_constraint(op.f(f"ck_{TEMPLATES}_space_types_list"), TEMPLATES, type_="check")
    op.drop_column(TEMPLATES, "space_types")

    op.drop_index("uq_contract_documents_inputs", table_name=DOCS)
    op.create_unique_constraint("uq_contract_documents_inputs", DOCS, ["contract_id", "input_hash"])
    _drop_user_column(DOCS, "sent_by")
    _drop_user_column(DOCS, "approved_by")
    op.drop_constraint(op.f("uq_contract_documents_reference"), DOCS, type_="unique")
    op.drop_column(DOCS, "reference")
    op.execute("DROP SEQUENCE agreement_reference_seq")
