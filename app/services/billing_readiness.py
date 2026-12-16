"""What a property still needs before its invoices can be issued (15 Dec 2026).

Read only. Every check comes from the same rules that block issuing (invoice_tax.py,
issuers.py) and from the saved records; nothing is verified, numbered or filled in here.
Each check names where an administrator fixes it.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.models.company import CompanyProfile, PropertyIssuer, PropertyOwner
from app.models.enums import ContractStatus, SpaceType
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.services.invoice_tax import financial_year, next_number
from app.services.occupancy import business_today


def _check(
    area: str, subject: str, item: str, ok: bool, detail: str, where: str, blocking: bool = True
) -> dict[str, Any]:
    return {
        "area": area,
        "subject": subject,
        "item": item,
        "ok": ok,
        "blocking": blocking,
        "detail": detail,
        "where": where,
    }


def readiness(session: Session, property_id: uuid.UUID) -> dict[str, Any]:
    prop = session.get(Property, property_id)
    if prop is None or prop.archived_at is not None:
        raise NotFoundError("Property not found.")
    checks: list[dict[str, Any]] = []
    year = financial_year(business_today())

    # --- the property ---------------------------------------------------------------------
    own = session.get(CompanyProfile, prop.company_profile_id) if prop.company_profile_id else None
    checks.append(
        _check(
            "PROPERTY",
            prop.name,
            "Company of the property",
            own is not None,
            own.legal_name if own else "No company profile is linked to the property.",
            "Property > Billing Setup",
        )
    )
    confirmed = list(
        session.scalars(
            select(CompanyProfile)
            .join(PropertyIssuer, PropertyIssuer.company_profile_id == CompanyProfile.id)
            .where(PropertyIssuer.property_id == prop.id)
        )
    )
    checks.append(
        _check(
            "PROPERTY",
            prop.name,
            "Permitted issuers confirmed",
            bool(confirmed),
            ", ".join(p.legal_name for p in confirmed)
            if confirmed
            else "No company is confirmed as permitted to invoice for this property yet. "
            "Only an authorised administrator confirms it.",
            "Property > Billing Setup",
        )
    )
    owners = session.scalars(
        select(PropertyOwner.id).where(PropertyOwner.property_id == prop.id)
    ).all()
    checks.append(
        _check(
            "PROPERTY",
            prop.name,
            "Owners recorded",
            bool(owners),
            f"{len(owners)} recorded." if owners else "No owner is recorded (not needed to issue).",
            "Property > Billing Setup",
            blocking=False,
        )
    )

    # --- each company that may issue --------------------------------------------------------
    issuers = {p.id: p for p in confirmed}
    if own is not None:
        issuers[own.id] = own
    for p in issuers.values():
        number = next_number(session, p.gstin, year) if p.gstin else None
        for item, ok, detail, where in (
            (
                "Verified",
                p.verification_status == "VERIFIED",
                "Verified."
                if p.verification_status == "VERIFIED"
                else "Not verified. Check its legal, tax and bank details, then verify it.",
                "Company Profiles",
            ),
            ("GSTIN", bool(p.gstin), p.gstin or "Missing.", "Company Profiles"),
            (
                "Registered address",
                bool(p.registered_address),
                "Recorded." if p.registered_address else "Missing.",
                "Company Profiles",
            ),
            (
                "SAC codes",
                bool(p.lease_sac_code and p.maintenance_sac_code),
                "Recorded."
                if p.lease_sac_code and p.maintenance_sac_code
                else "The lease and maintenance SAC codes are needed.",
                "Company Profiles",
            ),
            (
                "Signature",
                bool(p.signature_path),
                "Uploaded."
                if p.signature_path
                else "No signature: an invoice is not issued without it.",
                "Company Profiles",
            ),
            (
                f"Invoice numbers for {year}",
                number is not None,
                f"Next number {number}."
                if number is not None
                else "Not set up. An administrator enters the next number from the company's "
                "own records; it is never assumed.",
                "Company Profiles",
            ),
        ):
            checks.append(_check("ISSUER", p.legal_name, item, ok, detail, where))

    # --- contracts, their spaces and tenants ------------------------------------------------
    contracts = list(
        session.scalars(
            select(TenantOccupancy)
            .where(
                TenantOccupancy.property_id == prop.id,
                TenantOccupancy.status != ContractStatus.CANCELLED,
            )
            .order_by(TenantOccupancy.reference)
        )
    )
    floors = list(
        session.scalars(
            select(Space)
            .where(
                Space.property_id == prop.id,
                Space.space_type == SpaceType.FLOOR,
                Space.archived_at.is_(None),
            )
            .order_by(Space.code)
        )
    )
    held = {c.space_id for c in contracts if c.status == ContractStatus.ACTIVE}
    for f in floors:
        checks.append(
            _check(
                "SPACE",
                f.name,
                "Default issuer",
                f.default_issuer_id is not None,
                "Set."
                if f.default_issuer_id
                else "Not set: the property's company issues (set one only if another company "
                "should).",
                "Property > Billing Setup",
                blocking=False,
            )
        )
        checks.append(
            _check(
                "SPACE",
                f.name,
                "Let under an active contract",
                f.id in held,
                "Yes." if f.id in held else "No active contract for this floor.",
                "Contracts",
                blocking=False,
            )
        )
    if not contracts:
        checks.append(
            _check(
                "CONTRACT",
                prop.name,
                "Contracts",
                False,
                "No contract at this property: monthly invoices come only from active "
                "contracts. Add each lease with its agreed terms.",
                "Contracts",
            )
        )
    tenants = {
        t.id: t
        for t in session.scalars(
            select(Tenant).where(Tenant.id.in_({c.tenant_id for c in contracts}))
        )
    }
    for c in contracts:
        name = f"{c.reference} ({tenants[c.tenant_id].name})"
        for item, ok, detail, blocking in (
            ("Active", c.status == ContractStatus.ACTIVE, c.status.title(), True),
            ("Space", c.space_id is not None, "Set." if c.space_id else "Whole property.", False),
            (
                "Monthly rent",
                bool(c.monthly_rent),
                str(c.monthly_rent) if c.monthly_rent else "Missing.",
                True,
            ),
            (
                "Maintenance",
                c.maintenance_charge is not None,
                str(c.maintenance_charge) if c.maintenance_charge is not None else "Not stated.",
                False,
            ),
            (
                "GST",
                c.gst_treatment is not None,
                f"{c.gst_treatment.title()} {c.gst_rate or ''}%".strip()
                if c.gst_treatment
                else "Not stated: drafts would carry no GST.",
                True,
            ),
            (
                "Due day",
                c.payment_due_day is not None,
                f"Day {c.payment_due_day}." if c.payment_due_day else "Not stated.",
                False,
            ),
            (
                "Deposit",
                c.security_deposit is not None,
                str(c.security_deposit) if c.security_deposit is not None else "Not stated.",
                False,
            ),
        ):
            checks.append(_check("CONTRACT", name, item, ok, detail, "Contracts", blocking))
    for t in tenants.values():
        company = (t.entity_type or ("COMPANY" if t.company_name else None)) == "COMPANY"
        label = t.company_name or t.name
        for item, ok, detail, blocking in (
            (
                "Registered address",
                bool(t.registered_address),
                "Recorded." if t.registered_address else "Missing: needed on a tax invoice.",
                True,
            ),
            (
                "Billing address",
                bool(t.billing_address),
                "Recorded." if t.billing_address else "Not recorded.",
                False,
            ),
            (
                "GSTIN",
                bool(t.gstin) or not company,
                t.gstin or ("Missing." if company else "Not needed for a person."),
                False,
            ),
            ("Email", bool(t.email), "Recorded." if t.email else "Missing.", False),
            (
                "Verified",
                t.verification_status == "VERIFIED",
                (t.verification_status or "UNVERIFIED").title(),
                False,
            ),
        ):
            checks.append(_check("TENANT", label, item, ok, detail, "Tenant details", blocking))

    blocking = [c for c in checks if c["blocking"] and not c["ok"]]
    return {
        "property_id": prop.id,
        "property": prop.name,
        "financial_year": year,
        "ready": not blocking,
        "blocking_count": len(blocking),
        "checks": checks,
    }
