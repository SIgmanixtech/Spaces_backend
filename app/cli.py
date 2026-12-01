"""Administrative commands.

    python -m app.cli grant-admin user@example.com
    python -m app.cli revoke-access user@example.com
    python -m app.cli list-users
    python -m app.cli draft-monthly-invoices
    python -m app.cli purge-orphan-files [--delete] [--min-age-hours N]

The user must already exist in Supabase Auth (dashboard > Authentication > Users).
These commands only decide who this backend treats as an admin.
"""

import argparse
import sys

from sqlalchemy import select, text

from app.core.config import get_settings
from app.db.session import get_session_factory
from app.models.enums import UserRole
from app.models.user import AppUser


def grant_admin(email: str) -> int:
    with get_session_factory()() as session:
        row = session.execute(
            text("SELECT id, email FROM auth.users WHERE lower(email) = lower(:email)"),
            {"email": email},
        ).one_or_none()
        if row is None:
            print(f"No Supabase Auth user with email {email}. Create the user first.")
            return 1
        user = session.get(AppUser, row.id)
        if user is None:
            session.add(AppUser(id=row.id, email=row.email, role=UserRole.ADMIN))
        else:
            user.role, user.is_active, user.email = UserRole.ADMIN, True, row.email
        session.commit()
    print(f"{row.email} is now an active admin.")
    return 0


def revoke_access(email: str) -> int:
    with get_session_factory()() as session:
        user = session.scalar(select(AppUser).where(AppUser.email.ilike(email)))
        if user is None:
            print(f"{email} has no access to revoke.")
            return 1
        user.is_active = False
        session.commit()
    print(f"{email} can no longer use the API.")
    return 0


def list_users() -> int:
    with get_session_factory()() as session:
        users = session.scalars(select(AppUser).order_by(AppUser.email)).all()
    if not users:
        print("No application users. Use grant-admin to add one.")
    for user in users:
        print(f"{user.email}\t{user.role}\t{'active' if user.is_active else 'inactive'}")
    return 0


def purge_orphan_files(delete: bool, min_age_hours: float) -> int:
    """Stored objects that no files row refers to. Lists them; removes them with --delete."""
    # Imported here: the API layer is not needed by the other commands.
    from app.api.v1.endpoints.files import storage_from_settings
    from app.services.files import FileService

    storage = storage_from_settings(get_settings(), base_url="")
    with get_session_factory()() as session:
        orphans = FileService(session, storage).purge_orphans(
            min_age_seconds=int(min_age_hours * 3600), dry_run=not delete
        )
    for path in orphans:
        print(path)
    verb = "Removed" if delete else "Found (not removed; pass --delete)"
    print(f"{verb}: {len(orphans)} unreferenced object(s) in bucket {storage.bucket}.")
    return 0


def sync_meta_leads() -> int:
    """Fetch and import new Meta Ads leads of the enabled forms (Phase 3B-2). Meant for a
    scheduler; safe to repeat: each Meta lead is stored and imported once."""
    from app.services.meta_leads import MetaLeadService, client_from_settings, missing_settings

    settings = get_settings()
    missing = missing_settings(settings)
    if missing:
        print("Meta Ads is not configured. Missing: " + ", ".join(missing) + ".")
        return 2
    with get_session_factory()() as session:
        result = MetaLeadService(session, None, client_from_settings(settings)).sync()
    for form in result.forms:
        problem = f" ERROR: {form.error}" if form.error else ""
        print(
            f"{form.name}: {form.received} new, {form.already_known} already received, "
            f"{form.imported} imported, {form.failed} failed.{problem}"
        )
    print(f"Done: {result.received} new, {result.imported} imported, {result.failed} failed.")
    return 1 if any(f.error for f in result.forms) else 0


def release_expired_holds() -> int:
    """Release the space of pending contracts whose hold has ended (D12.4-D12.6). Holds
    are also released before every availability check, so this is optional; safe to repeat."""
    from app.services.allocations import AllocationEngine

    with get_session_factory()() as session:
        released = AllocationEngine(session).release_expired_holds()
        session.commit()
    print(f"Released {released} expired hold(s).")
    return 0


def draft_monthly_invoices() -> int:
    """Make the missing monthly invoice drafts (1 Dec 2026). Safe to repeat; issues nothing."""
    from app.services.invoice_drafts import run_monthly_drafts

    result = run_monthly_drafts()
    for skipped in result.skipped:
        print(f"Skipped {skipped.contract_reference}: {skipped.reason}")
    print(
        f"Made {len(result.created)} draft(s); {result.already_drafted} already made; "
        f"{len(result.skipped)} skipped."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("grant-admin").add_argument("email")
    commands.add_parser("revoke-access").add_argument("email")
    commands.add_parser("list-users")
    purge = commands.add_parser("purge-orphan-files")
    purge.add_argument("--delete", action="store_true", help="remove them, not just list them")
    purge.add_argument("--min-age-hours", type=float, default=1.0)
    commands.add_parser("sync-meta-leads", help="import new Meta Ads leads (for a scheduler)")
    commands.add_parser("release-expired-holds", help="free spaces of expired contract holds")
    commands.add_parser("draft-monthly-invoices", help="make missing monthly invoice drafts")
    args = parser.parse_args()

    if args.command == "draft-monthly-invoices":
        return draft_monthly_invoices()

    if args.command == "release-expired-holds":
        return release_expired_holds()
    if args.command == "grant-admin":
        return grant_admin(args.email)
    if args.command == "revoke-access":
        return revoke_access(args.email)
    if args.command == "sync-meta-leads":
        return sync_meta_leads()
    if args.command == "purge-orphan-files":
        return purge_orphan_files(args.delete, args.min_age_hours)
    return list_users()


if __name__ == "__main__":
    sys.exit(main())
