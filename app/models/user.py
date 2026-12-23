import uuid

from sqlalchemy import Boolean, CheckConstraint, String, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import Permission, UserRole
from app.models.mixins import TimestampMixin, enum_check


class AppUser(TimestampMixin, Base):
    """Backend authorization record for a Supabase Auth user.

    ``id`` is the Supabase Auth user id (the token's ``sub``). There is no
    foreign key into the ``auth`` schema: Supabase owns it and may change it.
    """

    __tablename__ = "app_users"
    __table_args__ = (
        enum_check("role", UserRole),
        # A customer who signs in with a mobile number may have no email.
        CheckConstraint("email IS NOT NULL OR phone IS NOT NULL", name="has_contact"),
        # Only known permissions, and only team members hold any (administrators have all,
        # customers none) (migration 0043).
        CheckConstraint(
            "permissions <@ ARRAY["
            + ", ".join(f"'{p.value}'" for p in Permission)
            + "]::varchar[]",
            name="permissions_known",
        ),
        CheckConstraint(
            "role = 'STAFF' OR cardinality(permissions) = 0", name="permissions_only_staff"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True)
    # E.164, e.g. +919876543210, as verified by the identity provider.
    phone: Mapped[str | None] = mapped_column(String(20), unique=True)
    full_name: Mapped[str | None] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"), nullable=False)
    # What a team member (role STAFF) may do; see Permission (migration 0043).
    permissions: Mapped[list[str]] = mapped_column(
        ARRAY(String(40)), server_default=text("'{}'::varchar[]"), nullable=False
    )

    def can(self, permission: Permission) -> bool:
        """Administrators may do everything; a team member only what was granted."""
        if not self.is_active:
            return False
        if self.role == "ADMIN":
            return True
        return self.role == "STAFF" and permission.value in (self.permissions or [])
