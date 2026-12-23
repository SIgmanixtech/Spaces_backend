"""The admin app's team and the permissions an administrator grants."""

import uuid
from datetime import datetime

from pydantic import EmailStr, Field, SecretStr

from app.models.enums import Permission, UserRole
from app.schemas.common import InputSchema, ReadSchema


class PermissionInfo(ReadSchema):
    key: Permission
    label: str
    description: str


class TeamMemberRead(ReadSchema):
    id: uuid.UUID
    email: str | None
    full_name: str | None
    role: UserRole
    is_active: bool
    permissions: list[Permission] = Field(
        description="What they may do now (administrators: everything; inactive: nothing)."
    )
    granted: list[Permission] = Field(description="What was granted (team members only).")
    created_at: datetime


class TeamMemberCreate(InputSchema):
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=200)
    password: SecretStr = Field(
        min_length=8, max_length=72, description="A temporary password to give the person."
    )
    permissions: list[Permission] = Field(default_factory=list)


class TeamPermissions(InputSchema):
    permissions: list[Permission]


class TeamActive(InputSchema):
    active: bool
