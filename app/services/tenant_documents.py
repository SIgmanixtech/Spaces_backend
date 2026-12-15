"""A tenant's document register (Phase 2, 15 Dec 2026).

Each entry is a document expected or received from the tenant: PAN card, Aadhaar, GST
certificate and so on. Files are PDF, JPG or PNG up to 10 MB, checked from their content,
stored privately under ``tenants/<tenant id>/documents/`` and read only through a
short-lived signed link by administrators.

Identity numbers: only the last four characters are kept and shown; the full number is
never stored, logged or returned. A document is VERIFIED only once it has a file, and a
verified document's file cannot be replaced or deleted (supersede it with a new entry).
"""

from __future__ import annotations

import contextlib
import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.tenant import Tenant, TenantDocument
from app.models.user import AppUser
from app.schemas.tenant_documents import DocumentLink, TenantDocumentRead
from app.services.base import commit, log_activity
from app.services.files import clean_name, inspect_content
from app.storage import ObjectStorage

DOCUMENT_TYPES = {"application/pdf": "pdf", "image/png": "png", "image/jpeg": "jpg"}
DOCUMENT_MAX_BYTES = 10 * 1024 * 1024
LINK_SECONDS = 300
LABELS = {
    "PAN_CARD": "PAN card",
    "AADHAAR": "Aadhaar",
    "GST_CERTIFICATE": "GST certificate",
    "INCORPORATION_CERTIFICATE": "Certificate of incorporation",
    "ADDRESS_PROOF": "Address proof",
    "PHOTO": "Photo",
    "AUTHORISATION_LETTER": "Authorisation letter",
    "SIGNED_AGREEMENT": "Signed agreement",
    "OTHER": "Other document",
}


def last4(number: str | None) -> str | None:
    """The last four letters or digits of an identity number, or None."""
    if not number:
        return None
    kept = re.sub(r"[^0-9A-Za-z]", "", number).upper()
    return kept[-4:] or None


def masked(tail: str | None) -> str | None:
    return f"••••{tail}" if tail else None


def to_read(doc: TenantDocument) -> TenantDocumentRead:
    return TenantDocumentRead(
        id=doc.id,
        tenant_id=doc.tenant_id,
        document_type=doc.document_type,  # type: ignore[arg-type]
        title=doc.title,
        number_masked=masked(doc.number_last4),
        status=doc.status,  # type: ignore[arg-type]
        expiry_date=doc.expiry_date,
        notes=doc.notes,
        has_file=doc.storage_path is not None,
        file_name=doc.file_name,
        content_type=doc.content_type,
        size_bytes=doc.size_bytes,
        uploaded_at=doc.uploaded_at,
        verified_at=doc.verified_at,
        created_at=doc.created_at,
    )


class TenantDocumentService:
    def __init__(self, session: Session, actor: AppUser, storage: ObjectStorage) -> None:
        self.session = session
        self.actor = actor
        self.storage = storage

    def _tenant(self, tenant_id: uuid.UUID) -> Tenant:
        tenant = self.session.get(Tenant, tenant_id)
        if tenant is None:
            raise NotFoundError("Tenant not found.")
        return tenant

    def _doc(self, tenant_id: uuid.UUID, doc_id: uuid.UUID) -> TenantDocument:
        doc = self.session.get(TenantDocument, doc_id, with_for_update=True)
        if doc is None or doc.tenant_id != tenant_id:
            raise NotFoundError("Document not found.")
        return doc

    def _log(self, doc: TenantDocument, action: str, what: str) -> None:
        log_activity(
            self.session,
            self.actor,
            action=action,
            entity_type="tenants",
            entity_id=doc.tenant_id,
            property_id=None,
            message=f"{LABELS[doc.document_type]} {what}.",
        )

    def list(self, tenant_id: uuid.UUID) -> list[TenantDocumentRead]:
        self._tenant(tenant_id)
        docs = self.session.scalars(
            select(TenantDocument)
            .where(TenantDocument.tenant_id == tenant_id)
            .order_by(TenantDocument.document_type, TenantDocument.created_at)
        ).all()
        return [to_read(d) for d in docs]

    def create(self, tenant_id: uuid.UUID, values: dict[str, Any]) -> TenantDocumentRead:
        self._tenant(tenant_id)
        number = values.pop("document_number", None)
        doc = TenantDocument(
            tenant_id=tenant_id, number_last4=last4(number), created_by=self.actor.id, **values
        )
        self.session.add(doc)
        self.session.flush()
        self._log(doc, "document_registered", "added to the document register")
        commit(self.session)
        return to_read(doc)

    def update(
        self, tenant_id: uuid.UUID, doc_id: uuid.UUID, values: dict[str, Any]
    ) -> TenantDocumentRead:
        doc = self._doc(tenant_id, doc_id)
        if doc.status == "VERIFIED":
            raise ConflictError("A verified document cannot be changed. Add a new entry.")
        if "document_number" in values:
            doc.number_last4 = last4(values.pop("document_number"))
        if values.get("status") == "RECEIVED" and doc.storage_path is None:
            raise BadRequestError("Upload the file before marking the document received.")
        for key, value in values.items():
            setattr(doc, key, value)
        self._log(doc, "document_updated", f"updated ({doc.status.lower()})")
        commit(self.session)
        return to_read(doc)

    def upload(
        self, tenant_id: uuid.UUID, doc_id: uuid.UUID, data: bytes, name: str | None
    ) -> TenantDocumentRead:
        if not data:
            raise BadRequestError("The file is empty.")
        if len(data) > DOCUMENT_MAX_BYTES:
            raise BadRequestError("The file is larger than 10 MB.")
        content = inspect_content(data)
        if content is None or content.content_type not in DOCUMENT_TYPES:
            raise BadRequestError("The file must be a complete PDF, JPG or PNG.")
        doc = self._doc(tenant_id, doc_id)
        if doc.status == "VERIFIED":
            raise ConflictError("A verified document's file cannot be replaced. Add a new entry.")
        ext = DOCUMENT_TYPES[content.content_type]
        path = f"tenants/{tenant_id}/documents/{doc.id}-{uuid.uuid4().hex}.{ext}"
        self.storage.put(path, data, content.content_type)
        previous = doc.storage_path
        doc.storage_path = path
        doc.file_name = clean_name(name)
        doc.content_type = content.content_type
        doc.size_bytes = len(data)
        doc.uploaded_at = datetime.now(UTC)
        if doc.status in ("PENDING", "REJECTED"):
            doc.status = "RECEIVED"
        self._log(doc, "document_uploaded", "file uploaded")
        try:
            commit(self.session)
        except BaseException:
            self.storage.delete(path)
            raise
        if previous:
            with contextlib.suppress(Exception):
                self.storage.delete(previous)
        return to_read(doc)

    def verify(self, tenant_id: uuid.UUID, doc_id: uuid.UUID) -> TenantDocumentRead:
        doc = self._doc(tenant_id, doc_id)
        if doc.storage_path is None:
            raise BadRequestError("Upload the document before verifying it.")
        if doc.status == "VERIFIED":
            return to_read(doc)
        doc.status = "VERIFIED"
        doc.verified_at = datetime.now(UTC)
        doc.verified_by = self.actor.id
        self._log(doc, "document_verified", "verified")
        commit(self.session)
        return to_read(doc)

    def link(self, tenant_id: uuid.UUID, doc_id: uuid.UUID) -> DocumentLink:
        doc = self.session.get(TenantDocument, doc_id)
        if doc is None or doc.tenant_id != tenant_id:
            raise NotFoundError("Document not found.")
        if doc.storage_path is None:
            raise NotFoundError("This document has no file yet.")
        signed = self.storage.signed_url(doc.storage_path, LINK_SECONDS)
        return DocumentLink(
            url=signed.url,
            expires_in=LINK_SECONDS,
            content_type=doc.content_type or "",
            file_name=doc.file_name,
        )

    def delete(self, tenant_id: uuid.UUID, doc_id: uuid.UUID) -> None:
        doc = self._doc(tenant_id, doc_id)
        if doc.status == "VERIFIED":
            raise ConflictError("A verified document is kept. It cannot be deleted.")
        path = doc.storage_path
        self._log(doc, "document_removed", "removed from the document register")
        self.session.delete(doc)
        commit(self.session)
        if path:
            with contextlib.suppress(Exception):
                self.storage.delete(path)
