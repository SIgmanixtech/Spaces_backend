"""Contract agreements: template management, template selection, customer details, and
document generation from admin-approved Word templates.

Rules this module keeps:

* A contract's type (SPACE_LEASE or COWORKING_LICENCE) comes from the contract itself or,
  when unset there, from its space. Both are set by an administrator. If neither is set,
  or they disagree, nothing is generated and the reason is reported.
* Only an ACTIVE (approved) template of exactly that type, for the contract's kind of
  space, is used (``pick_template``). A template can be approved only when every
  placeholder in it is one this module knows for its type.
* Every value put into a document comes from the database (contract, property, space,
  booking, prices) or from details the customer saved and this module validated. A
  placeholder with no value stops generation with a list of what is missing; nothing is
  filled with a guess.
* Generation needs a contract the property team has approved (ACTIVE). It is idempotent:
  the same inputs return the same document. Bytes are stored before the row is written,
  and removed again if the row cannot be saved, so a failure never looks like success.
* Documents are GENERATED, then APPROVED, SENT_FOR_SIGNATURE and SIGNED only by explicit
  administrator actions. A signed agreement is never replaced: every step that changes a
  contract's documents takes the same lock first, and a several-seat contract has one
  signed agreement for all its seats.
* A preview uses the same template and values, and stores nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, NoReturn

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.agreement import (
    AgreementPolicy,
    ContractDocument,
    ContractSignedCopy,
    ContractTemplate,
    agreement_reference_seq,
)
from app.models.booking import Booking
from app.models.building import Building, Floor
from app.models.company import CompanyProfile
from app.models.crm import Proposal
from app.models.enums import (
    ContractCategory,
    ContractStatus,
    ContractType,
    DocumentStatus,
    SpaceType,
    TemplateStatus,
    TemplateType,
)
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.services.amount_words import rupees_in_words
from app.services.base import commit, flush, log_activity, require
from app.services.booking_terms import BOOKING_PLACEHOLDERS
from app.services.contracts import group_members
from app.services.coworking_terms import COWORKING_PLACEHOLDERS
from app.services.coworking_terms import OPTIONAL as COWORKING_OPTIONAL
from app.services.document_text import document_blocks
from app.services.occupancy import business_today
from app.services.property_address import full_address
from app.storage import ObjectStorage, StorageError

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MAX_TEMPLATE_BYTES = 5 * 1024 * 1024
PDF = "application/pdf"
# Signed copies (Phase 4B): a scan of the agreement signed on paper.
MAX_SIGNED_COPY_BYTES = 20 * 1024 * 1024
SIGNER_PARTIES = ("TENANT", "COMPANY")
CUSTOM_FIELD_TYPES = ("text", "number", "date")
# Kept on the contract with the template's own fields, but not one of them.
RESERVED_FIELDS = ("other_charges",)
COMPANY_KEYS = (
    "legal_name",
    "registered_address",
    "signatory_name",
    "signatory_designation",
    "signatory_address",
    "gstin",
    "pan",
    "cin",
)
# Company-only customer fields, never required when the customer is a person.
INDIVIDUAL_OPTIONAL = {
    "customer.cin",
    "customer.gstin",
    "customer.company_name",
    "customer.representative_name",
    "customer.representative_designation",
}
# Tenant record -> agreement customer field, for the admin's explicit prefill.
TENANT_PREFILL = {
    "address": "registered_address",
    "representative_name": "signatory_name",
    "representative_designation": "signatory_designation",
    "signatory_address": "signatory_address",
    "gstin": "gstin",
    "pan": "pan",
    "cin": "cin",
}
TYPE_LABEL = {
    ContractType.SPACE_LEASE: "Space-based rental / lease contract",
    ContractType.COWORKING_LICENCE: "Coworking space licence agreement",
    TemplateType.BOOKING_AGREEMENT: "One-time booking agreement",
}

# --- what a customer may be asked for ---------------------------------------------------------


@dataclass(frozen=True)
class CustomerField:
    key: str
    label: str
    max_length: int
    pattern: str | None = None
    choices: tuple[str, ...] = ()
    hint: str = ""


CUSTOMER_FIELDS: dict[str, CustomerField] = {
    f.key: f
    for f in (
        CustomerField(
            "entity_type", "Individual or company", 20, choices=("INDIVIDUAL", "COMPANY")
        ),
        CustomerField("legal_name", "Legal name", 200),
        CustomerField("company_name", "Registered business name", 200),
        CustomerField("address", "Registered or correspondence address", 500),
        CustomerField("representative_name", "Authorised representative", 200),
        CustomerField("representative_designation", "Representative's designation", 120),
        CustomerField("phone", "Contact phone", 32, pattern=r"^\+?[0-9 ()-]{7,20}$"),
        CustomerField("email", "Contact email", 320, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
        CustomerField(
            "gstin",
            "GSTIN",
            15,
            pattern=r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$",
            hint="15 characters, e.g. 36ABCDE1234F1Z5",
        ),
        CustomerField("pan", "PAN", 10, pattern=r"^[A-Z]{5}[0-9]{4}[A-Z]$", hint="e.g. ABCDE1234F"),
        CustomerField(
            "cin",
            "CIN",
            21,
            pattern=r"^[LU][0-9]{5}[A-Z]{2}[0-9]{4}[A-Z]{3}[0-9]{6}$",
            hint="21 characters, e.g. U72200TG2015PTC123456",
        ),
        CustomerField("signatory_address", "Signatory's address (if different)", 500),
    )
}

# --- what a template may contain ---------------------------------------------------------------

# Rows of a space schedule (15 Dec 2026), one per space with its own dates and amounts:
# {%tr for space in spaces %} for this contract (every seat of a several-seat contract), or
# {%tr for space in tenant_spaces %} for all of the tenant's current contracts at this
# property, so one agreement can list two cabins without merging their contracts.
SPACE_ROW = {
    "space.name": "Space row: space name",
    "space.code": "Space row: space code",
    "space.floor": "Space row: floor",
    "space.portion": "Space row: portion",
    "space.contract": "Space row: contract reference",
    "space.start_date": "Space row: commencement date",
    "space.end_date": "Space row: end date",
    "space.rent": "Space row: monthly rent",
    "space.maintenance": "Space row: monthly maintenance",
    "space.deposit": "Space row: security deposit",
    "space.billing": "Space row: billing frequency",
}
COMMON_PLACEHOLDERS = {
    **SPACE_ROW,
    "contract.reference": "Contract reference",
    "contract.type": "Contract type",
    "contract.start_date": "Start date",
    "contract.end_date": "End date",
    "contract.terms": "Agreed terms (from the contract)",
    "booking.reference": "Booking reference",
    "tenant.name": "Tenant name on record",
    "property.name": "Property name",
    "property.address": "Property address",
    "property.city": "Property city",
    "building.name": "Building",
    "floor.name": "Floor",
    "space.name": "Space",
    "space.type": "Space type",
    "space.area_sqft": "Space area (sq ft)",
    "space.capacity": "Space capacity",
    "pricing.amount": "Approved monthly amount",
    "pricing.billing_period": "Billing period",
    "pricing.deposit": "Security deposit",
    "pricing.currency": "Currency",
    "document.generated_on": "Date generated",
    "document.reference": "The document's own unique reference",
    # Phase 4B
    "pricing.amount_words": "Approved monthly amount in words",
    "pricing.deposit_words": "Security deposit in words",
    "contract.other_charges": "Other charges (as entered)",
    "proposal.reference": "Proposal reference",
    "proposal.accepted_on": "Proposal accepted on",
    "company.legal_name": "Company legal name",
    "company.registered_address": "Company registered address",
    "company.signatory_name": "Company signatory",
    "company.signatory_designation": "Company signatory's designation",
    "company.signatory_address": "Company signatory's address",
    "company.gstin": "Company GSTIN",
    "company.pan": "Company PAN",
    "company.cin": "Company CIN",
    # Phase B3 (D8, D10): category and its details, as recorded on the contract.
    "contract.category": "Contract category",
    "contract.lock_in_period": "Lock-in period (as entered)",
    "contract.notice_period": "Notice period (as entered)",
    "contract.expected_headcount": "Expected headcount (Commercial)",
    "contract.occupants": "Number of occupants (Office)",
    "contract.government_department": "Government department",
    "contract.government_order_reference": "Government order reference",
    "contract.vehicle_registration": "Vehicle registration (Parking)",
    "contract.main_contract_reference": "Main contract reference (linked Parking)",
    # 1 Dec 2026 (migration 0030), as recorded on the contract.
    "pricing.maintenance": "Monthly maintenance charge",
    "pricing.maintenance_words": "Monthly maintenance charge in words",
    "contract.billing_frequency": "Billing frequency",
    "contract.gst": "GST, as agreed",
}
FREQUENCY_LABEL = {
    "MONTHLY": "Monthly",
    "QUARTERLY": "Quarterly",
    "HALF_YEARLY": "Half-yearly",
    "YEARLY": "Yearly",
}


def gst_text(treatment: str | None, rate: Any) -> str | None:
    if treatment == "EXEMPT":
        return "No GST"
    if treatment is None or rate is None:
        return None
    how = "included in the price" if treatment == "INCLUDED" else "added to the price"
    return f"{Decimal(rate).normalize():f}% GST, {how}"


CATEGORY_LABEL = {
    "SPACE": "Space",
    "OFFICE": "Office",
    "GOVERNMENT": "Government",
    "PARKING": "Parking",
    "COMMERCIAL": "Commercial",
}
# Each type has its own vocabulary; a licence template cannot use lease terms or vice versa.
TYPE_PLACEHOLDERS = {
    ContractType.SPACE_LEASE: {
        "lease.premises": "Leased premises",
        "lease.rent": "Monthly rent",
        "lease.commencement_date": "Lease commencement date",
        "lease.expiry_date": "Lease expiry date",
        "lease.rent_words": "Monthly rent in words",
    },
    ContractType.COWORKING_LICENCE: {
        "licence.workspace": "Licensed workspace",
        "licence.fee": "Licence fee",
        "licence.commencement_date": "Licence commencement date",
        "licence.expiry_date": "Licence expiry date",
        "licence.fee_words": "Licence fee in words",
        # The owner's names for the Coworking License Agreement (17 Nov 2026).
        **COWORKING_PLACEHOLDERS,
    },
}


# Printed in a preview where the stored document has its own reference.
PREVIEW_REFERENCE = "PREVIEW"


def clean_space_types(values: list[str]) -> list[str]:
    """The space types a template is for, sorted; empty: any type."""
    allowed = {t.value for t in SpaceType} - {SpaceType.NON_RENTABLE.value}
    wrong = sorted(set(values) - allowed)
    if wrong:
        raise BadRequestError(f"Not a space type a template can be for: {', '.join(wrong)}.")
    return sorted(set(values))


def pick_template(
    templates: list[ContractTemplate],
    *,
    property_id: uuid.UUID,
    category: str | None,
    space_types: set[str],
) -> ContractTemplate | None:
    """The template that applies, from ACTIVE templates of one type (D9.2, D8.6). One made
    for other space types never applies. Its own category comes before no category, then
    the property's own before the default, then its space type before any type."""
    applies = [
        t
        for t in templates
        if t.category in (category, None)
        and t.property_id in (property_id, None)
        and (not t.space_types or (space_types and space_types <= set(t.space_types)))
    ]
    return min(
        applies,
        key=lambda t: (t.category != category, t.property_id is None, not t.space_types),
        default=None,
    )


def template_reason(template: ContractTemplate) -> str:
    """Why this template was chosen, in words."""
    category = (
        f"for {CATEGORY_LABEL[template.category]} contracts"
        if template.category
        else "for any category"
    )
    parts = [] if template.contract_type == TemplateType.BOOKING_AGREEMENT else [category]
    parts.append("for this property" if template.property_id else "for every property")
    parts.append("for this type of space" if template.space_types else "for any type of space")
    return ", ".join(parts).capitalize() + "."


def check_stored(storage: ObjectStorage, path: str, sha256: str, what: str) -> bytes:
    """A stored file, only when it is still exactly the file that was recorded."""
    try:
        data = storage.get(path)
    except StorageError as exc:
        raise ConflictError(f"The {what} file could not be read. Try again later.") from exc
    if hashlib.sha256(data).hexdigest() != sha256:
        raise ConflictError(
            f"The stored {what} file is not the one that was recorded, so it is not used. "
            "Contact support."
        )
    return data


def fill_template(
    storage: ObjectStorage, template: ContractTemplate, context: dict[str, Any]
) -> bytes:
    from docxtpl import DocxTemplate
    from jinja2 import Environment, StrictUndefined

    source = check_stored(storage, template.object_path, template.sha256, "template")
    try:
        rendered = DocxTemplate(io.BytesIO(source))
        rendered.render(context, Environment(undefined=StrictUndefined), autoescape=True)
        out = io.BytesIO()
        rendered.save(out)
    except Exception as exc:  # the template is checked on approval; anything else is a fault
        raise ConflictError(
            "The agreement could not be generated from the template. The property team "
            "has to check the template."
        ) from exc
    return out.getvalue()


def missing_details(missing: list[str]) -> NoReturn:
    raise BadRequestError(
        "These details are needed before the agreement can be generated: "
        + ", ".join(missing)
        + ".",
        errors=[{"field": m, "message": "Required"} for m in missing],
    )


def _same_category(category: str | None):  # noqa: ANN202
    return (
        ContractTemplate.category.is_(None)
        if category is None
        else ContractTemplate.category == category
    )


def check_signers(signers: list[dict[str, Any]], signed_on: date) -> list[dict[str, Any]]:
    """Signers of a signed copy (agreement or addendum), cleaned. Each needs a party and
    a name; role, company and their own date are optional. Owner decision D11.3 (2 Nov
    2026): both the tenant and SIGMANIX must have signed. Dates are business dates (IST)
    and never in the future."""
    # The business date (Asia/Kolkata), not UTC: early-morning IST is still "yesterday"
    # in UTC, which would refuse a document signed today.
    if signed_on > business_today():
        raise BadRequestError("The signing date cannot be in the future.")
    clean = []
    for i, raw in enumerate(signers):
        party = str(raw.get("party") or "").upper()
        name = " ".join(str(raw.get("name") or "").split())
        designation = " ".join(str(raw.get("designation") or "").split()) or None
        company = " ".join(str(raw.get("company") or "").split()) or None
        if party not in SIGNER_PARTIES or not name or len(name) > 200:
            raise BadRequestError(f"Signer {i + 1}: give the party (tenant or company) and a name.")
        own_date = raw.get("signed_on")
        if isinstance(own_date, str) and own_date:
            own_date = date.fromisoformat(own_date)
        if own_date is not None and own_date > business_today():
            raise BadRequestError(f"Signer {i + 1}: the signing date cannot be in the future.")
        clean.append(
            {
                "party": party,
                "name": name,
                "designation": designation,
                "company": company,
                # Each signer's own date when they signed on different days; otherwise
                # the copy's signing date.
                "signed_on": (own_date or signed_on).isoformat(),
            }
        )
    parties = {s["party"] for s in clean}
    missing = [
        label
        for code, label in (("TENANT", "the tenant"), ("COMPANY", "SIGMANIX"))
        if code not in parties
    ]
    if missing:
        raise BadRequestError(
            "Both parties must have signed: add a signer for " + " and ".join(missing) + "."
        )
    return clean


_EXPR = re.compile(r"\{\{\s*(.*?)\s*\}\}", re.S)
_NAME = re.compile(r"^[a-z_]+(\.[a-z_]+)*$")


def allowed_placeholders(
    contract_type: TemplateType | ContractType,
    custom_fields: list[dict[str, Any]] | None = None,
) -> dict[str, str]:
    custom = {f"custom.{f['key']}": f["label"] for f in custom_fields or []}
    if contract_type == TemplateType.BOOKING_AGREEMENT:
        # A booking is not a contract: none of the contract or customer-detail names.
        return {**BOOKING_PLACEHOLDERS, **custom}
    customer = {f"customer.{k}": f.label for k, f in CUSTOMER_FIELDS.items()}
    return {**COMMON_PLACEHOLDERS, **TYPE_PLACEHOLDERS[contract_type], **customer, **custom}


def read_placeholders(data: bytes) -> list[str]:
    """Every {{ ... }} expression in the document body, headers and footers, as written
    (a filter such as |upper is ignored). Raises BadRequestError for a non-DOCX file."""
    from docxtpl import DocxTemplate

    if not data.startswith(b"PK"):
        raise BadRequestError("Upload a Word document (.docx).")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if "word/document.xml" not in archive.namelist():
                raise BadRequestError("Upload a Word document (.docx).")
        template = DocxTemplate(io.BytesIO(data))
        template.init_docx()
        parts = [template.get_xml()]
        for rel in template.docx.part.rels.values():
            if rel.reltype.endswith(("/header", "/footer")):
                parts.append(rel.target_part.blob.decode("utf-8"))
    except (zipfile.BadZipFile, KeyError, ValueError) as exc:
        raise BadRequestError("The file is not a readable Word document.") from exc
    found: list[str] = []
    for xml in parts:
        text = re.sub(r"<[^>]+>", "", template.patch_xml(xml))
        for expression in _EXPR.findall(text):
            name = expression.split("|", 1)[0].strip()
            if name not in found:
                found.append(name)
    return found


def unknown_placeholders(
    names: list[str],
    contract_type: TemplateType | ContractType,
    custom_fields: list[dict[str, Any]] | None = None,
) -> list[str]:
    allowed = allowed_placeholders(contract_type, custom_fields)
    return [n for n in names if not _NAME.match(n) or n not in allowed]


_KEY = re.compile(r"^[a-z][a-z_]{0,39}$")


def clean_custom_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A template's own fields (Phase 4B): key, label, type (text, number or date) and
    required. Filled as {{ custom.<key> }}. Raises BadRequestError with every problem."""
    errors: list[dict[str, str]] = []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    if len(fields) > 50:
        raise BadRequestError("A template has at most 50 custom fields.")
    for i, raw in enumerate(fields):
        key = str(raw.get("key") or "").strip()
        label = " ".join(str(raw.get("label") or "").split())
        kind = str(raw.get("type") or "text").strip().lower()
        where = f"custom_fields[{i}]"
        if not _KEY.match(key):
            errors.append({"field": where, "message": "Key: lowercase letters and _ only."})
        elif key in seen:
            errors.append({"field": where, "message": f"Key {key} is used twice."})
        elif key in RESERVED_FIELDS:
            errors.append({"field": where, "message": f"Key {key} is reserved."})
        if not label or len(label) > 120:
            errors.append({"field": where, "message": "Label: 1 to 120 characters."})
        if kind not in CUSTOM_FIELD_TYPES:
            errors.append({"field": where, "message": "Type: text, number or date."})
        seen.add(key)
        out.append(
            {"key": key, "label": label, "type": kind, "required": bool(raw.get("required"))}
        )
    if errors:
        raise BadRequestError("Some custom fields are not valid.", errors=errors)
    return out


def _custom_value(spec: dict[str, Any], raw: object) -> str | None:
    """Check one entered value against its field type; returns the stored text."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if not isinstance(raw, str | int | float):
        raise ValueError("Must be text.")
    value = " ".join(str(raw).split()) if spec["type"] != "text" else str(raw).strip()
    if spec["type"] == "number":
        try:
            Decimal(value.replace(",", ""))
        except ArithmeticError as exc:
            raise ValueError("Must be a number.") from exc
        value = value.replace(",", "")
    elif spec["type"] == "date":
        try:
            date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError("Must be a date (YYYY-MM-DD).") from exc
    if len(value) > 5000:
        raise ValueError("At most 5000 characters.")
    return value


# --- formatting -------------------------------------------------------------------------------


def _day(value: date | None) -> str | None:
    return value.strftime("%d %B %Y") if value else None


def _money(value: Decimal | None) -> str | None:
    if value is None:
        return None
    whole, _, cents = f"{Decimal(value):.2f}".partition(".")
    # Indian grouping: 1,15,500.00
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ",".join([*groups, tail]) + "." + cents


def _words(value: Decimal | None) -> str | None:
    return rupees_in_words(value) if value is not None else None


def _nest(flat: dict[str, Any]) -> dict[str, Any]:
    nested: dict[str, Any] = {}
    for key, value in flat.items():
        here = nested
        *parents, last = key.split(".")
        for part in parents:
            here = here.setdefault(part, {})
        here[last] = value
    return nested


# --- the service -------------------------------------------------------------------------------


@dataclass
class TypeDecision:
    contract_type: ContractType | None
    source: str | None  # "contract" or "space"
    problem: str | None


# Which statuses each step may start from (an explicit state machine; nothing else moves a
# document). SIGNED is only set by uploading the signed copy; SUPERSEDED only by generating
# a newer document.
TRANSITIONS: dict[DocumentStatus, tuple[DocumentStatus, ...]] = {
    DocumentStatus.APPROVED: (DocumentStatus.GENERATED,),
    DocumentStatus.SENT_FOR_SIGNATURE: (DocumentStatus.APPROVED,),
    DocumentStatus.PARTIALLY_SIGNED: (DocumentStatus.APPROVED, DocumentStatus.SENT_FOR_SIGNATURE),
    DocumentStatus.REJECTED: (
        DocumentStatus.APPROVED,
        DocumentStatus.SENT_FOR_SIGNATURE,
        DocumentStatus.PARTIALLY_SIGNED,
    ),
}
NEEDS_NOTE = {
    DocumentStatus.PARTIALLY_SIGNED: "Say who has signed so far.",
    DocumentStatus.REJECTED: "Give the reason it was refused.",
}
# Unsigned documents that a newer generation replaces.
REPLACEABLE = (
    DocumentStatus.GENERATED,
    DocumentStatus.APPROVED,
    DocumentStatus.SENT_FOR_SIGNATURE,
    DocumentStatus.PARTIALLY_SIGNED,
)
# Waiting for signatures: these can expire under the agreement policy.
AWAITING_SIGNATURE = (
    DocumentStatus.APPROVED,
    DocumentStatus.SENT_FOR_SIGNATURE,
    DocumentStatus.PARTIALLY_SIGNED,
)


def _status_words(status: str) -> str:
    return status.lower().replace("_", " ")


def _days(value: int | None) -> str:
    return "not set" if value is None else f"{value} days"


def expiry_of(document: ContractDocument, days: int | None) -> datetime | None:
    """When an unsigned document stops being valid, counted from when it was given for
    signing (or approved). None: it does not expire (signed, superseded, rejected, still
    under review, or no policy set; nothing is assumed)."""
    if days is None or document.status not in AWAITING_SIGNATURE:
        return None
    start = document.sent_at or document.approved_at
    return start + timedelta(days=days) if start else None


def is_expired(document: ContractDocument, days: int | None, now: datetime) -> bool:
    end = expiry_of(document, days)
    return end is not None and now >= end


class AgreementService:
    def __init__(
        self, session: Session, actor: AppUser | None, storage: ObjectStorage | None = None
    ) -> None:
        self.session = session
        self.actor = actor
        self.storage = storage

    # --- templates -------------------------------------------------------------------------

    def upload_template(
        self,
        *,
        contract_type: TemplateType,
        name: str,
        data: bytes,
        original_name: str,
        property_id: uuid.UUID | None,
        required_fields: list[str],
        notes: str | None,
        custom_fields: list[dict[str, Any]] | None = None,
        category: ContractCategory | None = None,
        space_types: list[str] | None = None,
    ) -> ContractTemplate:
        kinds = clean_space_types(space_types or [])
        if contract_type == TemplateType.BOOKING_AGREEMENT and (category or required_fields):
            raise BadRequestError(
                "A booking agreement template has no category and asks for no customer "
                "details; its values come from the booking and the tenant's record."
            )
        custom = clean_custom_fields(custom_fields or [])
        if len(data) > MAX_TEMPLATE_BYTES:
            raise BadRequestError("The template is larger than 5 MB.")
        if property_id is not None:
            require(self.session, Property, property_id, "Property")
        unknown_fields = [f for f in required_fields if f not in CUSTOMER_FIELDS]
        if unknown_fields:
            raise BadRequestError(f"Unknown customer field(s): {', '.join(unknown_fields)}.")
        placeholders = read_placeholders(data)
        used = [n.split(".", 1)[1] for n in placeholders if n.startswith("customer.")]
        fields = list(dict.fromkeys([*required_fields, *(u for u in used if u in CUSTOMER_FIELDS)]))
        scope = (
            ContractTemplate.property_id == property_id
            if property_id
            else ContractTemplate.property_id.is_(None)
        )
        same_scope = (
            ContractTemplate.contract_type == contract_type,
            _same_category(category),
            ContractTemplate.space_types == kinds,
            scope,
        )
        self._lock_templates()
        sha256 = hashlib.sha256(data).hexdigest()
        # The same file may come with other fields (an approved template's are fixed), or
        # bring back a retired one. An exact copy of one in use or waiting adds nothing.
        for same in self.session.scalars(
            select(ContractTemplate).where(
                *same_scope,
                ContractTemplate.sha256 == sha256,
                ContractTemplate.status != TemplateStatus.RETIRED,
            )
        ):
            if same.custom_fields == custom and set(same.required_fields) == set(fields):
                raise ConflictError(
                    f'This template is already here: "{same.name}" v{same.version} '
                    f"({same.status.lower()}), with the same file and fields."
                )
        version = (
            self.session.scalar(select(func.max(ContractTemplate.version)).where(*same_scope)) or 0
        ) + 1
        template = ContractTemplate(
            id=uuid.uuid4(),
            contract_type=contract_type,
            category=category,
            space_types=kinds,
            property_id=property_id,
            name=name.strip(),
            version=version,
            status=TemplateStatus.DRAFT,
            bucket=self._storage().bucket,
            original_name=(original_name or "template.docx")[-255:],
            size_bytes=len(data),
            sha256=sha256,
            placeholders=placeholders,
            required_fields=fields,
            notes=notes,
            custom_fields=custom,
            uploaded_by=self.actor.id if self.actor else None,
        )
        template.object_path = f"contracts/templates/{template.id}.docx"
        self._storage().put(template.object_path, data, DOCX)
        try:
            self.session.add(template)
            flush(self.session)
            self._log(
                "uploaded",
                "contract_templates",
                template.id,
                template.property_id,
                f'Contract template "{template.name}" v{version} uploaded.',
            )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            self._discard(template.object_path)
            raise
        return template

    def approve_template(self, template_id: uuid.UUID) -> ContractTemplate:
        """Approve a DRAFT and make it the ACTIVE template for its type and scope; the
        previously active one is retired (it stays, with every document made from it).
        Space types may not overlap another active template of the same scope, so exactly
        one template can apply."""
        self._lock_templates()
        template = self._template(template_id, refresh=True)
        if template.status != TemplateStatus.DRAFT:
            raise ConflictError(f"A {template.status.lower()} template cannot be approved.")
        unknown = unknown_placeholders(
            template.placeholders, TemplateType(template.contract_type), template.custom_fields
        )
        if unknown:
            raise ConflictError(
                "The template uses placeholders this system does not fill: "
                + ", ".join(unknown)
                + ". Correct the document and upload it again."
            )
        now = datetime.now(UTC)
        scope = (
            ContractTemplate.property_id == template.property_id
            if template.property_id
            else ContractTemplate.property_id.is_(None)
        )
        active = list(
            self.session.scalars(
                select(ContractTemplate)
                .where(
                    ContractTemplate.contract_type == template.contract_type,
                    _same_category(template.category),
                    ContractTemplate.status == TemplateStatus.ACTIVE,
                    scope,
                )
                .execution_options(populate_existing=True)
            )
        )
        for current in active:
            both = set(current.space_types) & set(template.space_types)
            if both and current.space_types != template.space_types:
                raise ConflictError(
                    f'"{current.name}" v{current.version} is already active for '
                    + ", ".join(t.replace("_", " ").lower() for t in sorted(both))
                    + ". Retire it first, or upload this template for other space types."
                )
        for current in active:
            if current.space_types == template.space_types:
                current.status = TemplateStatus.RETIRED
                current.retired_at = now
        flush(self.session)
        template.status = TemplateStatus.ACTIVE
        template.approved_by = self.actor.id if self.actor else None
        template.approved_at = now
        self._log(
            "approved",
            "contract_templates",
            template.id,
            template.property_id,
            f'Contract template "{template.name}" v{template.version} approved and active.',
        )
        commit(self.session)
        return template

    def set_custom_fields(
        self, template_id: uuid.UUID, fields: list[dict[str, Any]]
    ) -> ContractTemplate:
        """A draft's own fields (Phase 4B). An approved template's fields are fixed, so
        documents already made from it stay explainable; upload a new version instead."""
        self._lock_templates()
        template = self._template(template_id, refresh=True)
        if template.status != TemplateStatus.DRAFT:
            raise ConflictError(
                "Only a draft template's custom fields can change. Upload a new version."
            )
        template.custom_fields = clean_custom_fields(fields)
        self._log(
            "custom_fields_changed",
            "contract_templates",
            template.id,
            template.property_id,
            f'Contract template "{template.name}" v{template.version}: custom fields set '
            f"({len(template.custom_fields)}).",
        )
        commit(self.session)
        return template

    def retire_template(self, template_id: uuid.UUID) -> ContractTemplate:
        self._lock_templates()
        template = self._template(template_id, refresh=True)
        if template.status == TemplateStatus.RETIRED:
            raise ConflictError("The template is already retired.")
        if template.status == TemplateStatus.DRAFT:
            template.approved_at = datetime.now(UTC)  # a draft is retired without use
        template.status = TemplateStatus.RETIRED
        template.retired_at = datetime.now(UTC)
        self._log(
            "retired",
            "contract_templates",
            template.id,
            template.property_id,
            f'Contract template "{template.name}" v{template.version} retired.',
        )
        commit(self.session)
        return template

    def templates(
        self, contract_type: TemplateType | None = None, status: TemplateStatus | None = None
    ) -> list[ContractTemplate]:
        statement = select(ContractTemplate).order_by(
            ContractTemplate.contract_type,
            ContractTemplate.property_id,
            ContractTemplate.version.desc(),
        )
        if contract_type:
            statement = statement.where(ContractTemplate.contract_type == contract_type)
        if status:
            statement = statement.where(ContractTemplate.status == status)
        return list(self.session.scalars(statement))

    def template_link(self, template_id: uuid.UUID, expires_in: int = 600) -> str:
        return self._storage().signed_url(self._template(template_id).object_path, expires_in).url

    # --- type and template for a contract ------------------------------------------------

    def decide_type(self, contract: TenantOccupancy) -> TypeDecision:
        space = self.session.get(Space, contract.space_id) if contract.space_id else None
        own = ContractType(contract.contract_type) if contract.contract_type else None
        from_space = (
            ContractType(space.contract_type) if space is not None and space.contract_type else None
        )
        if own and from_space and own != from_space:
            return TypeDecision(
                None,
                None,
                f"The contract is set to {TYPE_LABEL[own].lower()} but its space is set to "
                f"{TYPE_LABEL[from_space].lower()}. The property team must resolve this.",
            )
        if own:
            return TypeDecision(own, "contract", None)
        if from_space:
            return TypeDecision(from_space, "space", None)
        return TypeDecision(
            None,
            None,
            "The contract type (space lease or coworking licence) has not been set by the "
            "property team yet.",
        )

    def select_template(
        self,
        contract_type: ContractType,
        property_id: uuid.UUID,
        category: str | None = None,
        space_types: set[str] | None = None,
    ) -> ContractTemplate | None:
        return pick_template(
            self.templates(contract_type, TemplateStatus.ACTIVE),  # type: ignore[arg-type]
            property_id=property_id,
            category=category,
            space_types=space_types or set(),
        )

    def space_types(self, contract: TenantOccupancy) -> set[str]:
        """The types of every space the agreement covers (a several-seat contract: all of
        them). Empty for a whole property, which only a template for any type fits."""
        ids = {m.space_id for m in group_members(self.session, contract)}
        if None in ids:
            return set()
        return set(self.session.scalars(select(Space.space_type).where(Space.id.in_(ids))))

    def plan(self, contract: TenantOccupancy, *, admin: bool = False) -> dict[str, Any]:
        """Where the agreement for a contract stands: type, template, fields, problems.

        `admin` (Phase 4B, Option A): the property team may generate while the contract is
        still PENDING; generating never approves, activates or holds anything. Customers
        (admin=False) still need an approved (ACTIVE) contract, as before."""
        decision = self.decide_type(contract)
        template = (
            self.select_template(
                decision.contract_type,
                contract.property_id,
                contract.category,
                self.space_types(contract),
            )
            if decision.contract_type
            else None
        )
        problem = decision.problem
        if problem is None and contract.category:
            # D10: a categorised contract prints its details; ask for them first.
            from app.services.contracts import ContractService

            missing = ContractService(self.session)._missing(contract)
            if missing:
                problem = "Before the agreement is made, record: " + ", ".join(missing) + "."
        if problem is None and template is None:
            label = TYPE_LABEL[decision.contract_type].lower()
            others = self.templates(decision.contract_type, TemplateStatus.ACTIVE)  # type: ignore[arg-type]
            problem = (
                f"No approved {label} template is for this contract's property, category and "
                "type of space. The property team must upload and approve one."
                if others
                else f"No approved {label} template is active "
                "yet. The property team must upload and approve one."
            )
        if (
            problem is None
            and contract.group_id
            and self._signed(contract)
            and not any(d.status == DocumentStatus.SIGNED for d in self._documents(contract.id))
        ):
            problem = (
                "The agreement signed for another seat of this contract covers this seat too; "
                "a new one is not generated."
            )
        if problem is None and not admin and self._in_signing(contract):
            problem = (
                "The property team has approved your agreement, so it is no longer generated "
                "again here. Ask them for any change."
            )
        saved = contract.customer_details or {}
        suggested = self._suggestions(contract)
        fields = [
            {
                "key": key,
                "label": CUSTOMER_FIELDS[key].label,
                "hint": CUSTOMER_FIELDS[key].hint,
                "choices": list(CUSTOMER_FIELDS[key].choices),
                "value": saved.get(key),
                "suggested": None if saved.get(key) else suggested.get(key),
            }
            for key in (template.required_fields if template else [])
        ]
        missing: list[str] = []
        if template is not None and problem is None:
            values, missing = self._values(contract, template)
        allowed = (
            (ContractStatus.PENDING, ContractStatus.ACTIVE) if admin else (ContractStatus.ACTIVE,)
        )
        if problem is None and contract.status not in allowed:
            problem = (
                f"A {contract.status.lower()} contract's agreement is not generated."
                if admin
                else "The property team must approve the contract before its agreement is "
                "generated."
            )
        return {
            "contract_type": decision.contract_type,
            "contract_type_label": TYPE_LABEL.get(decision.contract_type)
            if decision.contract_type
            else None,
            "type_source": decision.source,
            "template": template,
            "template_reason": template_reason(template) if template else None,
            "fields": fields,
            "missing": missing,
            "problem": problem,
            "can_generate": problem is None and not missing,
        }

    # --- customer details ------------------------------------------------------------------

    def save_details(self, contract: TenantOccupancy, values: dict[str, Any]) -> dict[str, Any]:
        """Validate and keep the customer's details. Only known fields are accepted."""
        errors = []
        clean: dict[str, Any] = {}
        for key, raw in values.items():
            spec = CUSTOMER_FIELDS.get(key)
            if spec is None:
                errors.append({"field": key, "message": "Not a field this agreement uses."})
                continue
            if raw is None or (isinstance(raw, str) and not raw.strip()):
                clean[key] = None
                continue
            if not isinstance(raw, str):
                errors.append({"field": key, "message": "Must be text."})
                continue
            multiline = key in ("address", "signatory_address")
            value = raw.strip() if multiline else " ".join(raw.split())
            if key in ("gstin", "pan", "cin"):
                value = value.upper().replace(" ", "")
            if key == "email":
                value = value.lower()
            if len(value) > spec.max_length:
                errors.append({"field": key, "message": f"At most {spec.max_length} characters."})
            elif spec.choices and value not in spec.choices:
                errors.append({"field": key, "message": f"One of {', '.join(spec.choices)}."})
            elif spec.pattern and not re.match(spec.pattern, value):
                errors.append({"field": key, "message": f"Not a valid {spec.label}."})
            else:
                clean[key] = value
        if errors:
            raise BadRequestError("Some details are not valid.", errors=errors)
        if any(d.status == DocumentStatus.SIGNED for d in self._documents(contract.id)):
            raise ConflictError("The agreement is signed; its details can no longer change.")
        merged = {**(contract.customer_details or {}), **clean}
        contract.customer_details = {k: v for k, v in merged.items() if v is not None}
        commit(self.session)
        return contract.customer_details

    # --- generation ------------------------------------------------------------------------

    def generate(self, contract: TenantOccupancy, *, admin: bool = False) -> ContractDocument:
        """Fill the template; never approves or activates the contract, holds no space."""
        self._lock_agreement(contract)
        template, values = self._ready(contract, admin=admin)
        documents = self._documents(contract.id, refresh=True)
        input_hash = hashlib.sha256(
            json.dumps(
                {"template": str(template.id), "values": values}, sort_keys=True, default=str
            ).encode()
        ).hexdigest()
        for document in documents:
            if document.input_hash == input_hash and document.status not in (
                DocumentStatus.SUPERSEDED,
                DocumentStatus.REJECTED,  # refused: the same details make a new document
            ):
                return document  # same inputs: the same document, nothing new is made

        number = self.session.scalar(select(agreement_reference_seq.next_value()))
        reference = f"AG-{business_today().year}-{number:06d}"
        # After the hash, so the new reference alone never makes a new document.
        if "document.reference" in values:
            values["document.reference"] = reference
        storage = self._storage()
        data = fill_template(storage, template, _nest(values))
        document = ContractDocument(
            id=uuid.uuid4(),
            reference=reference,
            contract_id=contract.id,
            template_id=template.id,
            template_version=template.version,
            contract_type=template.contract_type,
            status=DocumentStatus.GENERATED,
            bucket=storage.bucket,
            file_name=f"{contract.reference}-{template.contract_type.lower()}-v{template.version}.docx",
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            input_hash=input_hash,
            data=values,
            generated_by=self.actor.id if self.actor else None,
        )
        document.object_path = f"contracts/documents/{contract.id}/{document.id}.docx"
        storage.put(document.object_path, data, DOCX)
        try:
            now = datetime.now(UTC)
            for older in documents:
                if older.status in REPLACEABLE:
                    older.status = DocumentStatus.SUPERSEDED
                    older.superseded_at = now
            self.session.add(document)
            flush(self.session)
            self._log(
                "generated",
                "contract_documents",
                document.id,
                contract.property_id,
                f"Agreement {reference} for {contract.reference} generated from template "
                f'"{template.name}" v{template.version}.',
            )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            self._discard(document.object_path)
            raise
        return document

    def preview(self, contract: TenantOccupancy) -> list[dict[str, Any]]:
        """The text a new agreement would have now (administrators). Uses the same checks,
        template and values as generating; stores nothing and uses no reference."""
        template, values = self._ready(contract, admin=True)
        return document_blocks(fill_template(self._storage(), template, _nest(values)))

    def document_preview(self, document: ContractDocument) -> list[dict[str, Any]]:
        """The text of a stored document, from its unchanged file."""
        return document_blocks(
            check_stored(self._storage(), document.object_path, document.sha256, "agreement")
        )

    def _ready(
        self, contract: TenantOccupancy, *, admin: bool
    ) -> tuple[ContractTemplate, dict[str, Any]]:
        """The template and values for a new document, or why there cannot be one."""
        if self._signed(contract):
            raise ConflictError("This agreement is already signed; a new one is not generated.")
        plan = self.plan(contract, admin=admin)
        if plan["problem"]:
            raise ConflictError(plan["problem"])
        values, missing = self._values(contract, plan["template"])
        if missing:
            missing_details(missing)
        return plan["template"], values

    def advance(
        self, document_id: uuid.UUID, to: DocumentStatus, note: str | None = None
    ) -> ContractDocument:
        """An administrator moves a document one step (TRANSITIONS): approve, send, record a
        partial signature (who has signed: ``note``) or a refusal (the reason: ``note``).
        SIGNED is never set here: only the uploaded signed copy records it."""
        document = self._locked_document(document_id)
        if to == DocumentStatus.SIGNED:
            # Phase 4B: a signature is recorded only with its evidence.
            raise ConflictError(
                "Upload the signed copy (PDF) to record the signature; it can no longer be "
                "marked signed without it."
            )
        if document.status not in TRANSITIONS.get(to, ()):
            raise ConflictError(
                f"A {_status_words(document.status)} document cannot be marked {_status_words(to)}."
            )
        text_note = (note or "").strip() or None
        if to in NEEDS_NOTE and text_note is None:
            raise BadRequestError(NEEDS_NOTE[to])
        if text_note is not None and len(text_note) > 2000:
            raise BadRequestError("Keep the note under 2,000 characters.")
        now = datetime.now(UTC)
        document.status = to
        by = self.actor.id if self.actor else None
        if to == DocumentStatus.APPROVED:
            document.approved_at, document.approved_by = now, by
        elif to == DocumentStatus.SENT_FOR_SIGNATURE:
            document.sent_at, document.sent_by = now, by
        elif to == DocumentStatus.PARTIALLY_SIGNED:
            document.partially_signed_at, document.partially_signed_by = now, by
            document.signature_note = text_note
        else:  # REJECTED
            document.rejected_at, document.rejected_by = now, by
            document.rejection_reason = text_note
        contract = self.session.get(TenantOccupancy, document.contract_id)
        detail = f" Note: {text_note}" if text_note else ""
        self._log(
            to.lower(),
            "contract_documents",
            document.id,
            contract.property_id if contract else None,
            f"Agreement {document.reference} ({document.file_name}) marked "
            f"{_status_words(to)}.{detail}",
        )
        commit(self.session)
        return document

    # --- unsigned agreement expiry (migration 0041) -----------------------------------------

    def policy(self) -> AgreementPolicy:
        """The agreement policy; an unset one (no expiry) when none was saved yet."""
        return self.session.get(AgreementPolicy, 1) or AgreementPolicy(
            id=1, unsigned_expiry_days=None
        )

    def set_policy(self, unsigned_expiry_days: int | None) -> AgreementPolicy:
        if unsigned_expiry_days is not None and not 1 <= unsigned_expiry_days <= 365:
            raise BadRequestError("The expiry period is 1 to 365 days, or empty for none.")
        policy = self.session.get(AgreementPolicy, 1, with_for_update=True)
        if policy is None:
            policy = AgreementPolicy(id=1)
            self.session.add(policy)
        before = policy.unsigned_expiry_days
        policy.unsigned_expiry_days = unsigned_expiry_days
        policy.updated_by = self.actor.id if self.actor else None
        policy.updated_at = datetime.now(UTC)
        flush(self.session)
        self._log(
            "updated",
            "agreement_policy",
            None,
            None,
            "Unsigned agreement expiry changed from "
            f"{_days(before)} to {_days(unsigned_expiry_days)}.",
        )
        commit(self.session)
        return policy

    def documents(self, contract_id: uuid.UUID) -> list[ContractDocument]:
        return self._documents(contract_id)

    # --- Phase 4B: prefill, contract fields, signed copies -----------------------------------

    def _statuses(self, contract: TenantOccupancy) -> set[str]:
        """Of every agreement document of the contract, all its seats included (one
        agreement covers them all)."""
        ids = [m.id for m in group_members(self.session, contract)]
        return set(
            self.session.scalars(
                select(ContractDocument.status).where(ContractDocument.contract_id.in_(ids))
            )
        )

    def _signed(self, contract: TenantOccupancy) -> bool:
        return DocumentStatus.SIGNED in self._statuses(contract)

    def _in_signing(self, contract: TenantOccupancy) -> bool:
        """Approved or given for signing: only the property team may replace it now."""
        return bool(
            self._statuses(contract)
            & {
                DocumentStatus.APPROVED,
                DocumentStatus.SENT_FOR_SIGNATURE,
                DocumentStatus.PARTIALLY_SIGNED,
            }
        )

    def _lock_agreement(self, contract: TenantOccupancy) -> None:
        """One change at a time to the documents of a contract (and of all its seats).
        Without it, generating at the moment a signed copy is uploaded could mark the
        signed agreement superseded."""
        key = f"agreement:{contract.group_id or contract.id}"
        self.session.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(key, 0))))
        self.session.refresh(contract)

    def _locked_document(self, document_id: uuid.UUID) -> ContractDocument:
        contract_id = self.session.scalar(
            select(ContractDocument.contract_id).where(ContractDocument.id == document_id)
        )
        if contract_id is None:
            raise NotFoundError("Document not found.")
        self._lock_agreement(require(self.session, TenantOccupancy, contract_id, "Contract"))
        return self.session.scalars(
            select(ContractDocument)
            .where(ContractDocument.id == document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).one()

    def prefill_preview(self, contract: TenantOccupancy) -> list[dict[str, Any]]:
        """What the tenant's record would put in the agreement details, next to what is
        saved now. Nothing changes until the admin applies it."""
        tenant = self.session.get(Tenant, contract.tenant_id)
        saved = contract.customer_details or {}
        source: dict[str, str | None] = {
            "legal_name": (tenant.company_name or tenant.name) if tenant else None,
            "company_name": tenant.company_name if tenant else None,
            "entity_type": (
                (tenant.entity_type or ("COMPANY" if tenant.company_name else None))
                if tenant
                else None
            ),
            "email": tenant.email if tenant else None,
            "phone": tenant.phone if tenant else None,
        }
        for key, column in TENANT_PREFILL.items():
            source[key] = getattr(tenant, column) if tenant else None
        out = []
        for key, value in source.items():
            current = saved.get(key)
            out.append(
                {
                    "key": key,
                    "label": CUSTOMER_FIELDS[key].label,
                    "current": current,
                    "source": value,
                    "differs": bool(value) and value != current,
                }
            )
        return out

    def apply_prefill(self, contract: TenantOccupancy, keys: list[str]) -> dict[str, Any]:
        """Copy the chosen fields from the tenant's record into this contract's own
        details (the contract keeps its copy; later tenant edits do not change it)."""
        preview = {row["key"]: row for row in self.prefill_preview(contract)}
        unknown = [k for k in keys if k not in preview]
        if unknown:
            raise BadRequestError(f"Not a prefill field: {', '.join(unknown)}.")
        values = {k: preview[k]["source"] for k in keys if preview[k]["source"]}
        if not values:
            raise BadRequestError("The tenant's record has nothing to copy for those fields.")
        saved = self.save_details(contract, values)
        self._log(
            "prefilled",
            "tenant_occupancies",
            contract.id,
            contract.property_id,
            f"Agreement details for {contract.reference} copied from the tenant's record: "
            + ", ".join(CUSTOMER_FIELDS[k].label for k in values)
            + ".",
        )
        commit(self.session)
        return saved

    def save_contract_fields(
        self, contract: TenantOccupancy, values: dict[str, Any], *, admin: bool = False
    ) -> dict[str, Any]:
        """Values for the applicable template's own fields, and other charges."""
        if self._signed(contract):
            raise ConflictError("The agreement is signed; its details can no longer change.")
        plan = self.plan(contract, admin=admin)
        template: ContractTemplate | None = plan["template"]
        specs = {f["key"]: f for f in (template.custom_fields if template else [])}
        specs["other_charges"] = {"key": "other_charges", "label": "Other charges", "type": "text"}
        errors = []
        clean: dict[str, Any] = {}
        for key, raw in values.items():
            spec = specs.get(key)
            if spec is None:
                errors.append({"field": key, "message": "Not a field of this agreement."})
                continue
            try:
                clean[key] = _custom_value(spec, raw)
            except ValueError as exc:
                errors.append({"field": key, "message": str(exc)})
        if errors:
            raise BadRequestError("Some contract fields are not valid.", errors=errors)
        merged = {**(contract.contract_fields or {}), **clean}
        contract.contract_fields = {k: v for k, v in merged.items() if v is not None}
        if clean:
            self._log(
                "contract_fields_saved",
                "tenant_occupancies",
                contract.id,
                contract.property_id,
                f"Contract fields for {contract.reference} saved: "
                + ", ".join(specs[k]["label"] for k in clean)
                + ".",
            )
        commit(self.session)
        return contract.contract_fields

    def signed_copies(self, document_id: uuid.UUID) -> list[ContractSignedCopy]:
        return list(
            self.session.scalars(
                select(ContractSignedCopy)
                .where(ContractSignedCopy.document_id == document_id)
                .order_by(ContractSignedCopy.created_at.desc(), ContractSignedCopy.id)
            )
        )

    def current_copies(self, document_ids: set[uuid.UUID]) -> dict[uuid.UUID, ContractSignedCopy]:
        if not document_ids:
            return {}
        return {
            c.document_id: c
            for c in self.session.scalars(
                select(ContractSignedCopy).where(
                    ContractSignedCopy.document_id.in_(document_ids),
                    ContractSignedCopy.replaced_at.is_(None),
                )
            )
        }

    def upload_signed_copy(
        self,
        document_id: uuid.UUID,
        *,
        data: bytes,
        file_name: str,
        signed_on: date,
        signers: list[dict[str, Any]],
        notes: str | None,
        replace_reason: str | None = None,
    ) -> ContractSignedCopy:
        """Store the scan of the paper-signed agreement and mark the document SIGNED.
        Evidence of a paper signature, not a verified digital signature. Never activates
        the contract. A current copy is replaced only with a reason; the old one stays."""
        document = self._locked_document(document_id)
        contract = require(self.session, TenantOccupancy, document.contract_id, "Contract")
        if document.status != DocumentStatus.SIGNED and self._signed(contract):
            raise ConflictError(
                "Another agreement for this contract is already signed. It covers every seat "
                "and is never replaced."
            )
        if len(data) > MAX_SIGNED_COPY_BYTES:
            raise BadRequestError("The signed copy is larger than 20 MB.")
        if not data.startswith(b"%PDF-"):
            raise BadRequestError("Upload the signed copy as a PDF file.")
        # The business date (Asia/Kolkata), not UTC: early-morning IST is still "yesterday"
        # in UTC, which would refuse a document signed today.
        clean_signers = check_signers(signers, signed_on)
        current = self.current_copies({document.id}).get(document.id)
        reason = (replace_reason or "").strip() or None
        if current is not None and reason is None:
            raise ConflictError(
                "This agreement already has a signed copy. Replacing it needs a reason; the "
                "current copy is kept."
            )
        if current is None and reason is not None:
            raise BadRequestError("There is no signed copy to replace.")
        if current is None and document.status not in (
            DocumentStatus.APPROVED,
            DocumentStatus.SENT_FOR_SIGNATURE,
            DocumentStatus.PARTIALLY_SIGNED,  # the last signatures arrive with the copy
            DocumentStatus.SIGNED,  # signed before copies were kept: add its evidence
        ):
            raise ConflictError(
                f"A {document.status.lower().replace('_', ' ')} document cannot be signed. "
                "Approve it first."
            )
        storage = self._storage()
        copy = ContractSignedCopy(
            id=uuid.uuid4(),
            document_id=document.id,
            contract_id=document.contract_id,
            bucket=storage.bucket,
            file_name=(file_name or "signed.pdf")[-255:],
            size_bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            signed_on=signed_on,
            signers=clean_signers,
            notes=(notes or "").strip() or None,
            uploaded_by=self.actor.id if self.actor else None,
        )
        copy.object_path = f"contracts/signed/{document.contract_id}/{copy.id}.pdf"
        storage.put(copy.object_path, data, PDF)
        try:
            now = datetime.now(UTC)
            if current is not None:
                current.replaced_at = now
                current.replace_reason = reason
                flush(self.session)
            first_signature = document.status != DocumentStatus.SIGNED
            document.status = DocumentStatus.SIGNED
            if first_signature or document.signed_at is None:
                document.signed_at = now
            self.session.add(copy)
            flush(self.session)
            names = ", ".join(s["name"] for s in clean_signers)
            self._log(
                "signed_copy_replaced" if current else "signed_copy_uploaded",
                "contract_documents",
                document.id,
                contract.property_id,
                (
                    f"Signed copy of {document.file_name} replaced. Reason: {reason}"
                    if current
                    else f"Signed copy of {document.file_name} uploaded (signed on "
                    f"{signed_on.isoformat()} by {names}); the agreement is recorded as "
                    "signed on paper."
                ),
            )
            from app.services.lead_progress import leads_of_contracts, record_progress

            leads = leads_of_contracts(self.session, [document.contract_id])
            if leads:
                record_progress(
                    self.session, self.actor, leads, f"signed copy of {document.file_name}"
                )
            commit(self.session)
        except BaseException:
            self.session.rollback()
            self._discard(copy.object_path)
            raise
        return copy

    def signed_copy_link(self, copy_id: uuid.UUID, expires_in: int = 300) -> str:
        copy = self.session.get(ContractSignedCopy, copy_id)
        if copy is None:
            raise NotFoundError("Signed copy not found.")
        return self._storage().signed_url(copy.object_path, expires_in).url

    def document_link(self, document: ContractDocument, expires_in: int = 300) -> str:
        return self._storage().signed_url(document.object_path, expires_in).url

    # --- helpers -----------------------------------------------------------------------------

    def _values(
        self, contract: TenantOccupancy, template: ContractTemplate
    ) -> tuple[dict[str, Any], list[str]]:
        """The value of every placeholder the template uses, and the labels of any
        placeholder without a value."""
        available = self._facts(contract, ContractType(template.contract_type))
        details = contract.customer_details or {}
        for key in CUSTOMER_FIELDS:
            available[f"customer.{key}"] = details.get(key)
        entered = contract.contract_fields or {}
        optional: set[str] = set()
        for spec in template.custom_fields or []:
            name = f"custom.{spec['key']}"
            available[name] = entered.get(spec["key"])
            if not spec.get("required"):
                optional.add(name)
        if details.get("entity_type") == "INDIVIDUAL":
            # A person has no CIN, GSTIN or company (14 Dec 2026): never required of them.
            optional |= INDIVIDUAL_OPTIONAL
        labels = allowed_placeholders(ContractType(template.contract_type), template.custom_fields)
        values: dict[str, Any] = {}
        missing: list[str] = []
        if ContractType(template.contract_type) == ContractType.COWORKING_LICENCE:
            optional |= COWORKING_OPTIONAL
            if any(n.startswith("item.") for n in template.placeholders):
                # Rows of the membership table ({%tr for item in membership_items %}).
                values["membership_items"] = available.get("membership_items") or []
                if not values["membership_items"]:
                    missing.append(
                        "Membership table (needs the agreed fee on the contract and a monthly "
                        "pricing rule with GST for the space)"
                    )
        if any(n.startswith("space.") for n in template.placeholders):
            values["spaces"], values["tenant_spaces"] = self._space_rows(contract)
        for name in template.placeholders:
            if name.startswith(("item.", "space.")):
                continue  # a loop variable, filled row by row
            value = available.get(name)
            if value is None or value == "":
                if name in optional:
                    values[name] = ""  # an optional field left empty prints nothing
                else:
                    missing.append(labels.get(name, name))
            else:
                values[name] = value
        for spec in template.custom_fields or []:
            if (
                spec.get("required")
                and not entered.get(spec["key"])
                and spec["label"] not in missing
            ):
                missing.append(spec["label"])
        person = details.get("entity_type") == "INDIVIDUAL"
        for key in template.required_fields:
            if person and f"customer.{key}" in INDIVIDUAL_OPTIONAL:
                continue  # a template's company fields are never asked of a person
            if not details.get(key) and CUSTOMER_FIELDS[key].label not in missing:
                missing.append(CUSTOMER_FIELDS[key].label)
        return values, missing

    def _space_rows(
        self, contract: TenantOccupancy
    ) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
        """This contract's spaces, and all of the tenant's current contracts at the same
        property: each with its own dates and amounts, as stored on its contract."""
        from app.services.coworking_terms import money

        def row(c: TenantOccupancy) -> dict[str, str]:
            space = self.session.get(Space, c.space_id) if c.space_id else None
            floor = self.session.get(Floor, space.floor_id) if space and space.floor_id else None
            parent = (
                self.session.get(Space, space.parent_space_id)
                if space and space.parent_space_id
                else None
            )
            amount = lambda v: money(v) if v is not None else ""  # noqa: E731
            return {
                "name": space.name if space else "The whole property",
                "code": (space.code or "") if space else "",
                "floor": floor.name if floor else "",
                "portion": parent.name if parent and parent.space_type == "PORTION" else "",
                "contract": c.reference,
                "start_date": f"{c.start_date:%d %b %Y}",
                "end_date": f"{c.end_date:%d %b %Y}" if c.end_date else "Ongoing",
                "rent": amount(c.monthly_rent),
                "maintenance": amount(c.maintenance_charge),
                "deposit": amount(c.security_deposit),
                "billing": FREQUENCY_LABEL[c.billing_frequency or "MONTHLY"],
            }

        own = [row(c) for c in group_members(self.session, contract)]
        current = self.session.scalars(
            select(TenantOccupancy)
            .where(
                TenantOccupancy.tenant_id == contract.tenant_id,
                TenantOccupancy.property_id == contract.property_id,
                TenantOccupancy.status.in_((ContractStatus.ACTIVE, ContractStatus.PENDING)),
            )
            .order_by(TenantOccupancy.start_date, TenantOccupancy.reference)
        )
        return own, [row(c) for c in current]

    def _facts(self, contract: TenantOccupancy, contract_type: ContractType) -> dict[str, Any]:
        prop = self.session.get(Property, contract.property_id)
        space = self.session.get(Space, contract.space_id) if contract.space_id else None
        floor = self.session.get(Floor, space.floor_id) if space and space.floor_id else None
        building = (
            self.session.get(Building, space.building_id) if space and space.building_id else None
        )
        booking = self.session.get(Booking, contract.booking_id) if contract.booking_id else None
        tenant = self.session.get(Tenant, contract.tenant_id)
        address = full_address(prop)
        members = group_members(self.session, contract)
        seat_names = (
            [
                s.name
                for s in self.session.scalars(
                    select(Space)
                    .where(Space.id.in_({m.space_id for m in members if m.space_id}))
                    .order_by(Space.name)
                )
            ]
            if len(members) > 1
            else []
        )
        rents = [m.monthly_rent for m in members]
        monthly_rent = (
            sum(rents) if all(r is not None for r in rents) else None  # type: ignore[misc]
        )
        # A group's deposit is the sum of the deposits entered on its seats (a contract made
        # from a proposal carries it on its first seat). A single contract: its own.
        deposits = [m.security_deposit for m in members if m.security_deposit is not None]
        deposit = sum(deposits) if deposits else None
        premises = ", ".join(
            p
            for p in (
                ", ".join(seat_names)
                if seat_names
                else (space.name if space else "The whole property"),
                floor.name if floor else None,
                building.name if building else None,
                prop.name if prop else None,
            )
            if p
        )
        charges = [m.maintenance_charge for m in members if m.maintenance_charge is not None]
        maintenance = sum(charges) if charges else None
        facts: dict[str, Any] = {
            "pricing.maintenance": _money(maintenance),  # type: ignore[arg-type]
            "pricing.maintenance_words": _words(maintenance),  # type: ignore[arg-type]
            "contract.billing_frequency": FREQUENCY_LABEL[contract.billing_frequency or "MONTHLY"],
            "contract.gst": gst_text(contract.gst_treatment, contract.gst_rate),
            "contract.reference": contract.reference,
            "contract.type": TYPE_LABEL[contract_type],
            "contract.start_date": _day(contract.start_date),
            "contract.end_date": _day(contract.end_date),
            "contract.terms": contract.terms,
            "booking.reference": booking.reference if booking else None,
            "tenant.name": tenant.name if tenant else None,
            "property.name": prop.name if prop else None,
            "property.address": address,
            "property.city": prop.city if prop else None,
            "building.name": building.name if building else None,
            "floor.name": floor.name if floor else None,
            "space.name": space.name if space else "The whole property",
            "space.type": space.space_type.replace("_", " ").title() if space else "Property",
            "space.area_sqft": f"{space.area_sqft:,}" if space and space.area_sqft else None,
            "space.capacity": str(space.capacity) if space and space.capacity else None,
            "pricing.amount": _money(monthly_rent),
            "pricing.billing_period": "Monthly" if monthly_rent is not None else None,
            "pricing.deposit": _money(deposit),  # type: ignore[arg-type]
            "pricing.amount_words": _words(monthly_rent),  # type: ignore[arg-type]
            "pricing.deposit_words": _words(deposit),  # type: ignore[arg-type]
            "pricing.currency": contract.currency,
            "document.generated_on": _day(business_today()),  # IST date, not UTC
            "document.reference": PREVIEW_REFERENCE,  # generate() puts in the real one
            "contract.other_charges": (contract.contract_fields or {}).get("other_charges"),
            "contract.category": CATEGORY_LABEL.get(contract.category or ""),
            "contract.lock_in_period": contract.lock_in_period,
            "contract.notice_period": contract.notice_period,
            "contract.expected_headcount": str(contract.expected_headcount)
            if contract.expected_headcount
            else None,
            "contract.occupants": str(contract.occupants) if contract.occupants else None,
            "contract.government_department": contract.government_department,
            "contract.government_order_reference": contract.government_order_reference,
            "contract.vehicle_registration": contract.vehicle_registration,
            "contract.main_contract_reference": self.session.scalar(
                select(TenantOccupancy.reference).where(
                    TenantOccupancy.id == contract.main_contract_id
                )
            )
            if contract.main_contract_id
            else None,
        }
        proposal = (
            self.session.get(Proposal, contract.proposal_id) if contract.proposal_id else None
        )
        facts["proposal.reference"] = proposal.reference if proposal else None
        facts["proposal.accepted_on"] = _day(proposal.accepted_on) if proposal else None
        # The company profile of the property, copied into the document when it is made.
        profile = (
            self.session.get(CompanyProfile, prop.company_profile_id)
            if prop and prop.company_profile_id
            else None
        )
        for key in COMPANY_KEYS:
            facts[f"company.{key}"] = getattr(profile, key) if profile else None
        if contract_type == ContractType.SPACE_LEASE:
            facts.update(
                {
                    "lease.premises": premises,
                    "lease.rent": facts["pricing.amount"],
                    "lease.commencement_date": facts["contract.start_date"],
                    "lease.expiry_date": facts["contract.end_date"],
                    "lease.rent_words": facts["pricing.amount_words"],
                }
            )
        else:
            facts.update(
                {
                    "licence.workspace": premises,
                    "licence.fee": facts["pricing.amount"],
                    "licence.commencement_date": facts["contract.start_date"],
                    "licence.expiry_date": facts["contract.end_date"],
                    "licence.fee_words": facts["pricing.amount_words"],
                }
            )
            from app.services.coworking_terms import coworking_values

            facts.update(
                coworking_values(
                    self.session,
                    contract,
                    list(members),
                    prop=prop,
                    building=building,
                    floor=floor,
                    profile=profile,
                    premises=premises,
                    address=address,
                    generated_on=business_today(),
                )
            )
        return facts

    def _suggestions(self, contract: TenantOccupancy) -> dict[str, str]:
        tenant = self.session.get(Tenant, contract.tenant_id)
        if tenant is None:
            return {}
        out = {
            "legal_name": tenant.company_name or tenant.name,
            "company_name": tenant.company_name,
            "email": tenant.email,
            "phone": tenant.phone,
            "entity_type": tenant.entity_type or ("COMPANY" if tenant.company_name else None),
        }
        return {k: v for k, v in out.items() if v}

    def _documents(
        self, contract_id: uuid.UUID, *, refresh: bool = False
    ) -> list[ContractDocument]:
        return list(
            self.session.scalars(
                select(ContractDocument)
                .where(ContractDocument.contract_id == contract_id)
                .order_by(ContractDocument.created_at.desc(), ContractDocument.id)
                .execution_options(populate_existing=refresh)
            )
        )

    def _lock_templates(self) -> None:
        """One template change at a time, so versions and the active one never clash."""
        key = func.hashtextextended("contract-templates", 0)
        self.session.execute(select(func.pg_advisory_xact_lock(key)))

    def _template(self, template_id: uuid.UUID, *, refresh: bool = False) -> ContractTemplate:
        template = self.session.get(ContractTemplate, template_id, populate_existing=refresh)
        if template is None:
            raise NotFoundError("Template not found.")
        return template

    def _storage(self) -> ObjectStorage:
        if self.storage is None:
            raise ConflictError("File storage is not configured on the server.")
        return self.storage

    def _discard(self, path: str) -> None:
        # Left for purge_orphans if this fails; no row refers to it.
        with contextlib.suppress(StorageError):
            self._storage().delete(path)

    def _log(
        self,
        action: str,
        entity_type: str,
        entity_id: uuid.UUID | None,
        property_id: uuid.UUID | None,
        message: str,
    ) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            property_id=property_id,
            message=message[:500],
        )
