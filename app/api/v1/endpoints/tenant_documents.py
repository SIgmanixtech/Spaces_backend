"""Tenant document register endpoints (Phase 2, 15 Dec 2026). Administrators only."""

import uuid

from fastapi import APIRouter, Response, UploadFile

from app.api.dependencies import CurrentAdmin, DbSession
from app.api.responses import CONFLICT, NOT_FOUND, PROTECTED
from app.api.v1.endpoints.files import Storage
from app.schemas.tenant_documents import (
    DocumentLink,
    TenantDocumentCreate,
    TenantDocumentRead,
    TenantDocumentUpdate,
)
from app.services.tenant_documents import DOCUMENT_MAX_BYTES, TenantDocumentService

router = APIRouter(
    prefix="/tenants/{tenant_id}/documents", tags=["Tenant documents"], responses=PROTECTED
)


@router.get("", response_model=list[TenantDocumentRead], responses=NOT_FOUND)
def list_documents(
    admin: CurrentAdmin, session: DbSession, storage: Storage, tenant_id: uuid.UUID
) -> list[TenantDocumentRead]:
    return TenantDocumentService(session, admin, storage).list(tenant_id)


@router.post("", status_code=201, response_model=TenantDocumentRead, responses=NOT_FOUND)
def create_document(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    body: TenantDocumentCreate,
) -> TenantDocumentRead:
    """Adds an entry, PENDING until its file is uploaded. Only the last four characters of
    `document_number` are kept."""
    return TenantDocumentService(session, admin, storage).create(tenant_id, body.model_dump())


@router.patch("/{doc_id}", response_model=TenantDocumentRead, responses={**NOT_FOUND, **CONFLICT})
def update_document(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    body: TenantDocumentUpdate,
) -> TenantDocumentRead:
    return TenantDocumentService(session, admin, storage).update(
        tenant_id, doc_id, body.model_dump(exclude_unset=True)
    )


@router.put(
    "/{doc_id}/file", response_model=TenantDocumentRead, responses={**NOT_FOUND, **CONFLICT}
)
def upload_document(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
    file: UploadFile,
) -> TenantDocumentRead:
    """PDF, JPG or PNG, at most 10 MB."""
    return TenantDocumentService(session, admin, storage).upload(
        tenant_id, doc_id, file.file.read(DOCUMENT_MAX_BYTES + 1), file.filename
    )


@router.get("/{doc_id}/file", response_model=DocumentLink, responses=NOT_FOUND)
def document_link(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
) -> DocumentLink:
    """A link valid for five minutes."""
    return TenantDocumentService(session, admin, storage).link(tenant_id, doc_id)


@router.post("/{doc_id}/verify", response_model=TenantDocumentRead, responses=NOT_FOUND)
def verify_document(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
) -> TenantDocumentRead:
    return TenantDocumentService(session, admin, storage).verify(tenant_id, doc_id)


@router.delete("/{doc_id}", status_code=204, responses={**NOT_FOUND, **CONFLICT})
def delete_document(
    admin: CurrentAdmin,
    session: DbSession,
    storage: Storage,
    tenant_id: uuid.UUID,
    doc_id: uuid.UUID,
) -> Response:
    """Verified documents are kept and cannot be deleted."""
    TenantDocumentService(session, admin, storage).delete(tenant_id, doc_id)
    return Response(status_code=204)
