"""Billing policies, calculation previews and reconciliation exceptions (migration 0041).

Nothing here creates, changes, cancels or issues an invoice, and no amount on a contract or
invoice is changed. A preview works out a period from the contracts' own recorded terms
under a policy the administrator chooses; an unapproved policy is marked as such.
"""

from __future__ import annotations

import calendar
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError
from app.models.billing_policy import BillingPolicy, ReconciliationException
from app.models.enums import (
    BillingMethod,
    BillingPolicyStatus,
    ContractStatus,
    ExceptionStatus,
    MoneyRounding,
)
from app.models.invoice import Invoice
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.billing_policy import (
    BillingPolicyIn,
    CalculationIn,
    ExceptionDecision,
    ExceptionIn,
    ExceptionRead,
)
from app.services.base import commit, flush, log_activity, require
from app.services.billing_calc import Calculation, Policy, SpaceTerm, calculate
from app.services.customer_rentals import add_months
from app.services.invoice_tax import contract_gst


def as_policy(row: BillingPolicy | BillingPolicyIn, *, approved: bool | None = None) -> Policy:
    return Policy(
        name=row.name,
        method=BillingMethod(row.method),
        start_inclusive=row.start_inclusive,
        end_inclusive=row.end_inclusive,
        half_month_threshold_days=row.half_month_threshold_days,
        rounding=MoneyRounding(row.rounding),
        prorate_maintenance=row.prorate_maintenance,
        approved=(
            approved
            if approved is not None
            else getattr(row, "status", None) == BillingPolicyStatus.APPROVED
        ),
    )


class BillingPolicyService:
    def __init__(self, session: Session, actor: AppUser | None = None) -> None:
        self.session = session
        self.actor = actor

    # --- policies --------------------------------------------------------------------------

    def list(self) -> list[BillingPolicy]:
        return list(
            self.session.scalars(
                select(BillingPolicy).order_by(BillingPolicy.status, BillingPolicy.name)
            )
        )

    def create(self, body: BillingPolicyIn) -> BillingPolicy:
        policy = BillingPolicy(
            **body.model_dump(),
            status=BillingPolicyStatus.DRAFT,
            created_by=self._by(),
        )
        self.session.add(policy)
        flush(self.session)
        self._log(
            "created",
            "billing_policies",
            policy.id,
            f'Billing policy "{policy.name}" created as a draft (not approved).',
        )
        commit(self.session)
        return policy

    def update(self, policy_id: uuid.UUID, body: BillingPolicyIn) -> BillingPolicy:
        policy = self._locked(policy_id)
        if policy.status != BillingPolicyStatus.DRAFT:
            raise ConflictError("Only a draft policy can be changed; make a new one instead.")
        for key, value in body.model_dump().items():
            setattr(policy, key, value)
        flush(self.session)
        self._log(
            "updated", "billing_policies", policy.id, f'Billing policy "{policy.name}" changed.'
        )
        commit(self.session)
        return policy

    def approve(self, policy_id: uuid.UUID) -> BillingPolicy:
        """Make a draft the agreed rule; the one approved before is retired. Changes no
        contract, draft or invoice."""
        policy = self._locked(policy_id)
        if policy.status != BillingPolicyStatus.DRAFT:
            raise ConflictError("Only a draft policy can be approved.")
        now = datetime.now(UTC)
        for older in self.session.scalars(
            select(BillingPolicy)
            .where(BillingPolicy.status == BillingPolicyStatus.APPROVED)
            .with_for_update()
        ):
            older.status = BillingPolicyStatus.RETIRED
            self._log(
                "retired",
                "billing_policies",
                older.id,
                f'Billing policy "{older.name}" retired: "{policy.name}" approved.',
            )
        flush(self.session)
        policy.status = BillingPolicyStatus.APPROVED
        policy.approved_at, policy.approved_by = now, self._by()
        flush(self.session)
        self._log(
            "approved",
            "billing_policies",
            policy.id,
            f'Billing policy "{policy.name}" '
            "approved. No existing invoice or draft was recalculated.",
        )
        commit(self.session)
        return policy

    def retire(self, policy_id: uuid.UUID) -> BillingPolicy:
        policy = self._locked(policy_id)
        if policy.status == BillingPolicyStatus.RETIRED:
            raise ConflictError("This policy is already retired.")
        policy.status = BillingPolicyStatus.RETIRED
        flush(self.session)
        self._log(
            "retired", "billing_policies", policy.id, f'Billing policy "{policy.name}" retired.'
        )
        commit(self.session)
        return policy

    def _locked(self, policy_id: uuid.UUID) -> BillingPolicy:
        require(self.session, BillingPolicy, policy_id, "Billing policy")
        return self.session.scalars(
            select(BillingPolicy).where(BillingPolicy.id == policy_id).with_for_update()
        ).one()

    # --- calculation preview ---------------------------------------------------------------

    def preview(self, body: CalculationIn) -> tuple[Calculation, date | None]:
        """Work out the period from the contracts' recorded terms. Stores nothing."""
        if body.policy_id is not None:
            row = require(self.session, BillingPolicy, body.policy_id, "Billing policy")
            if row.status == BillingPolicyStatus.RETIRED:
                raise ConflictError("This policy is retired; choose another.")
            policy, due_days = as_policy(row), row.due_days
        else:
            assert body.policy is not None
            policy, due_days = as_policy(body.policy, approved=False), body.policy.due_days
        contracts = self._contracts(body.contract_ids)
        gst = {contract_gst(c) for c in contracts}
        if len(gst) > 1:
            raise BadRequestError(
                "These contracts record different GST; preview them one at a time."
            )
        treatment, rate = gst.pop()
        spaces = {
            s.id: s.code or s.name
            for s in self.session.scalars(
                select(Space).where(Space.id.in_({c.space_id for c in contracts if c.space_id}))
            )
        }
        terms = [
            SpaceTerm(
                label=f"{c.reference} / {spaces.get(c.space_id, 'no space')}",
                monthly_rent=c.monthly_rent or Decimal("0"),
                monthly_maintenance=c.maintenance_charge or Decimal("0"),
                start=c.start_date,
                end=c.end_date,
            )
            for c in contracts
        ]
        result = calculate(
            terms,
            body.period_start,
            body.period_end,
            policy,
            gst_treatment=treatment,
            gst_rate=rate,
            adjustments=body.adjustment,
            adjustment_note=body.adjustment_note,
        )
        missing = [c.reference for c in contracts if c.monthly_rent is None]
        if missing:
            result.warnings.append("No monthly rent recorded on " + ", ".join(missing) + ".")
        return result, self._due(contracts[0], body.period_start, due_days)

    def _contracts(self, ids: Sequence[uuid.UUID]) -> list[TenantOccupancy]:
        contracts = list(
            self.session.scalars(
                select(TenantOccupancy)
                .where(TenantOccupancy.id.in_(set(ids)))
                .order_by(TenantOccupancy.start_date, TenantOccupancy.reference)
            )
        )
        if len(contracts) != len(set(ids)):
            raise BadRequestError("A contract was not found.")
        if len({c.tenant_id for c in contracts}) > 1:
            raise BadRequestError("Preview contracts of one tenant at a time.")
        cancelled = [c.reference for c in contracts if c.status == ContractStatus.CANCELLED]
        if cancelled:
            raise BadRequestError("Cancelled contracts are not billed: " + ", ".join(cancelled))
        return contracts

    @staticmethod
    def _due(contract: TenantOccupancy, invoice_date: date, due_days: int | None) -> date | None:
        if due_days is not None:
            return invoice_date + timedelta(days=due_days)
        if contract.payment_due_day:
            # The contract's payment day in this period, as the monthly drafts set it: a day
            # already past in the period's first month falls in the next month.
            last = calendar.monthrange(invoice_date.year, invoice_date.month)[1]
            due = invoice_date.replace(day=min(contract.payment_due_day, last))
            return add_months(due, 1) if due < invoice_date else due
        return None

    # --- reconciliation exceptions ---------------------------------------------------------

    def exceptions(self, status: ExceptionStatus | None = None) -> list[ExceptionRead]:
        statement = select(ReconciliationException).order_by(
            ReconciliationException.status.desc(), ReconciliationException.code
        )
        if status is not None:
            statement = statement.where(ReconciliationException.status == status)
        return self._reads(list(self.session.scalars(statement)))

    def add_exception(self, body: ExceptionIn) -> ExceptionRead:
        for model, value, label in (
            (Property, body.property_id, "Property"),
            (Tenant, body.tenant_id, "Tenant"),
            (TenantOccupancy, body.contract_id, "Contract"),
            (Invoice, body.invoice_id, "Invoice"),
        ):
            if value is not None:
                require(self.session, model, value, label)
        row = ReconciliationException(**body.model_dump(), created_by=self._by())
        self.session.add(row)
        flush(self.session)
        self.session.refresh(row)
        self._log(
            "created",
            "reconciliation_exceptions",
            row.id,
            f"Exception {row.code} recorded: {row.title}.",
            row.property_id,
        )
        commit(self.session)
        return self._reads([row])[0]

    def decide(self, exception_id: uuid.UUID, body: ExceptionDecision) -> ExceptionRead:
        """Record the authorised decision. The amounts and the records it names are never
        changed here: any correction is made in its own workflow (e.g. a credit note)."""
        require(self.session, ReconciliationException, exception_id, "Exception")
        row = self.session.scalars(
            select(ReconciliationException)
            .where(ReconciliationException.id == exception_id)
            .with_for_update()
        ).one()
        if row.status != ExceptionStatus.OPEN:
            raise ConflictError("A decision is already recorded for this exception.")
        row.status = body.status
        row.resolution = body.resolution.strip()
        row.resolved_at, row.resolved_by = datetime.now(UTC), self._by()
        flush(self.session)
        self._log(
            "decided",
            "reconciliation_exceptions",
            row.id,
            f"Exception {row.code} {body.status.lower()}: {row.resolution}",
            row.property_id,
        )
        commit(self.session)
        return self._reads([row])[0]

    def _reads(self, rows: list[ReconciliationException]) -> list[ExceptionRead]:
        def names(model, ids, attr):  # type: ignore[no-untyped-def]  # noqa: ANN001, ANN202
            ids = {i for i in ids if i}
            if not ids:
                return {}
            return {
                r.id: getattr(r, attr)
                for r in self.session.scalars(select(model).where(model.id.in_(ids)))
            }

        props = names(Property, [r.property_id for r in rows], "name")
        tenants = names(Tenant, [r.tenant_id for r in rows], "name")
        contracts = names(TenantOccupancy, [r.contract_id for r in rows], "reference")
        invoices = (
            {
                i.id: i.invoice_number or i.reference
                for i in self.session.scalars(
                    select(Invoice).where(
                        Invoice.id.in_({r.invoice_id for r in rows if r.invoice_id})
                    )
                )
            }
            if any(r.invoice_id for r in rows)
            else {}
        )
        out = []
        for r in rows:
            read = ExceptionRead.model_validate(r)
            if r.recorded_amount is not None and r.expected_amount is not None:
                read.difference = r.expected_amount - r.recorded_amount
            read.property_name = props.get(r.property_id)
            read.tenant_name = tenants.get(r.tenant_id)
            read.contract_reference = contracts.get(r.contract_id)
            read.invoice_number = invoices.get(r.invoice_id)
            out.append(read)
        return out

    # --- helpers ---------------------------------------------------------------------------

    def _by(self) -> uuid.UUID | None:
        return self.actor.id if self.actor else None

    def _log(
        self,
        action: str,
        entity_type: str,
        entity_id: uuid.UUID | None,
        message: str,
        property_id: uuid.UUID | None = None,
    ) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            property_id=property_id,
            message=message[:500],
        )
