"""CRM core (Phase 3A): leads, interests, notes, follow-up tasks, duplicate warnings.
Phase 4A: proposals, and linking a lead to a tenant record.

Admin only. Nothing here creates a contract, allocation, booking or account, holds
inventory or sends messages.
"""

import json
import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Form, Query, Response, UploadFile

from app.api.dependencies import CurrentAdmin, DbSession, ListParams
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED, _error
from app.core.errors import BadRequestError
from app.models.enums import LeadImportFileType, LeadSource, LeadStage
from app.schemas.common import Page
from app.schemas.crm import (
    ContactCreate,
    ContactRead,
    DeclineLead,
    DuplicateCheck,
    DuplicateMatch,
    HoldLead,
    InterestCreate,
    InterestRead,
    LeadCreate,
    LeadPipeline,
    LeadRead,
    LeadUpdate,
    NoteCreate,
    NoteRead,
    OwnerRead,
    ProposalAccept,
    ProposalClose,
    ProposalCreate,
    ProposalRead,
    ProposalUpdate,
    ReopenLead,
    StageChange,
    TaskCreate,
    TaskRead,
    TaskUpdate,
    TenantFromLead,
    TenantLink,
    TenantUnlink,
)
from app.schemas.lead_import import ImportBatchRead, ImportBatchSummary, ImportPreview
from app.services.crm import CrmService
from app.services.lead_import_files import MAX_FILE_BYTES, template
from app.services.lead_imports import LeadImportService
from app.services.lead_pipeline import LeadPipelineService
from app.services.proposals import ProposalService

router = APIRouter(prefix="/crm", tags=["CRM"], responses=PROTECTED)
BAD = {400: _error("The request breaks a CRM rule (owner, property, space or values).")}
STAGE = {409: _error("The lead is declined or on hold, or its contract decides its stage.")}
CLOSE = {409: _error("Already closed (or already open), or the lead has a contract.")}
STEP = {409: _error("Not possible in the proposal's current status.")}
LINK = {
    409: _error(
        "Already linked; or, for a new tenant, possible matches need confirmation (listed in "
        "`conflicts`)."
    )
}


@router.get("/leads", response_model=Page[LeadRead], summary="List leads")
def list_leads(
    admin: CurrentAdmin,
    session: DbSession,
    query: ListParams,
    stage: LeadStage | None = None,
    source: LeadSource | None = None,
    owner_id: uuid.UUID | None = None,
    property_id: uuid.UUID | None = None,
    created_from: date | None = None,
    created_to: date | None = None,
    prospect: bool | None = None,
    tenant_id: uuid.UUID | None = None,
    closed: Literal["OPEN", "DECLINED", "ON_HOLD"] | None = None,
) -> Page[LeadRead]:
    """Newest first. `search` matches reference, company, contact name, email and phone.
    Dates are calendar days in the business time zone, both included. `prospect`: leads
    with (true) or without (false) a proposal that is not withdrawn. `tenant_id`: leads
    linked to that tenant. `closed`: open, declined or on-hold leads only."""
    items, total = CrmService(session, admin).leads(
        query,
        stage=stage,
        source=source,
        owner_id=owner_id,
        property_id=property_id,
        created_from=created_from,
        created_to=created_to,
        prospect=prospect,
        tenant_id=tenant_id,
        closed=closed,
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.post(
    "/leads", response_model=LeadRead, status_code=201, responses=BAD, summary="Create a lead"
)
def create_lead(admin: CurrentAdmin, session: DbSession, body: LeadCreate) -> LeadRead:
    """Starts at New. Possible duplicates do not stop it: check them with
    /leads/check-duplicates before, or /leads/{id}/duplicates after."""
    return CrmService(session, admin).create(body.model_dump())


@router.post(
    "/leads/check-duplicates",
    response_model=list[DuplicateMatch],
    summary="Possible duplicates for given details",
)
def check_duplicates(
    admin: CurrentAdmin, session: DbSession, body: DuplicateCheck
) -> list[DuplicateMatch]:
    """Leads and tenants with the same normalised email, phone or company. Warning only:
    nothing is merged, refused or changed."""
    return CrmService(session, admin).check_duplicates(**body.model_dump())


@router.get("/owners", response_model=list[OwnerRead], summary="Administrators who can own leads")
def owners(admin: CurrentAdmin, session: DbSession) -> list[OwnerRead]:
    return CrmService(session, admin).owners()


@router.get("/leads/{lead_id}", response_model=LeadRead, responses=NOT_FOUND, summary="A lead")
def get_lead(admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID) -> LeadRead:
    return CrmService(session, admin).get(lead_id)


@router.patch(
    "/leads/{lead_id}",
    response_model=LeadRead,
    responses={**NOT_FOUND, **BAD},
    summary="Update a lead",
)
def update_lead(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: LeadUpdate
) -> LeadRead:
    """The source never changes; the stage has its own endpoint."""
    return CrmService(session, admin).update(lead_id, body.model_dump(exclude_unset=True))


@router.post(
    "/leads/{lead_id}/stage",
    response_model=LeadRead,
    responses={**NOT_FOUND, **STAGE},
    summary="Move a lead to a stage",
)
def change_stage(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: StageChange
) -> LeadRead:
    """Any sales stage, forward or back, while the lead is open and no contract decides it."""
    return CrmService(session, admin).change_stage(lead_id, body.stage)


@router.get("/pipeline", response_model=LeadPipeline, summary="Leads by stage, for the board")
def lead_pipeline(
    admin: CurrentAdmin,
    session: DbSession,
    property_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    source: LeadSource | None = None,
    search: Annotated[str | None, Query(max_length=200)] = None,
) -> LeadPipeline:
    """Open leads by stage (then Contract Prepared and Won, from contracts), and the
    declined and on-hold leads. At most 50 cards a column, with each column's total."""
    return LeadPipelineService(session, admin).board(
        property_id=property_id, owner_id=owner_id, source=source, search=search
    )


@router.get(
    "/leads/{lead_id}/contacts",
    response_model=list[ContactRead],
    responses=NOT_FOUND,
    summary="Contacts logged with a lead, newest first",
)
def list_contacts(admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID) -> list[ContactRead]:
    return LeadPipelineService(session, admin).contacts(lead_id)


@router.post(
    "/leads/{lead_id}/contacts",
    response_model=ContactRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD},
    summary="Log a call, message, email, visit or meeting",
)
def log_contact(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: ContactCreate
) -> ContactRead:
    """Kept as logged: never edited or deleted. A next follow-up date adds a follow-up for
    the lead's owner. The first contact that reached a New lead moves it to Contacted."""
    return LeadPipelineService(session, admin).log_contact(lead_id, body.model_dump())


@router.post(
    "/leads/{lead_id}/decline",
    response_model=LeadRead,
    responses={**NOT_FOUND, **BAD, **CLOSE},
    summary="Mark a lead declined, with the reason",
)
def decline_lead(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: DeclineLead
) -> LeadRead:
    return LeadPipelineService(session, admin).decline(lead_id, body.reason, body.note)


@router.post(
    "/leads/{lead_id}/hold",
    response_model=LeadRead,
    responses={**NOT_FOUND, **BAD, **CLOSE},
    summary="Put a lead on hold until a date to check back",
)
def hold_lead(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: HoldLead
) -> LeadRead:
    return LeadPipelineService(session, admin).hold(lead_id, body.until, body.note)


@router.post(
    "/leads/{lead_id}/reopen",
    response_model=LeadRead,
    responses={**NOT_FOUND, **CLOSE},
    summary="Reopen a declined or on-hold lead",
)
def reopen_lead(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: ReopenLead
) -> LeadRead:
    return LeadPipelineService(session, admin).reopen(lead_id, body.note)


@router.get(
    "/leads/{lead_id}/duplicates",
    response_model=list[DuplicateMatch],
    responses=NOT_FOUND,
    summary="Possible duplicates of a lead",
)
def lead_duplicates(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID
) -> list[DuplicateMatch]:
    return CrmService(session, admin).duplicates_of(lead_id)


# --- lead-tenant link (Phase 4A) ------------------------------------------------------------


@router.post(
    "/leads/{lead_id}/tenant",
    response_model=LeadRead,
    responses={**NOT_FOUND, **BAD, **LINK},
    summary="Link a lead to an existing tenant",
)
def link_tenant(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: TenantLink
) -> LeadRead:
    """The lead and its history are kept. Gives no client-app access and creates no
    contract or account. A lead already linked is refused: unlink it first."""
    return CrmService(session, admin).link_tenant(lead_id, body.tenant_id)


@router.post(
    "/leads/{lead_id}/tenant/new",
    response_model=LeadRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD, **LINK},
    summary="Create a tenant from a lead and link it",
)
def create_tenant_from_lead(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: TenantFromLead
) -> LeadRead:
    """One step: the tenant is created and linked, or nothing is. If existing tenants may
    be the same (email, phone or company), the answer is 409 with them in `conflicts`
    unless `confirm_despite_matches` is true."""
    values = body.model_dump(exclude={"confirm_despite_matches"})
    return CrmService(session, admin).create_tenant_from_lead(
        lead_id, values, confirmed=body.confirm_despite_matches
    )


@router.post(
    "/leads/{lead_id}/tenant/unlink",
    response_model=LeadRead,
    responses={**NOT_FOUND, **BAD, **LINK},
    summary="Unlink a lead from its tenant",
)
def unlink_tenant(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: TenantUnlink
) -> LeadRead:
    """Needs a reason, recorded in the lead's and the tenant's history. Nothing else
    changes."""
    return CrmService(session, admin).unlink_tenant(lead_id, body.reason)


# --- proposals (Phase 4A) ------------------------------------------------------------------


@router.get(
    "/leads/{lead_id}/proposals",
    response_model=list[ProposalRead],
    responses=NOT_FOUND,
    summary="A lead's proposals, newest first",
)
def list_proposals(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID
) -> list[ProposalRead]:
    return ProposalService(session, admin).for_lead(lead_id)


@router.post(
    "/leads/{lead_id}/proposals",
    response_model=ProposalRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD},
    summary="Make a proposal (a draft)",
)
def create_proposal(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: ProposalCreate
) -> ProposalRead:
    """At any lead stage. Holds no space and creates no contract."""
    return ProposalService(session, admin).create(lead_id, body.model_dump())


@router.get(
    "/proposals/{proposal_id}",
    response_model=ProposalRead,
    responses=NOT_FOUND,
    summary="A proposal",
)
def get_proposal(admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID) -> ProposalRead:
    return ProposalService(session, admin).get(proposal_id)


@router.patch(
    "/proposals/{proposal_id}",
    response_model=ProposalRead,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Edit a draft proposal",
)
def update_proposal(
    admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID, body: ProposalUpdate
) -> ProposalRead:
    """Only a draft. A sent proposal is revised by making a new one."""
    return ProposalService(session, admin).update(proposal_id, body.model_dump(exclude_unset=True))


@router.post(
    "/proposals/{proposal_id}/send",
    response_model=ProposalRead,
    responses={**NOT_FOUND, **STEP},
    summary="Mark a draft as sent",
)
def send_proposal(admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID) -> ProposalRead:
    """Records that it was given to the lead. Nothing is emailed."""
    return ProposalService(session, admin).send(proposal_id)


@router.post(
    "/proposals/{proposal_id}/accept",
    response_model=ProposalRead,
    responses={**NOT_FOUND, **BAD, **STEP},
    summary="Record the lead's acceptance",
)
def accept_proposal(
    admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID, body: ProposalAccept
) -> ProposalRead:
    """A sent proposal only, with the date and how it was accepted. At most one accepted
    proposal per lead. Creates no contract, allocation, booking or tenant."""
    return ProposalService(session, admin).accept(proposal_id, body.model_dump())


@router.post(
    "/proposals/{proposal_id}/reject",
    response_model=ProposalRead,
    responses={**NOT_FOUND, **STEP},
    summary="Record that the lead declined",
)
def reject_proposal(
    admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID, body: ProposalClose
) -> ProposalRead:
    return ProposalService(session, admin).reject(proposal_id, body.reason)


@router.post(
    "/proposals/{proposal_id}/withdraw",
    response_model=ProposalRead,
    responses={**NOT_FOUND, **STEP},
    summary="Withdraw a draft or sent proposal",
)
def withdraw_proposal(
    admin: CurrentAdmin, session: DbSession, proposal_id: uuid.UUID, body: ProposalClose
) -> ProposalRead:
    return ProposalService(session, admin).withdraw(proposal_id, body.reason)


@router.get(
    "/leads/{lead_id}/interests",
    response_model=list[InterestRead],
    responses=NOT_FOUND,
    summary="Properties and spaces of interest",
)
def list_interests(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID
) -> list[InterestRead]:
    return CrmService(session, admin).interests(lead_id)


@router.post(
    "/leads/{lead_id}/interests",
    response_model=InterestRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD, **CONFLICT},
    summary="Add a property or space of interest",
)
def add_interest(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: InterestCreate
) -> InterestRead:
    """Records interest only: no booking, contract or hold."""
    return CrmService(session, admin).add_interest(lead_id, body.model_dump())


@router.delete(
    "/leads/{lead_id}/interests/{interest_id}",
    status_code=204,
    responses=NOT_FOUND,
    summary="Remove an interest",
)
def remove_interest(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, interest_id: uuid.UUID
) -> None:
    CrmService(session, admin).remove_interest(lead_id, interest_id)


@router.get(
    "/leads/{lead_id}/notes", response_model=list[NoteRead], responses=NOT_FOUND, summary="Notes"
)
def list_notes(admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID) -> list[NoteRead]:
    return CrmService(session, admin).notes(lead_id)


@router.post(
    "/leads/{lead_id}/notes",
    response_model=NoteRead,
    status_code=201,
    responses=NOT_FOUND,
    summary="Add a note",
)
def add_note(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: NoteCreate
) -> NoteRead:
    return CrmService(session, admin).add_note(lead_id, body.body)


@router.patch(
    "/leads/{lead_id}/notes/{note_id}",
    response_model=NoteRead,
    responses=NOT_FOUND,
    summary="Edit a note",
)
def update_note(
    admin: CurrentAdmin,
    session: DbSession,
    lead_id: uuid.UUID,
    note_id: uuid.UUID,
    body: NoteCreate,
) -> NoteRead:
    return CrmService(session, admin).update_note(lead_id, note_id, body.body)


@router.delete(
    "/leads/{lead_id}/notes/{note_id}",
    status_code=204,
    responses=NOT_FOUND,
    summary="Delete a note",
)
def delete_note(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, note_id: uuid.UUID
) -> None:
    CrmService(session, admin).delete_note(lead_id, note_id)


@router.get(
    "/leads/{lead_id}/tasks",
    response_model=Page[TaskRead],
    responses=NOT_FOUND,
    summary="A lead's follow-ups",
)
def list_lead_tasks(
    admin: CurrentAdmin,
    session: DbSession,
    lead_id: uuid.UUID,
    query: ListParams,
    due: Annotated[str, Query(pattern="^(overdue|today|upcoming|open|done|all)$")] = "all",
) -> Page[TaskRead]:
    items, total = CrmService(session, admin).tasks(query, lead_id=lead_id, due=due)
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.post(
    "/leads/{lead_id}/tasks",
    response_model=TaskRead,
    status_code=201,
    responses={**NOT_FOUND, **BAD},
    summary="Add a follow-up",
)
def add_task(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, body: TaskCreate
) -> TaskRead:
    return CrmService(session, admin).add_task(lead_id, body.model_dump())


@router.patch(
    "/leads/{lead_id}/tasks/{task_id}",
    response_model=TaskRead,
    responses={**NOT_FOUND, **BAD},
    summary="Update, complete or reopen a follow-up",
)
def update_task(
    admin: CurrentAdmin,
    session: DbSession,
    lead_id: uuid.UUID,
    task_id: uuid.UUID,
    body: TaskUpdate,
) -> TaskRead:
    return CrmService(session, admin).update_task(
        lead_id, task_id, body.model_dump(exclude_unset=True)
    )


@router.delete(
    "/leads/{lead_id}/tasks/{task_id}",
    status_code=204,
    responses=NOT_FOUND,
    summary="Delete a follow-up",
)
def delete_task(
    admin: CurrentAdmin, session: DbSession, lead_id: uuid.UUID, task_id: uuid.UUID
) -> None:
    CrmService(session, admin).delete_task(lead_id, task_id)


@router.get("/tasks", response_model=Page[TaskRead], summary="Follow-ups across all leads")
def list_tasks(
    admin: CurrentAdmin,
    session: DbSession,
    query: ListParams,
    due: Annotated[str, Query(pattern="^(overdue|today|upcoming|open|done|all)$")] = "open",
    owner_id: uuid.UUID | None = None,
    lead_id: uuid.UUID | None = None,
) -> Page[TaskRead]:
    """Due dates are compared with today's date in the business time zone. Open tasks are
    listed by due date, oldest first. Nothing is sent: these are in-app reminders only."""
    items, total = CrmService(session, admin).tasks(
        query, lead_id=lead_id, due=due, owner_id=owner_id
    )
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


# --- spreadsheet import (Phase 3B-1) ----------------------------------------------------

_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_IMPORT_ERRORS = {
    400: _error("The file or its mapping cannot be used."),
    413: _error("The file is larger than 5 MB."),
    415: _error("Not an .xlsx or .csv file, or a workbook with macros."),
}


def _read_upload(file: UploadFile) -> bytes:
    # One byte more than allowed, so an oversized file is recognised without reading it all.
    return file.file.read(MAX_FILE_BYTES + 1)


def _json_list(text: str | None, name: str) -> list[object] | None:
    if text is None or not text.strip():
        return None
    try:
        value = json.loads(text)
    except ValueError as exc:
        raise BadRequestError(f"{name} must be a JSON list.") from exc
    if not isinstance(value, list):
        raise BadRequestError(f"{name} must be a JSON list.")
    return value


def _mapping(text: str | None) -> list[str | None] | None:
    value = _json_list(text, "mapping")
    if value is not None and not all(v is None or isinstance(v, str) for v in value):
        raise BadRequestError("mapping must list a field name or null for each column.")
    return value  # type: ignore[return-value]


@router.get(
    "/imports/template",
    response_class=Response,
    responses={200: {"content": {_XLSX: {}, "text/csv": {}}}},
    summary="Blank lead import template",
)
def import_template(
    admin: CurrentAdmin, format: LeadImportFileType = LeadImportFileType.XLSX
) -> Response:
    """The header row of the import template, as .xlsx (default) or CSV UTF-8."""
    xlsx = format == LeadImportFileType.XLSX
    return Response(
        content=template(format),
        media_type=_XLSX if xlsx else "text/csv; charset=utf-8",
        headers={
            "Content-Disposition": "attachment; "
            f'filename="lead-import-template.{"xlsx" if xlsx else "csv"}"'
        },
    )


@router.post(
    "/imports/preview",
    response_model=ImportPreview,
    responses=_IMPORT_ERRORS,
    summary="Read and check a lead spreadsheet without saving anything",
)
def preview_import(
    admin: CurrentAdmin,
    session: DbSession,
    file: UploadFile,
    mapping: Annotated[
        str | None,
        Form(description="JSON list: a field name or null for each column. Omit to match headers."),
    ] = None,
) -> ImportPreview:
    """Multipart form. .xlsx or .csv, at most 5 MB and 2,000 data rows; the first sheet is
    read. Every row is checked like a lead entered by hand and compared with existing
    leads and tenants (email, phone, company; never names alone) and with the other rows.
    Nothing is saved: no lead and no import record."""
    return LeadImportService(session, admin).preview(
        _read_upload(file), file.filename, _mapping(mapping)
    )


@router.post(
    "/imports",
    response_model=ImportBatchRead,
    status_code=201,
    responses={**_IMPORT_ERRORS, **CONFLICT},
    summary="Import a previewed lead spreadsheet",
)
def run_import(
    admin: CurrentAdmin,
    session: DbSession,
    file: UploadFile,
    fingerprint: Annotated[
        str, Form(pattern="^[0-9a-f]{64}$", description="From the preview of this file.")
    ],
    mapping: Annotated[str | None, Form(description="As used for the preview.")] = None,
    skip_rows: Annotated[
        str | None, Form(description="JSON list of row numbers the admin chose to skip.")
    ] = None,
) -> ImportBatchRead:
    """The same file again: every row is checked again, then the valid rows not skipped
    are created in one transaction (all or nothing) with source EXCEL at Lead Created.
    Rows with errors are left out and reported. Possible duplicates are imported with a
    warning unless skipped; nothing is merged. The file itself is not kept."""
    skips = _json_list(skip_rows, "skip_rows") or []
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in skips):
        raise BadRequestError("skip_rows must list row numbers.")
    return LeadImportService(session, admin).run(
        _read_upload(file),
        file.filename,
        _mapping(mapping),
        set(skips),
        fingerprint,  # type: ignore[arg-type]
    )


@router.get("/imports", response_model=Page[ImportBatchSummary], summary="Lead import history")
def list_imports(
    admin: CurrentAdmin, session: DbSession, query: ListParams
) -> Page[ImportBatchSummary]:
    """Newest first. Search matches the file name."""
    items, total = LeadImportService(session, admin).batches(query)
    return Page(items=items, total=total, page=query.page, page_size=query.page_size)


@router.get(
    "/imports/{import_id}",
    response_model=ImportBatchRead,
    responses=NOT_FOUND,
    summary="One import and each row's outcome",
)
def get_import(admin: CurrentAdmin, session: DbSession, import_id: uuid.UUID) -> ImportBatchRead:
    return LeadImportService(session, admin).get(import_id)


@router.get(
    "/imports/{import_id}/report",
    response_class=Response,
    responses={**NOT_FOUND, 200: {"content": {"text/csv": {}}}},
    summary="Each row's outcome as CSV",
)
def import_report(admin: CurrentAdmin, session: DbSession, import_id: uuid.UUID) -> Response:
    """For Excel: values starting with =, +, - or @ are prefixed with ' so they are shown
    as text and never run as formulas."""
    name, content = LeadImportService(session, admin).report_csv(import_id)
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in name)
    return Response(
        content=content,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe}"'},
    )
