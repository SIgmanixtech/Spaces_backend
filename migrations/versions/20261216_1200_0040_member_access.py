"""Member access: tenant members, member information, access passes, devices and events

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-16 12:00:00.000000+00:00

16 Dec 2026 (client app: QR access and workspace information).

- tenant_members: other client app accounts allowed to use a tenant's workspace (passes and
  workspace information only; never the tenant's money or contracts).
- property_member_info: Wi-Fi, AC, parking, entry instructions and ordinary access hours,
  shown only to members holding a pass at the property.
- access_credentials: one pass per member and booking or contract. Holds no secret; the QR
  code is a short-lived code signed by the server.
- access_devices: doors and readers; only a SHA-256 hash of each device key is stored.
- access_events: every scan decision. UPDATE and DELETE are refused by a trigger, so the
  log cannot be rewritten (TRUNCATE by the database owner is still possible).
- leads.source gains WEBSITE (the public enquiry form).
- Row level security is enabled on every new table, like the other application tables
  (the backend connects as the owner; no policies are given to anon or authenticated).

New tables only; existing rows are unchanged. Prepared and tested locally; not applied to
any shared database. The downgrade refuses while any website lead exists.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_SOURCES = "'MANUAL', 'EXCEL', 'META_ADS', 'OTHER', 'CLIENT_APP'"
NEW_SOURCES = OLD_SOURCES + ", 'WEBSITE'"
TABLES = (
    "tenant_members",
    "property_member_info",
    "access_credentials",
    "access_devices",
    "access_events",
)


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
    """A key column, named as the models' naming convention names it."""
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


def upgrade() -> None:
    op.drop_constraint(op.f("ck_leads_source_valid"), "leads", type_="check")
    op.create_check_constraint(op.f("ck_leads_source_valid"), "leads", f"source IN ({NEW_SOURCES})")

    op.create_table(
        "tenant_members",
        *_id("tenant_members"),
        _fk("tenant_members", "tenant_id", "tenants", "CASCADE", nullable=False),
        _fk("tenant_members", "user_id", "app_users", "CASCADE", nullable=False),
        sa.Column("status", sa.String(12), server_default="ACTIVE", nullable=False),
        _fk("tenant_members", "added_by", "app_users", "SET NULL"),
        *_timestamps(),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'SUSPENDED')", name=op.f("ck_tenant_members_status_valid")
        ),
        sa.UniqueConstraint("tenant_id", "user_id", name="uq_tenant_members_once"),
    )
    op.create_index(op.f("ix_tenant_members_tenant_id"), "tenant_members", ["tenant_id"])
    op.create_index(op.f("ix_tenant_members_user_id"), "tenant_members", ["user_id"])

    op.create_table(
        "property_member_info",
        _fk("property_member_info", "property_id", "properties", "CASCADE", nullable=False),
        sa.PrimaryKeyConstraint("property_id", name=op.f("pk_property_member_info")),
        sa.Column("visible_to_members", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("access_instructions", sa.Text()),
        sa.Column("wifi_network", sa.String(100)),
        sa.Column("wifi_password", sa.String(200)),
        sa.Column("wifi_password_visible", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("wifi_instructions", sa.Text()),
        sa.Column("ac_available", sa.Boolean()),
        sa.Column("ac_instructions", sa.Text()),
        sa.Column("meeting_rooms", sa.Text()),
        sa.Column("parking", sa.Text()),
        sa.Column("support_contact", sa.String(300)),
        sa.Column("opens_at", sa.Time()),
        sa.Column("closes_at", sa.Time()),
        _fk("property_member_info", "updated_by", "app_users", "SET NULL"),
        *_timestamps(),
        sa.CheckConstraint(
            "(opens_at IS NULL) = (closes_at IS NULL)",
            name=op.f("ck_property_member_info_hours_both_or_neither"),
        ),
    )

    op.create_table(
        "access_credentials",
        *_id("access_credentials"),
        _fk("access_credentials", "user_id", "app_users", "CASCADE", nullable=False),
        _fk("access_credentials", "tenant_id", "tenants", "SET NULL"),
        _fk("access_credentials", "property_id", "properties", "CASCADE", nullable=False),
        _fk("access_credentials", "space_id", "spaces", "SET NULL"),
        _fk("access_credentials", "booking_id", "bookings", "CASCADE"),
        _fk("access_credentials", "contract_id", "tenant_occupancies", "CASCADE"),
        sa.Column("status", sa.String(12), server_default="ACTIVE", nullable=False),
        sa.Column("after_hours", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("parking", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        _fk("access_credentials", "revoked_by", "app_users", "SET NULL"),
        sa.Column("revoke_reason", sa.String(300)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        *_timestamps(),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'REVOKED')", name=op.f("ck_access_credentials_status_valid")
        ),
        sa.CheckConstraint(
            "(booking_id IS NULL) <> (contract_id IS NULL)",
            name=op.f("ck_access_credentials_one_entitlement"),
        ),
        sa.CheckConstraint(
            "status <> 'REVOKED' OR revoked_at IS NOT NULL",
            name=op.f("ck_access_credentials_revoked_has_time"),
        ),
        sa.UniqueConstraint("user_id", "booking_id", name="uq_access_credentials_booking"),
        sa.UniqueConstraint("user_id", "contract_id", name="uq_access_credentials_contract"),
    )
    op.create_index(op.f("ix_access_credentials_user_id"), "access_credentials", ["user_id"])
    op.create_index(op.f("ix_access_credentials_tenant_id"), "access_credentials", ["tenant_id"])
    op.create_index(
        "ix_access_credentials_property_status", "access_credentials", ["property_id", "status"]
    )

    op.create_table(
        "access_devices",
        *_id("access_devices"),
        _fk("access_devices", "property_id", "properties", "CASCADE", nullable=False),
        _fk("access_devices", "space_id", "spaces", "SET NULL"),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("kind", sa.String(12), nullable=False),
        sa.Column("adapter", sa.String(16), nullable=False),
        sa.Column("vendor", sa.String(60)),
        sa.Column("model", sa.String(60)),
        sa.Column("status", sa.String(12), server_default="ACTIVE", nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("key_hint", sa.String(8), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True)),
        sa.Column("notes", sa.Text()),
        _fk("access_devices", "created_by", "app_users", "SET NULL"),
        *_timestamps(),
        sa.CheckConstraint(
            "kind IN ('ENTRANCE', 'COMMON', 'SPACE', 'PARKING')",
            name=op.f("ck_access_devices_kind_valid"),
        ),
        sa.CheckConstraint(
            "status IN ('ACTIVE', 'DISABLED')", name=op.f("ck_access_devices_status_valid")
        ),
        sa.CheckConstraint(
            "adapter IN ('SIMULATOR', 'BIOMAX', 'GATEWAY')",
            name=op.f("ck_access_devices_adapter_valid"),
        ),
        sa.CheckConstraint(
            "kind <> 'SPACE' OR space_id IS NOT NULL",
            name=op.f("ck_access_devices_space_door_has_space"),
        ),
        sa.UniqueConstraint("key_hash", name=op.f("uq_access_devices_key_hash")),
    )
    op.create_index(op.f("ix_access_devices_property_id"), "access_devices", ["property_id"])

    op.create_table(
        "access_events",
        *_id("access_events"),
        _fk("access_events", "property_id", "properties", "SET NULL"),
        _fk("access_events", "device_id", "access_devices", "SET NULL"),
        _fk("access_events", "credential_id", "access_credentials", "SET NULL"),
        _fk("access_events", "user_id", "app_users", "SET NULL"),
        sa.Column("booking_id", sa.Uuid()),
        sa.Column("contract_id", sa.Uuid()),
        sa.Column("result", sa.String(8), nullable=False),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("code_hash", sa.String(64)),
        sa.Column("simulated", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "result IN ('GRANTED', 'DENIED')", name=op.f("ck_access_events_result_valid")
        ),
    )
    op.create_index(op.f("ix_access_events_device_id"), "access_events", ["device_id"])
    op.create_index(op.f("ix_access_events_credential_id"), "access_events", ["credential_id"])
    op.create_index(
        "ix_access_events_property_time", "access_events", ["property_id", "created_at"]
    )
    op.create_index(
        "uq_access_events_code_once",
        "access_events",
        ["code_hash"],
        unique=True,
        postgresql_where=sa.text("result = 'GRANTED'"),
    )
    # The log is append-only. ON DELETE SET NULL from a removed device or pass is allowed
    # (it changes nothing but the link); any other change is refused.
    op.execute(
        """
        CREATE FUNCTION access_events_append_only() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
          IF TG_OP = 'UPDATE'
             AND NEW.id = OLD.id AND NEW.created_at = OLD.created_at
             AND NEW.result = OLD.result AND NEW.reason = OLD.reason
             AND NEW.code_hash IS NOT DISTINCT FROM OLD.code_hash
             AND NEW.simulated = OLD.simulated
             AND NEW.booking_id IS NOT DISTINCT FROM OLD.booking_id
             AND NEW.contract_id IS NOT DISTINCT FROM OLD.contract_id
             AND (NEW.property_id IS NOT DISTINCT FROM OLD.property_id OR NEW.property_id IS NULL)
             AND (NEW.device_id IS NOT DISTINCT FROM OLD.device_id OR NEW.device_id IS NULL)
             AND (NEW.credential_id IS NOT DISTINCT FROM OLD.credential_id OR NEW.credential_id IS NULL)
             AND (NEW.user_id IS NOT DISTINCT FROM OLD.user_id OR NEW.user_id IS NULL)
          THEN
            RETURN NEW;
          END IF;
          RAISE EXCEPTION 'access_events is append-only';
        END $$;
        """
    )
    op.execute(
        "CREATE TRIGGER access_events_append_only BEFORE UPDATE OR DELETE ON access_events "
        "FOR EACH ROW EXECUTE FUNCTION access_events_append_only()"
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text("SELECT count(*) FROM leads WHERE source = 'WEBSITE'")).scalar():
        raise RuntimeError("Website leads exist; they would no longer be valid. Not downgraded.")
    op.execute("DROP TRIGGER access_events_append_only ON access_events")
    op.execute("DROP FUNCTION access_events_append_only()")
    for table in reversed(TABLES):
        op.drop_table(table)
    op.drop_constraint(op.f("ck_leads_source_valid"), "leads", type_="check")
    op.create_check_constraint(op.f("ck_leads_source_valid"), "leads", f"source IN ({OLD_SOURCES})")
