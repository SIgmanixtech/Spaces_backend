"""Shared FastAPI dependencies: database session, authentication, list parameters."""

from collections.abc import Callable
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, Query
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.errors import ForbiddenError, UnauthorizedError
from app.core.security import TokenVerifier
from app.db.session import get_db
from app.models.enums import Permission, UserRole
from app.models.user import AppUser
from app.schemas.common import ListQuery

DbSession = Annotated[Session, Depends(get_db)]
AppSettings = Annotated[Settings, Depends(get_settings)]

_bearer = HTTPBearer(auto_error=False, description="Supabase Auth access token.")


@lru_cache
def get_token_verifier() -> TokenVerifier:
    settings = get_settings()
    auth_url = f"{str(settings.supabase_url).rstrip('/')}/auth/v1"
    secret = settings.supabase_jwt_secret
    return TokenVerifier(
        issuer=auth_url,
        audience=settings.supabase_jwt_audience,
        jwks_url=f"{auth_url}/.well-known/jwks.json",
        hs256_secret=secret.get_secret_value() if secret else None,
    )


def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: DbSession,
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
) -> AppUser:
    if credentials is None:
        raise UnauthorizedError("Authentication is required.")
    claims = verifier.verify(credentials.credentials)
    # A valid Supabase login is not enough: the user must be registered here.
    user = session.get(AppUser, claims.subject)
    if user is None or not user.is_active:
        raise ForbiddenError("Your account is not authorized to use this application.")
    return user


CurrentUser = Annotated[AppUser, Depends(get_current_user)]


def get_optional_customer(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: DbSession,
    verifier: Annotated[TokenVerifier, Depends(get_token_verifier)],
) -> AppUser | None:
    """For public endpoints that do more for a signed-in customer. Anything else (no token,
    an invalid or expired one, an administrator) reads as a visitor; it never fails."""
    if credentials is None:
        return None
    try:
        claims = verifier.verify(credentials.credentials)
    except Exception:
        return None
    user = session.get(AppUser, claims.subject)
    if user is None or not user.is_active or user.role != UserRole.CUSTOMER:
        return None
    return user


OptionalCustomer = Annotated[AppUser | None, Depends(get_optional_customer)]


def require_roles(*roles: UserRole) -> Callable[[AppUser], AppUser]:
    def dependency(user: CurrentUser) -> AppUser:
        if user.role not in roles:
            raise ForbiddenError("You do not have permission to perform this action.")
        return user

    return dependency


CurrentAdmin = Annotated[AppUser, Depends(require_roles(UserRole.ADMIN))]


def require_permission(*permissions: Permission) -> Callable[[AppUser], AppUser]:
    """An administrator, or a team member granted every one of `permissions` (22 Dec 2026).
    Everything not behind one of these stays administrators only."""

    def dependency(user: CurrentUser) -> AppUser:
        if not all(user.can(p) for p in permissions):
            raise ForbiddenError("You do not have permission to perform this action.")
        return user

    return dependency


CanViewAccounts = Annotated[AppUser, Depends(require_permission(Permission.VIEW_ACCOUNTS))]
CanEditCompany = Annotated[AppUser, Depends(require_permission(Permission.EDIT_COMPANY_DETAILS))]
CanManageInvoices = Annotated[AppUser, Depends(require_permission(Permission.MANAGE_INVOICES))]
CanViewPayments = Annotated[AppUser, Depends(require_permission(Permission.VIEW_PAYMENTS))]
CanRecordPayments = Annotated[AppUser, Depends(require_permission(Permission.RECORD_PAYMENTS))]
CanViewDeposits = Annotated[AppUser, Depends(require_permission(Permission.VIEW_DEPOSITS))]
CanCleanUpInvoices = Annotated[AppUser, Depends(require_permission(Permission.CLEAN_UP_INVOICES))]
CanManageDeposits = Annotated[AppUser, Depends(require_permission(Permission.MANAGE_DEPOSITS))]
CanViewReports = Annotated[AppUser, Depends(require_permission(Permission.VIEW_REPORTS))]
CanExportReports = Annotated[AppUser, Depends(require_permission(Permission.EXPORT_REPORTS))]


def require_active_customer(user: CurrentUser, session: DbSession) -> AppUser:
    """The client app's customers: only tenants the property team invited, who have set
    a password (BR-003). Checked on every request, so deactivating a tenant takes effect
    at once. Admin and customer permissions never overlap."""
    from app.services.client_access import NOT_ACTIVATED, active_tenant

    if user.role != UserRole.CUSTOMER:
        raise ForbiddenError("You do not have permission to perform this action.")
    if active_tenant(session, user) is None:
        raise ForbiddenError(NOT_ACTIVATED)
    return user


CurrentCustomer = Annotated[AppUser, Depends(require_active_customer)]


def require_customer(user: CurrentUser) -> AppUser:
    """Any signed-in customer, tenant or not (12 Nov 2026: customers register themselves to
    book and to ask for long-term rentals). Contracts and money stay behind
    ``CurrentCustomer`` (an activated tenant). Admin and customer permissions never overlap."""
    if user.role != UserRole.CUSTOMER or not user.is_active:
        raise ForbiddenError("You do not have permission to perform this action.")
    return user


SignedInCustomer = Annotated[AppUser, Depends(require_customer)]


def list_query(
    page: Annotated[int, Query(ge=1, description="Page number, starting at 1.")] = 1,
    page_size: Annotated[int, Query(ge=1, le=100, description="Items per page.")] = 20,
    search: Annotated[
        str | None, Query(max_length=100, description="Case-insensitive text search.")
    ] = None,
    sort: Annotated[
        str | None,
        Query(max_length=50, description="Field to sort by. Prefix with `-` for descending."),
    ] = None,
) -> ListQuery:
    return ListQuery(page=page, page_size=page_size, search=search, sort=sort)


ListParams = Annotated[ListQuery, Depends(list_query)]
