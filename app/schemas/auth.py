import uuid
from typing import Any, Literal

from pydantic import EmailStr, Field, SecretStr, model_validator

from app.models.enums import Permission, UserRole
from app.schemas.common import InputSchema, ReadSchema


class CurrentUserRead(ReadSchema):
    id: uuid.UUID
    email: str | None
    phone: str | None = None
    full_name: str | None
    role: UserRole
    permissions: list[Permission] = Field(
        default_factory=list,
        description="What this user may do in My Accounts: every permission for an "
        "administrator, those granted for a team member, none for a customer.",
    )

    @model_validator(mode="before")
    @classmethod
    def _from_user(cls, data: Any) -> Any:
        if hasattr(data, "can"):  # an AppUser
            return {
                "id": data.id,
                "email": data.email,
                "phone": data.phone,
                "full_name": data.full_name,
                "role": data.role,
                "permissions": [p for p in Permission if data.can(p)],
            }
        return data


class LoginRequest(InputSchema):
    email: EmailStr
    # SecretStr keeps the password out of logs, reprs and validation errors.
    password: SecretStr = Field(min_length=1, max_length=128)


class RefreshRequest(InputSchema):
    refresh_token: str = Field(min_length=1, max_length=2000)


class SessionRead(ReadSchema):
    access_token: str = Field(description="Send as `Authorization: Bearer <token>`.")
    token_type: Literal["bearer"] = "bearer"
    expires_in: int = Field(description="Seconds until the access token expires.")
    refresh_token: str = Field(description="Exchange at /auth/refresh for a new session.")
    user: CurrentUserRead
