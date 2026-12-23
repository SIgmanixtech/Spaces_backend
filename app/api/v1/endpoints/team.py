"""The admin app's team: who may use it and what team members may do (22 Dec 2026).
Administrators only."""

import uuid

from fastapi import APIRouter

from app.api.dependencies import CurrentAdmin, DbSession
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.api.v1.endpoints.auth import Gateway
from app.schemas.team import (
    PermissionInfo,
    TeamActive,
    TeamMemberCreate,
    TeamMemberRead,
    TeamPermissions,
)
from app.services.team import TeamService, permission_info

router = APIRouter(prefix="/team", tags=["Team"], responses=PROTECTED)


@router.get("", response_model=list[TeamMemberRead], summary="Administrators and team members")
def list_team(admin: CurrentAdmin, session: DbSession) -> list[TeamMemberRead]:
    return TeamService(session, admin).list()


@router.get("/permissions", response_model=list[PermissionInfo], summary="What can be granted")
def list_permissions(admin: CurrentAdmin) -> list[PermissionInfo]:
    return permission_info()


@router.post(
    "",
    response_model=TeamMemberRead,
    status_code=201,
    responses={409: _error("The email is already used."), 503: _error("Sign-in unavailable.")},
    summary="Add a team member with a temporary password",
)
def add_member(
    admin: CurrentAdmin, session: DbSession, gateway: Gateway, body: TeamMemberCreate
) -> TeamMemberRead:
    """Creates their sign-in with the temporary password; nothing is emailed. They get only
    the permissions given here, and nothing outside My Accounts."""
    values = body.model_dump()
    values["password"] = body.password.get_secret_value()
    return TeamService(session, admin, gateway).add(values)


@router.put(
    "/{user_id}/permissions",
    response_model=TeamMemberRead,
    responses=NOT_FOUND,
    summary="Grant and revoke a team member's permissions",
)
def set_permissions(
    admin: CurrentAdmin, session: DbSession, user_id: uuid.UUID, body: TeamPermissions
) -> TeamMemberRead:
    """The list replaces what they had. Takes effect on their next request."""
    return TeamService(session, admin).set_permissions(user_id, body.permissions)


@router.put(
    "/{user_id}/active",
    response_model=TeamMemberRead,
    responses=NOT_FOUND,
    summary="Turn a team member's access off or on",
)
def set_active(
    admin: CurrentAdmin, session: DbSession, user_id: uuid.UUID, body: TeamActive
) -> TeamMemberRead:
    return TeamService(session, admin).set_active(user_id, body.active)
