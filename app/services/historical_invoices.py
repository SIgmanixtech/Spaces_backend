"""Historical invoices: invoices issued before this app, recorded with their original
numbers (15 Dec 2026, migration 0039).

- Nothing is filled in: every amount, date, number and issuer comes from the source
  document, and the GST given must be exactly what the saved line and rate produce, so
  the stored breakdown is the document's (otherwise the row is refused).
- The normal issuing path is never used: no number is taken from the live series, no
  signature is stamped, no email is sent, no internal allocation is made.
- A number already recorded for the same GSTIN (in the app or by an earlier import) is a
  duplicate and is never recorded twice.
- A preview changes nothing. Recording needs the word IMPORT and records only the rows
  that are still valid, in one transaction, each logged.
- The declared payment status is kept as a note; only payments recorded and verified
  here count as paid.
- Once recorded, a historical invoice is not edited, cancelled or emailed. Its original
  PDF can be attached once and is never replaced.
"""

from __future__ import annotations

import uuid
from collections import Counter
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import BadRequestError, ConflictError, NotFoundError
from app.models.company import CompanyProfile
from app.models.enums import ChargeCategory, InvoiceStatus, TaxTreatment
from app.models.invoice import Invoice, InvoiceLine
from app.models.property import Property
from app.models.space import Space
from app.models.tenant import Tenant, TenantOccupancy
from app.models.user import AppUser
from app.schemas.historical_invoice import HistoricalInvoiceIn, HistoricalRowResult
from app.services.base import commit, flush, log_activity
from app.services.files import clean_name, inspect_content
from app.services.invoice_tax import invoice_totals
from app.services.issuers import permitted_ids
from app.storage import ObjectStorage

ORIGINAL_MAX_BYTES = 10 * 1024 * 1024
LABEL = {"LEASE": "Space Fee", "MAINTENANCE": "Maintenance Fee"}
CATEGORY = {"LEASE": ChargeCategory.SPACE_FEE, "MAINTENANCE": ChargeCategory.MAINTENANCE_FEE}


class _Checked:
    def __init__(self, number: int, row: HistoricalInvoiceIn) -> None:
        self.number = number
        self.row = row
        self.problems: list[str] = []
        self.warnings: list[str] = []
        self.duplicate = False
        self.issuer: CompanyProfile | None = None
        self.property: Property | None = None
        self.tenant: Tenant | None = None
        self.space: Space | None = None
        self.contract: TenantOccupancy | None = None
        self.cgst = self.sgst = Decimal(0)
        self.total = Decimal(0)
        self.invoice_id: uuid.UUID | None = None

    @property
    def status(self) -> str:
        if self.duplicate:
            return "DUPLICATE"
        return "INVALID" if self.problems else "VALID"

    def result(self) -> HistoricalRowResult:
        r = self.row
        return HistoricalRowResult(
            row=self.number,
            invoice_number=r.invoice_number,
            status=self.status,  # type: ignore[arg-type]
            problems=self.problems,
            warnings=self.warnings,
            issuer=self.issuer.legal_name if self.issuer else None,
            issuer_verified=(self.issuer.verification_status == "VERIFIED")
            if self.issuer
            else None,
            property=self.property.name if self.property else None,
            tenant=(self.tenant.company_name or self.tenant.name) if self.tenant else None,
            space=self.space.name if self.space else None,
            contract=self.contract.reference if self.contract else None,
            taxable=r.taxable,
            cgst=self.cgst,
            sgst=self.sgst,
            total=self.total,
            invoice_id=self.invoice_id,
        )


class HistoricalInvoices:
    def __init__(self, session: Session, actor: AppUser) -> None:
        self.session = session
        self.actor = actor

    # --- checking ---------------------------------------------------------------------------

    def check(self, rows: list[HistoricalInvoiceIn]) -> list[_Checked]:
        checked = [_Checked(n, row) for n, row in enumerate(rows, start=1)]
        seen = Counter((c.row.issuer_gstin.upper(), c.row.invoice_number.strip()) for c in checked)
        for c in checked:
            self._one(c)
            key = (c.row.issuer_gstin.upper(), c.row.invoice_number.strip())
            if seen[key] > 1:
                c.duplicate = True
                c.problems.append("The same number appears more than once in this import.")
        return checked

    def _one(self, c: _Checked) -> None:
        r = c.row
        s = self.session
        gstin = r.issuer_gstin.upper()
        number = r.invoice_number.strip()
        profiles = list(
            s.scalars(select(CompanyProfile).where(func.upper(CompanyProfile.gstin) == gstin))
        )
        if len(profiles) != 1:
            c.problems.append(
                f"No company with GSTIN {gstin} is recorded. Add the issuer's company profile."
                if not profiles
                else f"More than one company has GSTIN {gstin}."
            )
        else:
            c.issuer = profiles[0]
            if c.issuer.verification_status != "VERIFIED":
                c.warnings.append(f"{c.issuer.legal_name} is not verified yet.")
        existing = s.scalar(
            select(Invoice.reference).where(
                func.upper(Invoice.number_gstin) == gstin, Invoice.invoice_number == number
            )
        )
        if existing:
            c.duplicate = True
            c.problems.append(f"{number} is already recorded for this GSTIN ({existing}).")

        c.property = s.scalar(
            select(Property).where(Property.code == r.property_code, Property.archived_at.is_(None))
        )
        if c.property is None:
            c.problems.append(f"No property has the code {r.property_code}.")
        elif c.issuer is not None and c.issuer.id not in permitted_ids(s, c.property.id):
            c.warnings.append(
                f"{c.issuer.legal_name} is not a permitted issuer of {c.property.name} today."
            )

        name = r.tenant_name.strip().lower()
        tenants = list(
            s.scalars(
                select(Tenant).where(
                    Tenant.archived_at.is_(None),
                    (func.lower(Tenant.name) == name) | (func.lower(Tenant.company_name) == name),
                )
            )
        )
        if len(tenants) != 1:
            c.problems.append(
                f"No tenant is named {r.tenant_name}."
                if not tenants
                else f"More than one tenant is named {r.tenant_name}."
            )
        else:
            c.tenant = tenants[0]

        if r.space_code:
            if c.property is not None:
                c.space = s.scalar(
                    select(Space).where(
                        Space.property_id == c.property.id,
                        Space.code == r.space_code,
                        Space.archived_at.is_(None),
                    )
                )
            if c.space is None:
                c.problems.append(f"No space {r.space_code} at property {r.property_code}.")
        if r.contract_reference:
            c.contract = s.scalar(
                select(TenantOccupancy).where(TenantOccupancy.reference == r.contract_reference)
            )
            if c.contract is None:
                c.problems.append(f"No contract {r.contract_reference}.")
            else:
                if c.tenant is not None and c.contract.tenant_id != c.tenant.id:
                    c.problems.append(f"Contract {c.contract.reference} is another tenant's.")
                if c.property is not None and c.contract.property_id != c.property.id:
                    c.problems.append(f"Contract {c.contract.reference} is at another property.")
                if c.space is not None and c.contract.space_id not in (None, c.space.id):
                    c.problems.append(f"Contract {c.contract.reference} is for another space.")
        else:
            c.warnings.append("No contract given: it is recorded against the tenant only.")

        if r.due_date and r.due_date < r.invoice_date:
            c.problems.append("The due date is before the invoice date.")
        if r.period_start and r.period_end and r.period_end < r.period_start:
            c.problems.append("The period ends before it starts.")
        if bool(r.period_start) != bool(r.period_end):
            c.problems.append("Give both ends of the billing period, or neither.")

        # The GST must be exactly what the saved line and rate give, so nothing is guessed.
        if r.igst > 0:
            c.problems.append("IGST invoices are not supported here; record it by hand.")
        treatment = TaxTreatment.ADDITIONAL.value if r.gst_rate else None
        parts = invoice_totals([r.taxable], treatment, r.gst_rate)
        c.cgst, c.sgst, c.total = parts.cgst, parts.sgst, parts.total
        if r.gst_rate is None and (r.cgst or r.sgst):
            c.problems.append("CGST or SGST is given without the GST rate.")
        elif (r.cgst, r.sgst) != (parts.cgst, parts.sgst):
            c.problems.append(
                f"CGST {r.cgst} and SGST {r.sgst} do not match {r.gst_rate}% of "
                f"{r.taxable} ({parts.cgst} and {parts.sgst}). Check the source document."
            )
        if r.total != parts.total:
            c.problems.append(
                f"The total {r.total} does not match the taxable amount and GST "
                f"({parts.total}). Check the source document."
            )
        if c.contract is not None and r.period_start:
            clash = s.scalar(
                select(Invoice.reference).where(
                    Invoice.contract_id == c.contract.id,
                    Invoice.status != InvoiceStatus.CANCELLED,
                    Invoice.period_start == r.period_start,
                    Invoice.id.in_(
                        select(InvoiceLine.invoice_id).where(
                            InvoiceLine.category == CATEGORY[r.invoice_type].value
                        )
                    ),
                )
            )
            if clash:
                c.warnings.append(f"{clash} already charges this contract for that period.")
        if r.payment_status in ("PAID", "PARTLY_PAID"):
            c.warnings.append(
                "Declared paid: record and verify the payment for it to count as paid."
            )

    # --- recording --------------------------------------------------------------------------

    def preview(self, rows: list[HistoricalInvoiceIn]) -> dict[str, Any]:
        checked = self.check(rows)
        self.session.rollback()  # a preview never changes anything
        return self._report(checked, committed=False)

    def commit(self, rows: list[HistoricalInvoiceIn]) -> dict[str, Any]:
        from app.services.invoice_drafts import open_account

        checked = self.check(rows)
        valid = [c for c in checked if c.status == "VALID"]
        if not valid:
            raise ConflictError("No row is valid, so nothing was recorded. Check the preview.")
        batch = uuid.uuid4().hex[:12]
        zone = ZoneInfo(get_settings().business_timezone)
        for c in valid:
            r = c.row
            assert c.issuer and c.tenant and c.property  # valid rows have them
            account_id = open_account(
                self.session, self.actor, c.tenant.id, "a historical invoice was recorded."
            )
            invoice = Invoice(
                account_id=account_id,
                contract_id=c.contract.id if c.contract else None,
                status=InvoiceStatus.ISSUED.value,
                origin="HISTORICAL",
                invoice_number=r.invoice_number.strip(),
                number_gstin=(c.issuer.gstin or "").upper(),
                issuer_profile_id=c.issuer.id,
                invoice_date=r.invoice_date,
                due_date=r.due_date,
                period_start=r.period_start,
                period_end=r.period_end,
                currency="INR",
                gst_treatment=TaxTreatment.ADDITIONAL.value if r.gst_rate else None,
                gst_rate=r.gst_rate,
                # The original invoice date, at the start of that day in India.
                issued_at=datetime.combine(r.invoice_date, time(0), tzinfo=zone).astimezone(UTC),
                issued_by=self.actor.id,
                issued_details={
                    "historical": True,
                    "seller": {"legal_name": c.issuer.legal_name, "gstin": c.issuer.gstin},
                },
                source_details={
                    "import_batch": batch,
                    "declared_payment_status": r.payment_status,
                    "source_file": clean_name(r.source_file) if r.source_file else None,
                    "property_code": r.property_code,
                    "space_code": r.space_code,
                    "notes": r.notes,
                },
                notes="Issued before this app; recorded with its original number. "
                + (r.notes or ""),
                created_by=self.actor.id,
                updated_by=self.actor.id,
            )
            self.session.add(invoice)
            flush(self.session)
            self.session.add(
                InvoiceLine(
                    invoice_id=invoice.id,
                    category=CATEGORY[r.invoice_type].value,
                    description=(r.description or LABEL[r.invoice_type])[:500],
                    amount=r.taxable,
                    sort_order=0,
                )
            )
            c.invoice_id = invoice.id
            log_activity(
                self.session,
                self.actor,
                action="historical_recorded",
                entity_type="invoices",
                entity_id=invoice.id,
                property_id=c.property.id,
                message=f"Historical invoice {invoice.invoice_number} of {c.issuer.legal_name} "
                f"recorded as {invoice.reference} (import {batch}).",
            )
        flush(self.session)
        commit(self.session)
        return self._report(checked, committed=True)

    @staticmethod
    def _report(checked: list[_Checked], committed: bool) -> dict[str, Any]:
        statuses = Counter(c.status for c in checked)
        return {
            "committed": committed,
            "valid": statuses["VALID"],
            "invalid": statuses["INVALID"],
            "duplicate": statuses["DUPLICATE"],
            "rows": [c.result() for c in checked],
        }

    # --- the original PDF -------------------------------------------------------------------

    def attach_original(
        self, invoice_id: uuid.UUID, data: bytes, name: str | None, storage: ObjectStorage
    ) -> None:
        invoice = self.session.scalar(
            select(Invoice).where(Invoice.id == invoice_id).with_for_update()
        )
        if invoice is None:
            raise NotFoundError("Invoice not found.")
        if invoice.origin != "HISTORICAL":
            raise ConflictError("Only a historical invoice takes an original PDF.")
        if invoice.source_file_path:
            raise ConflictError("Its original PDF is already attached and is never replaced.")
        if not data:
            raise BadRequestError("The file is empty.")
        if len(data) > ORIGINAL_MAX_BYTES:
            raise BadRequestError("The file is larger than 10 MB.")
        content = inspect_content(data)
        if content is None or content.content_type != "application/pdf":
            raise BadRequestError("The file must be a complete PDF.")
        path = f"invoices/historical/{invoice.id}-{uuid.uuid4().hex}.pdf"
        storage.put(path, data, "application/pdf")
        invoice.source_file_path = path
        invoice.source_details = {
            **(invoice.source_details or {}),
            "original_file_name": clean_name(name),
        }
        log_activity(
            self.session,
            self.actor,
            action="historical_original_attached",
            entity_type="invoices",
            entity_id=invoice.id,
            property_id=None,
            message=f"Original PDF attached to historical invoice {invoice.invoice_number}.",
        )
        try:
            commit(self.session)
        except BaseException:
            storage.delete(path)
            raise
