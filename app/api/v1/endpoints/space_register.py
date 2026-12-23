"""My Accounts → Spaces & Bookings (23 Dec 2026). Read only, for anyone who may view My
Accounts; making or changing bookings stays on the Bookings page (administrators)."""

import uuid
from datetime import date, datetime, time, timedelta
from typing import Annotated
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query

from app.api.dependencies import CanViewAccounts, DbSession, ListParams
from app.api.responses import NOT_FOUND, PROTECTED, _error
from app.core.config import get_settings
from app.core.errors import BadRequestError
from app.models.enums import BookingStatus, SpaceStatus, SpaceType
from app.schemas.booking import BookingRead
from app.schemas.common import Page
from app.schemas.space_register import (
    AvailabilityRead,
    BookingDetail,
    SpaceRegisterRow,
    SpaceRegisterSummary,
)
from app.services.bookings import BookingService
from app.services.space_register import SpaceRegister

router = APIRouter(prefix="/space-register", tags=["My Accounts"], responses=PROTECTED)
BAD_DATES = {400: _error("The start date is after the end date, or the range is too long.")}


@router.get("/summary", response_model=SpaceRegisterSummary, summary="Spaces and bookings counts")
def summary(
    user: CanViewAccounts, session: DbSession, property_id: uuid.UUID | None = None
) -> SpaceRegisterSummary:
    return SpaceRegister(session, user).summary(property_id)


@router.get("/spaces", response_model=Page[SpaceRegisterRow], summary="Every rentable space")
def spaces(
    user: CanViewAccounts,
    session: DbSession,
    query: ListParams,
    property_id: uuid.UUID | None = None,
    building_id: uuid.UUID | None = None,
    floor_id: uuid.UUID | None = None,
    space_type: SpaceType | None = None,
    status: Annotated[SpaceStatus | None, Query(description="Its status right now.")] = None,
) -> Page[SpaceRegisterRow]:
    """With the contract and booking holding each space. `search` matches name and code."""
    items, total = SpaceRegister(session, user).spaces(
        query,
        property_id=property_id,
        building_id=building_id,
        floor_id=floor_id,
        space_type=space_type,
        status=status,
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.get("/bookings", response_model=Page[BookingRead], responses=BAD_DATES, summary="Bookings")
def bookings(
    user: CanViewAccounts,
    session: DbSession,
    query: ListParams,
    property_id: uuid.UUID | None = None,
    space_id: uuid.UUID | None = None,
    status: BookingStatus | None = None,
    history: Annotated[
        bool | None,
        Query(description="true: finished or cancelled. false: still to come or running."),
    ] = None,
    date_from: Annotated[date | None, Query(description="Bookings running on or after.")] = None,
    date_to: Annotated[date | None, Query(description="Bookings running on or before.")] = None,
) -> Page[BookingRead]:
    """Newest start first. `search` matches the reference and the customer's name or email.
    The dates are days in India; a booking that overlaps them is included."""
    if date_from and date_to and date_from > date_to:
        raise BadRequestError("The start date must be on or before the end date.")
    zone = ZoneInfo(get_settings().business_timezone)
    items, total = BookingService(session, user).list(
        query,
        property_id=property_id,
        space_id=space_id,
        status=status,
        window_start=datetime.combine(date_from, time.min, zone) if date_from else None,
        window_end=datetime.combine(date_to + timedelta(days=1), time.min, zone)
        if date_to
        else None,
        ended=history,
    )
    return Page(items=list(items), total=total, page=query.page, page_size=query.page_size)


@router.get(
    "/bookings/{booking_id}",
    response_model=BookingDetail,
    responses=NOT_FOUND,
    summary="One booking with its space, invoices, agreements and history",
)
def booking(user: CanViewAccounts, session: DbSession, booking_id: uuid.UUID) -> BookingDetail:
    return SpaceRegister(session, user).booking(booking_id)


@router.get(
    "/availability",
    response_model=AvailabilityRead,
    responses={**NOT_FOUND, **BAD_DATES},
    summary="Which spaces are free for a range of dates",
)
def availability(
    user: CanViewAccounts,
    session: DbSession,
    property_id: uuid.UUID,
    date_from: date,
    date_to: date,
    building_id: uuid.UUID | None = None,
    floor_id: uuid.UUID | None = None,
) -> AvailabilityRead:
    """Checked with the same rules that accept or refuse a booking or contract."""
    return SpaceRegister(session, user).availability(
        property_id=property_id,
        date_from=date_from,
        date_to=date_to,
        building_id=building_id,
        floor_id=floor_id,
    )
