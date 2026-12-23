"""The admin app's team (22 Dec 2026): administrators, and team members who may do only what
an administrator granted them (for example the Accounts team in My Accounts).

Only administrators manage the team. Administrators always have every permission and are
managed with `python -m app.cli grant-admin`; this never makes or removes one. A customer
account is never turned into a team member.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.enums import Permission, UserRole
from app.models.user import AppUser
from app.schemas.team import PermissionInfo, TeamMemberRead
from app.services.base import commit, log_activity

PERMISSION_INFO: dict[Permission, tuple[str, str]] = {
    Permission.VIEW_ACCOUNTS: (
        "View My Accounts",
        "Open My Accounts: billing entities, invoices, monthly billing, contracts, spaces and "
        "bookings (read only).",
    ),
    Permission.VIEW_BANK_DETAILS: (
        "View bank details",
        "See full account numbers, IFSC and UPI ids. Without it they are masked.",
    ),
    Permission.EDIT_COMPANY_DETAILS: (
        "Edit account details",
        "Change a billing entity's name, address, GST, signatory, logo and signature.",
    ),
    Permission.EDIT_BANK_DETAILS: ("Edit bank details", "Change a billing entity's bank account."),
    Permission.MANAGE_INVOICES: (
        "Manage invoices",
        "Draft, generate, issue, email, split and cancel invoices; billing settings.",
    ),
    Permission.VIEW_PAYMENTS: ("View payments", "See payments, their proof and allocations."),
    Permission.RECORD_PAYMENTS: (
        "Record payments",
        "Record, verify, reject, reverse and allocate payments.",
    ),
    Permission.VIEW_DEPOSITS: (
        "View deposits",
        "See advances and security deposits received, used, refunded and retained.",
    ),
    Permission.MANAGE_DEPOSITS: (
        "Manage deposits",
        "Refund or retain security deposits.",
    ),
    Permission.VIEW_REPORTS: (
        "View balances",
        "Balances per tenant and the transaction history.",
    ),
    Permission.EXPORT_REPORTS: ("Export financial reports", "Download transaction history as CSV."),
    Permission.CLEAN_UP_INVOICES: (
        "Access invoice clean-up",
        "Review unwanted drafts and delete a draft made by hand (issued invoices are never "
        "deleted).",
    ),
}


def permission_info() -> list[PermissionInfo]:
    return [
        PermissionInfo(key=p, label=PERMISSION_INFO[p][0], description=PERMISSION_INFO[p][1])
        for p in Permission
    ]


def effective_permissions(user: AppUser) -> list[Permission]:
    return [p for p in Permission if user.can(p)]


def member_read(user: AppUser) -> TeamMemberRead:
    return TeamMemberRead(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        role=UserRole(user.role),
        is_active=user.is_active,
        permissions=effective_permissions(user) if user.is_active else [],
        granted=[Permission(p) for p in user.permissions or []],
        created_at=user.created_at,
    )


def _clean(permissions: list[Permission]) -> list[str]:
    # The order of Permission, without repeats.
    wanted = set(permissions)
    return [p.value for p in Permission if p in wanted]


class TeamService:
    def __init__(self, session: Session, actor: AppUser, gateway: Any = None) -> None:
        self.session = session
        self.actor = actor
        self.gateway = gateway

    def list(self) -> list[TeamMemberRead]:
        users = self.session.scalars(
            select(AppUser)
            .where(AppUser.role.in_((UserRole.ADMIN, UserRole.STAFF)))
            .order_by(AppUser.role, func.lower(func.coalesce(AppUser.full_name, AppUser.email)))
        )
        return [member_read(u) for u in users]

    def _member(self, user_id: uuid.UUID) -> AppUser:
        user = self.session.get(AppUser, user_id)
        if user is None or user.role not in (UserRole.ADMIN, UserRole.STAFF):
            raise NotFoundError("Team member not found.")
        if user.role == UserRole.ADMIN:
            raise BadRequestError(
                "Administrators always have every permission; their access is not changed here."
            )
        return user

    def add(self, values: dict[str, Any]) -> TeamMemberRead:
        email = values["email"].strip().lower()
        name = values["full_name"].strip()
        existing = self.session.scalar(select(AppUser).where(func.lower(AppUser.email) == email))
        if existing is not None:
            if existing.role == UserRole.CUSTOMER:
                raise ConflictError(
                    "This email belongs to a customer account. Use a work email for the team."
                )
            raise ConflictError("This person is already in the team.")
        user_id = uuid.UUID(self.gateway.create_user(email, values["password"], name))
        user = AppUser(
            id=user_id,
            email=email,
            full_name=name,
            role=UserRole.STAFF,
            permissions=_clean(values["permissions"]),
        )
        self.session.add(user)
        self.session.flush()
        self._log(user, f'Team member "{name}" added with: {self._names(user)}.')
        commit(self.session)
        return member_read(user)

    def set_permissions(self, user_id: uuid.UUID, permissions: list[Permission]) -> TeamMemberRead:
        user = self._member(user_id)
        before = set(user.permissions or [])
        user.permissions = _clean(permissions)
        after = set(user.permissions)
        if before != after:
            granted = sorted(after - before)
            revoked = sorted(before - after)
            parts = []
            if granted:
                parts.append(
                    "granted " + ", ".join(PERMISSION_INFO[Permission(p)][0] for p in granted)
                )
            if revoked:
                parts.append(
                    "revoked " + ", ".join(PERMISSION_INFO[Permission(p)][0] for p in revoked)
                )
            self._log(user, f'Permissions of "{user.full_name or user.email}": {"; ".join(parts)}.')
        commit(self.session)
        return member_read(user)

    def set_active(self, user_id: uuid.UUID, active: bool) -> TeamMemberRead:
        user = self._member(user_id)
        if user.is_active != active:
            user.is_active = active
            self._log(
                user,
                f'Team member "{user.full_name or user.email}" '
                + ("can use the admin app again." if active else "can no longer sign in."),
            )
        commit(self.session)
        return member_read(user)

    def _names(self, user: AppUser) -> str:
        return ", ".join(PERMISSION_INFO[Permission(p)][0] for p in user.permissions) or "nothing"

    def _log(self, user: AppUser, message: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action="team_changed",
            entity_type="app_users",
            entity_id=user.id,
            property_id=None,
            message=message,
        )
