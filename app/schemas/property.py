import re
import uuid
from datetime import datetime
from typing import Any, ClassVar

from pydantic import EmailStr, Field, ValidationInfo, field_validator

from app.models.enums import ManagementType, OccupancyStatus, PropertyStatus
from app.schemas.common import InputSchema, ReadSchema, UpdateSchema

PHONE = r"^\+?[0-9 ()-]{7,20}$"
# The columns hold 10 digits before the decimal point.
MAX_AREA = 10_000_000_000
INDIAN_PIN = re.compile(r"[1-9][0-9]{5}")


def postal_code_problem(country: str | None, postal_code: str) -> str | None:
    """Only India's PIN codes have a checked format; other countries differ."""
    if (country or "").strip().casefold() == "india" and not INDIAN_PIN.fullmatch(postal_code):
        return "An Indian PIN code has 6 digits and does not start with 0."
    return None


class PropertyCreate(InputSchema):
    name: str = Field(min_length=1, max_length=200)
    code: str | None = Field(default=None, min_length=1, max_length=50)
    property_type: str = Field(min_length=1, max_length=50)
    category: str = Field(min_length=1, max_length=50)
    description: str | None = None
    address: str = Field(min_length=1, max_length=500)
    address_line2: str | None = Field(default=None, max_length=300)
    landmark: str | None = Field(default=None, max_length=200)
    locality: str | None = Field(default=None, max_length=200)
    area_name: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=1, max_length=120)
    district: str | None = Field(default=None, max_length=120)
    state: str = Field(min_length=1, max_length=120)
    # Before postal_code, whose check depends on it.
    country: str = Field(min_length=1, max_length=100)
    postal_code: str = Field(min_length=1, max_length=20)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    # Also checked when left out: a latitude alone is refused.
    longitude: float | None = Field(default=None, ge=-180, le=180, validate_default=True)
    building_info: str | None = None
    floor_count: int | None = Field(default=None, ge=0)
    capacity: int | None = Field(default=None, ge=0)
    area_sqft: float | None = Field(default=None, ge=0, lt=MAX_AREA)
    management_type: ManagementType | None = None
    manager_name: str | None = Field(default=None, max_length=200)
    contact_name: str | None = Field(default=None, max_length=200)
    contact_phone: str | None = Field(default=None, pattern=PHONE)
    contact_email: EmailStr | None = None
    internal_notes: str | None = Field(default=None, max_length=5000)
    land_area_sqft: float | None = Field(default=None, ge=0, lt=MAX_AREA)
    company_profile_id: uuid.UUID | None = Field(
        default=None,
        description="The legal entity that owns the property and signs its agreements. "
        "Changed later from its company profile.",
    )
    availability_notes: str | None = None
    status: PropertyStatus = PropertyStatus.ACTIVE
    is_published: bool = Field(
        default=True,
        description="Listed for customers in the client app. New properties are listed at "
        "once; set false to keep one hidden.",
    )

    @field_validator("postal_code")
    @classmethod
    def _postal_code(cls, value: str, info: ValidationInfo) -> str:
        problem = postal_code_problem(info.data.get("country"), value)
        if problem:
            raise ValueError(problem)
        return value

    @field_validator("longitude")
    @classmethod
    def _both_coordinates(cls, value: float | None, info: ValidationInfo) -> float | None:
        # A latitude that was refused is missing here; it has its own message.
        if "latitude" in info.data and (value is None) != (info.data["latitude"] is None):
            raise ValueError("Enter both latitude and longitude, or neither.")
        return value


def property_field_rules() -> dict[str, dict[str, Any]]:
    """Each field's rules, read from PropertyCreate itself: the one source for the API and
    the admin form (scripts/export_property_fields.py)."""
    schema = PropertyCreate.model_json_schema()
    rules: dict[str, dict[str, Any]] = {}
    for name, raw in schema["properties"].items():
        rule: dict[str, Any] = {"required": name in schema["required"]}
        for part in (raw, *raw.get("anyOf", ())):
            if "$ref" in part:
                part = schema["$defs"][part["$ref"].rsplit("/", 1)[-1]]
            for key in ("maxLength", "pattern", "format", "minimum", "maximum", "enum"):
                if key in part:
                    rule[key] = part[key]
        rules[name] = rule
    return rules


class PropertyUpdate(UpdateSchema):
    required_fields: ClassVar[frozenset[str]] = frozenset(
        {
            "name",
            "property_type",
            "category",
            "address",
            "city",
            "state",
            "country",
            "postal_code",
            "status",
            "is_published",
        }
    )

    name: str | None = Field(default=None, min_length=1, max_length=200)
    code: str | None = Field(default=None, min_length=1, max_length=50)
    property_type: str | None = Field(default=None, min_length=1, max_length=50)
    category: str | None = Field(default=None, min_length=1, max_length=50)
    description: str | None = None
    address: str | None = Field(default=None, min_length=1, max_length=500)
    address_line2: str | None = Field(default=None, max_length=300)
    landmark: str | None = Field(default=None, max_length=200)
    locality: str | None = Field(default=None, max_length=200)
    area_name: str | None = Field(default=None, max_length=200)
    city: str | None = Field(default=None, min_length=1, max_length=120)
    district: str | None = Field(default=None, max_length=120)
    state: str | None = Field(default=None, min_length=1, max_length=120)
    country: str | None = Field(default=None, min_length=1, max_length=100)
    postal_code: str | None = Field(default=None, min_length=1, max_length=20)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    building_info: str | None = None
    floor_count: int | None = Field(default=None, ge=0)
    capacity: int | None = Field(default=None, ge=0)
    area_sqft: float | None = Field(default=None, ge=0, lt=MAX_AREA)
    management_type: ManagementType | None = None
    manager_name: str | None = Field(default=None, max_length=200)
    contact_name: str | None = Field(default=None, max_length=200)
    contact_phone: str | None = Field(default=None, pattern=PHONE)
    contact_email: EmailStr | None = None
    internal_notes: str | None = Field(default=None, max_length=5000)
    land_area_sqft: float | None = Field(default=None, ge=0, lt=MAX_AREA)
    availability_notes: str | None = None
    status: PropertyStatus | None = None
    is_published: bool | None = None


class PropertyRead(ReadSchema):
    id: uuid.UUID
    name: str
    code: str | None
    property_type: str
    category: str
    description: str | None
    address: str
    address_line2: str | None
    landmark: str | None
    locality: str | None
    area_name: str | None
    city: str
    district: str | None
    state: str
    country: str | None = Field(description="Null on properties made before it was asked.")
    postal_code: str
    latitude: float | None
    longitude: float | None
    building_info: str | None
    floor_count: int | None
    capacity: int | None
    area_sqft: float | None
    management_type: ManagementType | None
    manager_name: str | None
    contact_name: str | None
    contact_phone: str | None
    contact_email: str | None
    internal_notes: str | None
    land_area_sqft: float | None
    company_profile_id: uuid.UUID | None
    company_name: str | None = Field(description="The company profile's legal name.")
    availability_notes: str | None
    status: PropertyStatus = Field(description="Operational status, set by an admin.")
    is_published: bool = Field(description="Listed in the client app.")
    occupancy_status: OccupancyStatus = Field(
        description="Derived from current tenant occupancies and open bookings. Read-only."
    )
    occupancy_rate: float | None = Field(
        description="Occupied spaces divided by all spaces (0-1). Null when no spaces exist."
    )
    tenant_name: str | None = Field(
        description="The current tenant when exactly one tenant occupies the property."
    )
    amenities: list[str] = Field(description="Names of active amenities at this property.")
    archived_at: datetime | None
    created_at: datetime
    updated_at: datetime
