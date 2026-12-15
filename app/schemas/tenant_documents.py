"""Tenant document register (Phase 2, 15 Dec 2026)."""

import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import Field

from app.schemas.common import InputSchema, ReadSchema, UpdateSchema

DocumentType = Literal[
    "PAN_CARD",
    "AADHAAR",
    "GST_CERTIFICATE",
    "INCORPORATION_CERTIFICATE",
    "ADDRESS_PROOF",
    "PHOTO",
    "AUTHORISATION_LETTER",
    "SIGNED_AGREEMENT",
    "OTHER",
]
DocumentStatus = Literal["PENDING", "RECEIVED", "VERIFIED", "REJECTED"]


class TenantDocumentCreate(InputSchema):
    document_type: DocumentType
    title: str | None = Field(default=None, max_length=200)
    document_number: str | None = Field(
        default=None,
        max_length=40,
        description="Only its last four characters are kept; the full number is never stored.",
    )
    expiry_date: date | None = None
    notes: str | None = Field(default=None, max_length=2000)


class TenantDocumentUpdate(UpdateSchema):
    title: str | None = Field(default=None, max_length=200)
    document_number: str | None = Field(default=None, max_length=40)
    expiry_date: date | None = None
    notes: str | None = Field(default=None, max_length=2000)
    status: Literal["PENDING", "RECEIVED", "REJECTED"] | None = Field(
        default=None, description="Use the verify action to mark a document VERIFIED."
    )


class TenantDocumentRead(ReadSchema):
    id: uuid.UUID
    tenant_id: uuid.UUID
    document_type: DocumentType
    title: str | None
    number_masked: str | None = Field(description="Only the last four characters are shown.")
    status: DocumentStatus
    expiry_date: date | None
    notes: str | None
    has_file: bool
    file_name: str | None
    content_type: str | None
    size_bytes: int | None
    uploaded_at: datetime | None
    verified_at: datetime | None
    created_at: datetime


class DocumentLink(ReadSchema):
    url: str
    expires_in: int
    content_type: str
    file_name: str | None
