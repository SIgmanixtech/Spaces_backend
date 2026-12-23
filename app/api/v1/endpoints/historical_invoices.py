"""Historical invoices: issued before this app, recorded with their original numbers.
Administrators only. A preview changes nothing; recording needs the word IMPORT."""

import uuid

from fastapi import APIRouter, UploadFile

from app.api.dependencies import CanManageInvoices, DbSession
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED
from app.api.v1.endpoints.files import Storage
from app.schemas.historical_invoice import HistoricalCommit, HistoricalImport, HistoricalReport
from app.services.historical_invoices import ORIGINAL_MAX_BYTES, HistoricalInvoices

router = APIRouter(prefix="/historical-invoices", tags=["Historical invoices"], responses=PROTECTED)


@router.post("/preview", response_model=HistoricalReport)
def preview_import(
    admin: CanManageInvoices, session: DbSession, body: HistoricalImport
) -> HistoricalReport:
    """Checks every row: valid, invalid (and why) or duplicate. Nothing is recorded."""
    return HistoricalReport.model_validate(HistoricalInvoices(session, admin).preview(body.rows))


@router.post("/import", response_model=HistoricalReport, responses=CONFLICT)
def commit_import(
    admin: CanManageInvoices, session: DbSession, body: HistoricalCommit
) -> HistoricalReport:
    """Records the rows that are still valid, in one transaction, as issued invoices with
    their original numbers. The live number series is not touched and nothing is emailed."""
    return HistoricalReport.model_validate(HistoricalInvoices(session, admin).commit(body.rows))


@router.put("/{invoice_id}/original", status_code=204, responses={**NOT_FOUND, **CONFLICT})
def attach_original(
    admin: CanManageInvoices,
    session: DbSession,
    storage: Storage,
    invoice_id: uuid.UUID,
    file: UploadFile,
) -> None:
    """The original PDF, at most 10 MB, attached once and never replaced."""
    HistoricalInvoices(session, admin).attach_original(
        invoice_id, file.file.read(ORIGINAL_MAX_BYTES + 1), file.filename, storage
    )
