"""Invoice issuers, property owners and internal allocations (owner request of 14 Dec 2026).

* Owners: who owns a property and how much (property_owners). Kept apart from who
  invoices; Sigmanix Ventures owning 100% gives it no say over another issuer's invoice.
* Issuers: the companies allowed to invoice for a property (property_issuers). The
  property's own company is always one of them. A space may name a default issuer, and an
  invoice may name its own; both must be allowed for its property. Only a VERIFIED
  profile issues an invoice: an admin marks it verified once its legal, tax and bank
  details are checked. The issuer is copied into the invoice when it is issued, so a later
  change of mapping never changes an issued invoice.
* Internal allocations: a space's amount may be shared among participants (Madhu, Shiva
  Juluri) from a date; the shares add up to 100%. When an invoice for the space is issued,
  its taxable amount is shared out the same way (invoice_allocations). The customer's
  invoice is one invoice for the full amount; an allocation is never an invoice and is
  never owed by the customer. How it is settled or taxed is for the accountant.

Nothing here invents a legal name, GSTIN or share: every value comes from an admin.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.company import (
    CompanyProfile,
    PropertyIssuer,
    PropertyOwner,
    SpaceAllocation,
)
from app.models.invoice import Invoice, InvoiceAllocation
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import TenantOccupancy
from app.models.user import AppUser
from app.services.base import commit, flush, log_activity

HUNDRED = Decimal("100")
CENT = Decimal("0.01")


def _profile(session: Session, profile_id: uuid.UUID) -> CompanyProfile:
    profile = session.get(CompanyProfile, profile_id)
    if profile is None:
        raise NotFoundError("Company profile not found.")
    return profile


def _property(session: Session, property_id: uuid.UUID, lock: bool = False) -> Property:
    statement = select(Property).where(Property.id == property_id)
    if lock:
        statement = statement.with_for_update()
    prop = session.scalar(statement)
    if prop is None:
        raise NotFoundError("Property not found.")
    return prop


def permitted_ids(session: Session, property_id: uuid.UUID) -> set[uuid.UUID]:
    """The companies allowed to invoice for the property: its own company always."""
    ids = set(
        session.scalars(
            select(PropertyIssuer.company_profile_id).where(
                PropertyIssuer.property_id == property_id
            )
        )
    )
    own = session.scalar(select(Property.company_profile_id).where(Property.id == property_id))
    if own is not None:
        ids.add(own)
    return ids


def issuer_problems(
    session: Session, profile: CompanyProfile | None, property_id: uuid.UUID | None
) -> list[str]:
    """Why this profile may not issue an invoice for the property; empty when it may."""
    if profile is None:
        return []
    out = []
    if profile.verification_status != "VERIFIED":
        out.append(
            f"{profile.legal_name} is not verified to issue invoices yet. Check its legal, "
            "tax and bank details, then mark it verified (Company Profiles)."
        )
    if property_id is not None and profile.id not in permitted_ids(session, property_id):
        name = session.scalar(select(Property.name).where(Property.id == property_id))
        out.append(f"{profile.legal_name} is not allowed to invoice for {name}.")
    return out


class IssuerService:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    def _log(self, action: str, entity_type: str, entity_id: uuid.UUID, message: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            property_id=None,
            message=message[:500],
        )

    # --- verification ------------------------------------------------------------------------

    def verify(self, profile_id: uuid.UUID, verified: bool, note: str | None) -> CompanyProfile:
        profile = self.session.scalar(
            select(CompanyProfile).where(CompanyProfile.id == profile_id).with_for_update()
        )
        if profile is None:
            raise NotFoundError("Company profile not found.")
        note = (note or "").strip() or None
        if verified:
            missing = [
                label
                for value, label in (
                    (profile.legal_name, "legal name"),
                    (profile.registered_address, "registered address"),
                    (profile.pan, "PAN"),
                )
                if not value
            ]
            if missing:
                raise BadRequestError("Before it is verified, add its " + ", ".join(missing) + ".")
            profile.verification_status = "VERIFIED"
            profile.verified_at = datetime.now(UTC)
            profile.verified_by = self.actor.id
        else:
            if note is None:
                raise BadRequestError("Say why it is no longer verified.")
            profile.verification_status = "UNVERIFIED"
            profile.verified_at = None
            profile.verified_by = None
        profile.verification_note = note
        self._log(
            "verified" if verified else "unverified",
            "company_profiles",
            profile.id,
            f'Company profile "{profile.legal_name}" marked '
            + ("verified to issue invoices" if verified else f"not verified: {note}")
            + ".",
        )
        commit(self.session)
        return profile

    # --- owners and issuers of a property -------------------------------------------------------

    def owners(self, property_id: uuid.UUID) -> list[tuple[PropertyOwner, CompanyProfile]]:
        _property(self.session, property_id)
        return list(
            self.session.execute(
                select(PropertyOwner, CompanyProfile)
                .join(CompanyProfile, CompanyProfile.id == PropertyOwner.company_profile_id)
                .where(PropertyOwner.property_id == property_id)
                .order_by(PropertyOwner.share_percent.desc(), CompanyProfile.legal_name)
            ).tuples()
        )

    def set_owners(self, property_id: uuid.UUID, shares: list[dict[str, Any]]) -> None:
        prop = _property(self.session, property_id, lock=True)
        ids = [s["company_profile_id"] for s in shares]
        if len(set(ids)) != len(ids):
            raise BadRequestError("Name each owner once.")
        total = sum((Decimal(str(s["share_percent"])) for s in shares), Decimal(0))
        if total > HUNDRED:
            raise BadRequestError(f"The owners' shares add up to {total}%: at most 100%.")
        for profile_id in ids:
            _profile(self.session, profile_id)
        self.session.execute(delete(PropertyOwner).where(PropertyOwner.property_id == prop.id))
        for s in shares:
            self.session.add(
                PropertyOwner(
                    property_id=prop.id,
                    company_profile_id=s["company_profile_id"],
                    share_percent=Decimal(str(s["share_percent"])),
                )
            )
        names = dict(
            self.session.execute(
                select(CompanyProfile.id, CompanyProfile.legal_name).where(
                    CompanyProfile.id.in_(ids)
                )
            ).all()
        )
        self._log(
            "owners_set",
            "properties",
            prop.id,
            f'Owners of "{prop.name}": '
            + (
                ", ".join(
                    f"{names[i]} {s['share_percent']}%" for i, s in zip(ids, shares, strict=True)
                )
                or "none"
            )
            + ".",
        )
        commit(self.session)

    def issuers(self, property_id: uuid.UUID) -> list[CompanyProfile]:
        _property(self.session, property_id)
        ids = permitted_ids(self.session, property_id)
        return list(
            self.session.scalars(
                select(CompanyProfile)
                .where(CompanyProfile.id.in_(ids))
                .order_by(CompanyProfile.legal_name)
            )
        )

    def set_issuers(
        self, property_id: uuid.UUID, profile_ids: list[uuid.UUID]
    ) -> list[CompanyProfile]:
        prop = _property(self.session, property_id, lock=True)
        wanted = set(profile_ids)
        if prop.company_profile_id is not None:
            wanted.add(prop.company_profile_id)  # the property's own company always invoices
        for profile_id in wanted:
            _profile(self.session, profile_id)
        removed = permitted_ids(self.session, prop.id) - wanted
        if removed:
            in_use = self.session.scalar(
                select(func.count())
                .select_from(Space)
                .where(Space.property_id == prop.id, Space.default_issuer_id.in_(removed))
            )
            if in_use:
                raise ConflictError(
                    f"{in_use} space(s) of this property use a company being removed as their "
                    "default issuer. Change those spaces first."
                )
        self.session.execute(delete(PropertyIssuer).where(PropertyIssuer.property_id == prop.id))
        for profile_id in sorted(wanted):
            self.session.add(PropertyIssuer(property_id=prop.id, company_profile_id=profile_id))
        flush(self.session)
        result = self.issuers(prop.id)
        self._log(
            "issuers_set",
            "properties",
            prop.id,
            f'Companies that may invoice for "{prop.name}": '
            + ", ".join(p.legal_name for p in result)
            + ".",
        )
        commit(self.session)
        return result

    def set_space_issuer(self, space_id: uuid.UUID, profile_id: uuid.UUID | None) -> Space:
        space = self.session.scalar(select(Space).where(Space.id == space_id).with_for_update())
        if space is None:
            raise NotFoundError("Space not found.")
        if profile_id is not None and profile_id not in permitted_ids(
            self.session, space.property_id
        ):
            raise ConflictError(
                "That company is not allowed to invoice for this property. Add it to the "
                "property's invoicing companies first."
            )
        space.default_issuer_id = profile_id
        name = (
            self.session.scalar(
                select(CompanyProfile.legal_name).where(CompanyProfile.id == profile_id)
            )
            if profile_id
            else None
        )
        self._log(
            "issuer_set",
            "spaces",
            space.id,
            f'Space "{space.name}": default issuer '
            + (f"{name}." if name else "cleared (the property's company)."),
        )
        commit(self.session)
        return space

    # --- internal allocations --------------------------------------------------------------------

    def allocation_rules(self, space_id: uuid.UUID) -> list[tuple[SpaceAllocation, str]]:
        if self.session.get(Space, space_id) is None:
            raise NotFoundError("Space not found.")
        return list(
            self.session.execute(
                select(SpaceAllocation, CompanyProfile.legal_name)
                .join(CompanyProfile, CompanyProfile.id == SpaceAllocation.participant_id)
                .where(SpaceAllocation.space_id == space_id)
                .order_by(SpaceAllocation.effective_from.desc(), CompanyProfile.legal_name)
            ).tuples()
        )

    def set_allocation(
        self, space_id: uuid.UUID, effective_from: date, shares: list[dict[str, Any]]
    ) -> None:
        """From ``effective_from``, the space's amount is shared as given (adding up to
        100%), or not at all when ``shares`` is empty. Earlier shares end the day before;
        later ones are refused, so history is never rewritten."""
        space = self.session.scalar(select(Space).where(Space.id == space_id).with_for_update())
        if space is None:
            raise NotFoundError("Space not found.")
        ids = [s["participant_id"] for s in shares]
        if len(set(ids)) != len(ids):
            raise BadRequestError("Name each participant once.")
        total = sum((Decimal(str(s["share_percent"])) for s in shares), Decimal(0))
        if shares and total != HUNDRED:
            raise BadRequestError(f"The shares add up to {total}%: they must add up to 100%.")
        for profile_id in ids:
            _profile(self.session, profile_id)
        later = self.session.scalar(
            select(func.count())
            .select_from(SpaceAllocation)
            .where(
                SpaceAllocation.space_id == space.id,
                SpaceAllocation.effective_from >= effective_from,
            )
        )
        if later:
            raise ConflictError(
                "Shares already start on or after that date. Choose a later date, so "
                "earlier shares stay as they were."
            )
        for rule in self.session.scalars(
            select(SpaceAllocation).where(
                SpaceAllocation.space_id == space.id,
                or_(
                    SpaceAllocation.effective_to.is_(None),
                    SpaceAllocation.effective_to >= effective_from,
                ),
            )
        ):
            rule.effective_to = effective_from - timedelta(days=1)
        for s in shares:
            self.session.add(
                SpaceAllocation(
                    space_id=space.id,
                    participant_id=s["participant_id"],
                    share_percent=Decimal(str(s["share_percent"])),
                    effective_from=effective_from,
                    created_by=self.actor.id,
                )
            )
        names = dict(
            self.session.execute(
                select(CompanyProfile.id, CompanyProfile.legal_name).where(
                    CompanyProfile.id.in_(ids)
                )
            ).all()
        )
        self._log(
            "allocation_set",
            "spaces",
            space.id,
            f'Space "{space.name}" from {effective_from:%d %b %Y}: '
            + (
                ", ".join(
                    f"{names[i]} {s['share_percent']}%" for i, s in zip(ids, shares, strict=True)
                )
                if shares
                else "no internal allocation"
            )
            + ".",
        )
        commit(self.session)


def rules_on(
    session: Session, space_ids: list[uuid.UUID], day: date
) -> dict[uuid.UUID, list[SpaceAllocation]]:
    """Each space's shares in force on ``day``."""
    out: dict[uuid.UUID, list[SpaceAllocation]] = defaultdict(list)
    for rule in session.scalars(
        select(SpaceAllocation).where(
            SpaceAllocation.space_id.in_(space_ids),
            SpaceAllocation.effective_from <= day,
            or_(SpaceAllocation.effective_to.is_(None), SpaceAllocation.effective_to >= day),
        )
    ):
        out[rule.space_id].append(rule)
    return out


def invoice_spaces(session: Session, invoice: Invoice) -> list[uuid.UUID]:
    """The spaces an invoice is for: its contract's (every seat of a group) or booking's."""
    if invoice.contract_id is not None:
        contract = session.get(TenantOccupancy, invoice.contract_id)
        if contract is None:
            return []
        if contract.group_id is not None:
            return [
                s
                for s in session.scalars(
                    select(TenantOccupancy.space_id).where(
                        TenantOccupancy.group_id == contract.group_id
                    )
                )
                if s
            ]
        return [contract.space_id] if contract.space_id else []
    from app.models.booking import Booking

    if invoice.booking_id is not None:
        space = session.scalar(select(Booking.space_id).where(Booking.id == invoice.booking_id))
        return [space] if space else []
    return []


def allocation_problems(session: Session, invoice: Invoice) -> list[str]:
    """A several-seat invoice is shared out only when every seat is shared the same way."""
    spaces = invoice_spaces(session, invoice)
    if len(spaces) < 2:
        return []
    day = invoice.period_start or invoice.invoice_date
    rules = rules_on(session, spaces, day)
    shapes = {
        tuple(sorted((r.participant_id, r.share_percent) for r in rules.get(s, []))) for s in spaces
    }
    if len(shapes) > 1:
        return [
            "The seats of this contract are shared among participants in different ways. "
            "Give every seat the same internal allocation first."
        ]
    return []


def allocate(session: Session, invoice: Invoice, taxable: Decimal) -> list[InvoiceAllocation]:
    """At issue: share the invoice's taxable amount as its space is shared on the first day
    billed. The last share takes the rounding, so the shares add up exactly."""
    spaces = invoice_spaces(session, invoice)
    if not spaces:
        return []
    day = invoice.period_start or invoice.invoice_date
    rules = rules_on(session, spaces, day).get(spaces[0], [])
    if not rules:
        return []
    names = dict(
        session.execute(
            select(CompanyProfile.id, CompanyProfile.legal_name).where(
                CompanyProfile.id.in_([r.participant_id for r in rules])
            )
        ).all()
    )
    rules = sorted(rules, key=lambda r: names[r.participant_id])
    out = []
    given = Decimal(0)
    for i, rule in enumerate(rules):
        amount = (
            taxable - given
            if i == len(rules) - 1
            else (taxable * rule.share_percent / HUNDRED).quantize(CENT, ROUND_HALF_UP)
        )
        given += amount
        row = InvoiceAllocation(
            invoice_id=invoice.id,
            space_id=spaces[0],
            participant_id=rule.participant_id,
            participant_name=names[rule.participant_id],
            share_percent=rule.share_percent,
            base_amount=taxable,
            amount=amount,
        )
        session.add(row)
        out.append(row)
    return out
