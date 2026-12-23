"""Property-first views for My Accounts (24 Dec 2026).

* Properties with the number of companies (tenants with a contract or a booking there) and
  contracts, for Contracts & Agreements and Tenant Accounts.
* A property's tenants with their contacts, spaces, contract and agreement status. A tenant
  is listed whatever its agreement status: a pending or missing agreement is shown, never a
  reason to hide an operating tenant. Only operational tenant records are used; CRM leads
  are not listed (a lead appears only once converted into a tenant).
* Which billing entities are linked to which property: owner, permitted issuer, default
  issuer of spaces. Read from property_issuers, property_owners and spaces; changed only
  through the existing issuer endpoints.
* Payments per property and per payer. A payment belongs to a property through its contract
  or through the invoices it is allocated to (as the payments list filters them); one with
  neither is "not linked to a property", so no payment is left out.

Read only. Nothing here changes a record."""

from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import NotFoundError
from app.models.account import Account
from app.models.booking import Booking
from app.models.company import CompanyProfile, PropertyIssuer, PropertyOwner
from app.models.enums import PaymentPurpose, PaymentStatus
from app.models.invoice import Invoice, Payment, PaymentAllocation
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.contract import ContractRead
from app.schemas.property_directory import (
    DirectoryProperty,
    DirectoryTenant,
    EntityLink,
    Occupancy,
    PaymentPayer,
    PaymentPlace,
)
from app.services.contracts import ContractService
from app.services.occupancy import business_today

ZERO = Decimal(0)
NOT_LINKED = "Not linked to a property"


def _matches(term: str | None, *values: str | None) -> bool:
    if not term:
        return True
    term = term.strip().lower()
    return any(term in (v or "").lower() for v in values)


def occupancy_of(contracts: list[ContractRead]) -> Occupancy:
    today = business_today()
    if not contracts:
        return "BOOKING_ONLY"
    active = [c for c in contracts if c.status == "ACTIVE"]
    if any(c.start_date <= today for c in active):
        return "OCCUPYING"
    if active:
        return "UPCOMING"
    if any(c.status == "PENDING" for c in contracts):
        return "PENDING"
    return "ENDED"


class PropertyDirectory:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- properties and tenants -----------------------------------------------------------

    def properties(self, search: str | None = None) -> list[DirectoryProperty]:
        props = [
            p
            for p in self.session.scalars(select(Property).order_by(Property.name))
            if _matches(search, p.name, p.code, p.city)
        ]
        today = business_today()
        tenants: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        contracts: dict[uuid.UUID, int] = defaultdict(int)
        active: dict[uuid.UUID, int] = defaultdict(int)
        for prop_id, tenant_id, status, end in self.session.execute(
            select(
                TenantOccupancy.property_id,
                TenantOccupancy.tenant_id,
                TenantOccupancy.status,
                TenantOccupancy.end_date,
            )
        ):
            tenants[prop_id].add(tenant_id)
            contracts[prop_id] += 1
            if status == "ACTIVE" and (end is None or end >= today):
                active[prop_id] += 1
        for prop_id, tenant_id in self.session.execute(
            select(Booking.property_id, Booking.tenant_id).where(Booking.tenant_id.is_not(None))
        ):
            tenants[prop_id].add(tenant_id)
        return [
            DirectoryProperty(
                property_id=p.id,
                name=p.name,
                code=p.code,
                city=p.city,
                status=p.status,
                companies=len(tenants[p.id]),
                contracts=contracts[p.id],
                active_contracts=active[p.id],
            )
            for p in props
        ]

    def tenants(
        self,
        property_id: uuid.UUID,
        *,
        search: str | None = None,
        occupancy: str | None = None,
    ) -> list[DirectoryTenant]:
        if self.session.get(Property, property_id) is None:
            raise NotFoundError("Property not found.")
        rows = list(
            self.session.scalars(
                select(TenantOccupancy)
                .where(TenantOccupancy.property_id == property_id)
                .order_by(TenantOccupancy.start_date.desc(), TenantOccupancy.id)
            )
        )
        by_tenant: dict[uuid.UUID, list[ContractRead]] = defaultdict(list)
        for read in ContractService(self.session, self.actor).to_read(rows):
            by_tenant[read.tenant_id].append(read)
        bookings = dict(
            self.session.execute(
                select(Booking.tenant_id, func.count())
                .where(Booking.property_id == property_id, Booking.tenant_id.is_not(None))
                .group_by(Booking.tenant_id)
            )
            .tuples()
            .all()
        )
        ids = set(by_tenant) | set(bookings)
        people = {t.id: t for t in self.session.scalars(select(Tenant).where(Tenant.id.in_(ids)))}
        accounts = dict(
            self.session.execute(
                select(Account.tenant_id, Account.id).where(Account.tenant_id.in_(ids))
            )
            .tuples()
            .all()
        )
        out: list[DirectoryTenant] = []
        for tenant_id in ids:
            t = people.get(tenant_id)
            if t is None:
                continue
            contracts = by_tenant.get(tenant_id, [])
            current = [c for c in contracts if c.status in ("ACTIVE", "PENDING")] or contracts
            spaces: list[str] = []
            for c in current:
                for name in c.group_spaces or [c.space_name or "Whole property"]:
                    if name not in spaces:
                        spaces.append(name)
            state = occupancy_of(contracts)
            if occupancy and state != occupancy:
                continue
            if not _matches(search, t.name, t.company_name, t.email, t.phone, t.signatory_name):
                continue
            out.append(
                DirectoryTenant(
                    tenant_id=t.id,
                    name=t.name,
                    company_name=t.company_name,
                    entity_type=t.entity_type,
                    contact_person=t.signatory_name,
                    email=t.email,
                    phone=t.phone,
                    spaces=spaces,
                    contracts=len(contracts),
                    contract_statuses=sorted({c.status for c in contracts}),
                    agreement_status=contracts[0].agreement_status if contracts else None,
                    occupancy=state,
                    bookings=bookings.get(tenant_id, 0),
                    account_id=accounts.get(tenant_id),
                )
            )
        return sorted(out, key=lambda r: (r.company_name or r.name).lower())

    # --- billing entities and properties ---------------------------------------------------

    def entity_links(self) -> list[EntityLink]:
        props = {p.id: p for p in self.session.scalars(select(Property))}
        profiles = {p.id: p for p in self.session.scalars(select(CompanyProfile))}
        keys: set[tuple[uuid.UUID, uuid.UUID]] = set()
        owners = {(p.id, p.company_profile_id) for p in props.values() if p.company_profile_id}
        keys |= owners
        shares = {
            (o.property_id, o.company_profile_id): o.share_percent
            for o in self.session.scalars(select(PropertyOwner))
        }
        keys |= set(shares)
        issuers = {
            (i.property_id, i.company_profile_id)
            for i in self.session.scalars(select(PropertyIssuer))
        }
        keys |= issuers
        defaults = {
            (prop_id, profile_id): n
            for prop_id, profile_id, n in self.session.execute(
                select(Space.property_id, Space.default_issuer_id, func.count())
                .where(Space.default_issuer_id.is_not(None))
                .group_by(Space.property_id, Space.default_issuer_id)
            )
        }
        keys |= set(defaults)
        rows = [
            EntityLink(
                property_id=prop_id,
                property_name=props[prop_id].name,
                property_code=props[prop_id].code,
                company_profile_id=profile_id,
                legal_name=profiles[profile_id].legal_name,
                owner=(prop_id, profile_id) in owners,
                owner_share=shares.get((prop_id, profile_id)),
                issuer=(prop_id, profile_id) in issuers,
                default_spaces=defaults.get((prop_id, profile_id), 0),
            )
            for prop_id, profile_id in keys
            if prop_id in props and profile_id in profiles
        ]
        return sorted(rows, key=lambda r: (r.property_name.lower(), r.legal_name.lower()))

    # --- payments ---------------------------------------------------------------------------

    def _payment_properties(self) -> dict[uuid.UUID, set[uuid.UUID]]:
        """Each payment's properties: its contract's, and those of the invoices it pays."""
        places: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
        for payment_id, prop_id in self.session.execute(
            select(Payment.id, TenantOccupancy.property_id).join(
                TenantOccupancy, TenantOccupancy.id == Payment.contract_id
            )
        ):
            places[payment_id].add(prop_id)
        place = func.coalesce(TenantOccupancy.property_id, Booking.property_id)
        for payment_id, prop_id in self.session.execute(
            select(PaymentAllocation.payment_id, place)
            .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
            .outerjoin(TenantOccupancy, TenantOccupancy.id == Invoice.contract_id)
            .outerjoin(Booking, Booking.id == Invoice.booking_id)
            .where(PaymentAllocation.removed_at.is_(None), place.is_not(None))
        ):
            places[payment_id].add(prop_id)
        return places

    def _payments(self) -> list[tuple[Payment, uuid.UUID, Decimal]]:
        """Every payment with its tenant and what is allocated of it."""
        used = dict(
            self.session.execute(
                select(PaymentAllocation.payment_id, func.sum(PaymentAllocation.amount))
                .where(PaymentAllocation.removed_at.is_(None))
                .group_by(PaymentAllocation.payment_id)
            )
            .tuples()
            .all()
        )
        return [
            (payment, tenant_id, used.get(payment.id) or ZERO)
            for payment, tenant_id in self.session.execute(
                select(Payment, Account.tenant_id).join(Account, Account.id == Payment.account_id)
            ).tuples()
        ]

    def payment_places(self) -> list[PaymentPlace]:
        places = self._payment_properties()
        count: dict[uuid.UUID | None, int] = defaultdict(int)
        payers: dict[uuid.UUID | None, set[uuid.UUID]] = defaultdict(set)
        received: dict[uuid.UUID | None, Decimal] = defaultdict(lambda: ZERO)
        for payment, tenant_id, _ in self._payments():
            for prop_id in places.get(payment.id) or {None}:
                count[prop_id] += 1
                payers[prop_id].add(tenant_id)
                if payment.status == PaymentStatus.VERIFIED:
                    received[prop_id] += payment.amount
        rows = [
            PaymentPlace(
                property_id=p.id,
                name=p.name,
                code=p.code,
                payments=count[p.id],
                tenants=len(payers[p.id]),
                received=received[p.id],
            )
            for p in self.session.scalars(select(Property).order_by(Property.name))
        ]
        if count[None]:
            rows.append(
                PaymentPlace(
                    property_id=None,
                    name=NOT_LINKED,
                    code=None,
                    payments=count[None],
                    tenants=len(payers[None]),
                    received=received[None],
                )
            )
        return rows

    def payment_payers(
        self, property_id: uuid.UUID | None, search: str | None = None
    ) -> list[PaymentPayer]:
        """property_id None: payers of payments not linked to any property."""
        if property_id is not None and self.session.get(Property, property_id) is None:
            raise NotFoundError("Property not found.")
        places = self._payment_properties()
        totals: dict[uuid.UUID, dict] = {}
        for payment, tenant_id, used in self._payments():
            mine = places.get(payment.id) or set()
            if (property_id is None and mine) or (
                property_id is not None and property_id not in mine
            ):
                continue
            row = totals.setdefault(
                tenant_id,
                {
                    "payments": 0,
                    "received": ZERO,
                    "awaiting": ZERO,
                    "unallocated": ZERO,
                    "last": None,
                },
            )
            row["payments"] += 1
            if payment.status == PaymentStatus.VERIFIED:
                row["received"] += payment.amount
            elif payment.status == PaymentStatus.RECORDED:
                row["awaiting"] += payment.amount
            # As each payment shows it: a security deposit is held, never "not allocated".
            if (
                payment.status in (PaymentStatus.RECORDED, PaymentStatus.VERIFIED)
                and payment.purpose != PaymentPurpose.SECURITY_DEPOSIT
            ):
                row["unallocated"] += max(payment.amount - used, ZERO)
            if row["last"] is None or payment.paid_on > row["last"]:
                row["last"] = payment.paid_on
        people = {
            t.id: t for t in self.session.scalars(select(Tenant).where(Tenant.id.in_(set(totals))))
        }
        out = [
            PaymentPayer(
                tenant_id=t.id,
                name=t.name,
                company_name=t.company_name,
                email=t.email,
                phone=t.phone,
                payments=v["payments"],
                received=v["received"],
                awaiting=v["awaiting"],
                unallocated=v["unallocated"],
                last_paid_on=v["last"],
            )
            for tenant_id, v in totals.items()
            if (t := people.get(tenant_id)) is not None
            and _matches(search, t.name, t.company_name, t.email, t.phone)
        ]
        return sorted(out, key=lambda r: (r.company_name or r.name).lower())
