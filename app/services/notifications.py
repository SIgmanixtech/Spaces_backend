"""Admin notifications: the bell in the admin app (owner request of 7 Dec 2026).

Two kinds of source:

* Things that happen: a rental, booking or contract request from a customer, more time
  asked on a held space, a new Meta Ads lead, an invoice that could not be emailed. They
  are added where they happen (``notify``, in the same transaction), or just after the
  request is saved (``notify_now``, which never lets a failure reach the customer).
* Dates: follow-ups due today or overdue, on-hold leads whose check-back date has come,
  active contracts ending within 60 days, pending contracts whose hold ends within a day.
  ``run_checks`` adds them when an admin opens the bell, at most every few minutes.

Each notification goes to the admin it concerns (a follow-up's owner, a lead's owner),
otherwise to every active admin. One row per admin, with a key that makes the same
notification appear once per admin however often the checks run. A notification names
the record and links to its page; it never carries contact details or amounts.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.models.crm import Lead, LeadTask
from app.models.enums import ContractStatus, LeadClosure, NotificationKind, UserRole
from app.models.notification import Notification
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.services.occupancy import business_today

log = logging.getLogger("app.notifications")

ENDING_DAYS = 60  # the same window as the contracts' "ending soon"
CHECK_EVERY_SECONDS = 5 * 60
_last_check = 0.0


def admins(session: Session) -> list[uuid.UUID]:
    return list(
        session.scalars(
            select(AppUser.id).where(AppUser.role == UserRole.ADMIN, AppUser.is_active.is_(True))
        )
    )


def notify(
    session: Session,
    kind: NotificationKind,
    *,
    title: str,
    message: str,
    link: str | None,
    key: str,
    to: Iterable[uuid.UUID | None] | None = None,
) -> None:
    """Add one notification per admin in ``to`` (every active admin when none is given),
    once per admin for ``key``. Does not commit."""
    wanted = {r for r in (to or []) if r is not None}
    active = set(admins(session))
    recipients = (wanted & active) or active
    if not recipients:
        return
    session.execute(
        insert(Notification)
        .values(
            [
                {
                    "id": uuid.uuid4(),
                    "recipient_id": r,
                    "kind": kind.value,
                    "title": title[:200],
                    "message": message[:500],
                    "link": link,
                    "dedupe_key": key[:200],
                }
                for r in sorted(recipients)
            ]
        )
        .on_conflict_do_nothing(constraint="uq_notifications_once_per_admin")
    )


def notify_now(session: Session, kind: NotificationKind, **details: object) -> None:
    """``notify`` and commit, after the request itself is saved. A failure is logged and
    never reaches the person whose request it was."""
    try:
        notify(session, kind, **details)  # type: ignore[arg-type]
        session.commit()
    except Exception:
        session.rollback()
        log.exception("Could not add a %s notification", kind)


def _label(lead: Lead) -> str:
    return " · ".join(p for p in (lead.company_name, lead.contact_name) if p) or lead.reference


def run_checks(session: Session, *, force: bool = False, today: date | None = None) -> None:
    """Add the date notifications that are due. At most every few minutes per server
    unless ``force``. Commits."""
    global _last_check
    if not force and time.monotonic() - _last_check < CHECK_EVERY_SECONDS:
        return
    _last_check = time.monotonic()
    today = today or business_today()

    for task, lead in session.execute(
        select(LeadTask, Lead)
        .join(Lead, Lead.id == LeadTask.lead_id)
        .where(LeadTask.done.is_(False), LeadTask.due_date <= today)
    ):
        late = task.due_date < today
        notify(
            session,
            NotificationKind.FOLLOW_UP_DUE,
            title="Follow-up overdue" if late else "Follow-up due today",
            message=f'"{task.title}" for lead {lead.reference} ({_label(lead)})'
            + (f", due {task.due_date:%d %b %Y}" if late else ""),
            link=f"/crm/leads/{lead.id}",
            key=f"follow-up:{task.id}:{task.due_date}",
            to=[task.owner_id or lead.owner_id],
        )

    for lead in session.scalars(
        select(Lead).where(Lead.closed_status == LeadClosure.ON_HOLD, Lead.hold_until <= today)
    ):
        notify(
            session,
            NotificationKind.LEAD_CHECK_BACK,
            title="Time to check back",
            message=f"Lead {lead.reference} ({_label(lead)}) was on hold until "
            f"{lead.hold_until:%d %b %Y}.",
            link=f"/crm/leads/{lead.id}",
            key=f"lead-check-back:{lead.id}:{lead.hold_until}",
            to=[lead.owner_id],
        )

    renewed = select(TenantOccupancy.renews_contract_id).where(
        TenantOccupancy.renews_contract_id.is_not(None),
        TenantOccupancy.status != ContractStatus.CANCELLED,
    )
    ending = session.execute(
        select(TenantOccupancy, Tenant.name)
        .join(Tenant, Tenant.id == TenantOccupancy.tenant_id)
        .where(
            TenantOccupancy.status == ContractStatus.ACTIVE,
            TenantOccupancy.end_date >= today,
            TenantOccupancy.end_date <= today + timedelta(days=ENDING_DAYS),
            TenantOccupancy.id.not_in(renewed),
        )
        .order_by(TenantOccupancy.reference)
    ).all()
    seen_groups: set[uuid.UUID] = set()
    for contract, tenant in ending:
        if contract.group_id is not None:
            if contract.group_id in seen_groups:
                continue  # one notification for a several-seat contract
            seen_groups.add(contract.group_id)
        notify(
            session,
            NotificationKind.CONTRACT_ENDING,
            title="Contract ending soon",
            message=f"Contract {contract.reference} ({tenant}) ends on "
            f"{contract.end_date:%d %b %Y}. Renew it or let it end.",
            link="/contract-pipeline",
            key=f"contract-ending:{contract.id}:{contract.end_date}",
        )

    for contract, tenant in session.execute(
        select(TenantOccupancy, Tenant.name)
        .join(Tenant, Tenant.id == TenantOccupancy.tenant_id)
        .where(
            TenantOccupancy.status == ContractStatus.PENDING,
            TenantOccupancy.hold_until >= today,
            TenantOccupancy.hold_until <= today + timedelta(days=1),
        )
    ):
        if contract.group_id is not None and contract.group_id in seen_groups:
            continue
        if contract.group_id is not None:
            seen_groups.add(contract.group_id)
        notify(
            session,
            NotificationKind.HOLD_ENDING,
            title="Hold ending",
            message=f"Contract {contract.reference} ({tenant}) holds its space until "
            f"{contract.hold_until:%d %b %Y}. Approve it, hold it longer or let it go.",
            link="/contracts",
            key=f"hold-ending:{contract.id}:{contract.hold_until}",
        )
    session.commit()


class NotificationService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    def _mine(self):  # noqa: ANN202
        return select(Notification).where(Notification.recipient_id == self.actor.id)

    def list(self, *, unread_only: bool = False, limit: int = 30) -> tuple[list[Notification], int]:
        """The newest first, and how many are unread."""
        try:
            run_checks(self.session)
        except Exception:
            self.session.rollback()
            log.exception("Notification checks failed; listing what there is")
        statement = self._mine()
        if unread_only:
            statement = statement.where(Notification.read_at.is_(None))
        items = list(
            self.session.scalars(
                statement.order_by(Notification.created_at.desc(), Notification.id).limit(limit)
            )
        )
        unread = self.session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.recipient_id == self.actor.id, Notification.read_at.is_(None))
        )
        return items, int(unread or 0)

    def read(self, notification_id: uuid.UUID) -> Notification:
        item = self.session.scalar(self._mine().where(Notification.id == notification_id))
        if item is None:
            raise NotFoundError("Notification not found.")
        if item.read_at is None:
            item.read_at = datetime.now(UTC)
            self.session.commit()
        return item

    def read_all(self) -> int:
        result = self.session.execute(
            update(Notification)
            .where(Notification.recipient_id == self.actor.id, Notification.read_at.is_(None))
            .values(read_at=datetime.now(UTC))
        )
        self.session.commit()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
