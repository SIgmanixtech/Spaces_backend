import uuid
from datetime import date, datetime
from typing import Literal

from pydantic import Field

from app.models.enums import (
    ContractCategory,
    ContractType,
    DocumentStatus,
    SpaceType,
    TemplateStatus,
    TemplateType,
)
from app.schemas.common import InputSchema, ReadSchema


class TemplateRead(ReadSchema):
    id: uuid.UUID
    contract_type: TemplateType
    category: ContractCategory | None = Field(
        default=None, description="Null: used for any category without its own template."
    )
    property_id: uuid.UUID | None = Field(description="Null: the default for every property.")
    space_types: list[SpaceType] = Field(
        default_factory=list, description="The space types it is for. Empty: any type."
    )
    name: str
    version: int
    status: TemplateStatus
    original_name: str
    size_bytes: int
    placeholders: list[str]
    unknown_placeholders: list[str] = Field(
        default_factory=list, description="Placeholders the system cannot fill; block approval."
    )
    required_fields: list[str]
    custom_fields: list["CustomField"] = Field(default_factory=list)
    unused_custom_fields: list[str] = Field(
        default_factory=list, description="Custom fields the document never uses."
    )
    notes: str | None
    uploaded_by: uuid.UUID | None
    approved_by: uuid.UUID | None
    approved_at: datetime | None
    retired_at: datetime | None
    created_at: datetime


class TemplateSummary(ReadSchema):
    id: uuid.UUID
    name: str
    version: int
    contract_type: TemplateType


class AgreementField(ReadSchema):
    key: str
    label: str
    hint: str = ""
    choices: list[str] = Field(default_factory=list)
    value: str | None = Field(description="What the customer saved.")
    suggested: str | None = Field(description="From the customer's record, until they save.")


class DocumentBlock(ReadSchema):
    kind: Literal["text", "table"]
    text: str = ""
    rows: list[list[str]] = Field(default_factory=list)


class DocumentPreview(ReadSchema):
    """A document's words in reading order. Layout, numbering, pictures and text boxes are
    seen in the Word file."""

    blocks: list[DocumentBlock]


class DocumentRead(ReadSchema):
    id: uuid.UUID
    reference: str = Field(description="The document's own reference, e.g. AG-2026-000001.")
    status: DocumentStatus
    file_name: str
    contract_type: ContractType
    template_id: uuid.UUID
    template_version: int
    size_bytes: int
    created_at: datetime
    approved_at: datetime | None
    sent_at: datetime | None
    signed_at: datetime | None
    superseded_at: datetime | None
    partially_signed_at: datetime | None = None
    rejected_at: datetime | None = None
    expires_at: datetime | None = Field(
        default=None,
        description="When this unsigned document stops being valid under the agreement "
        "policy. Null: it does not expire, or no expiry period is set.",
    )
    expired: bool = Field(
        default=False, description="Past expires_at and still unsigned. Read, not stored."
    )


class AgreementRead(ReadSchema):
    """Where a contract's agreement stands, and what is still needed to generate it."""

    contract_id: uuid.UUID
    reference: str
    contract_status: str
    contract_type: ContractType | None
    contract_type_label: str | None
    type_source: Literal["contract", "space"] | None
    template: TemplateSummary | None
    fields: list[AgreementField]
    missing: list[str] = Field(description="Labels of values still needed.")
    problem: str | None = Field(description="Why the agreement cannot be generated yet.")
    can_generate: bool
    documents: list[DocumentRead]


class AgreementDetails(InputSchema):
    values: dict[str, str | None] = Field(
        description="Customer fields by key, e.g. legal_name, address, gstin."
    )


class LinkRead(ReadSchema):
    url: str
    expires_in: int


class FieldCatalogue(ReadSchema):
    customer_fields: list[AgreementField]
    placeholders: dict[TemplateType, dict[str, str]] = Field(
        description="Every placeholder a template of each type may use, with its meaning."
    )


# --- Phase 4B (administrators only) -----------------------------------------------------------


class CustomField(ReadSchema):
    key: str
    label: str
    type: Literal["text", "number", "date"]
    required: bool


class CustomFieldsInput(InputSchema):
    custom_fields: list[CustomField] = Field(max_length=50)


class CustomFieldValue(CustomField):
    value: str | None


class Signer(InputSchema):
    """One person who signed. Both parties are required (D11.3): at least one TENANT and
    one COMPANY (SIGMANIX) signer."""

    party: Literal["TENANT", "COMPANY"]
    name: str = Field(min_length=1, max_length=200)
    designation: str | None = Field(default=None, max_length=120, description="Role.")
    company: str | None = Field(default=None, max_length=200, description="Signing for.")
    signed_on: date | None = Field(
        default=None, description="This signer's date, if different from the copy's."
    )


class SignedCopyRead(ReadSchema):
    """A scan of the agreement signed on paper: evidence of a paper signature, not a
    verified digital signature."""

    id: uuid.UUID
    source: str
    file_name: str
    size_bytes: int
    sha256: str
    signed_on: date
    signers: list[Signer]
    notes: str | None
    uploaded_by: uuid.UUID | None
    created_at: datetime
    replaced_at: datetime | None
    replace_reason: str | None


class AdminDocumentRead(DocumentRead):
    generated_by_name: str | None = Field(
        default=None, description="Name or email. Null: not recorded, or the user was removed."
    )
    approved_by_name: str | None = None
    sent_by_name: str | None = None
    signature_note: str | None = Field(
        default=None, description="Partially signed: who has signed so far."
    )
    rejection_reason: str | None = None
    partially_signed_by_name: str | None = None
    rejected_by_name: str | None = None
    values: dict[str, object] = Field(
        default_factory=dict,
        description="Every value the document was made with (a snapshot; later record "
        "edits do not change it).",
    )
    signed_copy: SignedCopyRead | None = Field(
        default=None, description="The current signed copy, if one was uploaded."
    )
    signed_without_copy: bool = Field(
        default=False, description="Signed before copies were kept: no copy uploaded."
    )


class CompanySummary(ReadSchema):
    id: uuid.UUID
    legal_name: str


class AdminAgreementRead(AgreementRead):
    documents: list[AdminDocumentRead]  # type: ignore[assignment]
    template_reason: str | None = Field(description="Why this template was chosen.")
    lifecycle: str = Field(description="Draft, Generated, Ready for signing, ... (labels).")
    custom_fields: list[CustomFieldValue]
    other_charges: str | None
    proposal_id: uuid.UUID | None
    proposal_reference: str | None
    company_profile: CompanySummary | None


class PrefillRow(ReadSchema):
    key: str
    label: str
    current: str | None
    source: str | None = Field(description="From the tenant's record.")
    differs: bool


class PrefillApply(InputSchema):
    keys: list[str] = Field(min_length=1, max_length=20)


class ContractFieldsInput(InputSchema):
    values: dict[str, str | None] = Field(
        description="The template's own fields by key, and other_charges."
    )


class AgreementPolicyRead(ReadSchema):
    unsigned_expiry_days: int | None = Field(
        description="Days an approved or sent agreement stays valid unsigned. Null: not "
        "configured, so nothing expires."
    )
    configured: bool
    updated_at: datetime | None = None


class AgreementPolicyUpdate(InputSchema):
    unsigned_expiry_days: int | None = Field(default=None, ge=1, le=365)


class DocumentNote(InputSchema):
    note: str = Field(min_length=1, max_length=2000)
