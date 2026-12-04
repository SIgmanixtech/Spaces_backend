"""Lead pipeline: sales stages, declined and on-hold leads, and a log of each contact

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-03 10:00:00.000000+00:00

Owner request of 3 Dec 2026.

* Lead stages are now New (LEAD_CREATED), Contacted, Interested, Site Visit, Proposal Sent,
  Negotiating and Space Selected. "Lead Reviewed" goes: a lead there moves back to New,
  since nothing says it was ever contacted, and its history says so. Space Selected leads
  and everything after them are unchanged.
* A lead can be declined (with a reason; "other" needs a note) or put on hold (with a date
  to check back), and reopened. Who and when are kept.
* lead_contacts: each call, message, email, visit or meeting, with its result, what the
  lead said and the follow-up it created. Kept as logged; never edited.

Row level security is on for the new table (see 0033). The downgrade refuses while anything
here would be lost.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

L, C = "leads", "lead_contacts"
OLD_STAGES = "'LEAD_CREATED', 'LEAD_REVIEWED', 'SPACE_SELECTED'"
NEW_STAGES = (
    "'LEAD_CREATED', 'CONTACTED', 'INTERESTED', 'SITE_VISIT', 'PROPOSAL_SENT', "
    "'NEGOTIATING', 'SPACE_SELECTED'"
)
CLOSURE = (
    "(closed_status IS NULL) = (closed_at IS NULL)"
    " AND (COALESCE(closed_status, '') = 'DECLINED') = (decline_reason IS NOT NULL)"
    " AND (COALESCE(closed_status, '') = 'ON_HOLD') = (hold_until IS NOT NULL)"
    " AND (COALESCE(decline_reason, '') <> 'OTHER' OR closed_note IS NOT NULL)"
)
REASONS = (
    "'TOO_EXPENSIVE', 'LOCATION', 'CHOSE_ANOTHER', 'NO_RESPONSE', 'REQUIREMENT_CHANGED', 'OTHER'"
)
CHANNELS = "'CALL', 'WHATSAPP', 'EMAIL', 'VISIT', 'MEETING'"
OUTCOMES = (
    "'REACHED', 'NO_ANSWER', 'CALL_BACK', 'INTERESTED', 'NOT_INTERESTED', 'SITE_VISIT_BOOKED'"
)
MOVED = (
    "Stages changed on 3 Dec 2026: Lead Reviewed is no longer a stage, so this lead moved to "
    "New. Move it to Contacted or later if it was contacted."
)


def upgrade() -> None:
    op.drop_constraint(op.f(f"ck_{L}_stage_valid"), L, type_="check")
    # History first, naming each lead, then the move itself (one statement each).
    op.execute(
        sa.text(
            "INSERT INTO activity_log (id, actor_id, action, entity_type, entity_id, "
            "property_id, message, created_at) "
            "SELECT gen_random_uuid(), NULL, 'stage_changed', 'leads', id, property_id, "
            "'Lead ' || reference || ': ' || :moved, now() FROM leads "
            "WHERE stage = 'LEAD_REVIEWED'"
        ).bindparams(moved=MOVED)
    )
    op.execute(
        "UPDATE leads SET stage = 'LEAD_CREATED', stage_changed_at = now() "
        "WHERE stage = 'LEAD_REVIEWED'"
    )
    op.create_check_constraint(op.f(f"ck_{L}_stage_valid"), L, f"stage IN ({NEW_STAGES})")

    op.add_column(L, sa.Column("closed_status", sa.String(16)))
    op.add_column(L, sa.Column("decline_reason", sa.String(24)))
    op.add_column(L, sa.Column("closed_note", sa.Text()))
    op.add_column(L, sa.Column("hold_until", sa.Date()))
    op.add_column(L, sa.Column("closed_at", sa.DateTime(timezone=True)))
    op.add_column(L, sa.Column("closed_by", sa.Uuid()))
    op.create_foreign_key(
        op.f(f"fk_{L}_closed_by_app_users"), L, "app_users", ["closed_by"], ["id"],
        ondelete="SET NULL",
    )  # fmt: skip
    op.create_index(op.f(f"ix_{L}_closed_status"), L, ["closed_status"])
    op.create_check_constraint(
        op.f(f"ck_{L}_closed_status_valid"), L, "closed_status IN ('DECLINED', 'ON_HOLD')"
    )
    op.create_check_constraint(
        op.f(f"ck_{L}_decline_reason_valid"), L, f"decline_reason IN ({REASONS})"
    )
    op.create_check_constraint(op.f(f"ck_{L}_closure_complete"), L, CLOSURE)

    op.create_table(
        C,
        sa.Column("lead_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("outcome", sa.String(24), nullable=False),
        sa.Column("contacted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary", sa.Text()),
        sa.Column("follow_up_task_id", sa.Uuid()),
        sa.Column("created_by", sa.Uuid()),
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(f"channel IN ({CHANNELS})", name=op.f(f"ck_{C}_channel_valid")),
        sa.CheckConstraint(f"outcome IN ({OUTCOMES})", name=op.f(f"ck_{C}_outcome_valid")),
        sa.CheckConstraint(
            "outcome = 'NO_ANSWER' OR summary IS NOT NULL", name=op.f(f"ck_{C}_summary_given")
        ),
        sa.ForeignKeyConstraint(
            ["lead_id"], ["leads.id"], name=op.f(f"fk_{C}_lead_id_leads"), ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["follow_up_task_id"], ["lead_tasks.id"],
            name=op.f(f"fk_{C}_follow_up_task_id_lead_tasks"), ondelete="SET NULL",
        ),  # fmt: skip
        sa.ForeignKeyConstraint(
            ["created_by"], ["app_users.id"],
            name=op.f(f"fk_{C}_created_by_app_users"), ondelete="SET NULL",
        ),  # fmt: skip
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{C}")),
    )
    op.create_index("ix_lead_contacts_lead_when", C, ["lead_id", "contacted_at"])
    op.execute(f"ALTER TABLE {C} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    bind = op.get_bind()
    contacts = bind.scalar(sa.text(f"SELECT count(*) FROM {C}"))
    closed = bind.scalar(sa.text("SELECT count(*) FROM leads WHERE closed_status IS NOT NULL"))
    staged = bind.scalar(
        sa.text(
            "SELECT count(*) FROM leads WHERE stage NOT IN ('LEAD_CREATED', 'SPACE_SELECTED')"
        )
    )
    if contacts or closed or staged:
        raise RuntimeError(
            f"Not downgraded: {contacts} logged contacts, {closed} declined or on-hold leads "
            f"and {staged} leads at the new stages would be lost."
        )
    op.drop_index("ix_lead_contacts_lead_when", table_name=C)
    op.drop_table(C)
    op.drop_constraint(op.f(f"ck_{L}_closure_complete"), L, type_="check")
    op.drop_constraint(op.f(f"ck_{L}_decline_reason_valid"), L, type_="check")
    op.drop_constraint(op.f(f"ck_{L}_closed_status_valid"), L, type_="check")
    op.drop_index(op.f(f"ix_{L}_closed_status"), table_name=L)
    op.drop_constraint(op.f(f"fk_{L}_closed_by_app_users"), L, type_="foreignkey")
    for column in (
        "closed_by", "closed_at", "hold_until", "closed_note", "decline_reason", "closed_status"
    ):  # fmt: skip
        op.drop_column(L, column)
    op.drop_constraint(op.f(f"ck_{L}_stage_valid"), L, type_="check")
    # Leads moved from Lead Reviewed stay at New: their history says where they were.
    op.create_check_constraint(op.f(f"ck_{L}_stage_valid"), L, f"stage IN ({OLD_STAGES})")
