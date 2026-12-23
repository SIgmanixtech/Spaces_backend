"""My Accounts → Spaces & Bookings (23 Dec 2026): read-only views of spaces, bookings and
availability for the property and accounts teams.

Nothing here decides availability on its own: the status of a space now comes from
``space_statuses`` (as on every other screen), and availability over a date range from the
``AllocationEngine`` that bookings and contracts are checked against when they are made. So
a space shown free here is free by the same rules that would accept a booking."""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import BadRequestError
from app.models.activity import ActivityLog
from app.models.agreement import BookingDocument
from app.models.booking import Booking
from app.models.building import Building, Floor
from app.models.enums import (
    BookingStatus,
    ContractStatus,
    InvoiceStatus,
    SpaceOperationalStatus,
    SpaceStatus,
    SpaceType,
)
from app.models.invoice import Invoice
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.repositories.base import text_search
from app.schemas.common import ListQuery
from app.schemas.space_register import (
    AvailabilityRead,
    AvailabilityRow,
    BookingDetail,
    BookingDocumentRow,
    BookingEvent,
    BookingInvoice,
    SpaceRegisterRow,
    SpaceRegisterSummary,
)
from app.services.allocations import AllocationEngine, booking_period
from app.services.base import require
from app.services.bookings import BookingService
from app.services.occupancy import business_today, holds_inventory, is_rentable_unit, space_statuses

MAX_RANGE_DAYS = 366


class SpaceRegister:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- spaces -----------------------------------------------------------------------------

    def _spaces(
        self,
        *,
        property_id: uuid.UUID | None = None,
        building_id: uuid.UUID | None = None,
        floor_id: uuid.UUID | None = None,
        space_type: SpaceType | None = None,
        search: str | None = None,
    ) -> list[Space]:
        """Rentable spaces that are not archived, by property and name."""
        statement = (
            select(Space)
            .join(Property, Property.id == Space.property_id)
            .where(Space.archived_at.is_(None), Property.archived_at.is_(None), is_rentable_unit())
        )
        for column, value in (
            (Space.property_id, property_id),
            (Space.building_id, building_id),
            (Space.floor_id, floor_id),
            (Space.space_type, space_type),
        ):
            if value is not None:
                statement = statement.where(column == value)
        if search:
            statement = statement.where(text_search([Space.name, Space.code], search))
        return list(self.session.scalars(statement.order_by(Property.name, Space.name, Space.id)))

    def spaces(
        self,
        query: ListQuery,
        *,
        property_id: uuid.UUID | None = None,
        building_id: uuid.UUID | None = None,
        floor_id: uuid.UUID | None = None,
        space_type: SpaceType | None = None,
        status: SpaceStatus | None = None,
    ) -> tuple[list[SpaceRegisterRow], int]:
        spaces = self._spaces(
            property_id=property_id,
            building_id=building_id,
            floor_id=floor_id,
            space_type=space_type,
            search=query.search,
        )
        statuses = space_statuses(self.session, spaces)
        if status is not None:
            spaces = [s for s in spaces if statuses[s.id] == status]
        start = (query.page - 1) * query.page_size
        page = spaces[start : start + query.page_size]
        return self._rows(page, statuses), len(spaces)

    def _names(self, model: Any, ids: set[uuid.UUID | None]) -> dict[uuid.UUID, str]:
        wanted = {i for i in ids if i}
        if not wanted:
            return {}
        return dict(
            self.session.execute(select(model.id, model.name).where(model.id.in_(wanted)))
            .tuples()
            .all()
        )

    def _rows(
        self, spaces: Sequence[Space], statuses: dict[uuid.UUID, SpaceStatus]
    ) -> list[SpaceRegisterRow]:
        if not spaces:
            return []
        ids = [s.id for s in spaces]
        properties = self._names(Property, {s.property_id for s in spaces})
        buildings = self._names(Building, {s.building_id for s in spaces})
        floors = self._names(Floor, {s.floor_id for s in spaces})
        today = business_today()

        # The contract holding the space today; else the next one that will (or a pending
        # one), so a reserved space says what reserves it.
        contracts: dict[uuid.UUID, tuple[TenantOccupancy, str]] = {}
        rows = self.session.execute(
            select(TenantOccupancy, func.coalesce(Tenant.company_name, Tenant.name))
            .join(Tenant, Tenant.id == TenantOccupancy.tenant_id)
            .where(
                TenantOccupancy.space_id.in_(ids),
                or_(holds_inventory(), TenantOccupancy.status == ContractStatus.PENDING),
                or_(TenantOccupancy.end_date.is_(None), TenantOccupancy.end_date >= today),
            )
            .order_by(TenantOccupancy.start_date)
        ).all()
        covering: dict[uuid.UUID, bool] = {}
        for contract, tenant in rows:
            space_id: uuid.UUID = contract.space_id  # type: ignore[assignment]
            covers = contract.status != ContractStatus.PENDING and contract.start_date <= today
            if space_id not in contracts or (covers and not covering[space_id]):
                contracts[space_id] = (contract, tenant)
                covering[space_id] = covers

        now = datetime.now(UTC)
        bookings: dict[uuid.UUID, Booking] = {}
        for booking in self.session.scalars(
            select(Booking)
            .where(
                Booking.space_id.in_(ids),
                Booking.status.in_((BookingStatus.CONFIRMED, BookingStatus.PENDING)),
                Booking.end_at > now,
            )
            .order_by(Booking.start_at)
        ):
            bookings.setdefault(booking.space_id, booking)

        out = []
        for s in spaces:
            held = contracts.get(s.id)
            booking = bookings.get(s.id)
            out.append(
                SpaceRegisterRow(
                    id=s.id,
                    code=s.code,
                    name=s.name,
                    property_id=s.property_id,
                    property_name=properties.get(s.property_id, ""),
                    building_name=buildings.get(s.building_id) if s.building_id else None,
                    floor_name=floors.get(s.floor_id) if s.floor_id else None,
                    space_type=SpaceType(s.space_type),
                    area_sqft=float(s.area_sqft) if s.area_sqft is not None else None,
                    capacity=s.capacity,
                    price_amount=float(s.price_amount) if s.price_amount is not None else None,
                    price_unit=s.price_unit,  # type: ignore[arg-type]
                    currency=s.currency,
                    status=statuses[s.id],
                    tenant_name=held[1] if held else None,
                    contract_id=held[0].id if held else None,
                    contract_reference=held[0].reference if held else None,
                    monthly_rent=held[0].monthly_rent if held else None,
                    maintenance=held[0].maintenance_charge if held else None,
                    booking_id=booking.id if booking else None,
                    booking_reference=booking.reference if booking else None,
                    booking_customer=booking.customer_name if booking else None,
                )
            )
        return out

    def summary(self, property_id: uuid.UUID | None = None) -> SpaceRegisterSummary:
        spaces = self._spaces(property_id=property_id)
        counts: dict[SpaceStatus, int] = defaultdict(int)
        for status in space_statuses(self.session, spaces).values():
            counts[status] += 1
        bookings = select(Booking.status, func.count()).group_by(Booking.status)
        active = select(func.count()).where(
            Booking.status == BookingStatus.CONFIRMED, Booking.end_at > datetime.now(UTC)
        )
        if property_id is not None:
            bookings = bookings.where(Booking.property_id == property_id)
            active = active.where(Booking.property_id == property_id)
        by_status = dict(self.session.execute(bookings).tuples().all())
        return SpaceRegisterSummary(
            total_spaces=len(spaces),
            available=counts[SpaceStatus.AVAILABLE],
            reserved=counts[SpaceStatus.RESERVED],
            booked=counts[SpaceStatus.BOOKED],
            occupied=counts[SpaceStatus.OCCUPIED],
            unavailable=counts[SpaceStatus.UNAVAILABLE],
            active_bookings=self.session.execute(active.select_from(Booking)).scalar_one(),
            pending_bookings=by_status.get(BookingStatus.PENDING, 0),
            cancelled_bookings=by_status.get(BookingStatus.CANCELLED, 0),
        )

    # --- bookings ---------------------------------------------------------------------------

    def booking(self, booking_id: uuid.UUID) -> BookingDetail:
        from app.services.invoices import InvoiceService

        record = require(self.session, Booking, booking_id, "Booking")
        read = BookingService(self.session, self.actor).get(booking_id)
        space = self.session.get(Space, record.space_id)
        invoices = list(
            self.session.scalars(
                select(Invoice)
                .where(Invoice.booking_id == booking_id)
                .order_by(Invoice.invoice_date, Invoice.reference)
            )
        )
        reads = InvoiceService(self.session, self.actor)._reads(invoices)  # noqa: SLF001
        live = [r for r in reads if r.status != InvoiceStatus.CANCELLED]
        issued = [r for r in live if r.status == InvoiceStatus.ISSUED]
        if not live:
            state = "NO_INVOICE"
        elif not issued:
            state = "DRAFT"
        elif all(r.payment_state == "PAID" for r in issued):
            state = "PAID"
        elif any(r.payment_state in ("PAID", "PARTLY_PAID") for r in issued):
            state = "PARTLY_PAID"
        else:
            state = "UNPAID"
        documents = self.session.scalars(
            select(BookingDocument)
            .where(BookingDocument.booking_id == booking_id)
            .order_by(BookingDocument.created_at)
        )
        events = self.session.scalars(
            select(ActivityLog)
            .where(ActivityLog.entity_type == "bookings", ActivityLog.entity_id == booking_id)
            .order_by(ActivityLog.created_at)
        )
        return BookingDetail(
            booking=read,
            space_type=SpaceType(space.space_type) if space else None,
            space_code=space.code if space else None,
            area_sqft=float(space.area_sqft) if space and space.area_sqft is not None else None,
            capacity=space.capacity if space else None,
            building_name=self._names(Building, {space.building_id if space else None}).get(
                space.building_id  # type: ignore[arg-type,union-attr]
            )
            if space and space.building_id
            else None,
            floor_name=self._names(Floor, {space.floor_id if space else None}).get(
                space.floor_id  # type: ignore[arg-type,union-attr]
            )
            if space and space.floor_id
            else None,
            payment_state=state,  # type: ignore[arg-type]
            invoices=[
                BookingInvoice(
                    id=r.id,
                    reference=r.invoice_number or r.reference,
                    status=r.status,
                    payment_state=r.payment_state,
                    total=r.total,
                    outstanding=r.outstanding,
                )
                for r in reads
            ],
            agreements=[
                BookingDocumentRow(
                    id=d.id, reference=d.reference, status=d.status, file_name=d.file_name
                )
                for d in documents
            ],
            history=[
                BookingEvent(at=e.created_at, action=e.action, message=e.message) for e in events
            ],
        )

    # --- availability over dates --------------------------------------------------------------

    def availability(
        self,
        *,
        property_id: uuid.UUID,
        date_from: date,
        date_to: date,
        building_id: uuid.UUID | None = None,
        floor_id: uuid.UUID | None = None,
    ) -> AvailabilityRead:
        if date_from > date_to:
            raise BadRequestError("The start date must be on or before the end date.")
        if (date_to - date_from).days >= MAX_RANGE_DAYS:
            raise BadRequestError("Choose at most a year.")
        require(self.session, Property, property_id, "Property")
        zone = ZoneInfo(get_settings().business_timezone)
        start = datetime.combine(date_from, time.min, zone)
        end = datetime.combine(date_to + timedelta(days=1), time.min, zone)
        period = booking_period(start, end)

        spaces = self._spaces(property_id=property_id, building_id=building_id, floor_id=floor_id)
        everything = {
            s.id: s
            for s in self.session.scalars(select(Space).where(Space.property_id == property_id))
        }
        buildings = self._names(Building, {s.building_id for s in spaces})
        floors = self._names(Floor, {s.floor_id for s in spaces})
        engine = AllocationEngine(self.session)

        def closed(space: Space) -> bool:
            seen: set[uuid.UUID] = set()
            current: Space | None = space
            while current is not None and current.id not in seen:
                seen.add(current.id)
                if current.operational_status != SpaceOperationalStatus.ACTIVE:
                    return True
                current = (
                    everything.get(current.parent_space_id) if current.parent_space_id else None
                )
            return False

        rows = []
        for s in spaces:
            status, held_by, message = "AVAILABLE", None, "Free for the whole of these dates."
            if closed(s):
                status, message = "UNAVAILABLE", "Not open for use (set by an administrator)."
            else:
                conflicts = engine.conflicts(s.id, period)
                direct = [c for c in conflicts if c.relation in ("same", "contains")]
                if conflicts and not direct:
                    status = "PARTLY_TAKEN"
                    held_by = conflicts[0].reference
                    message = "Part of this space is taken for some of these dates."
                elif direct:
                    hold = direct[0]
                    held_by = hold.reference
                    where = "" if hold.relation == "same" else f' (as part of "{hold.space_name}")'
                    if hold.kind == "CONTRACT" and hold.status == ContractStatus.PENDING:
                        status = "RESERVED"
                        message = f"Reserved for a contract awaiting approval{where}."
                    elif hold.kind == "CONTRACT":
                        status = "OCCUPIED"
                        message = f"Occupied under a contract{where}."
                    elif hold.kind == "PAYMENT_HOLD":
                        status = "RESERVED"
                        message = f"Held while a customer pays{where}."
                    else:
                        status = "BOOKED"
                        message = f"Booked for some of these dates{where}."
            rows.append(
                AvailabilityRow(
                    space_id=s.id,
                    code=s.code,
                    name=s.name,
                    building_name=buildings.get(s.building_id) if s.building_id else None,
                    floor_name=floors.get(s.floor_id) if s.floor_id else None,
                    space_type=SpaceType(s.space_type),
                    status=status,  # type: ignore[arg-type]
                    held_by=held_by,
                    message=message,
                )
            )
        return AvailabilityRead(
            date_from=date_from,
            date_to=date_to,
            available=sum(1 for r in rows if r.status == "AVAILABLE"),
            reserved=sum(1 for r in rows if r.status in ("RESERVED", "BOOKED")),
            occupied=sum(1 for r in rows if r.status == "OCCUPIED"),
            partly_taken=sum(1 for r in rows if r.status == "PARTLY_TAKEN"),
            unavailable=sum(1 for r in rows if r.status == "UNAVAILABLE"),
            spaces=rows,
        )
