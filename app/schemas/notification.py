"""Admin notifications (owner request of 7 Dec 2026)."""

import uuid
from datetime import datetime

from pydantic import Field

from app.models.enums import NotificationKind
from app.schemas.common import ReadSchema


class NotificationRead(ReadSchema):
    id: uuid.UUID
    kind: NotificationKind
    title: str
    message: str
    link: str | None = Field(description="The admin app page to open.")
    read_at: datetime | None
    created_at: datetime


class NotificationList(ReadSchema):
    items: list[NotificationRead] = Field(description="The newest first, at most 30.")
    unread: int = Field(description="How many of this admin's notifications are unread.")


class ReadAllResult(ReadSchema):
    marked: int
