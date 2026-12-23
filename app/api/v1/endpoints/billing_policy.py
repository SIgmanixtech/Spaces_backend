"""Billing policies, calculation previews and reconciliation exceptions (migration 0041).
Admin only. Nothing here creates, changes or issues an invoice."""

import uuid

from fastapi import APIRouter

from app.api.dependencies import (
    CanManageInvoices,
    CanRecordPayments,
    CanViewAccounts,
    CanViewPayments,
    DbSession,
)
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED
from app.models.billing_policy import BillingPolicy
from app.models.enums import ExceptionStatus
from app.schemas.billing_policy import (
    BillingPolicyIn,
    BillingPolicyRead,
    CalculationIn,
    CalculationLine,
    CalculationRead,
    ExceptionDecision,
    ExceptionIn,
    ExceptionRead,
)
from app.services.billing_policies import BillingPolicyService, as_policy

router = APIRouter(tags=["Billing policy"], responses=PROTECTED)


def _read(policy: BillingPolicy) -> BillingPolicyRead:
    read = BillingPolicyRead.model_validate(policy)
    read.description = as_policy(policy).describe()
    return read


@router.get("/billing-policies", response_model=list[BillingPolicyRead], summary="Billing policies")
def list_policies(admin: CanViewAccounts, session: DbSession) -> list[BillingPolicyRead]:
    return [_read(p) for p in BillingPolicyService(session, admin).list()]


@router.post(
    "/billing-policies",
    response_model=BillingPolicyRead,
    status_code=201,
    responses=CONFLICT,
    summary="Add a billing policy (a draft until approved)",
)
def create_policy(
    admin: CanManageInvoices, session: DbSession, body: BillingPolicyIn
) -> BillingPolicyRead:
    return _read(BillingPolicyService(session, admin).create(body))


@router.put(
    "/billing-policies/{policy_id}",
    response_model=BillingPolicyRead,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Change a draft billing policy",
)
def update_policy(
    admin: CanManageInvoices, session: DbSession, policy_id: uuid.UUID, body: BillingPolicyIn
) -> BillingPolicyRead:
    return _read(BillingPolicyService(session, admin).update(policy_id, body))


@router.post(
    "/billing-policies/{policy_id}/approve",
    response_model=BillingPolicyRead,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Approve a policy as the agreed rule (recalculates nothing)",
)
def approve_policy(
    admin: CanManageInvoices, session: DbSession, policy_id: uuid.UUID
) -> BillingPolicyRead:
    return _read(BillingPolicyService(session, admin).approve(policy_id))


@router.post(
    "/billing-policies/{policy_id}/retire",
    response_model=BillingPolicyRead,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Retire a billing policy",
)
def retire_policy(
    admin: CanManageInvoices, session: DbSession, policy_id: uuid.UUID
) -> BillingPolicyRead:
    return _read(BillingPolicyService(session, admin).retire(policy_id))


@router.post(
    "/billing-calculations/preview",
    response_model=CalculationRead,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Work out a billing period with its formula (stores nothing)",
)
def preview_calculation(
    admin: CanViewAccounts, session: DbSession, body: CalculationIn
) -> CalculationRead:
    result, due = BillingPolicyService(session, admin).preview(body)
    return CalculationRead(
        period_start=result.period_start,
        period_end=result.period_end,
        policy=result.policy,
        policy_approved=result.policy_approved,
        lines=[CalculationLine.model_validate(line) for line in result.lines],
        adjustments=result.adjustments,
        rent=result.rent,
        maintenance=result.maintenance,
        taxable=result.taxable,
        gst_treatment=result.gst_treatment,
        gst_rate=result.gst_rate,
        cgst=result.cgst,
        sgst=result.sgst,
        round_off=result.round_off,
        total=result.total,
        due_date=due,
        warnings=result.warnings,
        explanation=result.explanation,
    )


@router.get(
    "/reconciliation-exceptions",
    response_model=list[ExceptionRead],
    summary="Differences found between records and their sources",
)
def list_exceptions(
    admin: CanViewPayments, session: DbSession, status: ExceptionStatus | None = None
) -> list[ExceptionRead]:
    return BillingPolicyService(session, admin).exceptions(status)


@router.post(
    "/reconciliation-exceptions",
    response_model=ExceptionRead,
    status_code=201,
    responses=NOT_FOUND,
    summary="Record an exception (changes no amount)",
)
def add_exception(admin: CanRecordPayments, session: DbSession, body: ExceptionIn) -> ExceptionRead:
    return BillingPolicyService(session, admin).add_exception(body)


@router.post(
    "/reconciliation-exceptions/{exception_id}/decision",
    response_model=ExceptionRead,
    responses={**NOT_FOUND, **CONFLICT},
    summary="Record the authorised decision on an exception",
)
def decide_exception(
    admin: CanRecordPayments, session: DbSession, exception_id: uuid.UUID, body: ExceptionDecision
) -> ExceptionRead:
    return BillingPolicyService(session, admin).decide(exception_id, body)
