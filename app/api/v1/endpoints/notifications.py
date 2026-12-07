"""The admin bell (owner request of 7 Dec 2026). Each admin sees only their own."""

import uuid

from fastapi import APIRouter

from app.api.dependencies import CurrentAdmin, DbSession
from app.api.responses import NOT_FOUND, PROTECTED
from app.schemas.notification import NotificationList, NotificationRead, ReadAllResult
from app.services.notifications import NotificationService

router = APIRouter(prefix="/notifications", tags=["Notifications"], responses=PROTECTED)


@router.get("", response_model=NotificationList, summary="My notifications, newest first")
def list_notifications(
    admin: CurrentAdmin, session: DbSession, unread_only: bool = False
) -> NotificationList:
    """Also adds any date notifications that have become due (follow-ups, contracts ending,
    holds ending, check-back dates)."""
    items, unread = NotificationService(session, admin).list(unread_only=unread_only)
    return NotificationList(
        items=[NotificationRead.model_validate(i, from_attributes=True) for i in items],
        unread=unread,
    )


@router.post(
    "/{notification_id}/read",
    response_model=NotificationRead,
    responses=NOT_FOUND,
    summary="Mark one of my notifications read",
)
def read_notification(
    admin: CurrentAdmin, session: DbSession, notification_id: uuid.UUID
) -> NotificationRead:
    item = NotificationService(session, admin).read(notification_id)
    return NotificationRead.model_validate(item, from_attributes=True)


@router.post("/read-all", response_model=ReadAllResult, summary="Mark all my notifications read")
def read_all(admin: CurrentAdmin, session: DbSession) -> ReadAllResult:
    return ReadAllResult(marked=NotificationService(session, admin).read_all())
