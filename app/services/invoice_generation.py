"""Generate an invoice from a contract (22 Dec 2026): the admin's manual invoice.

The admin picks a contract, a fee (rent, maintenance or the approved additional charges), a
billing period and the company that issues it. The amounts are worked out exactly as the
automatic monthly drafts work them out (invoice_drafts.plan_draft: the agreed rent with its
recorded escalation, the agreed maintenance, the contract's GST), and the same key stops a
period's fee being drafted twice, by hand or automatically. Additional charges are the
contract's reviewed expenses not invoiced yet, never an amount made up here.

``preview`` saves nothing. ``create`` saves a DRAFT; issuing it is still the admin's
separate approval (InvoiceService.issue), and nothing here issues or emails an invoice.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError, NotFoundError
from app.models.company import CompanyProfile
from app.models.enums import ChargeCategory, ContractStatus, InvoiceStatus
from app.models.invoice import Invoice, InvoiceLine
from app.models.property import Property
from app.models.reimbursement import ReimbursementExpense
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.invoice import (
    GeneratedLine,
    InvoiceGenerate,
    InvoicePreview,
    InvoiceRead,
    IssuerChoice,
    IssuerDetails,
)
from app.services.base import commit, flush
from app.services.invoice_drafts import (
    LEASE,
    MAINTENANCE,
    ContractPeriod,
    DraftPlan,
    Kind,
    account_of,
    contract_period,
    open_account,
    plan_draft,
    save_plan,
)
from app.services.invoice_pdf import _words, details_for, resolve_issuer
from app.services.invoice_tax import contract_gst, invoice_totals
from app.services.invoices import InvoiceService, issue_blockers, open_expenses
from app.services.issuers import permitted_ids
from app.services.occupancy import business_today

KINDS: dict[str, Kind] = {"RENT": LEASE, "MAINTENANCE": MAINTENANCE}
STATUS_WORD = {
    InvoiceStatus.DRAFT: "a draft",
    InvoiceStatus.ISSUED: "issued",
    InvoiceStatus.CANCELLED: "cancelled",
}


@dataclass
class _Work:
    contract: TenantOccupancy
    tenant: Tenant
    prop: Property
    invoice_date: date
    period: ContractPeriod | None = None
    plan: DraftPlan | None = None
    lines: list[GeneratedLine] = field(default_factory=list)
    expense_ids: list[uuid.UUID | None] = field(default_factory=list)
    period_start: date | None = None
    period_end: date | None = None
    issuer: CompanyProfile | None = None
    allowed: list[CompanyProfile] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    blocked: str | None = None
    existing: str | None = None
    gst: tuple[str | None, Decimal | None] = (None, None)


class InvoiceGeneration:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- working it out ------------------------------------------------------------------

    def _work(self, body: InvoiceGenerate, *, lock: bool = False) -> _Work:
        contract = self.session.get(TenantOccupancy, body.contract_id)
        if contract is None:
            raise NotFoundError("Contract not found.")
        tenant = self.session.get(Tenant, contract.tenant_id)
        prop = self.session.get(Property, contract.property_id)
        assert tenant is not None and prop is not None  # both required by the schema
        work = _Work(contract, tenant, prop, body.invoice_date or business_today())
        self._issuer(work, body.issuer_profile_id)
        if contract.status != ContractStatus.ACTIVE:
            work.blocked = (
                f"Contract {contract.reference} is {contract.status.lower()}: only an active "
                "contract is invoiced."
            )
            return work
        if body.category == "ADDITIONAL":
            self._additional(work)
            return work
        kind = KINDS[body.category]
        on = body.period_on or business_today()
        key = contract.group_id or contract.id
        period = contract_period(self.session, key, on, lock=lock)
        if period is None or contract.id not in {m.id for m in period.members}:
            ends = f" to {contract.end_date:%d %b %Y}" if contract.end_date else " (ongoing)"
            work.blocked = (
                f"Contract {contract.reference} does not run on {on:%d %b %Y}: it runs from "
                f"{contract.start_date:%d %b %Y}{ends}."
            )
            return work
        work.period, work.period_start, work.period_end = period, period.start, period.end
        made = self.session.scalar(select(Invoice).where(Invoice.auto_key == period.auto_key(kind)))
        if made is not None:
            work.existing = made.reference
            work.blocked = (
                f"{made.reference} is already {STATUS_WORD[InvoiceStatus(made.status)]} for the "
                f"{kind.label}, {period.dates}. A period's fee is invoiced once."
            )
            return work
        plan = plan_draft(self.session, kind, period, account_of(self.session, tenant.id))
        if isinstance(plan, str):
            work.blocked = f"No {kind.label} invoice: {plan}"
            return work
        work.plan, work.gst, work.notes = plan, (plan.gst_treatment, plan.gst_rate), plan.notes
        months = f" x {period.months} months" if period.months > 1 else ""
        for category, description, amount in plan.lines:
            work.lines.append(
                GeneratedLine(
                    category=category,
                    description=description,
                    amount=amount,
                    source=f"Contract {contract.reference}: agreed "
                    f"{'rent' if kind is LEASE else 'maintenance'} {contract.currency} "
                    f"{plan.monthly} a month{months}",
                )
            )
            work.expense_ids.append(None)
        return work

    def _additional(self, work: _Work) -> None:
        """The approved additional charges: reviewed expenses of the contract's seats not yet
        on an invoice. They carry their own tax, so the invoice has no GST of its own."""
        contract = work.contract
        key = contract.group_id or contract.id
        ids = [
            c.id
            for c in self.session.scalars(
                select(TenantOccupancy).where(
                    (TenantOccupancy.group_id == key) | (TenantOccupancy.id == key)
                )
            )
        ]
        found = open_expenses(self.session, ids, contract.currency)
        if not found:
            work.blocked = (
                f"Contract {contract.reference} has no approved additional charges to invoice: "
                "no reviewed expense is waiting. Nothing is made up."
            )
            return
        for item in found:
            work.lines.append(
                GeneratedLine(
                    category=item.category,
                    description=item.description,
                    amount=item.amount,
                    source=item.source,
                )
            )
            work.expense_ids.append(item.expense_id)
        spans = self.session.execute(
            select(ReimbursementExpense.period_start, ReimbursementExpense.period_end).where(
                ReimbursementExpense.id.in_([i for i in work.expense_ids if i])
            )
        ).all()
        work.period_start = min(s for s, _ in spans)
        work.period_end = max(e for _, e in spans)
        work.notes = [
            f"Approved additional charges of contract {contract.reference}: reviewed expenses, "
            "each at its reviewed total (its own tax included), so no GST is added here."
        ]

    def _issuer(self, work: _Work, chosen: uuid.UUID | None) -> None:
        allowed_ids = permitted_ids(self.session, work.prop.id)
        work.allowed = list(
            self.session.scalars(
                select(CompanyProfile)
                .where(CompanyProfile.id.in_(allowed_ids))
                .order_by(CompanyProfile.legal_name)
            )
        )
        if chosen is not None:
            if chosen not in allowed_ids:
                raise ConflictError(
                    f"That company is not allowed to invoice for {work.prop.name}. Choose one "
                    "of its issuers (Billing setup)."
                )
            work.issuer = self.session.get(CompanyProfile, chosen)
            return
        probe = Invoice(contract_id=work.contract.id)
        work.issuer = resolve_issuer(self.session, probe, work.tenant.id)

    def _probe(self, work: _Work) -> Invoice:
        """The invoice as it would be saved, never added to the session."""
        treatment, rate = work.gst
        return Invoice(
            account_id=account_of(self.session, work.tenant.id),
            contract_id=work.contract.id,
            issuer_profile_id=work.issuer.id if work.issuer else None,
            invoice_date=work.invoice_date,
            period_start=work.period_start,
            period_end=work.period_end,
            currency=work.contract.currency,
            gst_treatment=treatment,
            gst_rate=rate,
            status=InvoiceStatus.DRAFT.value,
        )

    # --- the two calls -------------------------------------------------------------------

    def preview(self, body: InvoiceGenerate) -> InvoicePreview:
        work = self._work(body)
        probe = self._probe(work)
        details = details_for(self.session, probe, work.tenant) if work.issuer else None
        treatment, rate = work.gst
        totals = invoice_totals([x.amount for x in work.lines], treatment, rate)
        problems: list[str] = []
        if work.blocked is None:
            problems = issue_blockers(
                self.session,
                probe,
                {x.category.value for x in work.lines},
                work.contract,
                details,
                work.tenant.id,
            )
        if work.blocked is None and not work.lines:
            problems.insert(0, "There is no amount yet: enter it on the draft before issuing.")
        issuer = work.issuer
        place = details.get("place") if details else None
        plan = work.plan
        contract = work.contract
        return InvoicePreview(
            contract_id=contract.id,
            contract_reference=contract.reference,
            contract_status=contract.status,
            contract_start=contract.start_date,
            contract_end=contract.end_date,
            billing_frequency=contract.billing_frequency,
            escalation_percent=contract.escalation_percent,
            escalation_interval_months=contract.escalation_interval_months,
            property_id=work.prop.id,
            property_name=work.prop.name,
            place=place["text"] if place else None,
            tenant_id=work.tenant.id,
            tenant_name=work.tenant.name,
            tenant_company=work.tenant.company_name,
            tenant_address=work.tenant.registered_address,
            tenant_gstin=work.tenant.gstin,
            category=body.category,
            period_start=work.period_start,
            period_end=work.period_end,
            months=work.period.months if work.period else None,
            invoice_date=work.invoice_date,
            due_date=plan.due_date
            if plan and plan.due_date and plan.due_date >= work.invoice_date
            else None,
            currency=contract.currency,
            monthly_amount=plan.monthly if plan else None,
            lines=work.lines,
            gst_treatment=treatment,
            gst_rate=rate,
            taxable=totals.taxable,
            cgst=totals.cgst,
            sgst=totals.sgst,
            round_off=totals.round_off,
            total=totals.total,
            total_in_words=_words(totals.total) if contract.currency == "INR" else None,
            issuer=_issuer_details(issuer) if issuer else None,
            issuers=[
                IssuerChoice(
                    id=p.id, legal_name=p.legal_name, verification_status=p.verification_status
                )
                for p in work.allowed
            ],
            notes=work.notes,
            issue_problems=problems,
            blocked=work.blocked,
            existing_invoice=work.existing,
        )

    def create(self, body: InvoiceGenerate) -> InvoiceRead:
        """Save the previewed invoice as a draft for the admin to check and issue."""
        work = self._work(body, lock=True)
        if work.blocked:
            raise ConflictError(work.blocked)
        issuer_id = work.issuer.id if work.issuer else None
        who = self.actor.email or self.actor.phone or "an administrator"
        if work.plan is not None:
            kind = work.plan.kind
            work.plan.notes.insert(
                0,
                f"Generated by {who} for contract {work.contract.reference}. Check it, then issue.",
            )
            invoice = save_plan(
                self.session,
                self.actor,
                work.plan,
                work.invoice_date,
                f"from contract {work.contract.reference}, {kind.label}, {work.plan.period.dates}",
                issuer_id,
                by_admin=True,
            )
        else:
            invoice = self._save_additional(work, issuer_id, who)
        commit(self.session)
        return InvoiceService(self.session, self.actor).get(invoice.id)

    def _save_additional(self, work: _Work, issuer_id: uuid.UUID | None, who: str) -> Invoice:
        contract = work.contract
        account_id = open_account(
            self.session, self.actor, work.tenant.id, f"contract {contract.reference} is active."
        )
        treatment, rate = contract_gst(None)
        invoice = Invoice(
            account_id=account_id,
            contract_id=contract.id,
            issuer_profile_id=issuer_id,
            generated_by_admin=True,
            invoice_date=work.invoice_date,
            period_start=work.period_start,
            period_end=work.period_end,
            currency=contract.currency,
            gst_treatment=treatment,
            gst_rate=rate,
            notes=" ".join(
                [f"Generated by {who} for contract {contract.reference}. Check it, then issue."]
                + work.notes
            ),
            created_by=self.actor.id,
            updated_by=self.actor.id,
        )
        self.session.add(invoice)
        flush(self.session)
        self.session.refresh(invoice, ["reference"])
        for position, (line, expense_id) in enumerate(
            zip(work.lines, work.expense_ids, strict=True)
        ):
            self.session.add(
                InvoiceLine(
                    invoice_id=invoice.id,
                    category=ChargeCategory.REIMBURSEMENT_FEE.value,
                    description=line.description[:500],
                    amount=line.amount,
                    expense_id=expense_id,
                    sort_order=position,
                )
            )
        flush(self.session)  # an expense already invoiced meanwhile is refused here
        InvoiceService(self.session, self.actor)._log(
            "invoices",
            "created",
            invoice.id,
            f"Invoice {invoice.reference} drafted from contract {contract.reference}: "
            f"approved additional charges.",
        )
        return invoice


def _issuer_details(profile: CompanyProfile) -> IssuerDetails:
    return IssuerDetails(
        id=profile.id,
        legal_name=profile.legal_name,
        entity_type=profile.entity_type,
        verification_status=profile.verification_status,
        gstin=profile.gstin,
        pan=profile.pan,
        registered_address=profile.registered_address,
        phone=profile.phone,
        email=profile.email,
        bank_name=profile.bank_name,
        bank_account_name=profile.bank_account_name,
        bank_account_number=profile.bank_account_number,
        bank_ifsc=profile.bank_ifsc,
        bank_branch=profile.bank_branch,
        upi_id=profile.upi_id,
        signatory_name=profile.signatory_name,
        signatory_designation=profile.signatory_designation,
        lease_sac_code=profile.lease_sac_code,
        maintenance_sac_code=profile.maintenance_sac_code,
        has_logo=profile.logo_path is not None,
        has_signature=profile.signature_path is not None,
    )
