"""An invoice as a PDF (owner request of 1 Dec 2026).

The seller is the company profile of the property the invoice is for; without one there
is no PDF. Seller and buyer are kept on the invoice when it is issued, so a later edit
never changes it. GST is not calculated (D6 is open), so the PDF is titled "INVOICE",
never "TAX INVOICE", and says so. Internal notes are never printed. Payments are shown as
they are when the PDF is made: only verified ones count.
"""

from __future__ import annotations

import io
import unicodedata
import uuid
from datetime import date
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import ConflictError
from app.models.account import Account
from app.models.booking import Booking
from app.models.company import CompanyProfile
from app.models.enums import ChargeCategory, InvoiceStatus
from app.models.invoice import Invoice
from app.models.property import Property
from app.models.tenant import Tenant, TenantOccupancy
from app.schemas.invoice import InvoiceRead
from app.services.amount_words import rupees_in_words
from app.services.coworking_terms import money

CATEGORY = {
    ChargeCategory.SPACE_FEE: "Space Fee",
    ChargeCategory.MAINTENANCE_FEE: "Maintenance Fee",
    ChargeCategory.REIMBURSEMENT_FEE: "Reimbursement Fee",
}
SELLER = (
    "legal_name",
    "registered_address",
    "gstin",
    "pan",
    "cin",
    "phone",
    "email",
    "bank_name",
    "bank_account_name",
    "bank_account_number",
    "bank_ifsc",
    "bank_branch",
    "upi_id",
)
BUYER = ("name", "company_name", "registered_address", "gstin", "email", "phone")
NO_SELLER = (
    "The PDF needs the company that bills this invoice. Link a company profile to the "
    "property (Contracts > Company Profiles). If the invoice has no contract and the tenant "
    "uses more than one company's properties, make it again with its contract."
)
TAX_NOTE = (
    "This is not a GST tax invoice: GST is not calculated or shown separately on this document."
)


def _seller(session: Session, invoice: Invoice, tenant_id: uuid.UUID) -> CompanyProfile | None:
    """The company of the contract's or booking's property. Without either, the company of
    the tenant's properties when they all have the same one; never a guess."""
    if invoice.contract_id is not None:
        properties = select(TenantOccupancy.property_id).where(
            TenantOccupancy.id == invoice.contract_id
        )
    elif invoice.booking_id is not None:
        properties = select(Booking.property_id).where(Booking.id == invoice.booking_id)
    else:
        properties = (
            select(TenantOccupancy.property_id)
            .where(TenantOccupancy.tenant_id == tenant_id)
            .union(select(Booking.property_id).where(Booking.tenant_id == tenant_id))
        )
    found = set(
        session.scalars(select(Property.company_profile_id).where(Property.id.in_(properties)))
    )
    only = found.pop() if len(found) == 1 else None
    return session.get(CompanyProfile, only) if only else None


def invoice_details(session: Session, invoice: Invoice) -> dict[str, Any] | None:
    """Seller, buyer and booking to print; None when the billing company is not known."""
    if invoice.issued_details:
        return invoice.issued_details
    tenant = session.scalars(
        select(Tenant)
        .join(Account, Account.tenant_id == Tenant.id)
        .where(Account.id == invoice.account_id)
    ).one()
    seller = _seller(session, invoice, tenant.id)
    if seller is None:
        return None
    return {
        "seller": {k: getattr(seller, k) for k in SELLER},
        "buyer": {k: getattr(tenant, k) for k in BUYER},
    }


def invoice_pdf(session: Session, invoice: Invoice, read: InvoiceRead) -> bytes:
    details = invoice_details(session, invoice)
    if details is None:
        raise ConflictError(NO_SELLER)
    return render(read, details)


# --- drawing ----------------------------------------------------------------------------

INK = colors.HexColor("#1f2937")
MUTED = colors.HexColor("#6b7280")
RULE = colors.HexColor("#d1d5db")
BASE = ParagraphStyle("base", fontName="Helvetica", fontSize=9, leading=12.5, textColor=INK)
SMALL = ParagraphStyle("small", parent=BASE, fontSize=8, leading=11, textColor=MUTED)
BOLD = ParagraphStyle("bold", parent=BASE, fontName="Helvetica-Bold")
RIGHT = ParagraphStyle("right", parent=BASE, alignment=TA_RIGHT)
RIGHT_BOLD = ParagraphStyle("right-bold", parent=BOLD, alignment=TA_RIGHT)
TITLE = ParagraphStyle("title", parent=RIGHT_BOLD, fontSize=20, leading=26)
NAME = ParagraphStyle("name", parent=BOLD, fontSize=13, leading=17)


def _text(value: object) -> str:
    """Safe for a paragraph. The built-in PDF fonts print Western European text only; other
    scripts are refused rather than printed wrongly (a name must never be garbled)."""
    text = str(value).replace("₹", "INR ").replace(" ", " ").replace("‑", "-")
    text = unicodedata.normalize("NFC", text)
    try:
        text.encode("cp1252")
    except UnicodeEncodeError as exc:
        bad = exc.object[exc.start : exc.end]
        raise ConflictError(
            f'The PDF cannot print "{bad}". Names, addresses and line descriptions must be '
            "in English letters."
        ) from None
    return escape(text).replace("\n", "<br/>")


def _p(value: object, style: ParagraphStyle = BASE) -> Paragraph:
    return Paragraph(_text(value), style)


def _day(value: date) -> str:
    return f"{value:%d %b %Y}"


def _block(rows: list[tuple[str | None, Any]]) -> list[Paragraph]:
    return [
        _p(f"{label}: {value}" if label else value) for label, value in rows if value is not None
    ]


def render(read: InvoiceRead, details: dict[str, Any]) -> bytes:
    seller, buyer = details["seller"], details["buyer"]

    def amount(value: Decimal) -> str:
        return f"{read.currency} {money(value)}"

    out = io.BytesIO()
    document = SimpleDocTemplate(
        out,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=20 * mm,
        title=f"Invoice {read.reference}",
        author=seller["legal_name"],
    )
    width = document.width
    top = [("VALIGN", (0, 0), (-1, -1), "TOP")]

    meta = [_p("INVOICE", TITLE), _p(read.reference, RIGHT_BOLD)]
    meta.append(_p(f"Invoice date: {_day(read.invoice_date)}", RIGHT))
    if read.due_date:
        meta.append(_p(f"Due date: {_day(read.due_date)}", RIGHT))
    if read.period_start and read.period_end:
        same = read.period_start == read.period_end
        period = _day(read.period_start) + ("" if same else f" to {_day(read.period_end)}")
        meta.append(_p(f"Period: {period}", RIGHT))
    if read.purpose:
        what = "Lease" if read.purpose == "LEASE" else "Maintenance"
        meta.append(_p(f"For: {what}", RIGHT))
    if read.contract_reference:
        meta.append(_p(f"Contract: {read.contract_reference}", RIGHT))
    if read.booking_reference:
        meta.append(_p(f"Booking: {read.booking_reference}", RIGHT))
    company = [_p(seller["legal_name"], NAME)] + _block(
        [
            (None, seller["registered_address"]),
            ("GSTIN", seller["gstin"]),
            ("PAN", seller["pan"]),
            ("CIN", seller["cin"]),
            ("Phone", seller["phone"]),
            ("Email", seller["email"]),
        ]
    )
    story: list[Any] = [
        Table([[company, meta]], colWidths=[width * 0.56, width * 0.44], style=TableStyle(top)),
        Spacer(1, 6 * mm),
        _p("Billed to", SMALL),
        _p(buyer["company_name"] or buyer["name"], BOLD),
    ]
    story += _block(
        [
            ("Contact", buyer["name"] if buyer["company_name"] else None),
            (None, buyer["registered_address"]),
            ("GSTIN", buyer["gstin"]),
            ("Email", buyer["email"]),
            ("Phone", buyer["phone"]),
        ]
    )
    story.append(Spacer(1, 6 * mm))

    rows = [[_p("Charge", BOLD), _p("Description", BOLD), _p("Amount", RIGHT_BOLD)]]
    for line in read.lines:
        rows.append(
            [_p(CATEGORY[line.category]), _p(line.description), _p(amount(line.amount), RIGHT)]
        )
    story.append(
        Table(
            rows,
            colWidths=[width * 0.22, width * 0.53, width * 0.25],
            repeatRows=1,
            style=TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#f3f4f6")),
                    ("LINEBELOW", (0, 0), (-1, -1), 0.5, RULE),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                    ("TOPPADDING", (0, 0), (-1, -1), 5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ]
            ),
        )
    )
    totals = [["", _p("Total", BOLD), _p(amount(read.total), RIGHT_BOLD)]]
    if read.status == InvoiceStatus.ISSUED:
        totals.append(["", _p("Paid (confirmed)"), _p(amount(read.paid), RIGHT)])
        totals.append(["", _p("Still to pay", BOLD), _p(amount(read.outstanding), RIGHT_BOLD)])
    story.append(Table(totals, colWidths=[width * 0.45, width * 0.27, width * 0.28]))
    if read.currency == "INR":
        story += [Spacer(1, 3 * mm), _p(f"Total in words: {rupees_in_words(read.total)}")]

    has_account = seller["bank_account_number"] and seller["bank_ifsc"]
    if read.status == InvoiceStatus.ISSUED and (has_account or seller["upi_id"]):
        story += [Spacer(1, 6 * mm), _p("Pay to", SMALL)]
        if has_account:
            story += _block(
                [
                    ("Account name", seller["bank_account_name"]),
                    ("Account number", seller["bank_account_number"]),
                    ("IFSC", seller["bank_ifsc"]),
                    ("Bank", seller["bank_name"]),
                    ("Branch", seller["bank_branch"]),
                ]
            )
        story += _block([("UPI", seller["upi_id"])])
    story += [Spacer(1, 6 * mm), _p(TAX_NOTE, SMALL)]

    mark = {
        InvoiceStatus.DRAFT: "DRAFT - NOT ISSUED",
        InvoiceStatus.CANCELLED: "CANCELLED",
    }.get(read.status)

    def page(canvas: Canvas, _: SimpleDocTemplate) -> None:
        canvas.saveState()
        if mark:
            canvas.setFillColor(colors.HexColor("#b91c1c"), alpha=0.14)
            canvas.setFont("Helvetica-Bold", 46)
            canvas.translate(A4[0] / 2, A4[1] / 2)
            canvas.rotate(40)
            canvas.drawCentredString(0, 0, mark)
        canvas.restoreState()
        canvas.saveState()
        canvas.setFillColor(MUTED)
        canvas.setFont("Helvetica", 8)
        canvas.drawString(18 * mm, 11 * mm, read.reference)
        canvas.drawRightString(A4[0] - 18 * mm, 11 * mm, f"Page {canvas.getPageNumber()}")
        canvas.restoreState()

    document.build(story, onFirstPage=page, onLaterPages=page)
    return out.getvalue()
