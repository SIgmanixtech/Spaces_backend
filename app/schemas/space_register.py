"""My Accounts → Spaces & Bookings: the space register, bookings and availability
(23 Dec 2026). Read only; worked out from spaces, contracts and bookings."""

import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import Field

from app.models.enums import PriceUnit, SpaceStatus, SpaceType
from app.schemas.booking import BookingRead
from app.schemas.common import ReadSchema

RangeStatus = Literal["AVAILABLE", "RESERVED", "BOOKED", "OCCUPIED", "PARTLY_TAKEN", "UNAVAILABLE"]


class SpaceRegisterRow(ReadSchema):
    id: uuid.UUID
    code: str | None
    name: str
    property_id: uuid.UUID
    property_name: str
    building_name: str | None
    floor_name: str | None
    space_type: SpaceType
    area_sqft: float | None
    capacity: int | None
    price_amount: float | None = Field(description="The space's listed price.")
    price_unit: PriceUnit | None
    currency: str
    status: SpaceStatus = Field(description="Right now, as everywhere else in the app.")
    tenant_name: str | None = Field(description="Under the contract holding it today.")
    contract_id: uuid.UUID | None
    contract_reference: str | None
    monthly_rent: Decimal | None = Field(description="Agreed in that contract.")
    maintenance: Decimal | None = Field(description="Monthly maintenance in that contract.")
    booking_id: uuid.UUID | None = Field(description="The booking running now, else the next.")
    booking_reference: str | None
    booking_customer: str | None


class SpaceRegisterSummary(ReadSchema):
    total_spaces: int
    available: int
    reserved: int = Field(description="Reserved for a contract or an upcoming booking.")
    booked: int = Field(description="Booked right now.")
    occupied: int
    unavailable: int
    active_bookings: int = Field(description="Confirmed and not finished.")
    pending_bookings: int = Field(description="Requests waiting for the property team.")
    cancelled_bookings: int


class BookingInvoice(ReadSchema):
    id: uuid.UUID
    reference: str
    status: str
    payment_state: str | None
    total: Decimal
    outstanding: Decimal


class BookingDocumentRow(ReadSchema):
    id: uuid.UUID
    reference: str
    status: str
    file_name: str


class BookingEvent(ReadSchema):
    at: datetime
    action: str
    message: str


class BookingDetail(ReadSchema):
    booking: BookingRead
    space_type: SpaceType | None
    space_code: str | None
    area_sqft: float | None
    capacity: int | None
    building_name: str | None
    floor_name: str | None
    payment_state: Literal["NO_INVOICE", "UNPAID", "PARTLY_PAID", "PAID", "DRAFT"]
    invoices: list[BookingInvoice]
    agreements: list[BookingDocumentRow]
    history: list[BookingEvent]


class AvailabilityRow(ReadSchema):
    space_id: uuid.UUID
    code: str | None
    name: str
    building_name: str | None
    floor_name: str | None
    space_type: SpaceType
    status: RangeStatus
    held_by: str | None = Field(description="The contract or booking in the way.")
    message: str


class AvailabilityRead(ReadSchema):
    date_from: date
    date_to: date
    available: int
    reserved: int
    occupied: int
    partly_taken: int = Field(description="Something inside it is taken for some of the dates.")
    unavailable: int
    spaces: list[AvailabilityRow]
