"""Admin notifications: the bell in the admin app (owner request of 7 Dec 2026).

One row per admin it is for, so each admin reads and clears their own. ``dedupe_key``
makes a notification about the same thing appear once per admin, however often the
checks run (a follow-up due on a day, a contract ending on a date). ``link`` is the admin
app page to open. Nothing here is shown to customers.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import NotificationKind
from app.models.mixins import CreatedAtMixin, UUIDPrimaryKeyMixin, enum_check


class Notification(UUIDPrimaryKeyMixin, CreatedAtMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (
        enum_check("kind", NotificationKind),
        UniqueConstraint("recipient_id", "dedupe_key", name="uq_notifications_once_per_admin"),
        Index("ix_notifications_recipient_unread", "recipient_id", "read_at", "created_at"),
    )

    recipient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("app_users.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    link: Mapped[str | None] = mapped_column(String(300))
    dedupe_key: Mapped[str] = mapped_column(String(200), nullable=False)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
