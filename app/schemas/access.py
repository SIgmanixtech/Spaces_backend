"""Member access: passes, QR codes, devices, the access log, members and member info."""

import uuid
from datetime import date, datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.models.enums import AccessDeviceAdapter, AccessDeviceKind, AccessDeviceStatus, MemberStatus

PassStatus = Literal["UPCOMING", "ACTIVE", "EXPIRED", "REVOKED"]


# --- client ----------------------------------------------------------------------------------


class AccessPassRead(BaseModel):
    id: uuid.UUID
    member_name: str | None
    property_id: uuid.UUID
    property_name: str
    property_address: str
    space_name: str | None
    source: Literal["BOOKING", "CONTRACT"]
    reference: str | None
    valid_from: datetime | None
    valid_until: datetime | None
    status: PassStatus
    after_hours: bool
    parking: bool
    opens_at: time | None
    closes_at: time | None
    access_instructions: str | None


class AccessCodeRead(BaseModel):
    """The QR code's content. Show it as a QR code; fetch a new one before ``expires_at``."""

    code: str
    expires_at: datetime
    refresh_after_seconds: int


class WorkspaceInfo(BaseModel):
    property_id: uuid.UUID
    property_name: str
    property_address: str
    spaces: list[str]
    access_instructions: str | None
    wifi_network: str | None
    wifi_password: str | None  # only while a pass at the property is valid now
    wifi_instructions: str | None
    ac_available: bool | None
    ac_instructions: str | None
    meeting_rooms: str | None
    parking: str | None
    support_contact: str | None
    opens_at: time | None
    closes_at: time | None


# --- devices (the door or its gateway) -------------------------------------------------------


class ScanIn(BaseModel):
    code: str = Field(min_length=1, max_length=1000)


class ScanDecision(BaseModel):
    """No personal details: the door only needs to know whether to open."""

    result: Literal["GRANTED", "DENIED"]
    reason: str
    event_id: uuid.UUID
    valid_until: datetime | None = None


# --- admin -----------------------------------------------------------------------------------


class AccessCredentialAdmin(BaseModel):
    id: uuid.UUID
    user_id: uuid.UUID
    member_name: str | None
    member_email: str | None
    tenant_id: uuid.UUID | None
    tenant_name: str | None
    property_id: uuid.UUID
    property_name: str
    space_name: str | None
    source: Literal["BOOKING", "CONTRACT"]
    reference: str | None
    valid_from: datetime | None
    valid_until: datetime | None
    status: PassStatus
    stored_status: str
    after_hours: bool
    parking: bool
    revoked_at: datetime | None
    revoke_reason: str | None
    last_used_at: datetime | None


class CredentialUpdate(BaseModel):
    after_hours: bool | None = None
    parking: bool | None = None


class RevokeIn(BaseModel):
    reason: str = Field(min_length=3, max_length=300)


class DeviceCreate(BaseModel):
    property_id: uuid.UUID
    space_id: uuid.UUID | None = None
    name: str = Field(min_length=1, max_length=120)
    kind: AccessDeviceKind
    adapter: AccessDeviceAdapter = AccessDeviceAdapter.SIMULATOR
    vendor: str | None = Field(default=None, max_length=60)
    model: str | None = Field(default=None, max_length=60)
    notes: str | None = Field(default=None, max_length=2000)


class DeviceUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    status: AccessDeviceStatus | None = None
    notes: str | None = Field(default=None, max_length=2000)


class DeviceRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    property_id: uuid.UUID
    property_name: str = ""
    space_id: uuid.UUID | None
    space_name: str | None = None
    name: str
    kind: str
    adapter: str
    adapter_verified: bool = False
    vendor: str | None
    model: str | None
    status: str
    health: str = ""
    key_hint: str
    last_seen_at: datetime | None
    notes: str | None
    created_at: datetime


class DeviceWithKey(DeviceRead):
    """Returned once, when the device is registered or its key replaced."""

    device_key: str


class AdapterInfo(BaseModel):
    adapter: str
    name: str
    verified: bool
    summary: str
    capabilities: dict[str, str]


class AccessEventRead(BaseModel):
    id: uuid.UUID
    created_at: datetime
    property_id: uuid.UUID | None
    property_name: str | None
    device_id: uuid.UUID | None
    device_name: str | None
    credential_id: uuid.UUID | None
    member_name: str | None
    reference: str | None
    result: str
    reason: str
    simulated: bool


class MemberAdd(BaseModel):
    email: EmailStr


class MemberUpdate(BaseModel):
    status: MemberStatus


class MemberRead(BaseModel):
    id: uuid.UUID | None  # None for the tenant's own account (the company representative)
    tenant_id: uuid.UUID
    user_id: uuid.UUID
    name: str | None
    email: str | None
    role: Literal["REPRESENTATIVE", "MEMBER"]
    status: str
    added_at: datetime | None


class MemberInfoRead(BaseModel):
    property_id: uuid.UUID
    visible_to_members: bool = False
    access_instructions: str | None = None
    wifi_network: str | None = None
    wifi_password_set: bool = False
    wifi_password_visible: bool = False
    wifi_instructions: str | None = None
    ac_available: bool | None = None
    ac_instructions: str | None = None
    meeting_rooms: str | None = None
    parking: str | None = None
    support_contact: str | None = None
    opens_at: time | None = None
    closes_at: time | None = None
    updated_at: datetime | None = None


class MemberInfoUpdate(BaseModel):
    visible_to_members: bool = False
    access_instructions: str | None = Field(default=None, max_length=4000)
    wifi_network: str | None = Field(default=None, max_length=100)
    # Leave out (None) to keep the saved password; an empty string removes it.
    wifi_password: str | None = Field(default=None, max_length=200)
    wifi_password_visible: bool = False
    wifi_instructions: str | None = Field(default=None, max_length=4000)
    ac_available: bool | None = None
    ac_instructions: str | None = Field(default=None, max_length=4000)
    meeting_rooms: str | None = Field(default=None, max_length=4000)
    parking: str | None = Field(default=None, max_length=4000)
    support_contact: str | None = Field(default=None, max_length=300)
    opens_at: time | None = None
    closes_at: time | None = None


# --- public website enquiry ------------------------------------------------------------------


class WebsiteInquiry(BaseModel):
    full_name: str = Field(min_length=2, max_length=200)
    company_name: str | None = Field(default=None, max_length=200)
    email: EmailStr
    phone: str = Field(min_length=7, max_length=20, pattern=r"^\+?[0-9 ()-]{7,20}$")
    property_id: uuid.UUID | None = None
    workspace_type: str | None = Field(default=None, max_length=40)
    area_sqft: int | None = Field(default=None, gt=0, le=1_000_000)
    start_date: date | None = None
    requirements: str | None = Field(default=None, max_length=2000)
    # Left empty by people; filled by many bots. A filled one is accepted and dropped.
    website: str | None = Field(default=None, max_length=200)


class InquiryReceived(BaseModel):
    received: bool
    message: str
