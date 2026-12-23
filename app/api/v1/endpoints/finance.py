"""My Accounts' figures: the balance summary, advances and security deposits, and the
transaction history (22 Dec 2026). Each figure is worked out from invoices, payments,
allocations and deposit adjustments; see app/services/finance.py."""

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from fastapi.responses import Response

from app.api.dependencies import (
    CanExportReports,
    CanManageDeposits,
    CanViewAccounts,
    CanViewDeposits,
    CanViewReports,
    DbSession,
    ListParams,
)
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.models.enums import PaymentPurpose
from app.schemas.common import Page
from app.schemas.finance import (
    DepositAdjustmentCreate,
    DepositAdjustmentRead,
    DepositRow,
    FinanceSummary,
    TenantBalance,
    TransactionRow,
)
from app.services.finance import FinanceService, Scope

router = APIRouter(prefix="/finance", tags=["My Accounts"], responses=PROTECTED)
BAD_DATES = {400: _error("The start date is after the end date.")}


def scope(
    company_profile_id: uuid.UUID | None = None,
    property_id: uuid.UUID | None = None,
    tenant_id: uuid.UUID | None = None,
    contract_id: uuid.UUID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
) -> Scope:
    return Scope(
        company_profile_id=company_profile_id,
        property_id=property_id,
        tenant_id=tenant_id,
        contract_id=contract_id,
        date_from=date_from,
        date_to=date_to,
    )


Filters = Annotated[Scope, Depends(scope)]


@router.get(
    "/summary", response_model=FinanceSummary, responses=BAD_DATES, summary="Balance summary"
)
def summary(user: CanViewAccounts, session: DbSession, filters: Filters) -> FinanceSummary:
    """Opening balance, billed, paid, closing balance, advances and deposits, for any mix of
    billing entity, property, tenant, contract and dates."""
    return FinanceService(session, user).summary(filters)


@router.get(
    "/balances",
    response_model=Page[TenantBalance],
    responses=BAD_DATES,
    summary="Balances per tenant",
)
def balances(
    user: CanViewReports, session: DbSession, query: ListParams, filters: Filters
) -> Page[TenantBalance]:
    """Opening balance, billed, paid, outstanding, advances and deposits, per tenant, for the
    same filters as the summary. `search` matches the tenant's name."""
    items, total = FinanceService(session, user).balances(filters, query)
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.get(
    "/deposits",
    response_model=Page[DepositRow],
    responses=BAD_DATES,
    summary="Advances or security deposits",
)
def deposits(
    user: CanViewDeposits,
    session: DbSession,
    query: ListParams,
    filters: Filters,
    purpose: Annotated[PaymentPurpose, Query()] = PaymentPurpose.SECURITY_DEPOSIT,
    status: Literal["PENDING", "OPEN", "CLOSED"] | None = None,
) -> Page[DepositRow]:
    """Advances and security deposits are separate lists, never mixed. `search` matches the
    payment, bank reference, tenant and contract."""
    items, total = FinanceService(session, user).deposits(
        filters, query, purpose=purpose, status=status
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.get(
    "/deposits/{payment_id}/history",
    response_model=list[DepositAdjustmentRead],
    responses=NOT_FOUND,
    summary="Refunds and retentions of a deposit",
)
def deposit_history(
    user: CanViewDeposits, session: DbSession, payment_id: uuid.UUID
) -> list[DepositAdjustmentRead]:
    return FinanceService(session, user).deposit_history(payment_id)


@router.post(
    "/deposits/{payment_id}/adjustments",
    response_model=DepositRow,
    status_code=201,
    responses={**NOT_FOUND, 409: _error("More than is left, or not verified.")},
    summary="Refund or retain (part of) a security deposit",
)
def adjust_deposit(
    user: CanManageDeposits,
    session: DbSession,
    payment_id: uuid.UUID,
    body: DepositAdjustmentCreate,
) -> DepositRow:
    """With a date and a reason. A deposit is never used to pay an invoice."""
    return FinanceService(session, user).adjust_deposit(payment_id, body.model_dump())


@router.get(
    "/transactions",
    response_model=Page[TransactionRow],
    responses=BAD_DATES,
    summary="Transaction history",
)
def transactions(
    user: CanViewReports, session: DbSession, query: ListParams, filters: Filters
) -> Page[TransactionRow]:
    """Invoices issued, payments, advances, deposits and deposit adjustments, newest first."""
    items, total = FinanceService(session, user).transactions(filters, query)
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.get(
    "/transactions.csv",
    responses={200: {"content": {"text/csv": {}}}, **BAD_DATES},
    summary="Transaction history as CSV",
)
def export_transactions(user: CanExportReports, session: DbSession, filters: Filters) -> Response:
    return Response(
        content=FinanceService(session, user).export_csv(filters),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="transactions.csv"',
            "Cache-Control": "private, no-store",
        },
    )
