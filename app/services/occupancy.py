"""Derived occupancy: what is occupied, reserved or free right now.

Nothing here is stored. Each value is computed from tenant occupancies and
bookings at the moment of the request:

Property (``OccupancyStatus``)
    UNAVAILABLE  the property is not operationally ACTIVE
    OCCUPIED     at least one tenant occupancy covers today
    RESERVED     no occupancy today, but a PENDING/CONFIRMED booking has not ended yet
    VACANT       none of the above

Space (``SpaceStatus``)
    UNAVAILABLE  the space is not operationally ACTIVE
    OCCUPIED     a tenant occupancy of the space (or of its whole property) covers today
    BOOKED       a CONFIRMED booking is in progress
    RESERVED     a PENDING/CONFIRMED booking has not ended yet
    AVAILABLE    none of the above

    A space also takes the status of any space containing it, when that is the
    stronger of the two (in the order above): a desk inside an occupied portion
    is OCCUPIED, one inside a booked portion is BOOKED, one inside a closed
    portion is UNAVAILABLE.

    A container is taken when everything inside it is (owner request of 4 Dec
    2026): a floor whose two portions are both occupied is OCCUPIED. It shows the
    freest of its contents, so one occupied and one reserved portion make it
    RESERVED. While anything inside is free it stays AVAILABLE, though booking it
    whole for a time when part of it is held is refused.
"""

import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.orm import Session, aliased

from app.core.config import get_settings
from app.models.booking import Booking
from app.models.enums import (
    HOLDING_CONTRACT_STATUSES,
    BookingStatus,
    OccupancyStatus,
    PropertyStatus,
    SpaceOperationalStatus,
    SpaceStatus,
    SpaceType,
)
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.services.hierarchy import chain, parent_map

# Bookings still open: a request waiting for the property team, or a confirmed booking.
OPEN_BOOKING_STATUSES = (BookingStatus.PENDING, BookingStatus.CONFIRMED)
# Bookings that hold their time (12 Nov 2026: a pending request reserves nothing).
HOLDING_BOOKING_STATUSES = (BookingStatus.CONFIRMED, BookingStatus.COMPLETED)


def business_today(now: datetime | None = None) -> date:
    """Today's calendar date in the configured business time zone."""
    moment = now or datetime.now(UTC)
    return moment.astimezone(ZoneInfo(get_settings().business_timezone)).date()


def is_rentable_unit() -> ColumnElement[bool]:
    """Spaces that count as inventory to let: not the whole-floor root, not non-rentable ones.

    Every space that existed before the hierarchy satisfies this, so counts and
    lists that use it are unchanged for existing data.
    """
    return and_(Space.is_rentable, Space.space_type != SpaceType.FLOOR)


def counts_as_unit() -> ColumnElement[bool]:
    """Spaces counted as units for occupancy (15 Dec 2026): every rentable unit, and a
    whole floor that has none inside it (a floor let only as a whole, as at THE 27).

    A floor that has portions or cabins is counted through them, never as well, so
    nothing is counted twice. Listings still use ``is_rentable_unit``.
    """
    inner = aliased(Space)
    return or_(
        is_rentable_unit(),
        and_(
            Space.space_type == SpaceType.FLOOR,
            Space.is_rentable,
            Space.floor_id.is_not(None),
            ~exists(
                select(inner.id).where(
                    inner.floor_id == Space.floor_id,
                    inner.id != Space.id,
                    inner.archived_at.is_(None),
                    inner.is_rentable,
                    inner.space_type != SpaceType.FLOOR,
                )
            ),
        ),
    )


def taken_units(
    session: Session, units: Sequence[uuid.UUID], held: set[uuid.UUID]
) -> set[uuid.UUID]:
    """The units held by a contract on themselves or on a space containing them (a
    whole floor or a portion let as one)."""
    if not units or not held:
        return set()
    parents = parent_map(session, units)
    return {u for u in units if u in held or any(p in held for p in chain(parents, u))}


def holds_inventory() -> ColumnElement[bool]:
    """Contracts that hold their dates: ACTIVE or TERMINATED, not PENDING or CANCELLED."""
    return TenantOccupancy.status.in_(HOLDING_CONTRACT_STATUSES)


def occupancy_covers(day: date) -> ColumnElement[bool]:
    return and_(
        holds_inventory(),
        TenantOccupancy.start_date <= day,
        or_(TenantOccupancy.end_date.is_(None), TenantOccupancy.end_date >= day),
    )


@dataclass(frozen=True)
class PropertyOccupancy:
    status: OccupancyStatus
    rate: float | None
    tenant_name: str | None


def property_occupancy(
    session: Session, properties: Sequence[Property], now: datetime | None = None
) -> dict[uuid.UUID, PropertyOccupancy]:
    """Occupancy for a batch of properties in a fixed number of queries."""
    if not properties:
        return {}
    now = now or datetime.now(UTC)
    ids = [prop.id for prop in properties]

    occupied_spaces: dict[uuid.UUID, set[uuid.UUID]] = defaultdict(set)
    whole_property: set[uuid.UUID] = set()
    tenants: dict[uuid.UUID, set[str]] = defaultdict(set)
    for property_id, space_id, tenant_name in session.execute(
        select(TenantOccupancy.property_id, TenantOccupancy.space_id, Tenant.name)
        .join(Tenant, Tenant.id == TenantOccupancy.tenant_id)
        .where(TenantOccupancy.property_id.in_(ids), occupancy_covers(business_today(now)))
    ):
        tenants[property_id].add(tenant_name)
        if space_id is None:
            whole_property.add(property_id)
        else:
            occupied_spaces[property_id].add(space_id)

    units: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for space_id, property_id in session.execute(
        select(Space.id, Space.property_id).where(
            Space.property_id.in_(ids), Space.archived_at.is_(None), counts_as_unit()
        )
    ):
        units[property_id].append(space_id)
    held = set().union(*occupied_spaces.values()) if occupied_spaces else set()
    taken = taken_units(session, [u for us in units.values() for u in us], held)
    reserved = set(
        session.scalars(
            select(Booking.property_id)
            .where(
                Booking.property_id.in_(ids),
                Booking.status == BookingStatus.CONFIRMED,  # pending reserves nothing
                Booking.end_at > now,
            )
            .distinct()
        )
    )

    result: dict[uuid.UUID, PropertyOccupancy] = {}
    for prop in properties:
        occupied = prop.id in tenants
        if prop.status != PropertyStatus.ACTIVE:
            status = OccupancyStatus.UNAVAILABLE
        elif occupied:
            status = OccupancyStatus.OCCUPIED
        elif prop.id in reserved:
            status = OccupancyStatus.RESERVED
        else:
            status = OccupancyStatus.VACANT

        total = len(units.get(prop.id, []))
        if prop.id in whole_property:
            rate: float | None = 1.0
        elif total:
            rate = round(sum(1 for u in units[prop.id] if u in taken) / total, 4)
        else:
            rate = None  # no spaces defined, so a rate would be meaningless

        names = tenants.get(prop.id, set())
        result[prop.id] = PropertyOccupancy(
            status=status,
            rate=rate,
            tenant_name=next(iter(names)) if len(names) == 1 else None,
        )
    return result


# Strongest first: a space shows the first of these that applies to it or a container.
_STATUS_ORDER = (
    SpaceStatus.UNAVAILABLE,
    SpaceStatus.OCCUPIED,
    SpaceStatus.BOOKED,
    SpaceStatus.RESERVED,
    SpaceStatus.AVAILABLE,
)


def space_statuses(
    session: Session, spaces: Sequence[Space], now: datetime | None = None
) -> dict[uuid.UUID, SpaceStatus]:
    if not spaces:
        return {}
    now = now or datetime.now(UTC)
    parents = parent_map(session, [space.id for space in spaces])
    property_ids = list({space.property_id for space in spaces})
    # The rentable spaces inside each space, to tell whether a container is all taken.
    children: dict[uuid.UUID, list[uuid.UUID]] = defaultdict(list)
    for child_id, parent_id in session.execute(
        select(Space.id, Space.parent_space_id).where(
            Space.property_id.in_(property_ids),
            Space.archived_at.is_(None),
            Space.is_rentable.is_(True),
            Space.parent_space_id.is_not(None),
        )
    ):
        children[parent_id].append(child_id)
    # The spaces asked about, every space containing them and every space inside them.
    family_ids = list(set(parents) | {c for kids in children.values() for c in kids})

    inactive = set(
        session.scalars(
            select(Space.id).where(
                Space.id.in_(family_ids),
                Space.operational_status != SpaceOperationalStatus.ACTIVE,
            )
        )
    )

    occupied_spaces: set[uuid.UUID] = set()
    occupied_properties: set[uuid.UUID] = set()
    for property_id, space_id in session.execute(
        select(TenantOccupancy.property_id, TenantOccupancy.space_id).where(
            TenantOccupancy.property_id.in_(property_ids), occupancy_covers(business_today(now))
        )
    ):
        if space_id is None:
            occupied_properties.add(property_id)
        else:
            occupied_spaces.add(space_id)

    in_progress: set[uuid.UUID] = set()
    upcoming: set[uuid.UUID] = set()
    for space_id, status, start_at in session.execute(
        select(Booking.space_id, Booking.status, Booking.start_at).where(
            Booking.space_id.in_(family_ids),
            Booking.status == BookingStatus.CONFIRMED,  # pending reserves nothing
            Booking.end_at > now,
        )
    ):
        if status == BookingStatus.CONFIRMED and start_at <= now:
            in_progress.add(space_id)
        else:
            upcoming.add(space_id)

    def own(space_id: uuid.UUID) -> SpaceStatus:
        if space_id in inactive:
            return SpaceStatus.UNAVAILABLE
        if space_id in occupied_spaces:
            return SpaceStatus.OCCUPIED
        if space_id in in_progress:
            return SpaceStatus.BOOKED
        if space_id in upcoming:
            return SpaceStatus.RESERVED
        return SpaceStatus.AVAILABLE

    contents_memo: dict[uuid.UUID, SpaceStatus | None] = {}

    def contents(space_id: uuid.UUID) -> SpaceStatus | None:
        """The freest of what is inside, each by its own holds and its contents; None
        when nothing rentable is inside."""
        if space_id not in contents_memo:
            contents_memo[space_id] = None  # guards a loop in bad data
            kids = [
                min(
                    [own(k), *([c] if (c := contents(k)) is not None else [])],
                    key=_STATUS_ORDER.index,
                )
                for k in children.get(space_id, [])
            ]
            contents_memo[space_id] = max(kids, key=_STATUS_ORDER.index) if kids else None
        return contents_memo[space_id]

    result: dict[uuid.UUID, SpaceStatus] = {}
    for space in spaces:
        candidates = [own(space_id) for space_id in [space.id, *chain(parents, space.id)]]
        inside = contents(space.id)
        if inside is not None:
            candidates.append(inside)
        if space.operational_status != SpaceOperationalStatus.ACTIVE:
            candidates.append(SpaceStatus.UNAVAILABLE)
        if space.property_id in occupied_properties:
            candidates.append(SpaceStatus.OCCUPIED)
        result[space.id] = min(candidates, key=_STATUS_ORDER.index)
    return result
