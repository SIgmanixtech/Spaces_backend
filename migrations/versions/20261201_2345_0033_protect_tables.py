"""Keep every table out of Supabase's Data API

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-01 23:45:00.000000+00:00

Owner request of 1 Dec 2026. Supabase serves the public schema through its Data API and
gives its public roles (anon and authenticated) full rights on every new table. Row level
security with no policies is what closes a table to them. 0001 turned it on, but many
later migrations that added tables did not, so anyone with the project's public key could
read, add, change or delete their rows.

This turns it on for those 27 tables. invoice_series is listed too, because a database that
ran 0032 before that migration protected it would be missed; repeating it changes nothing.
No row, column or permission changes. The backend connects as the tables' owner, which row
level security does not limit (it is not forced).

The downgrade leaves the protection on: no older version of the app needs these tables open,
and going back must never expose them again.

Every migration that adds a table must turn this on for it. tests/test_migrations.py fails
when any table is left open.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = (
    "accounts",
    "allocation_claims",
    "allocations",
    "billing_profiles",
    "booking_documents",
    "company_profiles",
    "contract_addenda",
    "contract_documents",
    "contract_signed_copies",
    "contract_templates",
    "invoice_lines",
    "invoice_series",
    "invoices",
    "lead_import_batches",
    "lead_interests",
    "lead_notes",
    "lead_tasks",
    "leads",
    "meta_lead_events",
    "meta_lead_forms",
    "payment_holds",
    "payments",
    "pricing_rules",
    "proposal_spaces",
    "proposals",
    "reimbursement_expense_types",
    "reimbursement_expenses",
    "reimbursement_terms",
)


def upgrade() -> None:
    # Give up instead of making the running app queue behind this; nothing is left half done.
    op.execute("SET LOCAL lock_timeout = '10s'")
    for table in TABLES:
        op.execute(f"ALTER TABLE public.{table} ENABLE ROW LEVEL SECURITY")


def downgrade() -> None:
    """Nothing to undo: the protection stays on (see above)."""
